"""Recover one archive store move under the checkpoint service's maintenance locks."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import shutil
import zipfile
from pathlib import Path
from threading import current_thread

from backend.approval import snapshot_lifecycle
from backend.approval.operation_undo import publish_new
from backend.approval.snapshot_store import check_cancelled, object_path, read_tree, stable_key
from backend.common.atomic_io import atomic_write_durable_json, fsync_file_path, fsync_directory_best_effort
from backend.external.config import normalize_checkpoint_archive_dir
from backend.skills.catalog import _path_is_link_like


def intent_path(owner):
    return owner.checkpoint_log_path.with_name("checkpoint-relocation.json")


def storage_roots(owner):
    """Both halves of a pending move belong to the same recovery store."""
    live = owner.checkpoint_store_dir
    marker = intent_path(owner)
    try:
        if marker.is_file() and not _path_is_link_like(marker):
            owner._ports.ensure_config()
            live = owner.checkpoint_store_dir
            intent = json.loads(marker.read_text(encoding="utf-8"))
            old, new = Path(intent["fromDir"]), Path(intent["toDir"])
            if live.resolve() in (old, new):
                return old, new
    except (OSError, ValueError, KeyError, TypeError):
        # Reconciliation owns damaged intents. Never lose protection on the live store.
        pass
    return (live,)


def _stop(owner):
    if owner._archive_prune_closed and current_thread() is owner._archive_prune_timer:
        raise InterruptedError("Archive maintenance stopped.")
    check_cancelled()


def _identity(path):
    info = path.lstat()
    return [info.st_dev, info.st_ino]


def _digest(owner, path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(1024 * 1024):
            _stop(owner)
            digest.update(block)
    return digest.hexdigest()


def _path(root, name):
    path = root / name
    if (not name or ":" in name or ".." in Path(name).parts or path == root
            or not path.is_relative_to(root) or path.resolve() != path
            or (path.exists() and _path_is_link_like(path))):
        raise ValueError(f"Unsafe archive relocation path: {name}")
    return path


def _inventory(owner, root, archives):
    sources = set(archives)
    for path in archives:
        _stop(owner)
        _path(root, path.relative_to(root).as_posix())
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as archive:
                tree = read_tree(archive)
            if tree:
                sources.update(object_path(path.parent, entry[0]) for entry in tree["files"].values())
    files = {}
    for path in sources:
        _stop(owner)
        name = path.relative_to(root).as_posix()
        _path(root, name)
        files[name] = dict(original=_identity(path), sha256=_digest(owner, path),
                           stage=f".relocate-{secrets.token_hex(16)}.tmp")
    return files


def _copy(owner, intent):
    old, new = Path(intent["fromDir"]), Path(intent["toDir"])
    files = intent["managedArchives"]
    for row in files.values():
        _stop(owner)
        stage = new / row["stage"]
        stage.touch(exist_ok=False)
        row["staged"] = _identity(stage)
    # Persist reservations before writing data. A reused name alone never proves ownership.
    if files:
        atomic_write_durable_json(intent_path(owner), intent)
    for name, row in files.items():
        _stop(owner)
        stage = _path(new, row["stage"])
        if _identity(stage) != row["staged"]:
            raise ValueError(f"Archive staging file replaced: {stage}")
        shutil.copy2(_path(old, name), stage)
        fsync_file_path(stage)
    if set(new.iterdir()) != {new / row["stage"] for row in files.values()}:
        raise FileExistsError("Archive folder changed while staging.")
    parents, verified = set(), {}
    for name, row in files.items():
        _stop(owner)
        dest = _path(new, name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        publish_new(_path(new, row["stage"]), dest)
        verified[name] = stable_key(dest)
        if _identity(dest) != row["staged"] or _digest(owner, dest) != row["sha256"]:
            raise ValueError(f"Archive changed during copy: {name}")
        parents.update(dest.parents[:len(dest.parts) - len(new.parts)])
    for parent in parents:
        fsync_directory_best_effort(parent)
    return verified


def _retire(owner, root, path, identity, digest, *, reservation=False):
    if not path.exists():
        return False
    try:
        if (not reservation and _identity(path) != identity) or _digest(owner, path) != digest:
            raise ValueError("Relocation file was changed or replaced.")
        _stop(owner)
        path.unlink()
    except InterruptedError:
        raise
    except (OSError, ValueError) as exc:
        owner._ports.append_audit(dict(event="checkpoint_archive_relocate_preserved", path=str(path), error=str(exc)))
        return False
    for directory in path.parents[:len(path.parts) - len(root.parts) - 1]:
        try:
            directory.rmdir()
        except OSError:
            break
    return True


def reconcile(owner, verified=None):
    """Use the persisted directory even if the config write raised after its atomic replace."""
    marker = intent_path(owner)
    if not marker.exists():
        return 0
    if _path_is_link_like(marker):
        raise ValueError("Invalid relocation intent.")
    intent = json.loads(marker.read_text(encoding="utf-8"))
    old, new = Path(intent["fromDir"]), Path(intent["toDir"])
    files = intent["managedArchives"]
    owner._ports.ensure_config()
    live = owner.checkpoint_store_dir.resolve()
    if (live not in (old, new) or old.is_relative_to(new) or new.is_relative_to(old)
            or old.resolve() != old or new.resolve() != new or not isinstance(files, dict)):
        raise ValueError("Archive relocation does not match the configured store.")
    committed = live == new
    retired = old if committed else new
    paths = {}
    for name, row in files.items():
        _stop(owner)
        if (not re.fullmatch(r"\.relocate-[a-f0-9]{32}\.tmp", row["stage"])
                or not re.fullmatch(r"[^/\\]+/(?:[^/\\]+\.zip|objects/[a-f0-9]{2}/[a-f0-9]{62}\.blob)", name)):
            raise ValueError("Invalid managed archive name.")
        path = _path(live, name)
        other = _path(retired, name)
        if name.endswith(".zip"):
            paths[other] = path
    if not committed or verified is None:
        owner._rewrite_checkpoint_archive_paths(paths)
        if not set(paths.values()) <= owner._relocation_archives(live):
            raise ValueError("Relocation ledger ownership changed.")
    for name, row in files.items():
        _stop(owner)
        path = live / name
        if committed and verified and verified[name] and stable_key(path) == verified[name]:
            continue
        if _identity(path) != row["staged" if committed else "original"] or _digest(owner, path) != row["sha256"]:
            raise ValueError(f"Configured archive changed: {path}")
    removed = 0
    # Retain objects behind any surviving tree, including an externally replaced ZIP.
    retained = {}
    for name, row in sorted(files.items(), key=lambda item: item[0].endswith(".blob")):
        _stop(owner)
        path = _path(retired, name)
        stage = _path(new, row["stage"])
        if stage.exists():
            # Before identities were synced, only the exact reserved empty file can be ours.
            reserved = "staged" not in row
            expected = row["sha256"] if not reserved and stage.stat().st_size else hashlib.sha256(b"").hexdigest()
            _retire(owner, new, stage, row.get("staged"), expected, reservation=reserved)
        if name.endswith(".blob"):
            project = path.parents[2]
            if project not in retained:
                retained[project] = any(project.glob("*.zip*"))
            if retained[project]:
                continue
        if _retire(owner, retired, path, row.get("original" if committed else "staged"), row["sha256"]):
            removed += name.endswith(".zip")
    marker.unlink()
    fsync_directory_best_effort(marker.parent)
    return removed


def relocate(owner, target_directory):
    ports = owner._ports
    # Load the current store override before resolving the source. Only edit
    # the latest settings after copying, so an intervening permission change survives.
    config = ports.ensure_config()
    raw = normalize_checkpoint_archive_dir(target_directory)
    if not raw:
        return dict(ok=False, code="directory_required", error="checkpoint archive directory required")
    if not Path(raw).is_absolute():
        return dict(ok=False, code="not_absolute", error="directory must be an absolute path")
    old, new = owner.checkpoint_store_dir.resolve(), Path(raw).resolve()
    result = dict(ok=True, schema="vrcforge.checkpoint_archive_relocate.v1", directory=str(new),
                  copiedCount=0, rewrittenCount=0, removedOldCount=0)
    if new == old:
        with ports.edit_config() as config:
            config.checkpoint_archive_dir = str(new)
        result["unchanged"] = True
    else:
        if old in new.parents or new in old.parents:
            return dict(ok=False, code="nested", error="new directory must not nest with the current one")
        archives = owner._relocation_archives(old)
        protected = snapshot_lifecycle.recovery_ids(owner, snapshot_lifecycle.latest_records(owner))
        for path in old.rglob("*.zip"):
            if not path.is_file():
                continue
            if path.stem in protected:
                return dict(ok=False, code="active_recovery",
                            error="an apply rollback is still pending; resolve it before relocating")
            if path not in archives:
                ports.append_audit(dict(event="checkpoint_archive_relocate_preserved", path=str(path), reason="untracked"))
        try:
            new.mkdir(parents=True, exist_ok=True)
            if any(new.iterdir()):
                return dict(ok=False, code="destination_not_empty", error="Archive folder is not empty.")
        except OSError as exc:
            return dict(ok=False, code="mkdir_failed", error=str(exc))
        rewritten = 0
        try:
            files = _inventory(owner, old, archives)
            intent = dict(fromDir=str(old), toDir=str(new), managedArchives=files)
            atomic_write_durable_json(intent_path(owner), intent)
            verified = _copy(owner, intent)
            rewritten = owner._rewrite_checkpoint_archive_paths({p: new / p.relative_to(old) for p in archives})
            _stop(owner)
            with ports.edit_config() as config:
                config.checkpoint_archive_dir = str(new)
        except (OSError, ValueError, zipfile.BadZipFile) as exc:
            ports.append_audit(dict(event="checkpoint_archive_relocate_copy_failed", path=str(new), error=str(exc)))
            removed = reconcile(owner)
            if owner.checkpoint_store_dir.resolve() != new:
                return dict(ok=False, code="copy_failed", error=str(exc))
        else:
            removed = reconcile(owner, verified)
        result.update({"from": str(old), "to": str(new)}, copiedCount=len(archives),
                      rewrittenCount=rewritten, removedOldCount=removed)
        ports.append_audit(dict(event="checkpoint_archive_relocated", **result))
    usage = owner.checkpoint_archive_usage(config)
    return dict(result, sizeBytes=usage["sizeBytes"], archiveCount=usage["archiveCount"])
