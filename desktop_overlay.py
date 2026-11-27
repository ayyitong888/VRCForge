from __future__ import annotations

import ctypes
import logging
import math
import os
import sys
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any, Callable

from desktop_overlay_visuals import (
    DesktopOverlayGeometry,
    load_managed_theme_appearance,
    managed_theme_appearance_path,
    parse_overlay_accent,
    premultiplied_bgra,
    render_overlay_glow,
    render_overlay_pill,
    resolve_desktop_overlay_geometry,
    resolve_desktop_overlay_palette,
)


_activity_window_handles: set[int] = set()
_UNCHANGED = object()
_LOG = logging.getLogger(__name__)


def _tauri_process_pid() -> int:
    """The owning shell passes its PID when it launches this backend."""
    try:
        configured = int(os.environ.get("VRCFORGE_TAURI_PID", "0"))
        if configured > 0:
            return configured
    except ValueError:
        pass
    return os.getpid()


def is_activity_window(handle: int) -> bool:
    return handle in _activity_window_handles


class DesktopOverlayError(RuntimeError):
    pass


class _POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class _SIZE(ctypes.Structure):
    _fields_ = [("cx", wintypes.LONG), ("cy", wintypes.LONG)]


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]

    def bounds(self) -> tuple[int, int, int, int]:
        return self.left, self.top, self.right - self.left, self.bottom - self.top


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("rcMonitor", _RECT), ("rcWork", _RECT), ("dwFlags", wintypes.DWORD),
    ]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _RGBQUAD(ctypes.Structure):
    _fields_ = [
        ("rgbBlue", ctypes.c_ubyte),
        ("rgbGreen", ctypes.c_ubyte),
        ("rgbRed", ctypes.c_ubyte),
        ("rgbReserved", ctypes.c_ubyte),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", _RGBQUAD * 1)]


class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
    ]


_WNDPROC = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)(
    ctypes.c_ssize_t,
    wintypes.HWND,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
)
_WINEVENTPROC = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)(
    None, wintypes.HANDLE, wintypes.DWORD, wintypes.HWND, wintypes.LONG, wintypes.LONG,
    wintypes.DWORD, wintypes.DWORD,
)


class _WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", _WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HCURSOR),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


class _TRACKMOUSEEVENT(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
        ("hwndTrack", wintypes.HWND), ("dwHoverTime", wintypes.DWORD),
    ]


@dataclass
class _LayeredSurface:
    hwnd: int
    left: int
    top: int
    width: int
    height: int
    memory_dc: int
    bitmap: int
    previous_bitmap: int
    kind: str
    bits: int


def _activity_frame(state: str, elapsed: float, moving: bool, dark: bool) -> tuple[float, float, int | None]:
    """Return glow strength, pill opacity, and milliseconds to the next frame."""
    if state == "starting":
        strength = 0.12 * min(1, elapsed / 0.22) if moving else 0.12
        return strength, 1, 32 if moving and elapsed < 0.22 else None
    if state == "running":
        if not moving:
            return 0.16, 1, None
        wave = (1 - math.cos(elapsed * math.tau / 3.6)) / 2
        return 0.14 + (0.08 if dark else 0.02) * wave, 1, 100
    if state == "waiting_for_user":
        return 0.20, 1, None
    dwell, glow_duration, peak = (1.4, 0.30, 0.16) if state == "completed" else (3.5, 0.40, 0.18)
    glow = peak * max(0, 1 - elapsed / glow_duration) if moving else 0
    if elapsed < dwell:
        next_frame = 32 if glow else max(1, math.ceil((dwell - elapsed) * 1000))
        return glow, 1, next_frame
    if moving and elapsed < dwell + 0.12:
        return 0, 1 - (elapsed - dwell) / 0.12, 32
    return 0, 0, None


class WindowsDesktopActivityOverlay:
    WS_POPUP = 0x80000000
    WS_EX_TOPMOST = 0x00000008
    WS_EX_TRANSPARENT = 0x00000020
    WS_EX_TOOLWINDOW = 0x00000080
    WS_EX_LAYERED = 0x00080000
    WS_EX_NOACTIVATE = 0x08000000
    ULW_ALPHA = 0x00000002
    AC_SRC_OVER = 0x00
    AC_SRC_ALPHA = 0x01
    BI_RGB = 0
    DIB_RGB_COLORS = 0
    SWP_NOACTIVATE = 0x0010
    SWP_SHOWWINDOW = 0x0040
    SW_HIDE = 0
    SW_RESTORE = 9
    SW_SHOWNOACTIVATE = 4
    GWL_EXSTYLE = -20
    GW_OWNER = 4
    WM_MOUSEMOVE = 0x0200
    WM_LBUTTONUP = 0x0202
    WM_MOUSELEAVE = 0x02A3
    WM_TIMER = 0x0113
    WM_HOTKEY = 0x0312
    WM_REFRESH_PILL = 0x8001
    WM_MOUSEACTIVATE = 0x0021
    WM_NCHITTEST = 0x0084
    WM_DISPLAYCHANGE = 0x007E
    WM_DPICHANGED = 0x02E0
    WM_SETTINGCHANGE = 0x001A
    WM_QUIT = 0x0012
    MA_NOACTIVATE = 3
    HTCLIENT = 1
    HTTRANSPARENT = -1
    TME_LEAVE = 0x00000002
    MOD_CONTROL = 0x0002
    MOD_SHIFT = 0x0004
    MOD_NOREPEAT = 0x4000
    VK_F12 = 0x7B
    VK_RETURN = 0x0D
    HOTKEY_ID = 0x5646
    CONFIRM_HOTKEY_ID = 0x5648
    PULSE_TIMER_ID = 0x5647
    MANAGED_THEME_TIMER_ID = 0x5649
    SPI_GETCLIENTAREAANIMATION = 0x1042
    WDA_EXCLUDEFROMCAPTURE = 0x00000011
    MONITOR_DEFAULTTONEAREST = 2
    MDT_EFFECTIVE_DPI = 0
    EVENT_SYSTEM_FOREGROUND = 0x0003
    EVENT_OBJECT_LOCATIONCHANGE = 0x800B
    SPI_SETWORKAREA = 0x002F

    def __init__(self) -> None:
        if sys.platform != "win32" or not hasattr(ctypes, "WinDLL"):
            raise DesktopOverlayError("The desktop activity overlay is available only on Windows.")
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.shcore = ctypes.WinDLL("shcore", use_last_error=True)
        self._configure_signatures()
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self._windows: list[int] = []
        self._surfaces: list[_LayeredSurface] = []
        self._banner_hwnd = 0
        self._glow_hwnd = 0
        self._ready = threading.Event()
        self._error = ""
        self._cancel_callback: Callable[[], None] | None = None
        self._confirm_callback: Callable[[], None] | None = None
        self._open_app_callback: Callable[[], None] | None = None
        self._cancel_requested = False
        self._confirm_requested = False
        self._detail_override = ""
        self._palette = resolve_desktop_overlay_palette("light")
        self._locale = "en-US"
        self._geometry: DesktopOverlayGeometry | None = None
        self._capture_affinity: dict[int, bool] = {}
        self._timer_id = 0
        self._timer_interval = 0
        self._motion_enabled = True
        self._state = "starting"
        self._state_since = 0.0
        self._app_name = ""
        self._step_count = 0
        self._visible = False
        self._dismissed = False
        self._glow_key: tuple[Any, ...] | None = None
        self._last_glow_opacity: int | None = None
        self._hovered: str | None = None
        self._tracking_mouse = False
        self._target_hwnd = 0
        self._watched_target: int | None = None
        self._target_hook = 0
        self._hotkey_available = False
        self._confirm_hotkey_available = False
        self._accent_custom = False
        self._managed_theme_path = None
        self._managed_appearance: dict[str, Any] = {}
        self._managed_signature: tuple[int, int, int] | None = None
        self._managed_timer_id = 0
        self._class_name = f"VRCForgeDesktopOverlay_{os.getpid()}_{id(self)}"
        self._wnd_proc_callback = _WNDPROC(self._wnd_proc)
        self._win_event_callback = _WINEVENTPROC(self._on_window_event)

    def _configure_signatures(self) -> None:
        self.kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        self.kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        self.kernel32.GetCurrentThreadId.restype = wintypes.DWORD
        self.kernel32.GetUserDefaultLocaleName.argtypes = [wintypes.LPWSTR, ctypes.c_int]
        self.kernel32.GetUserDefaultLocaleName.restype = ctypes.c_int
        self.user32.RegisterClassW.argtypes = [ctypes.POINTER(_WNDCLASSW)]
        self.user32.RegisterClassW.restype = wintypes.ATOM
        self.user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
        self.user32.UnregisterClassW.restype = wintypes.BOOL
        self.user32.CreateWindowExW.argtypes = [
            wintypes.DWORD,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            wintypes.HMENU,
            wintypes.HINSTANCE,
            wintypes.LPVOID,
        ]
        self.user32.CreateWindowExW.restype = wintypes.HWND
        self.user32.DestroyWindow.argtypes = [wintypes.HWND]
        self.user32.DestroyWindow.restype = wintypes.BOOL
        self.user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        self.user32.DefWindowProcW.restype = ctypes.c_ssize_t
        self.user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
        self.user32.SetWindowPos.restype = wintypes.BOOL
        self.user32.TrackMouseEvent.argtypes = [ctypes.POINTER(_TRACKMOUSEEVENT)]
        self.user32.TrackMouseEvent.restype = wintypes.BOOL
        self.user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
        self.user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
        self.user32.UpdateLayeredWindow.argtypes = [
            wintypes.HWND,
            wintypes.HDC,
            ctypes.POINTER(_POINT),
            ctypes.POINTER(_SIZE),
            wintypes.HDC,
            ctypes.POINTER(_POINT),
            wintypes.COLORREF,
            ctypes.POINTER(_BLENDFUNCTION),
            wintypes.DWORD,
        ]
        self.user32.UpdateLayeredWindow.restype = wintypes.BOOL
        self.user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        self.user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
        self.user32.GetWindowDisplayAffinity.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        self.user32.GetWindowDisplayAffinity.restype = wintypes.BOOL
        self.user32.SystemParametersInfoW.argtypes = [wintypes.UINT, wintypes.UINT, wintypes.LPVOID, wintypes.UINT]
        self.user32.SystemParametersInfoW.restype = wintypes.BOOL
        self.user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, wintypes.LPVOID]
        self.user32.SetTimer.restype = ctypes.c_size_t
        self.user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
        self.user32.KillTimer.restype = wintypes.BOOL
        self.user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        self.user32.RegisterHotKey.restype = wintypes.BOOL
        self.user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        self.user32.UnregisterHotKey.restype = wintypes.BOOL
        self.user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        self.user32.PostMessageW.restype = wintypes.BOOL
        self.user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        self.user32.ShowWindow.restype = wintypes.BOOL
        self.user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        self.user32.PostThreadMessageW.restype = wintypes.BOOL
        self.user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        self.user32.GetMessageW.restype = wintypes.BOOL
        self.user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
        self.user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        self.user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
        self.user32.IsWindow.argtypes = [wintypes.HWND]
        self.user32.IsWindow.restype = wintypes.BOOL
        self.user32.GetForegroundWindow.restype = wintypes.HWND
        self.user32.GetDesktopWindow.restype = wintypes.HWND
        self.user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        self.user32.MonitorFromWindow.restype = wintypes.HANDLE
        self.user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MONITORINFO)]
        self.user32.GetMonitorInfoW.restype = wintypes.BOOL
        self.shcore.GetDpiForMonitor.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT),
        ]
        self.shcore.GetDpiForMonitor.restype = ctypes.c_long
        self.user32.GetDpiForWindow.argtypes = [wintypes.HWND]
        self.user32.GetDpiForWindow.restype = wintypes.UINT
        self.user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        self.user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        self.user32.EnumWindows.argtypes = [ctypes.c_void_p, wintypes.LPARAM]
        self.user32.EnumWindows.restype = wintypes.BOOL
        self.user32.IsWindowVisible.argtypes = [wintypes.HWND]
        self.user32.IsWindowVisible.restype = wintypes.BOOL
        self.user32.IsIconic.argtypes = [wintypes.HWND]
        self.user32.IsIconic.restype = wintypes.BOOL
        self.user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        self.user32.GetWindow.restype = wintypes.HWND
        self.user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        self.user32.SetForegroundWindow.restype = wintypes.BOOL
        self.user32.SetWinEventHook.argtypes = [
            wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE, _WINEVENTPROC, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        ]
        self.user32.SetWinEventHook.restype = wintypes.HANDLE
        self.user32.UnhookWinEvent.argtypes = [wintypes.HANDLE]
        self.user32.UnhookWinEvent.restype = wintypes.BOOL
        if hasattr(self.user32, "GetDpiForSystem"):
            self.user32.GetDpiForSystem.restype = wintypes.UINT
        if hasattr(self.user32, "SetThreadDpiAwarenessContext"):
            self.user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
            self.user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        self.gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        self.gdi32.CreateCompatibleDC.restype = wintypes.HDC
        self.gdi32.DeleteDC.argtypes = [wintypes.HDC]
        self.gdi32.DeleteDC.restype = wintypes.BOOL
        self.gdi32.CreateDIBSection.argtypes = [wintypes.HDC, ctypes.POINTER(_BITMAPINFO), wintypes.UINT, ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD]
        self.gdi32.CreateDIBSection.restype = wintypes.HBITMAP
        self.gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        self.gdi32.SelectObject.restype = wintypes.HGDIOBJ
        self.gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        self.gdi32.DeleteObject.restype = wintypes.BOOL

    @staticmethod
    def _signed_word(value: int) -> int:
        return ctypes.c_short(value & 0xFFFF).value

    def show(
        self,
        cancel_callback: Callable[[], None],
        message: str = "",
        *,
        theme: str = "light",
        accent: str = "",
        appearance: dict[str, str | float] | None = None,
        lock_appearance: bool = False,
        confirm_callback: Callable[[], None] | None = None,
        open_app_callback: Callable[[], None] | None = None,
        app_name: str = "",
        target_hwnd: int = 0,
    ) -> None:
        with self._lock:
            self._cancel_callback = cancel_callback
            self._confirm_callback = confirm_callback
            self._open_app_callback = open_app_callback
            self._cancel_requested = False
            self._confirm_requested = False
            self._detail_override = str(message or "").strip()
            self._app_name = app_name
            self._target_hwnd = target_hwnd
            self._step_count = 0
            self._state = "waiting_for_user" if confirm_callback else "starting"
            self._state_since = time.monotonic()
            self._dismissed = False
            self._hovered = None
            self._managed_theme_path = None if lock_appearance else managed_theme_appearance_path()
            self._managed_appearance = {}
            self._managed_signature = None
            initial_appearance = {**(self._read_changed_appearance() or {}), **(appearance or {})}
            self._apply_appearance(initial_appearance, theme=theme, accent=accent)
            self._error = ""
            self._ready.clear()
            if self._thread is not None and self._thread.is_alive():
                if self._banner_hwnd:
                    self._refresh()
            else:
                self._thread = threading.Thread(target=self._run, name="vrcforge-desktop-overlay", daemon=True)
                self._thread.start()
        if not self._ready.wait(4.0):
            self.hide()
            raise DesktopOverlayError("Desktop activity overlay did not start in time.")
        if self._error:
            error = self._error
            self.hide()
            raise DesktopOverlayError(error)

    def update(
        self,
        *,
        state: str,
        app_name: str | None = None,
        target_hwnd: int | None = None,
        step_label: str | None = None,
        steps: int | None = None,
        confirm_callback: Callable[[], None] | None | object = _UNCHANGED,
    ) -> None:
        if state not in {"starting", "running", "waiting_for_user", "completed", "error"}:
            raise ValueError(f"Invalid desktop activity state: {state!r}")
        with self._lock:
            if self._dismissed:
                return
            if state != self._state:
                self._state = state
                self._state_since = time.monotonic()
            if app_name is not None:
                self._app_name = app_name
            if target_hwnd is not None:
                self._target_hwnd = target_hwnd
            if step_label is not None:
                self._detail_override = step_label
            if steps is not None:
                self._step_count = steps
            if confirm_callback is not _UNCHANGED:
                self._confirm_callback = confirm_callback
                self._confirm_requested = False
            self._refresh()

    def _refresh(self) -> None:
        if self._banner_hwnd:
            self.user32.PostMessageW(self._banner_hwnd, self.WM_REFRESH_PILL, 0, 0)

    def _read_changed_appearance(self) -> dict[str, Any] | None:
        path = self._managed_theme_path
        if path is None:
            return None
        try:
            stat = path.stat()
        except OSError:
            return None
        signature = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
        if signature == self._managed_signature:
            return None
        appearance = load_managed_theme_appearance(path.parent.parent)
        if not appearance:
            return None
        self._managed_signature = signature
        if appearance == self._managed_appearance:
            return None
        self._managed_appearance = appearance
        return appearance

    def _apply_appearance(self, appearance: dict[str, Any], *, theme: str = "light", accent: str = "") -> None:
        selected_theme = str(appearance.get("theme") or theme)
        selected_accent = str(appearance.get("accent") or accent)
        self._accent_custom = appearance.get("palette") == "custom" or (
            not appearance.get("palette") and parse_overlay_accent(selected_accent) is not None
        )
        self._palette = resolve_desktop_overlay_palette(
            selected_theme, accent=selected_accent, appearance=appearance,
        )

    def hide(self) -> None:
        with self._lock:
            thread = self._thread
            thread_id = self._thread_id
        if thread is None:
            return
        if thread_id:
            self.user32.PostThreadMessageW(thread_id, self.WM_QUIT, 0, 0)
        if thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=4.0)
        with self._lock:
            if not thread.is_alive():
                self._thread = None
                self._thread_id = 0
                self._cancel_callback = None

    def diagnostics(self) -> dict[str, Any]:
        with self._lock:
            geometry = self._geometry
            thread = self._thread
            affinity = list(self._capture_affinity.values())
            return {
                "renderer": "win32-layered-pillow",
                "visible": bool(thread and thread.is_alive() and self._visible),
                "state": self._state,
                "appName": self._app_name,
                "targetHwnd": self._target_hwnd,
                "theme": self._palette.theme,
                "accent": "#{0:02x}{1:02x}{2:02x}".format(*self._palette.accent),
                "accentSource": "custom" if self._accent_custom else "theme",
                "dpi": geometry.dpi if geometry else 0,
                "windowCount": len(self._windows),
                "glowWindowCount": sum(surface.kind == "glow" for surface in self._surfaces),
                "captureExcluded": bool(affinity) and all(affinity),
                "fontFamily": "Segoe UI",
                "pulseIntervalMs": self._timer_interval if self._state == "running" else 0,
                "motionEnabled": self._motion_enabled,
                "hotkeyAvailable": self._hotkey_available,
                "singleSurfaceStrategy": "native-for-embedded-bridge",
                "stopping": self._cancel_requested,
                "confirmationMode": self._confirm_callback is not None,
                "confirmHotkeyAvailable": self._confirm_hotkey_available,
                "openAppAvailable": self._state == "error",
                "bannerSize": list(geometry.banner[2:]) if geometry else [],
                "stopHitTargetSize": list(geometry.stop[2:]) if geometry and geometry.stop else [],
                "approveHitTargetSize": list(geometry.approve[2:]) if geometry and geometry.approve else [],
            }

    def _request_cancel(self) -> None:
        with self._lock:
            if self._cancel_requested:
                return
            if self._state == "completed":
                return
            if self._state == "error":
                self._dismiss()
                return
            self._cancel_requested = True
            callback = self._cancel_callback
            banner = self._banner_hwnd
        if banner:
            self.user32.PostMessageW(banner, self.WM_REFRESH_PILL, 0, 0)
        if callback is not None:
            callback()

    def _request_confirm(self) -> None:
        with self._lock:
            if self._state != "waiting_for_user" or self._confirm_requested or self._confirm_callback is None:
                return
            self._confirm_requested = True
            callback = self._confirm_callback
            banner = self._banner_hwnd
        if banner:
            self.user32.PostMessageW(banner, self.WM_REFRESH_PILL, 0, 0)
        if callback is not None:
            callback()

    def _request_open_app(self) -> None:
        with self._lock:
            if self._state != "error" or self._dismissed:
                return
            self._dismissed = True
            try:
                if self._open_app_callback is not None:
                    self._open_app_callback()
                else:
                    self._restore_tauri_window()
            except Exception:
                _LOG.exception("Could not open VRCForge from the activity overlay.")
            finally:
                self._dismiss()

    def _restore_tauri_window(self) -> bool:
        pid = _tauri_process_pid()
        found = 0

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def pick_window(hwnd: int, _param: int) -> bool:
            nonlocal found
            if self._window_belongs_to_process(hwnd, pid):
                found = hwnd
                return False
            return True

        self.user32.EnumWindows(pick_window, 0)
        if not found or not self._window_belongs_to_process(found, pid):
            return False
        if self.user32.IsIconic(found):
            self.user32.ShowWindow(found, self.SW_RESTORE)
        return bool(self.user32.SetForegroundWindow(found))

    def _window_belongs_to_process(self, hwnd: int, pid: int) -> bool:
        if not self.user32.IsWindowVisible(hwnd) or is_activity_window(int(hwnd)):
            return False
        if self.user32.GetWindow(hwnd, self.GW_OWNER) or self.user32.GetWindowLongPtrW(hwnd, self.GWL_EXSTYLE) & self.WS_EX_TOOLWINDOW:
            return False
        process_id = wintypes.DWORD()
        self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process_id))
        return int(process_id.value) == pid

    def _point_in_stop(self, x: int, y: int) -> bool:
        if self._geometry is None:
            return False
        left, top, width, height = self._geometry.stop or (0, 0, 0, 0)
        return left <= x < left + width and top <= y < top + height

    def _point_in_approve(self, x: int, y: int) -> bool:
        if self._geometry is None or (self._state != "error" and self._confirm_callback is None):
            return False
        left, top, width, height = self._geometry.approve or (0, 0, 0, 0)
        return left <= x < left + width and top <= y < top + height

    def _button_at(self, x: int, y: int) -> str | None:
        if self._point_in_approve(x, y):
            return "open_app" if self._state == "error" else "approve"
        if self._point_in_stop(x, y):
            return "close" if self._state == "error" else "stop"
        return None

    def _set_hovered(self, button: str | None) -> None:
        if self._hovered != button:
            self._hovered = button
            self._refresh()

    def _wnd_proc(self, hwnd: int, message: int, wparam: int, lparam: int) -> int:
        try:
            if message == self.WM_REFRESH_PILL and int(hwnd) == self._banner_hwnd:
                self._render_activity()
                self._ready.set()
                return 0
            if int(hwnd) == self._banner_hwnd and (
                message in {self.WM_DISPLAYCHANGE, self.WM_DPICHANGED}
                or (message == self.WM_SETTINGCHANGE and int(wparam) == self.SPI_SETWORKAREA)
            ):
                self._refresh()
                return 0
            if message == self.WM_NCHITTEST:
                if int(hwnd) != int(self._banner_hwnd):
                    return self.HTTRANSPARENT
                window_rect = _RECT()
                if not self.user32.GetWindowRect(hwnd, ctypes.byref(window_rect)):
                    return self.HTTRANSPARENT
                screen_x = self._signed_word(int(lparam))
                screen_y = self._signed_word(int(lparam) >> 16)
                local_x, local_y = screen_x - window_rect.left, screen_y - window_rect.top
                button = self._button_at(local_x, local_y)
                self._set_hovered(button)
                return self.HTCLIENT if button else self.HTTRANSPARENT
            if message == self.WM_MOUSEMOVE and int(hwnd) == self._banner_hwnd:
                if not self._tracking_mouse:
                    tracking = _TRACKMOUSEEVENT(ctypes.sizeof(_TRACKMOUSEEVENT), self.TME_LEAVE, hwnd, 0)
                    self._tracking_mouse = bool(self.user32.TrackMouseEvent(ctypes.byref(tracking)))
                return 0
            if message == self.WM_MOUSELEAVE and int(hwnd) == self._banner_hwnd:
                self._tracking_mouse = False
                self._set_hovered(None)
                return 0
            if message == self.WM_MOUSEACTIVATE:
                return self.MA_NOACTIVATE
            if message == self.WM_LBUTTONUP and int(hwnd) == int(self._banner_hwnd):
                local_x = self._signed_word(int(lparam))
                local_y = self._signed_word(int(lparam) >> 16)
                button = self._button_at(local_x, local_y)
                if button == "approve":
                    self._request_confirm()
                elif button == "open_app":
                    self._request_open_app()
                elif button is not None:
                    self._request_cancel()
                return 0
            if message == self.WM_TIMER and int(wparam) == self._managed_timer_id:
                self._render_activity(theme_change_only=True)
                return 0
            if message == self.WM_TIMER and int(wparam) == int(self._timer_id):
                with self._lock:
                    self._render_frame()
                return 0
            if message == self.WM_HOTKEY and int(wparam) == self.HOTKEY_ID:
                self._request_cancel()
                return 0
            if message == self.WM_HOTKEY and int(wparam) == self.CONFIRM_HOTKEY_ID:
                self._request_confirm()
                return 0
        except Exception as exc:  # noqa: BLE001 - user32 callbacks cannot propagate exceptions.
            with self._lock:
                self._error = str(exc)
            self._ready.set()
            self.user32.PostThreadMessageW(self._thread_id, self.WM_QUIT, 0, 0)
        return int(self.user32.DefWindowProcW(hwnd, message, wparam, lparam))

    def _locale_name(self) -> str:
        buffer = ctypes.create_unicode_buffer(85)
        return str(buffer.value or "en-US") if self.kernel32.GetUserDefaultLocaleName(buffer, len(buffer)) > 0 else "en-US"

    def _dpi(self) -> int:
        return max(96, int(self.user32.GetDpiForSystem())) if hasattr(self.user32, "GetDpiForSystem") else 96

    def _client_animations_enabled(self) -> bool:
        enabled = wintypes.BOOL(True)
        if not self.user32.SystemParametersInfoW(self.SPI_GETCLIENTAREAANIMATION, 0, ctypes.byref(enabled), 0):
            return True
        return bool(enabled.value)

    def _set_capture_exclusion(self, hwnd: int) -> None:
        ctypes.set_last_error(0)
        if not self.user32.SetWindowDisplayAffinity(hwnd, self.WDA_EXCLUDEFROMCAPTURE):
            raise DesktopOverlayError(
                f"The Computer Use overlay could not be excluded from desktop capture (Windows error {ctypes.get_last_error()})."
            )
        self._verify_capture_exclusion(hwnd)

    def _verify_capture_exclusion(self, hwnd: int) -> None:
        affinity = wintypes.DWORD(0)
        if (not self.user32.GetWindowDisplayAffinity(hwnd, ctypes.byref(affinity))
                or affinity.value != self.WDA_EXCLUDEFROMCAPTURE):
            raise DesktopOverlayError(
                f"The Computer Use overlay did not retain capture exclusion (read back {affinity.value:#x})."
            )

    def _create_window(self, instance: int, *, title: str, rect: tuple[int, int, int, int], click_through: bool) -> int:
        left, top, width, height = rect
        ex_style = self.WS_EX_LAYERED | self.WS_EX_TOPMOST | self.WS_EX_TOOLWINDOW | self.WS_EX_NOACTIVATE
        if click_through:
            ex_style |= self.WS_EX_TRANSPARENT
        hwnd = self.user32.CreateWindowExW(ex_style, self._class_name, title, self.WS_POPUP, left, top, width, height, 0, 0, instance, None)
        if not hwnd:
            raise DesktopOverlayError(f"CreateWindowExW failed with Windows error {ctypes.get_last_error()}.")
        self._windows.append(int(hwnd))
        _activity_window_handles.add(int(hwnd))
        # User32 can reject affinity on an already-layered HWND with error 8.
        # Apply it while the window is still hidden, then restore its layered style.
        self._set_extended_style(hwnd, ex_style & ~self.WS_EX_LAYERED)
        self._set_capture_exclusion(int(hwnd))
        self._set_extended_style(hwnd, ex_style)
        # The style change is required to render. Verify the final layered HWND.
        self._verify_capture_exclusion(int(hwnd))
        self._capture_affinity[int(hwnd)] = True
        return int(hwnd)

    def _set_extended_style(self, hwnd: int, style: int) -> None:
        ctypes.set_last_error(0)
        previous = self.user32.SetWindowLongPtrW(hwnd, self.GWL_EXSTYLE, style)
        if not previous and ctypes.get_last_error():
            raise DesktopOverlayError(f"SetWindowLongPtrW failed with Windows error {ctypes.get_last_error()}.")

    def _surface(self, kind: str) -> _LayeredSurface | None:
        return next((surface for surface in self._surfaces if surface.kind == kind), None)

    def _draw_surface(self, hwnd: int, rect: tuple[int, int, int, int], pixels: bytes, kind: str) -> None:
        left, top, width, height = rect
        if len(pixels) != width * height * 4:
            raise DesktopOverlayError(f"Invalid {kind} pixel buffer size.")
        old = self._surface(kind)
        if old is not None and (old.width, old.height) == (width, height):
            old.left, old.top = left, top
            ctypes.memmove(old.bits, pixels, len(pixels))
            return
        memory_dc = self.gdi32.CreateCompatibleDC(0)
        if not memory_dc:
            raise DesktopOverlayError("CreateCompatibleDC failed for the desktop overlay.")
        info = _BITMAPINFO()
        info.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        info.bmiHeader.biWidth = width
        info.bmiHeader.biHeight = -height
        info.bmiHeader.biPlanes = 1
        info.bmiHeader.biBitCount = 32
        info.bmiHeader.biCompression = self.BI_RGB
        bits = ctypes.c_void_p()
        bitmap = self.gdi32.CreateDIBSection(memory_dc, ctypes.byref(info), self.DIB_RGB_COLORS, ctypes.byref(bits), 0, 0)
        if not bitmap or not bits.value:
            if bitmap:
                self.gdi32.DeleteObject(bitmap)
            self.gdi32.DeleteDC(memory_dc)
            raise DesktopOverlayError("CreateDIBSection failed for the desktop overlay.")
        previous = self.gdi32.SelectObject(memory_dc, bitmap)
        if not previous or previous == ctypes.c_void_p(-1).value:
            self.gdi32.DeleteObject(bitmap)
            self.gdi32.DeleteDC(memory_dc)
            raise DesktopOverlayError("SelectObject failed for the desktop overlay.")
        new = _LayeredSurface(int(hwnd), left, top, width, height, int(memory_dc), int(bitmap), int(previous), kind, int(bits.value))
        ctypes.memmove(new.bits, pixels, len(pixels))
        self._surfaces.append(new)
        if old is not None:
            self._release_surface(old)
            self._surfaces.remove(old)

    def _present_surface(self, surface: _LayeredSurface, opacity: int) -> None:
        destination = _POINT(surface.left, surface.top)
        size = _SIZE(surface.width, surface.height)
        source = _POINT(0, 0)
        blend = _BLENDFUNCTION(self.AC_SRC_OVER, 0, max(0, min(int(opacity), 255)), self.AC_SRC_ALPHA)
        if not self.user32.UpdateLayeredWindow(surface.hwnd, 0, ctypes.byref(destination), ctypes.byref(size), surface.memory_dc, ctypes.byref(source), 0, ctypes.byref(blend), self.ULW_ALPHA):
            raise DesktopOverlayError(f"UpdateLayeredWindow failed for {surface.kind} with Windows error {ctypes.get_last_error()}.")

    def _release_surface(self, surface: _LayeredSurface) -> None:
        self.gdi32.SelectObject(surface.memory_dc, surface.previous_bitmap)
        self.gdi32.DeleteObject(surface.bitmap)
        self.gdi32.DeleteDC(surface.memory_dc)

    def _sync_timer(self, milliseconds: int | None) -> None:
        interval = milliseconds or 0
        if interval == self._timer_interval:
            return
        if self._timer_id:
            self.user32.KillTimer(self._banner_hwnd, self._timer_id)
        self._timer_id = 0
        self._timer_interval = 0
        if interval:
            self._timer_id = int(self.user32.SetTimer(self._banner_hwnd, self.PULSE_TIMER_ID, interval, None) or 0)
            if self._timer_id:
                self._timer_interval = interval

    def _sync_hotkeys(self, *, stop: bool, confirm: bool) -> None:
        modifiers = self.MOD_CONTROL | self.MOD_SHIFT | self.MOD_NOREPEAT
        if not stop and self._hotkey_available:
            self.user32.UnregisterHotKey(self._banner_hwnd, self.HOTKEY_ID)
            self._hotkey_available = False
        elif stop and not self._hotkey_available:
            self._hotkey_available = bool(self.user32.RegisterHotKey(self._banner_hwnd, self.HOTKEY_ID, modifiers, self.VK_F12))
        if not confirm and self._confirm_hotkey_available:
            self.user32.UnregisterHotKey(self._banner_hwnd, self.CONFIRM_HOTKEY_ID)
            self._confirm_hotkey_available = False
        elif confirm and not self._confirm_hotkey_available:
            self._confirm_hotkey_available = bool(self.user32.RegisterHotKey(
                self._banner_hwnd, self.CONFIRM_HOTKEY_ID, modifiers, self.VK_RETURN,
            ))

    def _dismiss(self) -> None:
        self._sync_timer(None)
        if self._managed_timer_id:
            self.user32.KillTimer(self._banner_hwnd, self._managed_timer_id)
            self._managed_timer_id = 0
        self._sync_hotkeys(stop=False, confirm=False)
        self._unwatch_target()
        for hwnd in self._windows:
            self.user32.ShowWindow(hwnd, self.SW_HIDE)
        self._visible = False
        self._dismissed = True
        self._cancel_callback = None
        self._confirm_callback = None
        self._open_app_callback = None

    def _render_frame(self, *, pill_dirty: bool = False) -> bool:
        glow, opacity, next_frame = _activity_frame(
            self._state, time.monotonic() - self._state_since, self._motion_enabled, self._palette.theme == "dark",
        )
        if not opacity:
            self._dismiss()
            return False
        glow_opacity = round(glow / 0.22 * 255)
        if glow_opacity != self._last_glow_opacity:
            self._present_surface(self._surface("glow"), glow_opacity)
            self._last_glow_opacity = glow_opacity
        if pill_dirty or opacity < 1:
            self._present_surface(self._surface("pill"), round(opacity * 255))
        self._sync_timer(next_frame)
        return True

    def _display_geometry(self) -> DesktopOverlayGeometry:
        target = self._target_hwnd
        if not target or not self.user32.IsWindow(target):
            target = self.user32.GetForegroundWindow() or self.user32.GetDesktopWindow()
        monitor = self.user32.MonitorFromWindow(target, self.MONITOR_DEFAULTTONEAREST)
        info = _MONITORINFO()
        info.cbSize = ctypes.sizeof(info)
        if not monitor or not self.user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
            raise DesktopOverlayError(f"Could not locate the target display (Windows error {ctypes.get_last_error()}).")
        dpi_x, dpi_y = wintypes.UINT(), wintypes.UINT()
        result = self.shcore.GetDpiForMonitor(
            monitor, self.MDT_EFFECTIVE_DPI, ctypes.byref(dpi_x), ctypes.byref(dpi_y),
        )
        dpi = int(dpi_x.value) if result == 0 and dpi_x.value else self._dpi()
        if (self._banner_hwnd and self.user32.MonitorFromWindow(
                self._banner_hwnd, self.MONITOR_DEFAULTTONEAREST) == monitor):
            # A Per-Monitor V2 window reports the effective DPI even when its
            # host process uses a different default DPI-awareness context.
            dpi = int(self.user32.GetDpiForWindow(self._banner_hwnd) or dpi)
        return resolve_desktop_overlay_geometry(
            monitor_rect=info.rcMonitor.bounds(), work_rect=info.rcWork.bounds(), dpi=dpi, state=self._state,
        )

    def _unwatch_target(self) -> None:
        if self._target_hook:
            self.user32.UnhookWinEvent(self._target_hook)
            self._target_hook = 0
        self._watched_target = None

    def _watch_target(self) -> None:
        handle = self._target_hwnd
        thread = self.user32.GetWindowThreadProcessId(handle, None) if handle else 0
        target = handle if thread else 0
        if target == self._watched_target:
            return
        self._unwatch_target()
        # Out-of-context hooks deliver on this HWND thread. A bound target
        # subscribes only to its GUI thread and the callback filters by HWND.
        event = self.EVENT_OBJECT_LOCATIONCHANGE if target else self.EVENT_SYSTEM_FOREGROUND
        self._target_hook = int(self.user32.SetWinEventHook(event, event, None, self._win_event_callback, 0, thread, 0) or 0)
        self._watched_target = target
        if not self._target_hook:
            _LOG.warning("Could not watch the Computer Use target position (Windows error %s).", ctypes.get_last_error())

    def _on_window_event(self, hook, event, hwnd, object_id, child_id, _thread, _time) -> None:
        try:
            with self._lock:
                if not self._visible or hook != self._target_hook or object_id or child_id:
                    return
                if event == self.EVENT_OBJECT_LOCATIONCHANGE and int(hwnd or 0) != self._target_hwnd:
                    return
                if self._display_geometry() != self._geometry:
                    self._refresh()
        except (DesktopOverlayError, OSError) as exc:
            _LOG.warning("Could not update the Computer Use target position: %s", exc)

    def _render_activity(self, *, theme_change_only: bool = False) -> None:
        with self._lock:
            if self._dismissed:
                return
            appearance = self._read_changed_appearance()
            if appearance is not None:
                self._apply_appearance(appearance)
            elif theme_change_only:
                return
            geometry = self._display_geometry()
            accent = self._palette.accent
            if self._state == "waiting_for_user":
                accent = self._palette.warning
            elif self._state == "error":
                accent = self._palette.destructive
            glow_key = (geometry.glow, geometry.dpi, accent)
            if glow_key != self._glow_key:
                glow = render_overlay_glow(geometry, color=accent, peak_alpha=56)
                self._draw_surface(self._glow_hwnd, geometry.glow, premultiplied_bgra(glow), "glow")
                self._glow_key = glow_key
                self._last_glow_opacity = None
            pill = render_overlay_pill(
                geometry, self._palette, state=self._state, locale_name=self._locale,
                app_name=self._app_name, step_label=self._detail_override, steps=self._step_count,
                hovered=self._hovered, stopping=self._cancel_requested, approving=self._confirm_requested,
            )
            self._draw_surface(self._banner_hwnd, geometry.banner, premultiplied_bgra(pill), "pill")
            old_geometry = self._geometry
            self._geometry = geometry
            terminal = self._state in {"completed", "error"}
            if terminal:
                self._unwatch_target()
            else:
                self._watch_target()
            self._sync_hotkeys(stop=not terminal, confirm=self._state == "waiting_for_user" and self._confirm_callback is not None)
            if self._managed_theme_path is not None and not self._managed_timer_id:
                self._managed_timer_id = int(self.user32.SetTimer(self._banner_hwnd, self.MANAGED_THEME_TIMER_ID, 500, None) or 0)
            elif self._managed_theme_path is None and self._managed_timer_id:
                self.user32.KillTimer(self._banner_hwnd, self._managed_timer_id)
                self._managed_timer_id = 0
            if not self._render_frame(pill_dirty=True):
                return
            if not self._visible or geometry != old_geometry:
                for kind in ("glow", "pill"):
                    surface = self._surface(kind)
                    if not self.user32.SetWindowPos(
                        surface.hwnd, -1, surface.left, surface.top, surface.width, surface.height,
                        self.SWP_NOACTIVATE | self.SWP_SHOWWINDOW,
                    ):
                        raise DesktopOverlayError(f"SetWindowPos failed with Windows error {ctypes.get_last_error()}.")
                    self.user32.ShowWindow(surface.hwnd, self.SW_SHOWNOACTIVATE)
                self._visible = True

    def _run(self) -> None:
        instance = self.kernel32.GetModuleHandleW(None)
        self._thread_id = int(self.kernel32.GetCurrentThreadId())
        previous_dpi_context = None
        if hasattr(self.user32, "SetThreadDpiAwarenessContext"):
            previous_dpi_context = self.user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        window_class = _WNDCLASSW()
        window_class.lpfnWndProc = self._wnd_proc_callback
        window_class.hInstance = instance
        window_class.lpszClassName = self._class_name
        registered = False
        try:
            if not self.user32.RegisterClassW(ctypes.byref(window_class)):
                raise DesktopOverlayError(f"RegisterClassW failed with Windows error {ctypes.get_last_error()}.")
            registered = True
            self._locale = self._locale_name()
            self._motion_enabled = self._client_animations_enabled()
            geometry = self._display_geometry()
            self._glow_hwnd = self._create_window(instance, title="VRCForge Desktop Glow", rect=geometry.glow, click_through=True)
            self._banner_hwnd = self._create_window(instance, title="VRCForge Desktop Activity", rect=geometry.banner, click_through=False)
            self._render_activity()
            self._ready.set()
            message = wintypes.MSG()
            while True:
                result = int(self.user32.GetMessageW(ctypes.byref(message), 0, 0, 0))
                if result == -1:
                    raise DesktopOverlayError(f"GetMessageW failed with Windows error {ctypes.get_last_error()}.")
                if result == 0:
                    break
                self.user32.TranslateMessage(ctypes.byref(message))
                self.user32.DispatchMessageW(ctypes.byref(message))
        except Exception as exc:  # noqa: BLE001 - startup errors are handed back to the worker.
            with self._lock:
                self._error = str(exc)
            _LOG.warning("Desktop activity overlay closed: %s", exc)
            self._ready.set()
        finally:
            self._unwatch_target()
            if self._timer_id and self._banner_hwnd:
                self.user32.KillTimer(self._banner_hwnd, self._timer_id)
            if self._managed_timer_id and self._banner_hwnd:
                self.user32.KillTimer(self._banner_hwnd, self._managed_timer_id)
            if self._hotkey_available and self._banner_hwnd:
                self.user32.UnregisterHotKey(self._banner_hwnd, self.HOTKEY_ID)
            if self._confirm_hotkey_available and self._banner_hwnd:
                self.user32.UnregisterHotKey(self._banner_hwnd, self.CONFIRM_HOTKEY_ID)
            for hwnd in reversed(self._windows):
                self.user32.DestroyWindow(hwnd)
                _activity_window_handles.discard(hwnd)
            for surface in self._surfaces:
                self._release_surface(surface)
            self._surfaces = []
            self._windows = []
            self._capture_affinity = {}
            self._banner_hwnd = 0
            self._glow_hwnd = 0
            self._visible = False
            self._glow_key = None
            self._last_glow_opacity = None
            self._tracking_mouse = False
            self._timer_interval = 0
            self._geometry = None
            self._timer_id = 0
            self._managed_timer_id = 0
            self._hotkey_available = False
            self._confirm_hotkey_available = False
            if registered:
                self.user32.UnregisterClassW(self._class_name, instance)
            if previous_dpi_context and hasattr(self.user32, "SetThreadDpiAwarenessContext"):
                self.user32.SetThreadDpiAwarenessContext(previous_dpi_context)
            with self._lock:
                self._thread_id = 0
                self._cancel_callback = None
                self._open_app_callback = None
                self._confirm_callback = None
