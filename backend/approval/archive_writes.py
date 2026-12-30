"""Own a checkpoint ZIP from exclusive creation through ledger registration."""
from __future__ import annotations

import hashlib
import json
import os
import re
from functools import wraps
from pathlib import Path

from backend.approval.snapshot_store import check_cancelled, stable_key
from backend.common.atomic_io import flush_and_fsync
from backend.skills.catalog import _path_is_link_like


def _directory(owner):
    return owner.checkpoint_log_path.with_name("checkpoint-writes")


def pending(owner):
    return any(_directory(owner).glob("ckpt_*.json"))


def _lock(handle):
    # A local OS lock, released on close or process exit. Never wait for a writer.
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _identity(path):
    info = path.lstat()
    if not info.st_ino or info.st_nlink != 1 or _path_is_link_like(path):
        raise OSError("Cannot establish checkpoint file identity.")
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def _digest(path, stop):
    # The container (normally just snapshot.json) is not content-addressed.
    # Never read project files or shared objects to seal a publication.
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            if stop():
                raise InterruptedError("Archive maintenance stopped.")
            digest.update(chunk)
    return digest.hexdigest()


class _Publication:
    def __init__(self, owner):
        self.owner = owner
        self.handle = None

    def reserve(self, final):
        if os.path.lexists(final) or _path_is_link_like(final.parent):
            raise FileExistsError(f"Checkpoint destination already exists or is linked: {final}")
        if re.fullmatch(r"ckpt_[\w-]+", final.stem):
            directory = _directory(self.owner)
            directory.mkdir(parents=True, exist_ok=True)
            if _path_is_link_like(directory):
                raise ValueError("Linked checkpoint write directory.")
            self.handle = (directory / (final.stem + ".json")).open("xb")
            _lock(self.handle)
        temp = final.with_suffix(".zip.tmp")
        temp.touch(exist_ok=False)
        self.temp = temp
        return temp

    def seal(self):
        if self.handle is None:
            return
        receipt = dict(temp=str(self.temp.absolute()), identity=_identity(self.temp),
                       sha256=_digest(self.temp, check_cancelled))
        self.handle.write(json.dumps(receipt).encode())
        flush_and_fsync(self.handle)


def tracked(create):
    """Keep the lock across capture, rename and the writer's existing durable append."""
    @wraps(create)
    def write(owner, *args, **kwargs):
        publication = _Publication(owner)
        try:
            result = create(owner, *args, **kwargs, publication=publication)
        finally:
            if publication.handle is not None:
                publication.handle.close()
        if publication.handle is not None:
            _forget(owner, Path(publication.handle.name))
        return result
    return write


def _forget(owner, marker):
    try:
        marker.unlink(missing_ok=True)
    except OSError as exc:
        owner._ports.append_audit(dict(event="checkpoint_write_marker_retained", error=str(exc)))


def _receipts(owner, root, maintenance):
    directory = _directory(owner)
    if not directory.is_dir() or _path_is_link_like(directory):
        return
    for marker in directory.glob("ckpt_*.json"):
        try:
            if _path_is_link_like(marker):
                raise ValueError("Linked write marker.")
            with marker.open("r+b") as handle:
                try:
                    _lock(handle)
                except OSError:
                    yield marker, None
                    continue
                receipt = json.load(handle)
            temp = Path(receipt["temp"])
            if (temp.name != marker.stem + ".zip.tmp" or temp.parent.parent != root
                    or temp.parent.resolve() != temp.parent or not receipt.get("identity")
                    or not re.fullmatch("[0-9a-f]{64}", receipt.get("sha256", ""))):
                raise ValueError("Invalid checkpoint write marker.")
            yield marker, receipt
        except (OSError, ValueError, KeyError, TypeError) as exc:
            if maintenance:
                owner._ports.append_audit(dict(event="checkpoint_write_marker_retained", path=str(marker),
                                               error=str(exc)))


def classify(owner, rows, read_records, *, maintenance=False, stop=lambda: False):
    """Probe locks before reading the ledger, so a just-finished append always wins."""
    root = owner.checkpoint_store_dir.resolve()
    pending = {marker.stem: (marker, receipt) for marker, receipt in _receipts(owner, root, maintenance)}
    records = read_records(owner)
    for row in rows:
        path, cid = row["path"], row["checkpointId"]
        record = records.get(cid)
        marker, receipt = pending.get(cid, (None, None))
        try:
            if marker and receipt is None:
                row["blocked"] = "active_write"
            elif row.get("unsafe") or row.get("statFailed") or not path.absolute().is_relative_to(root):
                row["blocked"] = "unknown_archive"
            elif record:
                if (record.get("status") == "failed" or path.name != cid + ".zip"
                        or Path(record.get("archivePath") or "") != path.absolute()
                        or record.get("archiveBytes", row["archiveBytes"]) != row["archiveBytes"]):
                    row["blocked"] = "unknown_archive"
            elif receipt and path in (Path(receipt["temp"]), Path(receipt["temp"]).with_suffix("")):
                key = stable_key(path)
                if (_identity(path) == receipt["identity"] and _digest(path, stop) == receipt["sha256"]):
                    row["residual"] = marker
                    row["identity"] = key or receipt["identity"]
                else:
                    row["blocked"] = "modified_archive"
            else:
                row["blocked"] = "unknown_archive"
        except (OSError, ValueError, TypeError, KeyError):
            row["blocked"] = "unknown_archive"
    if maintenance:
        for cid, (marker, receipt) in pending.items():
            if receipt:
                temp = Path(receipt["temp"])
                if not os.path.lexists(temp) and (cid in records or not os.path.lexists(temp.with_suffix(""))):
                    _forget(owner, marker)
    return records


def discard(owner, row):
    path = row["path"]
    if (stable_key(path) or _identity(path)) != row["identity"] or path.resolve() != path.absolute():
        raise OSError("Interrupted checkpoint changed during cleanup.")
    path.unlink()
    _forget(owner, row["residual"])
    return dict(path=str(path), checkpointId=row["checkpointId"], sizeBytes=row["archiveBytes"],
                reason="interrupted_write")
