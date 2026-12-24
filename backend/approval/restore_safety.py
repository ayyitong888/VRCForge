"""Durably retain the exact file set about to be replaced by a disk restore."""
from __future__ import annotations

import hashlib
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path

from backend.approval.checkpoints import CHECKPOINT_RECORD_SCHEMA, checkpoint_file_path
from backend.common.values import utc_now_iso
from shell_operation_checkpoint import shell_checkpoint_path, shell_current_file, write_shell_manifest


class SafetyBackupError(RuntimeError):
    """No file may be published when its current state could not be saved."""


def safety_record(checkpoint, recovery_id=""):
    return {
        "schema": CHECKPOINT_RECORD_SCHEMA,
        "id": f"restore_safety_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{secrets.token_hex(4)}",
        "createdAt": utc_now_iso(),
        "targetTool": "vrcforge_restore_checkpoint",
        "reason": "Current files before restoring a checkpoint.",
        "projectRoot": str(checkpoint.get("projectRoot") or ""),
        "safetyBackupForCheckpointId": checkpoint["id"],
        **({"recoveryId": recovery_id} if recovery_id else {}),
    }


def save_current_files(archive, root, record, before):
    """Called by the normal archive writer. Missing files stay in the exact scope."""
    shell = record.get("shellOperation")
    total = count = 0
    for name in before:
        if not (shell_checkpoint_path(name, record["shellStoragePath"]) if shell else checkpoint_file_path(name)):
            raise ValueError(f"Unsafe backup member: {name}")
        path = root / name
        if path.resolve() != path:
            raise ValueError(f"Restore backup crosses a link: {name}")
        if not os.path.lexists(path):
            continue
        if not path.is_file():
            raise ValueError(f"Restore backup is not a regular file: {name}")
        before[name], size = archive.add_file(path, "before/" + name if shell else name)
        total += size
        count += 1
    if shell:
        write_shell_manifest(archive, {name: digest for name, digest in before.items() if digest}, [])
    return count, total


def start_backup(owner, source, names, safety):
    """The project storage scope excludes cleanup until the restore exits."""
    original = dict.fromkeys(names)
    record = {**safety_record(source), "restoreMode": "operation"}
    if source.get("shellOperation"):
        record.update(shellOperation=True, shellStoragePath=source.get("shellStoragePath", ""),
                      shellUnityProject=source.get("shellUnityProject", False), shellSafetyFiles=list(original))
    try:
        captured = owner._create_archive_checkpoint(Path(source["projectRoot"]), record, restore_files=original)
    except Exception as exc:
        raise SafetyBackupError(str(exc)) from exc
    safety.update(captured)
    if not captured.get("ok"):
        raise SafetyBackupError(captured.get("error") or "Could not back up the files before restore.")
    return original


def publication_backup(owner, source, records, archive, originals, safety, expected):
    """Only the staged differences can be affected, including history-only deletes."""
    before = start_backup(owner, source, (item["name"] for item in records), safety)
    changes = {}
    for item in records:
        name, stage = item["name"], item["stage"]
        if name in expected and before[name] != expected[name]:
            raise ValueError(f"File changed while undo was being prepared: {name}")
        target_digest = None
        if stage is not None:
            donor = originals.get(name, (archive,))[0]
            member = originals[name][1].filename if name in originals else (
                "before/" + name if source.get("shellOperation") else name
            )
            target_digest = donor.digest(member)
            if not target_digest:  # Old standalone ZIPs do not contain content addresses.
                with stage.open("rb") as handle:
                    target_digest = hashlib.file_digest(handle, "sha256").hexdigest()
        changes[name] = {"before": before[name], "after": target_digest}
    return changes


def finish_backup(owner, safety, changes):
    # The after values come from the actual staged bytes we just published.
    field = "shellChanges" if safety.get("shellOperation") else "fileChanges"
    completed = {**safety, "status": "ready", field: changes}
    owner._append_checkpoint(completed)
    safety.update(completed)


def failed_backup(checkpoint, error, safety):
    return {"ok": False, "checkpoint": checkpoint, "status": "restore_safety_backup_failed",
            "errorCode": "recovery_safety_backup_failed", "mutationStarted": False, "committed": False,
            "error": str(error), "safetyBackup": safety}


def restore_git_files(owner, checkpoint, run_git, safety):
    """Legacy Git restores only change the selected working-tree paths."""
    git_root = Path(checkpoint["gitRoot"])
    project = Path(checkpoint["projectRoot"]).resolve()
    ref = checkpoint["checkpointRef"]
    paths = checkpoint["pathspecs"]
    if not safety:
        diff = run_git(git_root, ["diff", "--name-only", "-z", "--no-renames", ref, "--", *paths], binary=True)
        if not diff["ok"]:
            return failed_backup(checkpoint, diff["error"], safety)
        try:
            names = [(git_root / os.fsdecode(name)).relative_to(project).as_posix()
                     for name in diff["stdout"].split(b"\0" if isinstance(diff["stdout"], bytes) else "\0") if name]
            before = start_backup(owner, checkpoint, names, safety) if names else {}
        except (ValueError, OSError, SafetyBackupError) as exc:
            return failed_backup(checkpoint, exc, safety)
    else:
        before = {}
    result = run_git(git_root, ["restore", "--source", ref, "--worktree", "--", *paths], timeout_seconds=120)
    if before:
        finish_backup(owner, safety, {name: {"before": digest, "after": shell_current_file(project, name)[1]}
                                      for name, digest in before.items()})
    if not result["ok"]:
        return {"ok": False, "checkpoint": checkpoint, "error": result["error"],
                "stdout": result["stdout"], "stderr": result["stderr"]}
    return {"ok": True, "checkpoint": checkpoint, "restoredRef": ref, "cleaned": [], "error": ""}
