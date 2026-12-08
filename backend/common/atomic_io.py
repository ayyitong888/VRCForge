from __future__ import annotations

import hashlib
import json
import os
import secrets
import stat
from pathlib import Path
from typing import Any

from atomic_file_replace import replace_with_retry

_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def assert_regular_or_absent(path: Path, *, label: str) -> None:
    """Reject link-like and non-file targets without following them."""
    try:
        metadata = os.lstat(path)
    except FileNotFoundError:
        return
    attributes = int(getattr(metadata, "st_file_attributes", 0) or 0)
    if stat.S_ISLNK(metadata.st_mode) or attributes & _FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError(f"{label} cannot be a link or reparse point.")
    if not stat.S_ISREG(metadata.st_mode):
        raise OSError(f"{label} must be a regular file.")


def same_file_identity(left: os.stat_result, right: os.stat_result) -> bool:
    left_identity = (int(getattr(left, "st_dev", 0) or 0), int(getattr(left, "st_ino", 0) or 0))
    right_identity = (int(getattr(right, "st_dev", 0) or 0), int(getattr(right, "st_ino", 0) or 0))
    return left_identity == right_identity if left_identity[1] and right_identity[1] else True


def open_regular_file(path: Path, flags: int, *, label: str, mode: int = 0o600) -> int:
    assert_regular_or_absent(path, label=label)
    safe_flags = flags | int(getattr(os, "O_BINARY", 0) or 0)
    safe_flags |= int(getattr(os, "O_NOFOLLOW", 0) or 0)
    descriptor = os.open(path, safe_flags, mode)
    try:
        handle_metadata = os.fstat(descriptor)
        if not stat.S_ISREG(handle_metadata.st_mode):
            raise OSError(f"{label} must be a regular file.")
        assert_regular_or_absent(path, label=label)
        path_metadata = os.lstat(path)
        if not same_file_identity(handle_metadata, path_metadata):
            raise OSError(f"{label} changed while it was being opened.")
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def stable_hash(value: str) -> str:
    return hashlib.sha256(str(value).encode("utf-8", errors="replace")).hexdigest()


def atomic_write_durable_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with temp_path.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False, indent=2))
        flush_and_fsync(handle)
    replace_with_retry(temp_path, path)
    fsync_directory_best_effort(path.parent)


def flush_and_fsync(handle: Any) -> None:
    handle.flush()
    os.fsync(handle.fileno())


def fsync_file_path(path: Path) -> None:
    with path.open("r+b") as handle:
        os.fsync(handle.fileno())


def fsync_directory_best_effort(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def atomic_write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp")
    try:
        with temp_path.open("xb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        replace_with_retry(temp_path, path)
        try:
            directory_fd = os.open(str(path.parent), os.O_RDONLY)
        except OSError:
            directory_fd = -1
        if directory_fd >= 0:
            try:
                os.fsync(directory_fd)
            except OSError:
                pass
            finally:
                os.close(directory_fd)
    finally:
        temp_path.unlink(missing_ok=True)


def atomic_write_text(path: Path, content: str) -> None:
    atomic_write_bytes(path, content.encode("utf-8"))


def atomic_write_json(path: Path, payload: Any) -> None:
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))
