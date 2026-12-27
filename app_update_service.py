"""Bounded checks for a newer VRCForge release in the selected channel."""

from __future__ import annotations

import gzip
import http.client
import io
import json
import threading
from dataclasses import dataclass
from typing import Any, Callable, Literal, Protocol

from backend.common.semver import SemVerPrecedence, semver_precedence


APP_UPDATE_SCHEMA = "vrcforge.app_update.v1"
GITHUB_RELEASE_API_HOST = "api.github.com"
GITHUB_RELEASE_API_PATH = "/repos/ayyitong888/VRCForge/releases/latest"
GITHUB_RELEASES_API_PATH = "/repos/ayyitong888/VRCForge/releases?per_page=100"
GITHUB_RELEASE_API_URL = f"https://{GITHUB_RELEASE_API_HOST}{GITHUB_RELEASE_API_PATH}"
GITHUB_RELEASE_PAGE_PREFIX = "https://github.com/ayyitong888/VRCForge/releases/tag/v"
MAX_RELEASE_RESPONSE_BYTES = 64 * 1024
MAX_RELEASES_RESPONSE_BYTES = 4 * 1024 * 1024
RELEASE_REQUEST_TIMEOUT_SECONDS = 4.0

UpdateChannel = Literal["stable", "pre"]


def _app_version(version: str) -> SemVerPrecedence:
    key = semver_precedence(version) if version.isascii() else None
    if key is None or max(key[:3]) > 999_999_999:
        raise ValueError("invalid application version")
    return key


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
        version = str(raw or "").strip().removeprefix("v")
        key = _app_version(version)
        if not key.stable or "+" in version:
            raise ValueError("version must be a canonical stable MAJOR.MINOR.PATCH value")
        return cls(*key[:3])


class ReleaseClient(Protocol):
    def fetch(self, cancel_event: threading.Event) -> bytes: ...

    def cancel(self) -> None: ...


class GitHubReleaseClient:
    """Perform one bounded HTTPS GET against the compile-time GitHub endpoint."""

    def __init__(
        self,
        *,
        include_prereleases: bool = False,
        connection_factory: Callable[[str, float], Any] | None = None,
    ) -> None:
        self._path = GITHUB_RELEASES_API_PATH if include_prereleases else GITHUB_RELEASE_API_PATH
        self._max_bytes = MAX_RELEASES_RESPONSE_BYTES if include_prereleases else MAX_RELEASE_RESPONSE_BYTES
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
                    "Accept-Encoding": "gzip",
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
            if len(body) <= self._max_bytes and response.getheader("Content-Encoding") == "gzip":
                with gzip.GzipFile(fileobj=io.BytesIO(body)) as compressed:
                    body = compressed.read(self._max_bytes + 1)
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
        self._version = str(current_version or "").strip().removeprefix("v")
        self._current = _app_version(self._version)
        self._default_channel: UpdateChannel = "stable" if self._current.stable else "pre"
        self._clients: dict[UpdateChannel, ReleaseClient] = {
            "stable": client or GitHubReleaseClient(),
            "pre": client or GitHubReleaseClient(include_prereleases=True),
        }
        self._cancel_event = threading.Event()
        self._condition = threading.Condition()
        self._closed = False
        self._inflight: set[UpdateChannel] = set()
        self._results: dict[UpdateChannel, dict[str, Any]] = {}

    @property
    def current_version(self) -> str:
        return self._version

    def _perform_check(self, channel: UpdateChannel) -> dict[str, Any]:
        try:
            raw = self._clients[channel].fetch(self._cancel_event)
            document = json.loads(raw.decode("utf-8"))
            releases = document if channel == "pre" else [document]
            if not isinstance(releases, list):
                return _unavailable_base()
            candidates = []
            for release in releases:
                if not isinstance(release, dict) or release.get("draft") is not False:
                    continue
                tag = release.get("tag_name")
                if not isinstance(tag, str) or not tag.startswith("v"):
                    continue
                try:
                    version = _app_version(tag[1:])
                except ValueError:
                    continue
                is_preview = not version.stable
                if release.get("prerelease") is not is_preview:
                    continue
                if channel == "pre" or version.stable:
                    candidates.append((version, tag[1:]))
            if not candidates:
                return _unavailable_base()
            latest, name = max(candidates)
            newer = latest > self._current
            return {
                "ok": True,
                "status": "update_available" if newer else "up_to_date",
                "latestVersion": name,
                "latestPrerelease": not latest.stable,
                "releaseUrl": f"{GITHUB_RELEASE_PAGE_PREFIX}{name}" if newer else "",
            }
        except Exception:  # noqa: BLE001 - keep raw response and transport errors out of the UI.
            return _unavailable_base()

    def _result(self, channel: UpdateChannel, base: dict[str, Any]) -> dict[str, Any]:
        result = {
            "schema": APP_UPDATE_SCHEMA,
            "channel": channel,
            "currentVersion": self.current_version,
            "latestPrerelease": False,
            "shouldNotify": base["status"] == "update_available",
            **base,
        }
        if not self._current.stable:
            result["currentPrerelease"] = True
        return result

    def check(self, *, refresh: bool = False, channel: UpdateChannel | None = None) -> dict[str, Any]:
        channel = channel or self._default_channel
        with self._condition:
            if channel in self._inflight:
                self._condition.wait_for(lambda: self._closed or channel not in self._inflight)
                refresh = False
            if self._closed:
                return self._result(channel, _cancelled_base())
            if channel in self._results and not refresh:
                return dict(self._results[channel])
            self._inflight.add(channel)
        base = self._perform_check(channel)
        with self._condition:
            result = self._result(channel, _cancelled_base() if self._closed else base)
            self._results[channel] = dict(result)
            self._inflight.remove(channel)
            self._condition.notify_all()
            return result

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._cancel_event.set()
            active = [self._clients[channel] for channel in self._inflight]
            self._condition.notify_all()
        for client in active:
            client.cancel()


__all__ = [
    "APP_UPDATE_SCHEMA",
    "GITHUB_RELEASE_API_HOST",
    "GITHUB_RELEASE_API_PATH",
    "GITHUB_RELEASE_API_URL",
    "MAX_RELEASE_RESPONSE_BYTES",
    "AppUpdateService",
    "GitHubReleaseClient",
    "StableVersion",
    "UpdateChannel",
]
