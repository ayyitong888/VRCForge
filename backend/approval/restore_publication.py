"""Resume an approved file publication using its existing safety checkpoint and sibling files."""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

from backend.approval import restore_safety
from backend.approval.checkpoints import checkpoint_file_path
from backend.approval.operation_undo import publish_new, remove_created_directories
from backend.approval.snapshot_store import SnapshotArchive
from backend.common.values import ensure_dict
from backend.unity.footprint import cleanup_absent_directories, is_asset_footprint
from shell_operation_checkpoint import shell_current_file


def _identity(path):
    info = path.lstat()
    return [info.st_dev, info.st_ino]


def begin(owner, source, safety, records, expected, archive):
    """Sync intent before moving any original. No path from the caller is trusted as a scratch file."""
    rows = {}
    for item in records:
        name, stage, backup = item["name"], item["stage"], item["backup"]
        rows[name] = {
            "original": _identity(item["target"]) if expected[name] is not None else None,
            "backup": backup.name, "placeholder": _identity(backup),
            "stage": stage.name if stage else None, "staged": _identity(stage) if stage else None,
            "destination": archive.digest(name) if stage else None,
        }
    pending = {"safetyCheckpointId": safety["id"], "files": rows, "expected": expected}
    owner._append_checkpoint({**source, "restorePublication": pending})
    return pending


def _scratch(root, target, leaf):
    if not isinstance(leaf, str) or not re.fullmatch(r"\.vrcforge-restore-[a-z0-9_]+\.tmp", leaf):
        raise ValueError("Invalid restore temporary filename.")
    path = target.with_name(leaf)
    _, digest = shell_current_file(root, path.relative_to(root).as_posix())
    return path, digest, _identity(path) if digest is not None else None


def _inspect(root, name, row, before, *, returned=False):
    target, current = shell_current_file(root, name)
    identity = _identity(target) if current is not None else None
    backup, saved, backup_id = _scratch(root, target, row["backup"])
    stage = None
    after = row["destination"]
    if after is not None:
        stage, staged, stage_id = _scratch(root, target, row["stage"])
        if staged is not None and (staged != after or stage_id != row["staged"]):
            raise ValueError(f"Staged content or identity changed: {stage.name}")
    if returned:
        # Only the scratch paths are ours to clean after returning a concurrent edit.
        if saved is not None:
            raise ValueError(f"Backup path was reused: {backup.name}")
        return None
    done = current == after and identity == row["staged"]
    if done and stage and staged is not None:
        raise ValueError("Unexpected staging file after publication.")
    if done and saved is None:
        return None  # Interrupted during cleanup.
    moved = before is not None and saved == before and backup_id == row["original"]
    if not moved and (saved != hashlib.sha256(b"").hexdigest() or backup_id != row["placeholder"]):
        raise ValueError(f"Backup content or identity changed: {backup.name}")
    if done and (moved or before is None):
        return None
    if (current, identity) != ((None, None) if moved else (before, row["original"])):
        raise ValueError("Target content or identity changed.")
    if stage and staged is None:
        raise ValueError("Staged file is missing.")
    return {"name": name, "target": target, "backup": backup, "stage": stage,
            "moved": moved, "published": False}


def _plan(owner, source):
    pending = source["restorePublication"]
    root = Path(source["projectRoot"])
    remaining, already, conflicts, changed = [], [], [], []
    conflicts.extend({"path": name, "reason": "unknown_after_state"}
                     for name in source.get("afterStateSkippedFiles", []))
    safety = owner._load_checkpoint(pending["safetyCheckpointId"])
    if (not safety or safety.get("safetyBackupForCheckpointId") != source["id"]
            or safety.get("projectRoot") != source["projectRoot"] or not owner._checkpoint_available(safety)["ok"]):
        raise ValueError("Original restore safety checkpoint is unavailable.")
    with (SnapshotArchive(owner._resolve_checkpoint_archive_path(source, "archive")) as baseline,
          SnapshotArchive(owner._resolve_checkpoint_archive_path(safety, "archive")) as backup):
        expected = pending["expected"]
        if not pending["files"] or not pending["files"].keys() <= expected.keys():
            raise ValueError("Incomplete restore publication.")
        for name, change in source.get("fileChanges", {}).items():
            if name not in expected:
                if not checkpoint_file_path(name) or shell_current_file(root, name)[1] != change["before"]:
                    conflicts.append({"path": name, "reason": "unresolved_operation_difference"})
                elif change["before"] != change["after"]:
                    already.append(name)
        for name, before in expected.items():
            try:
                if not checkpoint_file_path(name):
                    raise ValueError("Unsafe restore path.")
                if name not in pending["files"]:
                    if shell_current_file(root, name)[1] != before:
                        raise ValueError("Related file changed.")
                    continue
                row = pending["files"][name]
                if backup.digest(name) != before or baseline.digest(name) != row["destination"]:
                    raise ValueError("File does not match the source and safety checkpoints.")
                item = _inspect(root, name, row, before)
                if item is None:
                    already.append(name)
                else:
                    remaining.append(item)
                    kind = "A" if not item["stage"] else "D" if item["moved"] or before is None else "M"
                    changed.append(f"{kind}\t{name}")
            except (ValueError, OSError) as exc:
                conflicts.append({"path": name, "reason": str(exc)})
    preview = {"ok": not conflicts, "changedFiles": changed, "workingTreeStatus": changed,
               "alreadyRestoredFiles": already, "conflicts": conflicts,
               "restoreResume": {"safetyCheckpointId": safety["id"], "changedFiles": changed}}
    if conflicts:
        preview.update(error="Interrupted restore has conflicting files. No files were changed.",
                       errorCode="checkpoint_restore_conflict", mutationStarted=False, committed=False)
    return preview, remaining, safety


def preview(owner, source):
    try:
        return _plan(owner, source)[0]
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc), "errorCode": "checkpoint_restore_unavailable",
                "mutationStarted": False, "committed": False}


def check_request(owner, source, params):
    if source.get("safetyBackupForCheckpointId"):
        parent = owner._load_checkpoint(source["safetyBackupForCheckpointId"])
        if ensure_dict((parent or {}).get("restorePublication")).get("safetyCheckpointId") == source["id"]:
            return {"ok": False, "errorCode": "checkpoint_restore_pending", "mutationStarted": False,
                    "error": "This safety checkpoint belongs to an unfinished restore.", "committed": False}
    if "restorePublication" in source:
        selected = ensure_dict(params.get("restoreResume"))
        if (not params.get("_vrcforge_incident_restore_auto") and not params.get("_vrcforge_owned_rollback")
                and selected.get("safetyCheckpointId") and selected["safetyCheckpointId"]
                == ensure_dict(source["restorePublication"]).get("safetyCheckpointId")):
            return None
    elif "restoreResume" not in params:
        return None
    return {"ok": False, "errorCode": "checkpoint_restore_preview_required",
            "error": "Preview and explicitly approve the remaining restore changes again.",
            "mutationStarted": False, "committed": False}


def publish(records, expected):
    """Share the no-overwrite publish path for fresh and interrupted restores."""
    for item in records:
        target, name, backup = item["target"], item["name"], item["backup"]
        if not item["moved"] and (target.exists() if expected is None else expected[name] is not None):
            os.replace(target, backup)
            item["moved"] = True
            try:
                if expected is not None and shell_current_file(backup.parent, backup.name)[1] != expected[name]:
                    raise ValueError(f"File changed during undo: {target}")
            except (OSError, ValueError):
                # This call just moved the file. Give it back before rejecting the
                # publication, even on resume. Never replace a new occupant.
                publish_new(backup, target)
                item["moved"] = False
                item["returned"] = True
                raise
        if item["stage"] is not None:
            publish_new(item["stage"], target)
            item["published"] = True


def revert(records, error, pending, root):
    failures = []
    for item in reversed(records):
        try:
            if pending:
                name = item["name"]
                _inspect(root, name, pending["files"][name], pending["expected"][name],
                         returned=item.get("returned", False))
            if item["published"]:
                publish_new(item["target"], item["stage"])
            if item["moved"]:
                publish_new(item["backup"], item["target"])
        except Exception as exc:
            failures.append(f"{item['target']}: {exc}; backup={item['backup']}")
    if failures:
        raise RuntimeError(
            f"{error}; rollback failed, recovery files preserved: {'; '.join(failures)}"
        ) from error


def finish(owner, source, pending):
    root = Path(source["projectRoot"])
    for name, row in pending["files"].items():
        if _inspect(root, name, row, pending["expected"][name]) is not None:
            raise ValueError(f"File publication incomplete: {name}")
        (root / name).with_name(row["backup"]).unlink(missing_ok=True)
    settled = {key: value for key, value in source.items() if key != "restorePublication"}
    owner._append_checkpoint(settled)
    return settled


def resume(owner, source, params, safety):
    pending = source["restorePublication"]
    started = False
    try:
        plan, records, original = _plan(owner, source)
        if not plan["ok"]:
            return plan
        if params.get("restoreResume") != plan["restoreResume"]:
            raise ValueError("Interrupted restore changed after approval.")
        safety.update(original)
        started = bool(records)
        publish(records, pending["expected"])
        if safety.get("status") == "pending_operation":
            reverse = {name: {"before": pending["expected"][name], "after": row["destination"]}
                       for name, row in pending["files"].items()}
            restore_safety.finish_backup(owner, safety, reverse)
        source = finish(owner, source, pending)
        if is_asset_footprint(source):
            cleanup_absent_directories(Path(source["projectRoot"]), source)
        else:
            remove_created_directories(source, [n for n, row in pending["files"].items() if not row["stage"]])
        restored = [item["name"] for item in records if item["stage"]]
        deleted = [item["name"] for item in records if not item["stage"]]
        return {"ok": True, "checkpoint": source, "restoredFiles": restored, "deletedFiles": deleted,
                "restoredFileCount": len(restored), "deletedFileCount": len(deleted), "cleaned": deleted,
                "alreadyRestoredFiles": plan["alreadyRestoredFiles"], "mutationStarted": started,
                "mutationApplied": started, "status": "restored"}
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        return {"ok": False, "checkpoint": source, "error": str(exc), "mutationStarted": started,
                "committed": False, "checkpointRecoveryRequired": True}
