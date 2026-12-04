"""Private, gateway-owned native history; never an approval or execution queue.

Uses the gateway's local audit root and authenticated session boundary. No new
network interface or open handle is retained. Files live until session deletion;
process shutdown does not delete them. Callers serialize access with their lock.
"""
from __future__ import annotations

import hashlib
import json
import ntpath
import os
from atomic_file_replace import replace_with_retry
import tempfile
import time
from pathlib import Path
from typing import Any, Iterator, Mapping


def project_native_binding(project_root: str) -> str:
    project = ntpath.normcase(ntpath.normpath(project_root)) if project_root else ""
    return "project:v1:" + hashlib.sha256(project.encode()).hexdigest()


class NativeHistoryPersistenceError(OSError):
    """A local durable-history failure, never a Provider transport failure."""


class NativeHistoryStore:
    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def _paths(self, session_id: str) -> list[Path]:
        prefix = hashlib.sha256(session_id.encode("utf-8")).hexdigest() + "-"
        return [p for p in self.directory.glob(prefix + "*.json")
                if len(p.stem) == 129 and all(c in "0123456789abcdef" for c in p.stem[65:])]

    def _path(self, session_id: str, binding: str) -> Path:
        session = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
        route = hashlib.sha256(binding.encode("utf-8")).hexdigest()
        return self.directory / (session + "-" + route + ".json")

    def _read_only_path(self, session_id: str) -> Path:
        session = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
        return self.directory / (session + ".read-only")

    def _general_read_roots_path(self, session_id: str) -> Path:
        session = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
        return self.directory / (session + ".read-roots.json")

    def _recovery_path(self, session_id: str, digest: str) -> Path:
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise NativeHistoryPersistenceError("Invalid native recovery blob address.")
        session = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
        return self.directory / (session + "-recovery-" + digest + ".json")

    def archive_recovery(self, session_id: str, binding: str, recovery: Mapping[str, Any]) -> dict[str, Any]:
        """Write immutable content before any conversation or approval points to it."""
        raw = json.dumps(recovery, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()
        path = self._recovery_path(session_id, digest)
        if not path.is_file():
            self._write_atomic(path, raw)
        return {
            "sourceDigest": recovery["sourceDigest"], "summaryDigest": recovery["summaryDigest"],
            "summarySource": recovery["summarySource"], "sourceEntryCount": len(recovery["sourceEntries"]),
            "blobDigest": digest,
        }

    def prepare_snapshot(self, session_id: str, snapshot: dict[str, Any]) -> dict[str, Any]:
        if "compactionRecovery" not in snapshot:
            return snapshot
        from context_compaction import normalize_compaction_recovery
        from agent_handoff_package_inventory import _recovery_package_inventories

        index = list(snapshot.get("compactionRecoveryIndex", ()))
        known = {entry["blobDigest"] for entry in index}
        for value in snapshot["compactionRecovery"]:
            normalized = normalize_compaction_recovery(value)
            entry = self.archive_recovery(session_id, snapshot["binding"], normalized)
            package_facts = _recovery_package_inventories(normalized)
            if package_facts:
                entry["packageInventoryFacts"] = package_facts
            if entry["blobDigest"] not in known:
                index.append(entry)
                known.add(entry["blobDigest"])
            elif package_facts:
                for existing in index:
                    if existing.get("blobDigest") == entry["blobDigest"]:
                        existing.setdefault("packageInventoryFacts", package_facts)
                        break
        hot = dict(snapshot)
        del hot["compactionRecovery"]
        if index:
            hot["compactionRecoveryIndex"] = index
        return hot

    def load_general_read_roots(self, session_id: str) -> tuple[str, ...]:
        try:
            value = json.loads(self._general_read_roots_path(session_id).read_bytes())
        except (OSError, UnicodeError, ValueError, RecursionError):
            return ()
        if not isinstance(value, dict) or value.get("sessionId") != session_id:
            return ()
        roots = value.get("roots")
        if not isinstance(roots, list) or not all(isinstance(root, str) and Path(root).is_absolute() for root in roots):
            return ()
        return tuple(roots)

    def save_general_read_roots(self, session_id: str, roots: tuple[str, ...]) -> None:
        data = json.dumps({"sessionId": session_id, "roots": roots}, ensure_ascii=False, separators=(",", ":"))
        self._write_atomic(self._general_read_roots_path(session_id), data.encode("utf-8"))

    def _attachment_directory(self, session_id: str) -> Path:
        session = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
        return self.directory / (session + ".attachments")

    @staticmethod
    def _is_attachment_key(key: Any) -> bool:
        return isinstance(key, str) and len(key) == 64 and all(char in "0123456789abcdef" for char in key)

    def read_attachment_text(self, session_id: str, key: str) -> str | None:
        if not self._is_attachment_key(key):
            return None
        try:
            return (self._attachment_directory(session_id) / (key + ".txt")).read_bytes().decode("utf-8")
        except (OSError, UnicodeError):
            return None

    def _with_attachment_files(self, session_id: str, snapshot: dict[str, Any]) -> dict[str, Any]:
        archive = snapshot.get("handoffArchive", {})
        files = {}
        for identity, record in archive.items():
            if record.get("source") != "attachment" or not record.get("fileName") or "text" not in record:
                continue
            try:
                content = record["text"].encode("utf-8")
                key = hashlib.sha256(content).hexdigest()
                path = self._attachment_directory(session_id) / (key + ".txt")
                if not path.is_file():
                    self._write_atomic(path, content)
            except (OSError, UnicodeError):
                # An attachment is still readable through the same owner-scoped
                # tool if the optional standalone text file cannot be written.
                continue
            files[identity] = {**{field: value for field, value in record.items() if field != "text"}, "textFile": key}
        return {**snapshot, "handoffArchive": {**archive, **files}} if files else snapshot

    def load(self, session_id: str, binding: str | None = None) -> dict[str, Any] | None:
        if binding is None:
            paths = self._paths(session_id)
            if not paths:
                return None
            path = max(paths, key=lambda p: p.stat().st_mtime_ns)
        else:
            path = self._path(session_id, binding)
        return self._read(path, session_id, binding)

    def legacy_snapshots(self, session_id: str) -> Iterator[dict[str, Any]]:
        for path in sorted(self._paths(session_id), key=lambda item: item.stat().st_mtime_ns, reverse=True):
            saved = self._read(path, session_id)
            if saved and not saved["native"]["binding"].startswith("project:"):
                yield saved

    def _read(self, path: Path, session_id: str, binding: str | None = None) -> dict[str, Any] | None:
        try:
            with path.open("rb") as stream:
                raw = stream.read()
        except FileNotFoundError:
            return None
        # Parsing can be expensive; do not hold a Windows read handle that
        # prevents another process from atomically replacing this snapshot.
        value = json.loads(raw)
        if not isinstance(value, dict) or value.get("version") != 1 or value.get("sessionId") != session_id:
            raise ValueError("Saved native history identity is invalid")
        native = value.get("native")
        source = native.get("binding") if isinstance(native, dict) else None
        if not isinstance(source, str) or path != self._path(session_id, source) or (binding is not None and source != binding):
            raise ValueError("Saved native history binding is invalid")
        value["native"] = self.prepare_snapshot(session_id, native)
        return value

    def read_recovery(self, session_id: str, binding: str, entry: Mapping[str, Any]) -> dict[str, Any]:
        digest = entry["blobDigest"]
        path = self._recovery_path(session_id, digest)
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise NativeHistoryPersistenceError("Native recovery archive content does not match its locator.")
        return json.loads(raw)

    def save(self, session_id: str, snapshot: dict[str, Any], selections: dict[str, Any]) -> None:
        hot = self.prepare_snapshot(session_id, snapshot)
        native = self._with_attachment_files(session_id, hot)
        raw = json.dumps({"version": 1, "sessionId": session_id, "native": native,
                          "selections": selections}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._write_atomic(self._path(session_id, snapshot["binding"]), raw)

    @staticmethod
    def _write_atomic(target: Path, raw: bytes) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        # mkstemp owns a single private handle; close before atomic replacement.
        fd, temporary = tempfile.mkstemp(prefix=".native-", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                # Retry only the same already-written private file, never
                # a Provider request or a tool whose side effects occurred.
                replace_with_retry(temporary, target)
            except OSError as exc:
                raise NativeHistoryPersistenceError("Could not persist local native history.") from exc
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def save_approval(self, approval_id: str, session_id: str, snapshot: dict[str, Any], selections: dict[str, Any]) -> dict[str, Any]:
        """Freeze one approval's native context under its approval identity."""
        approval_id = str(approval_id or "").strip()
        if not approval_id or not session_id or not isinstance(snapshot, dict):
            raise ValueError("approval native history identity is invalid")
        target = self.directory / ("approval-" + hashlib.sha256(approval_id.encode("utf-8")).hexdigest() + ".json")
        if target.exists():
            existing = json.loads(target.read_bytes())
            if existing.get("approvalId") != approval_id or existing.get("sessionId") != session_id:
                raise NativeHistoryPersistenceError("Approval native history identity is invalid.")
            return {"schema": "vrcforge.native-history-ref.v1", "approvalId": approval_id,
                    "sessionId": session_id, "binding": str(existing.get("native", {}).get("binding") or "")}
        raw = json.dumps({"version": 1, "approvalId": approval_id, "sessionId": session_id,
                          "native": self._with_attachment_files(session_id, self.prepare_snapshot(session_id, snapshot)), "selections": selections}, ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8")
        self.directory.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".approval-native-", dir=self.directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
            return {"schema": "vrcforge.native-history-ref.v1", "approvalId": approval_id,
                    "sessionId": session_id, "binding": str(snapshot.get("binding") or "")}
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def load_approval(self, reference: dict[str, Any]) -> dict[str, Any] | None:
        approval_id = str(reference.get("approvalId") or "").strip() if isinstance(reference, dict) else ""
        if not approval_id:
            return None
        path = self.directory / ("approval-" + hashlib.sha256(approval_id.encode("utf-8")).hexdigest() + ".json")
        try:
            value = json.loads(path.read_bytes())
        except FileNotFoundError:
            return None
        if value.get("version") != 1 or value.get("approvalId") != approval_id:
            raise ValueError("Saved approval native history identity is invalid")
        if str(reference.get("sessionId") or "") != value.get("sessionId"):
            raise ValueError("Saved approval native history session is invalid")
        native = value.get("native")
        if not isinstance(native, dict) or str(reference.get("binding") or "") != native.get("binding"):
            raise ValueError("Saved approval native history binding is invalid")
        value["native"] = self.prepare_snapshot(value["sessionId"], native)
        return value

    def delete(self, session_id: str) -> None:
        def attachment_keys(saved: dict[str, Any] | None) -> set[str]:
            archive = (saved or {}).get("native", {}).get("handoffArchive", {})
            return {key for record in archive.values()
                    if isinstance(record, dict) and record.get("source") == "attachment"
                    and self._is_attachment_key(key := record.get("textFile"))}

        self._read_only_path(session_id).unlink(missing_ok=True)
        self._general_read_roots_path(session_id).unlink(missing_ok=True)
        files = set()
        for path in self._paths(session_id):
            try:
                files.update(attachment_keys(self._read(path, session_id)))
            except (OSError, UnicodeError, ValueError, AttributeError):
                pass
            path.unlink(missing_ok=True)
        session_prefix = hashlib.sha256(session_id.encode("utf-8")).hexdigest() + "-"
        for path in self.directory.glob(session_prefix + "recovery-*.json"):
            path.unlink(missing_ok=True)
        for path in self.directory.glob("approval-*.json"):
            try:
                value = json.loads(path.read_bytes())
            except (FileNotFoundError, OSError, UnicodeError, ValueError):
                continue
            if value.get("sessionId") == session_id:
                try:
                    files.update(attachment_keys(value))
                except AttributeError:
                    pass
                path.unlink(missing_ok=True)
        directory = self._attachment_directory(session_id)
        if directory.is_symlink() or getattr(directory, "is_junction", lambda: False)():
            return
        for key in files:
            path = directory / (key + ".txt")
            if path.is_symlink() or not path.is_file():
                continue
            try:
                if hashlib.sha256(path.read_bytes()).hexdigest() == key:
                    path.unlink()
            except OSError:
                continue
        try:
            directory.rmdir()
        except OSError:
            pass
