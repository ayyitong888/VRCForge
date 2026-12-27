"""Per-project immutable blobs and independently readable checkpoint trees.

Project storage scopes serialize publication with maintenance. The last tree is
also a disposable read cache: a cache miss always streams the current source.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
import time
import zipfile
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from backend.approval.checkpoint_timing import ms, read_and_hash_file_timed
from backend.common.atomic_io import fsync_directory_best_effort, fsync_file_path
from backend.skills.catalog import _path_is_link_like

_MARKER = b"vrcforge.snapshot.v1"
_TREE = "snapshot.json"
BLOB_MARKER = b"vrcforge.blob.v1"
_STORED = {".gz", ".jpeg", ".jpg", ".mp3", ".mp4", ".ogg", ".png", ".unitypackage", ".webm", ".zip"}
_MAX_FLUSHES = 4
_cancel = ContextVar("snapshot_cancel", default=None)
_ntfs_volume_cache: ContextVar[dict[int, bool] | None] = ContextVar("snapshot_ntfs_volume_cache", default=None)


@contextmanager
def snapshot_volume_cache():
    existing = _ntfs_volume_cache.get()
    if existing is not None:
        yield existing
        return
    cache: dict[int, bool] = {}
    token = _ntfs_volume_cache.set(cache)
    try:
        yield cache
    finally:
        _ntfs_volume_cache.reset(token)


@contextmanager
def snapshot_cancellation(cancel_check):
    token = _cancel.set(cancel_check)
    try:
        yield
    finally:
        _cancel.reset(token)


def check_cancelled():
    check = _cancel.get()
    if check and check():
        raise InterruptedError("Checkpoint capture cancelled.")


if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes
    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _basic = _kernel.GetFileInformationByHandleEx
    _basic.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    _volume = _kernel.GetVolumeInformationByHandleW
    _volume.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.LPDWORD,
                        wintypes.LPDWORD, wintypes.LPDWORD, wintypes.LPWSTR, wintypes.DWORD)


def stable_key(path: Path) -> tuple[int, ...] | None:
    """Never treat a DOS modification time or Windows creation time as change time."""
    if os.name == "nt":
        with open(path, "rb", buffering=0) as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode):
                return None
            handle = msvcrt.get_osfhandle(source.fileno())
            vol_cache = _ntfs_volume_cache.get()
            dev = int(info.st_dev)
            is_ntfs = vol_cache.get(dev) if (vol_cache is not None and dev) else None
            if is_ntfs is None:
                fs = ctypes.create_unicode_buffer(32)
                is_ntfs = bool(_volume(handle, None, 0, None, None, None, fs, len(fs)) and fs.value == "NTFS")
                if vol_cache is not None and dev:
                    vol_cache[dev] = is_ntfs
            if not is_ntfs:
                return None
            basic = (ctypes.c_longlong * 5)()  # FILE_BASIC_INFO, ChangeTime is the fourth LARGE_INTEGER
            if not _basic(handle, 0, basic, ctypes.sizeof(basic)):
                return None
            change = basic[3]
    else:
        info = path.stat()
        if not stat.S_ISREG(info.st_mode):
            return None
        change = info.st_ctime_ns
    if info.st_ino and change:
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, change
    return None


def _capture_key(path):
    key = stable_key(path)
    if key is not None:
        return key
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def object_path(directory: Path, digest: str) -> Path:
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("Invalid checkpoint content address.")
    return directory / "objects" / digest[:2] / (digest[2:] + ".blob")


def read_tree(archive):
    if archive.comment != _MARKER:
        return None
    try:
        tree = json.loads(archive.read(_TREE))
        if not isinstance(tree["files"], dict):
            raise ValueError("Invalid checkpoint tree.")
        return tree
    except (TypeError, KeyError) as exc:
        raise ValueError("Malformed snapshot manifest.") from exc


class _VerifiedSource:
    """Verify the expected immutable object as the restore stage consumes it."""
    def __init__(self, source, expected):
        self.source, self.expected = source, expected
        self.hash = hashlib.sha256()

    def read(self, size=-1):
        data = self.source.read(size)
        self.hash.update(data)
        if size < 0 or (not data and size != 0):
            if self.hash.hexdigest() != self.expected:
                raise zipfile.BadZipFile("Checkpoint content address mismatch.")
        return data

    def close(self):
        self.source.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def snapshot_entry_stat(path: Path, *, root: Path, links: dict, skipped_links: list[str] | None,
                        baseline, optional=False, allowed_links=None):
    """Only follow links present at capture, before they can claim a directory's cycle ID."""
    try:
        entry = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        if optional:
            return None
        raise
    junction = os.name == "nt" and entry.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    if not junction and not stat.S_ISLNK(entry.st_mode):
        return entry
    name = path.relative_to(root).as_posix()
    # A safety capture writes its own link map but can only follow the source snapshot's links.
    expected = (links or {}) if skipped_links is None else allowed_links
    if expected is not None and name not in expected:
        # Baseline members are also probed directly by settlement and publication.
        # Never let those paths pass through a newly introduced parent link.
        prefix = Path(name)
        if any(Path(member).is_relative_to(prefix) for member in baseline):
            raise ValueError(f"Checkpoint member path now crosses an unrecorded link: {name}")
        return None
    try:
        target = path.stat()
    except FileNotFoundError:
        if expected is not None:
            raise
        skipped_links.append(name)
        return None
    identity = [target.st_dev, target.st_ino]
    if expected is not None and expected[name] != identity:
        raise ValueError(f"Checkpoint link target changed: {name}")
    if skipped_links is not None:
        links[name] = identity
    return target


class SnapshotArchive(zipfile.ZipFile):
    """ZIP metadata and tree, with virtual members backed by shared blobs."""

    def __init__(self, path, mode="r", *, full=True, directories: list[str] | None = None, **kwargs):
        self.full = full
        self.links: dict[str, list[int]] = {}
        self._directories: list[str] | None = directories if mode == "w" else None
        self._created = []
        self._publisher = None
        self._pending: dict[str, Future[int]] = {}
        self.directory = Path(path).parent
        self._files = {}
        self._index = {}
        self.parent_id = None
        self._object_sizes: dict[str, int] = {}
        self.metrics = dict(storedBytes=0, readBytes=0, reusedFiles=0, hashMs=0., readMs=0., compressMs=0.)
        super().__init__(path, mode, **kwargs)
        try:
            if mode == "r":
                tree = read_tree(self)
                if tree is not None:
                    self._load(tree)
            elif mode == "w":
                self.comment = _MARKER
                self._previous()
            else:
                raise ValueError("Snapshot archives support read or create only.")
        except Exception:
            self.close()
            raise

    def _previous(self):
        candidates = sorted(self.directory.glob("*.zip"), key=lambda p: p.stat().st_mtime_ns, reverse=True)
        for path in candidates:
            check_cancelled()
            if path == Path(self.filename):
                continue
            try:
                with zipfile.ZipFile(path) as previous:
                    tree = read_tree(previous)
                if tree is None:
                    continue
                self.parent_id = self.parent_id or path.stem
                for row in tree["files"].values():
                    if row[1]:
                        self._index.setdefault(tuple(row[1]), row)
                if tree.get("full", True):
                    break
            except (OSError, ValueError, zipfile.BadZipFile, TypeError, IndexError, KeyError):
                continue

    def _load(self, tree):
        self.filelist.remove(self.NameToInfo.pop(_TREE))
        self.parent_id = tree.get("parent")
        self.links = tree.get("links", {})
        raw_dirs = tree.get("directories")
        if isinstance(raw_dirs, list) and all(isinstance(item, str) for item in raw_dirs):
            self._directories = list(raw_dirs)
        self._files = tree["files"]
        for name, row in self._files.items():
            digest, key, size, packed, crc, method, date = row
            if name in self.NameToInfo or not name or not isinstance(name, str) or "\0" in name:
                raise ValueError("Invalid or duplicate checkpoint tree member.")
            object_path(self.directory, digest)
            info = zipfile.ZipInfo(name, tuple(date))
            info.file_size, info.compress_size, info.CRC, info.compress_type = size, packed, crc, method
            self.filelist.append(info)
            self.NameToInfo[name] = info

    @property
    def directories(self) -> list[str] | None:
        return list(self._directories) if self._directories is not None else None

    def digest(self, name):
        return self._files[name][0] if name in self._files else None

    def key(self, name):
        key = self._files[name][1] if name in self._files else None
        return tuple(key) if key else None

    def open(self, name, mode="r", pwd=None, *, force_zip64=False):
        member = name.filename if isinstance(name, zipfile.ZipInfo) else name
        digest = self.digest(member)
        if digest is None:
            return super().open(name, mode, pwd, force_zip64=force_zip64)
        with zipfile.ZipFile(object_path(self.directory, digest)) as blob:
            return _VerifiedSource(blob.open("data"), digest)

    @property
    def unique_object_bytes(self) -> int:
        return sum(self._object_sizes.values())

    def add_file(self, path, name):
        check_cancelled()
        row = self._index.get(stable_key(path)) if self._index else None
        blob_size = None
        if row:
            try:
                blob_stat = object_path(self.directory, row[0]).stat()
                if stat.S_ISREG(blob_stat.st_mode):
                    blob_size = blob_stat.st_size
            except OSError:
                blob_size = None
        if row and blob_size is not None:
            self.metrics["reusedFiles"] += 1
            self._object_sizes[row[0]] = blob_size
        else:
            row = self._store(path)
        self._files[name] = row
        return row[0], row[2]

    def _store(self, path):
        info = zipfile.ZipInfo.from_file(path, "data", strict_timestamps=False)
        info.compress_type = zipfile.ZIP_STORED if path.suffix.lower() in _STORED else zipfile.ZIP_DEFLATED
        info._compresslevel = 1
        temp = None
        try:
            with tempfile.NamedTemporaryFile(delete=False, dir=self.directory, suffix=".part") as handle:
                temp = Path(handle.name)
                started = time.perf_counter()
                with zipfile.ZipFile(handle, "w") as blob, blob.open(info, "w", force_zip64=True) as out:
                    blob.comment = BLOB_MARKER
                    digest, size, key, walk, read, hashed, _ = read_and_hash_file_timed(
                        path, _capture_key, out, cancel_check=check_cancelled,
                    )
            self.metrics["readBytes"] += size
            self.metrics["readMs"] += ms(read)
            self.metrics["hashMs"] += ms(hashed)
            self.metrics["compressMs"] += ms(time.perf_counter() - started - walk - read - hashed)
            dest = object_path(self.directory, digest)
            if digest in self._pending:
                self._finish_object(digest)
            if not dest.exists():
                if self.full:
                    if self._publisher is None:
                        self._publisher = ThreadPoolExecutor(max_workers=_MAX_FLUSHES, thread_name_prefix="checkpoint")
                    if len(self._pending) == _MAX_FLUSHES:
                        self._finish_object(next(iter(self._pending)))
                    self._pending[digest] = self._publisher.submit(self._publish_object, temp, dest)
                    temp = None  # The worker now owns the closed, private file.
                else:
                    blob_size = self._publish_object(temp, dest)
                    temp = None
                    self.metrics["storedBytes"] += blob_size
                    self._object_sizes[digest] = blob_size
            else:
                with zipfile.ZipFile(dest) as previous:
                    stored = previous.getinfo("data")
                    info.compress_size, info.compress_type = stored.compress_size, stored.compress_type
                self._object_sizes[digest] = dest.stat().st_size
            return [digest, key if len(key) == 5 else None, size, info.compress_size,
                    info.CRC, info.compress_type, info.date_time]
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    def _publish_object(self, temp, dest):
        try:
            dest.parent.parent.mkdir(exist_ok=True)
            if _path_is_link_like(dest.parent.parent):
                raise ValueError("Invalid checkpoint object root.")
            dest.parent.mkdir(exist_ok=True)
            if _path_is_link_like(dest.parent):
                raise ValueError("Invalid checkpoint object directory.")
            fsync_file_path(temp)
            temp.replace(dest)
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
        self._created.append(dest)
        fsync_directory_best_effort(dest.parent)
        return dest.stat().st_size

    def _finish_object(self, digest):
        size = self._pending.pop(digest).result()
        self.metrics["storedBytes"] += size
        self._object_sizes[digest] = size

    def __exit__(self, exc_type, exc, tb):
        complete = False
        try:
            # Join even on cancellation: no worker may publish after cleanup.
            if self._publisher is not None:
                self._publisher.shutdown(wait=True)
                if exc_type is None:
                    for digest in tuple(self._pending):
                        self._finish_object(digest)
            if self.mode == "w" and exc_type is None:
                check_cancelled()
                manifest_data = {"parent": self.parent_id, "full": self.full, "files": self._files}
                if self.links:
                    manifest_data["links"] = self.links
                if self._directories is not None:
                    manifest_data["directories"] = self._directories
                manifest = json.dumps(manifest_data, ensure_ascii=False, separators=(",", ":"))
                self.writestr(_TREE, manifest, compress_type=zipfile.ZIP_DEFLATED, compresslevel=1)
                complete = True
        finally:
            super().__exit__(exc_type, exc, tb)
            if not complete:
                for obj in self._created:
                    obj.unlink(missing_ok=True)
