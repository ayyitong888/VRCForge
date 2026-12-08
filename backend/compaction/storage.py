"""Cold recovery bodies and their hot snapshot index."""
from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import quote

from backend.sessions.history_format import NativeHistoryPersistenceError, merge_native_recoveries, recovery_identity


def recovery_path(directory: Path, session_id: str, entry: Mapping[str, Any]) -> Path:
    session = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    if "blobDigest" in entry:  # Existing snapshots retain their original filename.
        suffix = entry["blobDigest"]
        if len(suffix) != 64 or any(c not in "0123456789abcdef" for c in suffix):
            raise NativeHistoryPersistenceError("Invalid native recovery blob address.")
    else:
        suffix = quote("-".join(recovery_identity(entry)), safe="")
    return directory / (session + "-recovery-" + suffix + ".json")


def archive_recoveries(directory: Path, session_id: str, snapshot: dict[str, Any],
                        *, write_atomic: Callable[[Path, bytes], None], migrating_on_read: bool) -> dict[str, Any]:
    """Move accepted bodies to cold storage and return their hot index."""
    from agent_handoff_package_inventory import _recovery_package_inventories

    index = {recovery_identity(entry): entry for entry in snapshot.get("compactionRecoveryIndex", ())}
    # Resolve every destination before a failed optional write can return
    # the admitted inline snapshot. Malformed legacy locators still fail.
    destinations = []
    for normalized in snapshot["compactionRecovery"]:
        key = recovery_identity(normalized)
        entry = index.get(key)
        if entry is None:
            entry = {field: normalized[field] for field in ("sourceDigest", "summaryDigest", "summarySource")}
            entry["sourceEntryCount"] = len(normalized["sourceEntries"])
        destinations.append((normalized, entry, recovery_path(directory, session_id, entry)))
    for normalized, entry, path in destinations:
        if not path.is_file():
            raw = json.dumps(normalized, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            try:
                write_atomic(path, raw)
            except OSError as exc:
                if not migrating_on_read:
                    raise
                logging.getLogger(__name__).warning("Could not migrate inline native recovery: %s", exc)
                return snapshot
        package_facts = _recovery_package_inventories(normalized)
        if package_facts and "packageInventoryFacts" not in entry:
            entry = {**entry, "packageInventoryFacts": package_facts}
        index[recovery_identity(entry)] = entry
    hot = dict(snapshot)
    del hot["compactionRecovery"]
    if index:
        hot["compactionRecoveryIndex"] = list(index.values())
    return hot


def prepare_snapshot(directory: Path, session_id: str, snapshot: dict[str, Any], *, write_atomic: Callable[[Path, bytes], None], migrating_on_read: bool) -> dict[str, Any]:
    if "compactionRecovery" not in snapshot:
        return snapshot
    bodies = merge_native_recoveries([], snapshot["compactionRecovery"])
    return archive_recoveries(directory, session_id, {**snapshot, "compactionRecovery": bodies},
                                    write_atomic=write_atomic, migrating_on_read=migrating_on_read)
