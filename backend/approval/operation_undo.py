"""File ownership of a single completed execution, independent of blob reuse."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from backend.approval.checkpoints import checkpoint_file_path
from backend.approval.scene_precision import scene_only_restore
from backend.approval.snapshot_store import SnapshotArchive, check_cancelled, read_tree, snapshot_volume_cache, stable_key
from backend.common.values import ensure_dict
from backend.unity.footprint import checkpoint_restore_file_scope
from shell_operation_checkpoint import _asset_group, asset_change_groups, plan_shell_restore, shell_current_file


def capture_operation(checkpoint: dict, archive_path: Path, project_files) -> dict:
    project = Path(checkpoint["projectRoot"])
    scope = checkpoint_restore_file_scope(checkpoint)
    with snapshot_volume_cache(), SnapshotArchive(archive_path) as archive:
        archive_directories = archive.directories
        before = {name: archive.digest(name) for name in archive.namelist()}
        if not all(before.values()):
            raise ValueError("Missing operation baseline.")
        # Probe baseline paths even when an inaccessible entry disappeared from the walk.
        files = scope if scope is not None else before.keys() | {
            name for _, name in project_files(project, checkpoint["pathspecs"], links=archive.links, baseline=before)
        }
        after = {}
        skipped = set()
        for name in files:
            if not checkpoint_file_path(name):
                raise ValueError("Invalid operation path.")
            key = archive.key(name)
            try:
                matched = False
                if key:
                    try:
                        matched = stable_key(project / name) == key
                    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
                        matched = False
                if matched:
                    after[name] = before[name]
                else:
                    after[name] = shell_current_file(project, name)[1]
            except (OSError, ValueError):
                # A sharing violation or a file changing during the read is not a deletion.
                skipped.add(name)
    names = (before.keys() | after.keys()) - skipped
    groups = {_asset_group(n) for n in names if before.get(n) != after.get(n)}
    changes = {n: {"before": before.get(n), "after": after.get(n)}
               for n in sorted(names) if _asset_group(n) in groups}
    result = {**checkpoint, "status": "ready", "fileChanges": changes}
    if skipped:
        blocked = {os.path.normcase(_asset_group(name)) for name in skipped}
        for rows in asset_change_groups(changes, ""):
            if any(os.path.normcase(_asset_group(name)) in blocked for name, _ in rows):
                for name, _ in rows:
                    skipped.add(name)
                    del changes[name]
        result["afterStateSkippedFiles"] = sorted(skipped)
    has_log_baseline = "directoryBaseline" in result and isinstance(result.get("directoryBaseline"), list)
    raw_baseline = result.pop("directoryBaseline", None)
    if has_log_baseline:
        baseline_dirs: set[str] | None = {d for d in raw_baseline if isinstance(d, str)}
    elif archive_directories is not None:
        baseline_dirs = set(archive_directories)
    else:
        baseline_dirs = None
    if scope is None:
        added = (name for name, row in changes.items() if row["before"] is None)
        result["createdDirectories"] = sorted(_file_parents(added) - baseline_dirs) if baseline_dirs is not None else []
    return result


def unverified_original_files(project, changes):
    """Compare just the owned files after Unity has had a chance to write them again."""
    unverified = set()
    for name, change in changes.items():
        try:
            if shell_current_file(project, name)[1] != change["before"]:
                unverified.add(name)
        except (OSError, ValueError, KeyError):
            unverified.add(name)
    return unverified


def _file_parents(files):
    return {parent.as_posix() for name in files for parent in Path(name).parents if len(parent.parts) > 1}


def _transaction_sources(checkpoint):
    """An operation may consume its approved originals, never an entire project replacement."""
    operation = checkpoint.get("transactionOperation")
    if (checkpoint.get("restoreMode") == "operation" and checkpoint.get("status") == "ready"
            and isinstance(operation, dict) and operation.get("terminal") is True):
        return operation.get("scope")
    return None


def restore_inventory(checkpoint, source):
    tree = read_tree(source) or {}
    baseline = tree.get("files") if _transaction_sources(checkpoint) else None
    return ensure_dict(tree.get("links")), baseline


def check_transaction_archive(checkpoint, path):
    """Scoped checks must neither populate nor rely on the whole-history ZIP cache."""
    scope = _transaction_sources(checkpoint)
    if not scope:
        return None
    try:
        with SnapshotArchive(path) as archive:
            if not all(checkpoint_file_path(name) for name in archive.namelist()):
                raise ValueError("Unsafe transaction archive member.")
            _verify_transaction_sources(archive, scope, checkpoint["fileChanges"])
        return True, ""
    except Exception as exc:
        return False, str(exc)


def _verify_transaction_sources(archive, scope, changes):
    """Verify every original in the sealed footprint, including unchanged companion files."""
    existing = set(scope["existing"])
    absent = set(scope["absent"])
    if (not changes.keys() <= existing | absent or existing & absent
            or any(archive.digest(name) is not None for name in absent)):
        raise ValueError("The approved transaction paths differ from the operation archive.")
    for name in existing:
        if not archive.digest(name):
            raise ValueError(f"Missing transaction original: {name}")
        # SnapshotArchive verifies both the CRC and the content address at EOF.
        with archive.open(name) as source:
            while source.read(1024 * 1024):
                check_cancelled()


def operation_plan(checkpoint: dict[str, Any], archive: SnapshotArchive):
    changes = checkpoint["fileChanges"]
    scope = checkpoint_restore_file_scope(checkpoint)
    allowed = set(scope) if scope is not None else None
    for name, row in changes.items():
        if (not checkpoint_file_path(name) or name.split("/", 1)[0] not in checkpoint["pathspecs"]
                or (allowed is not None and name not in allowed) or row["before"] != archive.digest(name)):
            raise ValueError("Operation path or before-state differs from its checkpoint.")
    return plan_shell_restore(Path(checkpoint["projectRoot"]), changes, "")


def select_restore_mode(checkpoint, params, *, active=False):
    """History replacement requires an explicit choice for automatic disk checkpoints."""
    if checkpoint.get("strategy") not in {"archive", "git"}:
        return checkpoint
    if active:
        return {"ok": False, "checkpoint": checkpoint, "status": "not_executed", "mutationStarted": False,
                "errorCode": "checkpoint_operation_active", "error": "The selected operation is still running."}
    if params.get("restoreMode") == "history":
        if params.get("_vrcforge_incident_restore_auto"):
            return {"ok": False, "error": "History replacement requires explicit approval."}
        selected = {**checkpoint, "restoreMode": "history"}
        if checkpoint.get("status") == "shell_after_unknown":
            # Only the after-state failed. The original archive is still validated before use.
            selected["ok"] = True
        return selected
    if scene_only_restore(checkpoint):
        return checkpoint
    if checkpoint.get("shellOperation"):
        return checkpoint if checkpoint.get("status") == "ready" else unowned(checkpoint)
    if (checkpoint.get("assetFootprint") and checkpoint.get("executionId")
            and not isinstance(checkpoint.get("createdAssetPostState"), dict)):
        return unowned(checkpoint)
    if checkpoint.get("restoreMode") == "operation":
        if checkpoint.get("status") != "ready" or not isinstance(checkpoint.get("fileChanges"), dict):
            return unowned(checkpoint)
    elif checkpoint.get("strategy") == "git" or (
        checkpoint.get("approvalId") and not checkpoint.get("assetFootprint")
        and not checkpoint.get("manual") and not checkpoint.get("restoreMode")
    ):
        return unowned(checkpoint)
    return checkpoint


def shell_history(checkpoint, archive):
    """Compute a temporary replacement plan. Never attribute crash-time changes to the Shell."""
    from shell_operation_checkpoint import load_shell_baseline_state, shell_checkpoint_path, shell_file_changes

    excluded = checkpoint.get("shellStoragePath", "")
    before, _, directories = load_shell_baseline_state(archive, excluded, checkpoint.get("originalArchiveRefs"))
    project = Path(checkpoint["projectRoot"])
    if checkpoint.get("safetyBackupForCheckpointId"):
        changes, folders = {}, {}
        for name in checkpoint["shellSafetyFiles"]:
            if not shell_checkpoint_path(name, excluded):
                raise ValueError("Invalid Shell restore safety path.")
            changes[name] = {"before": before.get(name), "after": shell_current_file(project, name)[1]}
    else:
        changes, folders, _ = shell_file_changes(project, archive, excluded, baseline_state=(before, {}, directories))
    return {**checkpoint, "shellChanges": changes, "shellGuards": {}, "shellDirectories": folders,
            "shellGitChanged": False, "shellGitIndexChanges": {}}


def unowned(checkpoint):
    return {"ok": False, "checkpoint": checkpoint, "status": "not_executed", "mutationStarted": False,
            "errorCode": "checkpoint_ownership_unknown",
            "error": "No verified file after-state. Review the snapshot and explicitly select history to replace its scope."}


def remove_created_directories(checkpoint, deleted, *, baseline=None):
    from shell_operation_checkpoint import shell_directory_path

    # History can include later additions outside the operation's settled file list.
    parents = _file_parents(deleted)
    if baseline is not None:
        parents.difference_update(baseline)
    else:
        parents.intersection_update(checkpoint.get("createdDirectories", ()))
    for name in sorted(parents, reverse=True):
        try:
            folder, exists = shell_directory_path(Path(checkpoint["projectRoot"]), name, "")
            if exists:
                folder.rmdir()
        except (ValueError, OSError):
            pass  # Later user files keep their directory.


def publish_new(source: Path, target: Path):
    """Fail if a concurrent writer filled the destination after staging."""
    if os.name == "nt":
        source.rename(target)
    else:
        os.link(source, target)
        source.unlink()
