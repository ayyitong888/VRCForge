"""Windows batch directory enumeration via FileIdBothDirectoryInfo.

Directory entries are used strictly for traversal (names, attributes, and
directory cycle IDs). Callers must still use per-file handles to prove a file
is unchanged before reusing a backup object or skipping post-write hashing.
"""

from __future__ import annotations

import os
import struct
from pathlib import Path

FILE_ATTRIBUTE_DIRECTORY = 0x10
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
WIN_BATCH_SCAN = os.name == "nt"

if WIN_BATCH_SCAN:
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _create_file = _kernel32.CreateFileW
    _create_file.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    _create_file.restype = wintypes.HANDLE
    _query_dir = _kernel32.GetFileInformationByHandleEx
    _query_dir.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    )
    _query_dir.restype = wintypes.BOOL
    _close_handle = _kernel32.CloseHandle
    _close_handle.argtypes = (wintypes.HANDLE,)
    _close_handle.restype = wintypes.BOOL

    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    _FILE_LIST_AND_READ_ATTRS = 0x0001 | 0x0080
    _SHARE_ALL = 7
    _OPEN_EXISTING = 3
    _FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    _FILE_ID_BOTH_DIRECTORY_INFO = 10
    _ERROR_NO_MORE_FILES = 18
    _ERROR_MORE_DATA = 234
    _INITIAL_BUFFER_BYTES = 65536
    _MAX_BUFFER_BYTES = 1024 * 1024


def _extended_path(directory: Path) -> str:
    raw = os.path.abspath(directory)
    if len(raw) >= 248 and not raw.startswith("\\\\?\\"):
        if raw.startswith("\\\\"):
            return "\\\\?\\UNC\\" + raw[2:]
        return "\\\\?\\" + raw
    return raw


def iter_dir_entries(directory: Path) -> list[tuple[str, int, int]]:
    """Return (name, file_attributes, file_id) for direct children, excluding '.' and '..'."""
    if not WIN_BATCH_SCAN:
        raise OSError("Windows batch directory scan is unavailable on this platform.")
    handle = _create_file(
        _extended_path(directory),
        _FILE_LIST_AND_READ_ATTRS,
        _SHARE_ALL,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_BACKUP_SEMANTICS,
        None,
    )
    if not handle or handle == _INVALID_HANDLE_VALUE:
        raise ctypes.WinError(ctypes.get_last_error())
    entries: list[tuple[str, int, int]] = []
    buf_size = _INITIAL_BUFFER_BYTES
    buf = ctypes.create_string_buffer(buf_size)
    try:
        while True:
            if not _query_dir(handle, _FILE_ID_BOTH_DIRECTORY_INFO, buf, buf_size):
                err = ctypes.get_last_error()
                if err == _ERROR_NO_MORE_FILES:
                    break
                if err == _ERROR_MORE_DATA and buf_size < _MAX_BUFFER_BYTES:
                    buf_size = min(buf_size * 2, _MAX_BUFFER_BYTES)
                    buf = ctypes.create_string_buffer(buf_size)
                    continue
                raise ctypes.WinError(err)
            view = memoryview(buf)
            offset = 0
            while True:
                next_offset = struct.unpack_from("<I", view, offset)[0]
                attrs, name_len = struct.unpack_from("<II", view, offset + 56)
                file_id = struct.unpack_from("<q", view, offset + 96)[0]
                name = bytes(view[offset + 104 : offset + 104 + name_len]).decode("utf-16-le")
                if name not in (".", ".."):
                    entries.append((name, attrs, file_id))
                if not next_offset:
                    break
                offset += next_offset
    finally:
        _close_handle(handle)
    return entries
