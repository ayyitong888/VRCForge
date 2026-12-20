"""Skill-tree invalidation under the registry's existing writer lock."""
from __future__ import annotations

import os
import stat
import weakref
from pathlib import Path

if os.name == "nt":
    import ctypes
    from ctypes.wintypes import BOOL, DWORD, HANDLE, LPCWSTR

    _kernel = ctypes.WinDLL("kernel32")
    _watch = _kernel.FindFirstChangeNotificationW
    _watch.argtypes = (LPCWSTR, BOOL, DWORD)
    _watch.restype = HANDLE
    _wait = _kernel.WaitForSingleObject
    _wait.argtypes = (HANDLE, DWORD)
    _wait.restype = DWORD
    _close = _kernel.FindCloseChangeNotification
    _close.argtypes = (HANDLE,)
    _close.restype = BOOL
    # File/directory names, attributes, size, last write, creation and ACLs.
    _changes = 0x01 | 0x02 | 0x04 | 0x08 | 0x10 | 0x40 | 0x100


def path_stat_signature(path: Path) -> tuple[int, int, int] | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return (int(st.st_mode), int(st.st_size), int(st.st_mtime_ns))


class SkillTreeChanges:
    """Own read-only, process-local Windows notifications for the current roots."""

    def __init__(self):
        self._handles = {}
        self._signature = None
        weakref.finalize(self, self._release, self._handles)

    @staticmethod
    def _release(handles):
        for _, handle in handles.values():
            _close(handle)
        handles.clear()

    def signature(self, roots: tuple[Path, ...], scan):
        """Recheck metadata on notification, including delayed last-write signals."""
        if os.name != "nt":
            return scan()
        present = {}
        for root in roots:
            try:
                info = root.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                self._release(self._handles)
                self._signature = None
                return scan()
            if not stat.S_ISDIR(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                self._release(self._handles)
                self._signature = None
                return scan()
            present[root] = (info.st_dev, info.st_ino, info.st_ctime_ns)
        if self._signature is not None and self._handles.keys() == present.keys() and all(
            identity == present[root] and _wait(handle, 0) == 258  # WAIT_TIMEOUT
            for root, (identity, handle) in self._handles.items()
        ):
            return self._signature
        # Re-arm before the registry is built. An edit during the build will
        # signal the new handle and invalidate every cached exposure slot.
        self._release(self._handles)
        self._signature = None
        for root, identity in present.items():
            handle = _watch(str(root), True, _changes)
            if handle == HANDLE(-1).value:
                self._release(self._handles)
                self._signature = None
                return scan()
            self._handles[root] = (identity, handle)
        self._signature = scan()
        return self._signature
