"""Checkpoint retention. Mutations run under the service's exclusive maintenance scope."""
from __future__ import annotations

import hashlib
import os
import re
import stat
import zipfile
import zlib
from collections import Counter
from pathlib import Path
from threading import current_thread

from agent_command_safety import normalize_filesystem_path
from backend.approval import archive_writes
from backend.approval.checkpoints import CHECKPOINT_ARCHIVE_BYTES_PER_MB as MB
from backend.approval.snapshot_store import BLOB_MARKER, object_path, read_tree
from backend.common.values import ensure_dict, ensure_list
from backend.external.config import normalize_checkpoint_archive_max_size_mb
from backend.skills.catalog import _path_is_link_like


def _objects(root):
    for directory in root.glob("*/objects"):
        if _path_is_link_like(directory) or _path_is_link_like(directory.parent):
            continue
        for bucket in directory.iterdir():
            if (not re.fullmatch("[0-9a-f]{2}", bucket.name) or not bucket.is_dir()
                    or _path_is_link_like(bucket)):
                continue
            with os.scandir(bucket) as blobs:
                for entry in blobs:
                    if re.fullmatch(r"[0-9a-f]{62}\.blob", entry.name) and entry.is_file(follow_symlinks=False):
                        yield Path(entry.path)


def unreachable(root, rows):
    live = {obj for row in rows for obj in row["objects"]}
    for obj in _objects(root):
        if obj not in live:
            yield obj


def _collection_guard(rows):
    """A different gateway may be publishing a tree that reuses even an old blob."""
    inventoried = {row["path"] for row in rows}
    blocked = {row["path"].parent for row in rows
               if row.get("unreadable") or row.get("blocked") in {"active_write", "modified_archive"}
               or (row.get("temporary") and not row.get("residual"))}
    checked = {}

    def allowed(project):
        if project in blocked:
            return False
        # Recheck the tree names on directory changes, not for every blob in a tree.
        modified = project.stat().st_mtime_ns
        if checked.get(project) != modified:
            for path in project.iterdir():
                if path.name.lower().endswith((".zip.tmp", ".zip")) and path not in inventoried:
                    blocked.add(project)
                    return False
            checked[project] = modified
        return True

    return allowed


def sweep(root, rows, stop):
    """Recover from a crash between tree deletion and object collection."""
    return _collect(unreachable(root, rows), _collection_guard(rows), stop)


def _collect(candidates, allowed, stop):
    recovered = 0
    for obj in candidates:
        if stop():
            break
        project = obj.parents[2]
        try:
            if _path_is_link_like(obj) or obj.resolve() != obj.absolute() or not allowed(project):
                continue
            with zipfile.ZipFile(obj) as blob:
                if blob.comment != BLOB_MARKER:
                    continue
                digest = hashlib.sha256()
                with blob.open("data") as source:
                    while chunk := source.read(1024 * 1024):
                        if stop():
                            return recovered
                        digest.update(chunk)
            if object_path(project, digest.hexdigest()) == obj and allowed(project):
                size = obj.stat().st_size
                obj.unlink()
                recovered += size
        except (OSError, zipfile.BadZipFile, KeyError, ValueError, RuntimeError, zlib.error, EOFError):
            continue
    return recovered


def stored_bytes(root):
    """Size of the whole store without opening an archive. Never below what a prune counts."""
    if not root.is_dir():
        return 0
    total, pending = 0, [str(root)]
    while pending:
        try:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except FileNotFoundError:
                        continue
        except FileNotFoundError:
            continue
    return total


def archive_files(root):
    """Charge each blob once, to its newest referencing tree (oldest-first rotation)."""
    rows = []
    if not root.is_dir():
        return rows
    for path in root.rglob("*.[zZ][iI][pP]*"):
        if not path.name.lower().endswith((".zip", ".zip.tmp")):
            continue
        temporary = path.name.lower().endswith(".zip.tmp")
        cid = path.name[:-8] if temporary else path.stem
        try:
            info = path.lstat()
            unsafe = (stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)
                      or path.absolute() != path.resolve())
        except FileNotFoundError:
            continue
        except OSError:
            rows.append(dict(path=path, checkpointId=cid, sizeBytes=0, archiveBytes=0,
                             modifiedAt=0.0, objects=(), snapshot=False, unreadable=True, statFailed=True))
            continue
        if not stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode):
            continue
        rows.append(dict(path=path, checkpointId=cid, sizeBytes=info.st_size, archiveBytes=info.st_size,
                         modifiedAt=info.st_mtime, objects=(), snapshot=False, temporary=temporary,
                         unreadable=unsafe, unsafe=unsafe))
    if not any(root.glob("*/objects")):
        return rows
    sizes = {}
    cache = {}
    for row in sorted(rows, key=lambda x: x["modifiedAt"], reverse=True):
        if row.get("unreadable"):
            continue
        path = row["path"]
        try:
            with zipfile.ZipFile(path) as archive:
                tree = read_tree(archive)
            if tree is None:
                continue
            paths = cache.setdefault(path.parent, {})
            refs = set()
            for entry in tree["files"].values():
                digest = entry[0]
                if digest not in paths:
                    paths[digest] = object_path(path.parent, digest)
                refs.add(paths[digest])
            row.update(snapshot=True, objects=refs, full=tree.get("full", True), objectSizes=sizes)
            for obj in refs:
                if obj not in sizes:
                    sizes[obj] = obj.stat().st_size
                    row["sizeBytes"] += sizes[obj]
        except (OSError, ValueError, zipfile.BadZipFile, KeyError, TypeError, IndexError,
                RuntimeError, zlib.error, EOFError):
            # Never collect from a project whose retained references cannot be enumerated.
            row["unreadable"] = True
    return rows


def _release(item, counts, allowed, audit):
    path = item["path"]
    size = path.stat().st_size
    path.unlink()
    for obj in item["objects"]:
        counts[obj] -= 1
        if counts[obj]:
            continue
        try:
            if _path_is_link_like(obj) or obj.resolve().parent.parent != path.parent.resolve() / "objects":
                continue
            amount = obj.stat().st_size
            if not allowed(path.parent):
                break
            obj.unlink()
            size += amount
        except OSError as exc:
            audit({"event": "checkpoint_object_cleanup_failed", "path": str(obj), "error": str(exc)})
    return {"path": str(path), "checkpointId": item["checkpointId"], "sizeBytes": size}


def retained_ids(rows, records):
    """Keep one complete baseline per project, including pre-snapshot project ZIPs."""
    newest = {}
    for row in sorted(rows, key=lambda r: (r["modifiedAt"], r["checkpointId"]), reverse=True):
        path, cid = row["path"], row["checkpointId"]
        if path.parent in newest or row.get("unreadable") or row.get("blocked") or row.get("temporary"):
            continue
        record = records.get(cid, {})
        if (_missing_after(record)
                or normalize_filesystem_path(record.get("archivePath") or "") != normalize_filesystem_path(str(path))):
            continue
        if not row["snapshot"]:
            if (record.get("strategy") != "archive" or record.get("archiveFiles") is not None
                    or record.get("assetFootprint") or record.get("originalArchiveRefs")
                    or not zipfile.is_zipfile(path)):
                continue
        elif not row.get("full"):
            continue
        newest[path.parent] = cid
    return set(newest.values())


def retained_bytes(rows, ids, *, include_blocked=False):
    """A newer partial snapshot may have been charged for blobs shared by the baseline."""
    counted = set()
    total = 0
    for row in rows:
        if (include_blocked if row.get("blocked") else row["checkpointId"] in ids):
            total += row["archiveBytes"]
            for obj in row["objects"]:
                if obj not in counted:
                    counted.add(obj)
                    total += row["objectSizes"].get(obj, 0)
    return total


def latest_records(service):
    latest = {}
    for record in service._read_checkpoint_entries(limit=None):
        latest.setdefault(record["id"], record)
    return latest


def _missing_after(record):
    if record.get("status") in {"pending_operation", "pending_shell", "shell_after_unknown"}:
        return True
    if record.get("assetFootprint") and record.get("executionId"):
        return not isinstance(record.get("createdAssetPostState"), dict)
    field = "shellChanges" if record.get("shellOperation") else "fileChanges"
    return record.get("restoreMode") == "operation" and not isinstance(record.get(field), dict)


def recovery_ids(service, records):
    """A recovery may need an archive precisely because its after-state was never recorded."""
    protected = set(service._active_checkpoint_ids)
    for cid, checkpoint in records.items():
        pending = ensure_dict(checkpoint.get("restorePublication"))
        if pending.get("safetyCheckpointId"):
            protected.update((cid, pending["safetyCheckpointId"]))
    for recovery in service._archive_retaining_apply_recoveries():
        references = [
            recovery.get("checkpointId"),
            recovery.get("checkpoint_id"),
            ensure_dict(recovery.get("checkpoint")).get("id"),
            recovery.get("restoreSafetyCheckpointId"),
            ensure_dict(recovery.get("restoreSafetyCheckpoint")).get("id"),
            *ensure_list(recovery.get("restoreSafetyCheckpointIds")),
        ]
        protected.update(
            reference.strip() for reference in references
            if isinstance(reference, str) and reference.strip()
        )
    return protected


def _inventory(rows):
    return Counter(obj for row in rows for obj in row["objects"]), _collection_guard(rows)


def warnings(rows):
    return [dict(path=str(row["path"]), reason=row["blocked"]) for row in rows
            if row.get("blocked") and row["blocked"] != "active_write"]


def _discard(service, row, counts, allowed, audit, stop):
    if not row.get("residual"):
        return _release(row, counts, allowed, audit)
    result = archive_writes.discard(service, row)
    candidates = []
    for obj in row["objects"]:
        counts[obj] -= 1
        if not counts[obj]:
            candidates.append(obj)
    result["sizeBytes"] += _collect(candidates, allowed, stop)
    return result


def delete_archives(service, checkpoint_ids):
    from checkpoint_unity_evidence import cleanup_checkpoint_evidence
    requested = {str(cid).strip() for cid in checkpoint_ids or () if str(cid).strip()}
    rows = service._checkpoint_archive_files()
    records = archive_writes.classify(service, rows, latest_records, maintenance=True)
    counts, allowed = _inventory(rows)
    protected = recovery_ids(service, records)
    dependents = service._original_archive_dependents(rows, records)
    remaining = {row["checkpointId"] for row in rows}
    deleted = []
    audit = service._ports.append_audit
    for row in sorted(rows, key=lambda item: item["checkpointId"] in dependents):
        cid = row["checkpointId"]
        if cid not in requested or remaining.intersection(dependents.get(cid, ())):
            continue
        if cid in protected or row.get("blocked"):
            continue
        try:
            deleted.append(_discard(service, row, counts, allowed, audit, lambda: False))
        except OSError as exc:
            audit({"event": "checkpoint_archive_delete_failed", "path": str(row["path"]), "error": str(exc)})
            continue
        remaining.remove(cid)
        if not row.get("residual"):
            cleanup_checkpoint_evidence(service, cid)
        service._remove_empty_checkpoint_archive_parents(row["path"].parent)
    result = dict(deletedCount=len(deleted), deletedBytes=sum(item["sizeBytes"] for item in deleted),
                  deletedReferencedCheckpointIds=[])
    if deleted:
        audit({"event": "checkpoint_archive_deleted", **result})
    usage = service.checkpoint_archive_usage_summary()
    return {"ok": True, "schema": "vrcforge.checkpoint_archive_delete.v1", **result,
            "directory": str(service.checkpoint_store_dir), "requestedCount": len(requested),
            "deleted": deleted[:50], "warnings": warnings(rows),
            **{k: usage[k] for k in ("sizeBytes", "sizeMb", "archiveCount")}}


def retained_bytes_by_project(rows, ids):
    """Per-project baseline bytes matching retained_bytes()."""
    counted = set()
    by_project = {}
    for row in rows:
        if not row.get("blocked") and row["checkpointId"] in ids:
            key = row["path"].parent.name
            amount = row["archiveBytes"]
            for obj in row["objects"]:
                if obj not in counted:
                    counted.add(obj)
                    amount += row["objectSizes"].get(obj, 0)
            by_project[key] = by_project.get(key, 0) + amount
    return by_project


def prune_archives(service, max_size_mb=None, *, protected_checkpoint_ids=None, headroom=False, baselines_out=None):
    from checkpoint_unity_evidence import cleanup_checkpoint_evidence
    config = service._ports.ensure_config()
    limit = normalize_checkpoint_archive_max_size_mb(
        config.checkpoint_archive_max_size_mb if max_size_mb is None else max_size_mb)
    rows = service._checkpoint_archive_files()
    root = service.checkpoint_store_dir.resolve()

    def stopped():
        return service._archive_prune_closed and current_thread() is service._archive_prune_timer

    records = archive_writes.classify(service, rows, latest_records, maintenance=True, stop=stopped)
    loose = list(unreachable(root, rows))
    initial = sum(row["sizeBytes"] for row in rows) + sum(obj.stat().st_size for obj in loose if obj.is_file())
    reclaimed = _collect(loose, _collection_guard(rows), stopped) if limit > 0 else 0
    remaining = initial - reclaimed
    protected = (set(protected_checkpoint_ids or ()) | recovery_ids(service, records)
                 | service._original_archive_dependents(rows, records).keys())
    baselines = retained_ids(rows, records)
    protected.update(baselines)
    baseline_by_project = retained_bytes_by_project(rows, baselines)
    baseline_bytes = sum(baseline_by_project.values())
    if baselines_out is not None:
        baselines_out.clear()
        baselines_out.update(baseline_by_project)
    target = limit * MB + baseline_bytes
    deleted = []
    audit = service._ports.append_audit
    preserved = warnings(rows)
    if preserved:
        audit({"event": "checkpoint_archives_preserved", "warnings": preserved[:20], "count": len(preserved)})
    if (limit > 0 and remaining > target) or any(row.get("residual") for row in rows):
        counts, allowed = _inventory(rows)
        rows.sort(key=lambda x: (not x.get("residual"), x["modifiedAt"], x["checkpointId"]))
        # Leave a tenth free on background runs so every later write does not re-prune.
        floor = None
        try:
            for row in rows:
                if stopped():
                    break
                if not row.get("residual"):
                    if floor is None:
                        if limit <= 0 or remaining <= target:
                            break
                        floor = (target - limit * MB // 10) if headroom else target
                    if remaining <= floor:
                        break
                cid, path = row["checkpointId"], row["path"]
                if cid in protected or row.get("blocked"):
                    continue
                try:
                    entry = _discard(service, row, counts, allowed, audit, stopped)
                except OSError as exc:
                    audit({"event": "checkpoint_archive_prune_failed", "path": str(path), "error": str(exc)})
                    continue
                deleted.append(entry)
                remaining -= entry["sizeBytes"]
                if not row.get("residual"):
                    cleanup_checkpoint_evidence(service, cid)
                service._remove_empty_checkpoint_archive_parents(path.parent)
        finally:
            if deleted:
                service._record_checkpoint_archive_cleanup(max_size_mb=limit, deleted=deleted)
    result = {"ok": True, "schema": "vrcforge.checkpoint_archive_prune.v1", "directory": str(root),
              "maxSizeMb": limit, "limitEnabled": limit > 0, "initialBytes": initial, "warnings": preserved,
              "remainingBytes": remaining, "remainingMb": round(remaining / MB, 2),
              "baselineBytes": baseline_bytes, "budgetedBytes": remaining - baseline_bytes,
              "overLimit": limit > 0 and remaining > target, "overLimitBytes": max(0, remaining - target) if limit else 0,
              "archiveCount": len(rows) - len(deleted), "deletedCount": len(deleted),
              "deletedBytes": initial - remaining, "protectedCount": len(protected), "deleted": deleted[:20]}
    if limit <= 0:
        result = {**service.checkpoint_archive_usage(config), **result}
    if deleted or reclaimed:
        audit({"event": "checkpoint_archives_pruned", **result})
    return result
