"""Live VPM package observations. Only the CLI exit and project readback settle an install."""
from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path
from threading import Lock
from time import time_ns
from urllib.parse import unquote, urlsplit

VRC_GET_LOG = "info,vrc_get_vpm::environment::package_installer=debug"
_INSTALLER = "DEBUG vrc_get_vpm::environment::package_installer]"
_PACKAGE = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,100}"
_VERSION = r"[0-9][0-9A-Za-z.+-]{0,80}"
_LIMIT = 12


def installer_diagnostics(stderr: str, truncated: bool) -> str:
    """Keep ordinary CLI diagnostics, never the new debug stream with download URLs."""
    lines = stderr.splitlines()
    return "\n".join(line for line in lines[int(truncated):] if _INSTALLER not in line)[-1500:]


class PackageProgress:
    """Track the observed package set, not an estimate of bytes or time remaining."""

    def __init__(self) -> None:
        self._publish: Callable[[dict], None] | None = None
        self._labels: dict[str, str] = {}
        self._cache: Path | None = None
        self._started_at = time_ns()
        self._sizes: dict[str, int] = {}
        self._in_plan = False
        self._completed: set[str] = set()
        self._downloads: dict[str, str] = {}
        self._extracting: set[str] = set()
        self._cached: set[str] = set()
        self._downloaded: set[str] = set()
        self._last: dict = {}
        self._lock = Lock()

    @property
    def active(self) -> bool:
        return self._publish is not None

    def start(self, packages: list[str], publish: Callable[[dict], None]) -> None:
        self._publish = publish
        self._labels = {name.split("@")[0]: name for name in packages}
        self._emit("resolving", list(self._labels.values()))

    def observe(self, env: dict[str, str]) -> dict:
        """Only the child gets the installer's debug feed. No repository or URL is polled."""
        env.update(RUST_LOG=VRC_GET_LOG, RUST_LOG_STYLE="never")
        if local := env.get("LOCALAPPDATA"):
            self._cache = Path(local) / "VRChatCreatorCompanion" / "Repos"
        return {"on_line": self.on_line, **({"on_tick": self.on_tick} if self._cache else {})}

    def _sample_size(self, label: str) -> None:
        # vrc-get creates/truncates this exact ZIP before reporting Download started.
        name, _, version = label.partition("@")
        if not self._cache or not version:
            return
        try:
            archive = self._cache / name / f"vrc-get-{name}-{version}.zip"
            observation = archive.stat()
        except OSError:
            return
        if observation.st_mtime_ns >= self._started_at and observation.st_size:
            self._sizes[label] = observation.st_size

    def on_tick(self) -> None:
        with self._lock:
            if not self._downloads:
                return
            candidates = set(self._downloads.values())
            if "" in candidates:
                # Opaque URLs need evidence from the current plan, never a scan of the cache.
                candidates.update(self._remaining()[:_LIMIT])
            for label in candidates - self._cached - self._extracting:
                self._sample_size(label)
            self._emit_downloading()

    def _emit_downloading(self) -> None:
        names = set(filter(None, self._downloads.values()))
        if "" in self._downloads.values():
            observed = self._sizes.keys() - self._downloaded - self._cached - self._extracting
            if len(names | observed) <= len(self._downloads):
                names.update(observed)
        self._emit("downloading", sorted(names))

    def _emit(self, phase: str, names: list[str]) -> None:
        state = {"phase": phase, "packages": names[:_LIMIT]}
        if self._labels and (phase != "done" or len(self._completed) == len(self._labels)):
            state.update(completed=len(self._completed), total=len(self._labels))
        if self._sizes:
            state["downloadedBytes"] = sum(self._sizes.values())
        if self._last == state:
            return
        self._last = state
        try:
            if self._publish:
                self._publish(dict(state))
        except Exception:
            logging.getLogger(__name__).warning("Package progress could not be delivered.")

    def _download_label(self, url: str) -> str:
        # Parallel downloads can interleave. Match an archive only to a known, unique ID.
        filename = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
        match = []
        for name, label in self._labels.items():
            if filename == name + ".zip":
                match.append(label)
            elif version := re.fullmatch(re.escape(name) + rf"[-_]v?({_VERSION})\.zip", filename):
                candidate = f"{name}@{version[1]}"
                if label in {name, candidate}:
                    match.append(candidate)
        return match[0] if len(match) == 1 else ""

    def on_line(self, stream: str, line: str) -> None:
        """Called by the two existing pipe readers. Raw output never enters an event."""
        with self._lock:
            if stream == "stdout":
                if line == "You're installing the following packages:":
                    self._in_plan = True
                elif self._in_plan:
                    package = re.fullmatch(rf"- ({_PACKAGE}) version ({_VERSION})(?: \(yanked\))?", line)
                    if package:
                        self._labels[package[1]] = f"{package[1]}@{package[2]}"
                    else:
                        self._in_plan = False
                return
            _, marker, message = line.partition(_INSTALLER)
            if not marker:
                return
            message = message.strip()
            if adding := re.fullmatch(rf"adding package ({_PACKAGE})", message):
                self._labels.setdefault(adding[1], adding[1])
                return
            if message.startswith("Download started for "):
                url = message.removeprefix("Download started for ")
                self._downloads[url] = self._download_label(url)
            elif message.startswith("finished downloading "):
                label = self._downloads.pop(message.removeprefix("finished downloading "), "")
                if label:
                    self._downloaded.add(label)
                    self._sample_size(label)
            else:
                event = re.fullmatch(
                    rf"(using cache for|Extracting zip file for|Extracted zip file for) ({_PACKAGE})@({_VERSION})",
                    message,
                )
                if not event:
                    return
                action, name, version = event.groups()
                label = self._labels[name] = f"{name}@{version}"
                if action == "using cache for":
                    self._cached.add(label)
                elif action == "Extracting zip file for":
                    self._extracting.add(label)
                    if label in self._sizes and label not in self._cached:
                        self._downloaded.add(label)
                else:
                    self._extracting.discard(label)
                    self._completed.add(name)
                    if label in self._downloaded:
                        self._sample_size(label)
                if not self._downloads:
                    if action == "using cache for":
                        self._emit("cached", [label])
                    elif self._extracting:
                        self._emit("extracting", sorted(self._extracting))
                    elif len(self._completed) < len(self._labels):
                        self._emit("resolving", self._remaining())
                    return
            if self._downloads:
                self._emit_downloading()

    def _remaining(self) -> list[str]:
        return [label for name, label in self._labels.items() if name not in self._completed]

    def verifying(self) -> None:
        self._emit("verifying", list(self._labels.values()))

    def finish(self, ok: bool) -> dict:
        previous = self._last["phase"]
        self._emit("done" if ok else "failed", list(self._labels.values()))
        result = {**self._last, "lastPhase": previous}
        if self._cached:
            result["cached"] = sorted(self._cached)[:_LIMIT]
        if self._downloaded:
            result["downloaded"] = sorted(self._downloaded)[:_LIMIT]
        return result


_OWNER: ContextVar[dict | None] = ContextVar("vpm_progress_owner", default=None)


def progress_owner(context: Mapping) -> dict:
    return {key: context[key] for key in ("sessionId", "clientTurnId") if context.get(key)}


@contextmanager
def _bind_owner(approval_id: str, owner: Mapping):
    token = _OWNER.set({"requestId": approval_id, **progress_owner(owner)})
    try:
        yield
    finally:
        _OWNER.reset(token)


def progress_scope(tool: str, approval_id: str, approval: Mapping | None, task: Mapping):
    if tool != "vrcforge_install_vpm_package":
        return nullcontext()
    # A wrapper approval may execute later, on a thread with no active chat.
    preview = (approval or {}).get("preview")
    origin = preview.get("packageProgressOwner") if isinstance(preview, Mapping) else None
    return _bind_owner(approval_id, origin if isinstance(origin, Mapping) and not task.get("sessionId") else task)


class PackageTransfers:
    """Live reads share the existing single active writer for each project."""

    def __init__(self, broadcast: Callable) -> None:
        self._broadcast = broadcast
        self._active: dict[Path, dict] = {}
        self._lock = Lock()

    def read(self, project: Path) -> dict | None:
        with self._lock:
            row = self._active.get(project)
            return {**row, "packages": list(row["packages"])} if row else None

    def publisher(self, project: Path) -> Callable[[dict], None]:
        owner = _OWNER.get() or {}

        def publish(state: dict) -> None:
            with self._lock:
                if state["phase"] in ("done", "failed"):
                    self._active.pop(project, None)
                else:
                    self._active[project] = state
            if owner.get("sessionId"):
                self._broadcast("packageProgress", {"scope": "agent", **owner, **state})

        return publish
