"""Bounded checks for a newer VRCForge release in the current channel."""

from __future__ import annotations

import http.client
import json
import re
import threading
from dataclasses import dataclass
from typing import Any, Callable, Protocol


APP_UPDATE_SCHEMA = "vrcforge.app_update.v1"
GITHUB_RELEASE_API_HOST = "api.github.com"
GITHUB_RELEASE_API_PATH = "/repos/ayyitong888/VRCForge/releases/latest"
GITHUB_NIGHTLY_API_PATH = "/repos/ayyitong888/VRCForge/releases?per_page=10"
GITHUB_RELEASE_API_URL = f"https://{GITHUB_RELEASE_API_HOST}{GITHUB_RELEASE_API_PATH}"
GITHUB_RELEASE_PAGE_PREFIX = "https://github.com/ayyitong888/VRCForge/releases/tag/v"
MAX_RELEASE_RESPONSE_BYTES = 64 * 1024
MAX_NIGHTLY_RESPONSE_BYTES = 256 * 1024
RELEASE_REQUEST_TIMEOUT_SECONDS = 4.0

_STABLE_VERSION_PATTERN = re.compile(r"^v?(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})$")
_PRERELEASE_PATTERN = re.compile(r"[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*(?:\+[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*)?")
_NIGHTLY_PATTERN = re.compile(r"next(?:\.(0|[1-9][0-9]{0,8}))?")


def _nightly_sequence(suffix: str) -> int | None:
    match = _NIGHTLY_PATTERN.fullmatch(suffix)
    if match is None:
        return None
    return int(match[1]) if match[1] is not None else -1


@dataclass(frozen=True, order=True)
class StableVersion:
    major: int
    minor: int
    patch: int

    @property
    def parts(self) -> tuple[int, int, int]:
        return (self.major, self.minor, self.patch)

    def __str__(self) -> str:
        return f"{self.major}.{self.minor}.{self.patch}"

    @classmethod
    def parse(cls, raw: str) -> "StableVersion":
        match = _STABLE_VERSION_PATTERN.fullmatch(str(raw or "").strip())
        if match is None:
            raise ValueError("version must be a canonical stable MAJOR.MINOR.PATCH value")
        return cls(*(int(part) for part in match.groups()))


class ReleaseClient(Protocol):
    def fetch(self, cancel_event: threading.Event) -> bytes: ...

    def cancel(self) -> None: ...


class GitHubReleaseClient:
    """Perform one bounded HTTPS GET against the compile-time GitHub endpoint."""

    def __init__(
        self,
        *,
        nightly: bool = False,
        connection_factory: Callable[[str, float], Any] | None = None,
    ) -> None:
        self._path = GITHUB_NIGHTLY_API_PATH if nightly else GITHUB_RELEASE_API_PATH
        self._max_bytes = MAX_NIGHTLY_RESPONSE_BYTES if nightly else MAX_RELEASE_RESPONSE_BYTES
        self._connection_factory = connection_factory or (
            lambda host, timeout: http.client.HTTPSConnection(host, timeout=timeout)
        )
        self._lock = threading.Lock()
        self._active_connection: Any | None = None

    def fetch(self, cancel_event: threading.Event) -> bytes:
        if cancel_event.is_set():
            raise RuntimeError("request cancelled")
        connection = self._connection_factory(
            GITHUB_RELEASE_API_HOST,
            RELEASE_REQUEST_TIMEOUT_SECONDS,
        )
        with self._lock:
            self._active_connection = connection
        try:
            connection.request(
                "GET",
                self._path,
                None,
                {
                    "Accept": "application/vnd.github+json",
                    "Connection": "close",
                    "User-Agent": "VRCForge-App-Update",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            )
            response = connection.getresponse()
            if int(response.status) != 200:
                raise RuntimeError("release endpoint returned a non-success status")
            declared_length = response.getheader("Content-Length")
            if declared_length is not None:
                try:
                    length = int(declared_length)
                except (TypeError, ValueError) as exc:
                    raise RuntimeError("release endpoint returned an invalid response length") from exc
                if length < 0 or length > self._max_bytes:
                    raise RuntimeError("release endpoint response exceeded the byte limit")
            body = response.read(self._max_bytes + 1)
            if len(body) > self._max_bytes:
                raise RuntimeError("release endpoint response exceeded the byte limit")
            if cancel_event.is_set():
                raise RuntimeError("request cancelled")
            return bytes(body)
        finally:
            with self._lock:
                if self._active_connection is connection:
                    self._active_connection = None
            try:
                connection.close()
            except Exception:  # noqa: BLE001 - best-effort transport cleanup.
                pass

    def cancel(self) -> None:
        with self._lock:
            connection = self._active_connection
        if connection is not None:
            try:
                connection.close()
            except Exception:  # noqa: BLE001 - cancellation remains best effort.
                pass


def _cancelled_base() -> dict[str, Any]:
    return {
        "ok": False,
        "status": "cancelled",
        "latestVersion": "",
        "releaseUrl": "",
    }


def _unavailable_base() -> dict[str, Any]:
    return {
        "ok": False,
        "status": "unavailable",
        "latestVersion": "",
        "releaseUrl": "",
    }


class AppUpdateService:
    """Cache startup evidence while allowing explicit fresh checks."""

    def __init__(self, current_version: str, *, client: ReleaseClient | None = None) -> None:
        base, separator, suffix = str(current_version or "").strip().partition("-")
        self._current = StableVersion.parse(base)
        if separator and not _PRERELEASE_PATTERN.fullmatch(suffix):
            raise ValueError("current version has an invalid prerelease suffix")
        self._prerelease = suffix
        self._nightly = _nightly_sequence(suffix.partition("+")[0])
        self._client: ReleaseClient = client or GitHubReleaseClient(nightly=self._nightly is not None)
        self._cancel_event = threading.Event()
        self._condition = threading.Condition()
        self._closed = False
        self._inflight = False
        self._result: dict[str, Any] | None = None

    @property
    def current_version(self) -> str:
        return f"{self._current}-{self._prerelease}" if self._prerelease else str(self._current)

    @staticmethod
    def _release_result(version: str, update_available: bool) -> dict[str, Any]:
        return {
            "ok": True,
            "status": "update_available" if update_available else "up_to_date",
            "latestVersion": version,
            "releaseUrl": f"{GITHUB_RELEASE_PAGE_PREFIX}{version}" if update_available else "",
        }

    def _check_nightly_releases(self, document: Any, current: int) -> dict[str, Any]:
        if not isinstance(document, list):
            raise ValueError("nightly release response must be an array")
        prefix = f"v{self._current}-"
        candidates = []
        for release in document:
            if not isinstance(release, dict) or release.get("draft") is not False or release.get("prerelease") is not True:
                continue
            tag = str(release.get("tag_name") or "")
            if tag.startswith(prefix) and (sequence := _nightly_sequence(tag[len(prefix):])) is not None:
                candidates.append((sequence, tag[1:]))
        if not candidates:
            return self._release_result("", False)
        sequence, version = max(candidates)
        return self._release_result(version, sequence > current)

    def _perform_check(self) -> dict[str, Any]:
        if self._cancel_event.is_set():
            return _cancelled_base()
        if self._prerelease and self._nightly is None:
            return {"ok": True, "status": "up_to_date"}
        try:
            raw = self._client.fetch(self._cancel_event)
            if self._cancel_event.is_set():
                return _cancelled_base()
            response_limit = MAX_NIGHTLY_RESPONSE_BYTES if self._nightly is not None else MAX_RELEASE_RESPONSE_BYTES
            if len(raw) > response_limit:
                raise ValueError("response exceeded limit")
            document = json.loads(raw.decode("utf-8"))
            if self._nightly is not None:
                return self._check_nightly_releases(document, self._nightly)
            if not isinstance(document, dict):
                raise ValueError("release response must be an object")
            if type(document.get("draft")) is not bool or type(document.get("prerelease")) is not bool:
                raise ValueError("release flags must be boolean")
            if document["draft"] or document["prerelease"]:
                raise ValueError("latest release must be stable")
            latest = StableVersion.parse(str(document.get("tag_name") or ""))
            return self._release_result(str(latest), latest > self._current)
        except Exception:  # noqa: BLE001 - raw transport/response details must not cross this boundary.
            return _cancelled_base() if self._cancel_event.is_set() else _unavailable_base()

    def check(self, *, refresh: bool = False) -> dict[str, Any]:
        owner = False
        with self._condition:
            if self._closed:
                base = _cancelled_base()
            elif self._result is not None and not refresh:
                return dict(self._result)
            elif self._inflight:
                while self._inflight and not self._closed:
                    self._condition.wait()
                if self._result is not None:
                    return dict(self._result)
                base = _cancelled_base() if self._closed else _unavailable_base()
            else:
                self._inflight = True
                owner = True
                base = {}
        if owner:
            base = self._perform_check()
        result = {
            "ok": bool(base.get("ok")),
            "schema": APP_UPDATE_SCHEMA,
            "status": str(base.get("status") or "unavailable"),
            "currentVersion": self.current_version,
            "latestVersion": str(base.get("latestVersion") or ""),
            "releaseUrl": str(base.get("releaseUrl") or ""),
            "shouldNotify": base.get("status") == "update_available",
        }
        if self._prerelease:
            result["currentPrerelease"] = True
        if owner:
            with self._condition:
                self._result = dict(result)
                self._inflight = False
                self._condition.notify_all()
        return result

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._cancel_event.set()
            self._condition.notify_all()
        self._client.cancel()


__all__ = [
    "APP_UPDATE_SCHEMA",
    "GITHUB_RELEASE_API_HOST",
    "GITHUB_RELEASE_API_PATH",
    "GITHUB_RELEASE_API_URL",
    "MAX_RELEASE_RESPONSE_BYTES",
    "AppUpdateService",
    "GitHubReleaseClient",
    "StableVersion",
]
