from __future__ import annotations

import ctypes
import json
import sys
import threading
import time
import unittest
from ctypes import wintypes
from types import SimpleNamespace

from pathlib import Path
from unittest.mock import patch

import pytest

from desktop_overlay import _activity_frame
from desktop_overlay_visuals import load_managed_theme_appearance


def test_native_overlay_uses_one_layered_bitmap_per_window() -> None:
    source = Path(__file__).resolve().parents[1].joinpath("desktop_overlay.py").read_text(encoding="utf-8")
    assert "UpdateLayeredWindow" in source
    assert "CreateRoundRectRgn" not in source
    assert "SetWindowRgn" not in source


def test_overlay_frames_cover_all_states_and_respect_reduced_motion() -> None:
    assert _activity_frame("starting", 0.11, True, True) == (0.06, 1, 32)
    assert _activity_frame("starting", 0.22, True, False) == (0.12, 1, None)
    assert _activity_frame("running", 0, True, True) == (0.14, 1, 100)
    assert _activity_frame("running", 1.8, True, True)[0] == pytest.approx(0.22)
    assert _activity_frame("running", 1.8, True, False)[0] == pytest.approx(0.16)
    assert _activity_frame("running", 50, False, True) == (0.16, 1, None)
    assert _activity_frame("waiting_for_user", 50, True, True) == (0.2, 1, None)
    assert _activity_frame("completed", 0.3, True, False)[:2] == (0, 1)
    assert _activity_frame("completed", 1.4, False, False) == (0, 0, None)
    assert _activity_frame("error", 0, True, False) == (0.18, 1, 32)
    assert _activity_frame("error", 0.4, True, False)[:2] == (0, 1)
    assert _activity_frame("error", 3.7, True, False) == (0, 0, None)


def test_managed_appearance_does_not_read_the_implicit_windows_profile(tmp_path, monkeypatch):
    profile = tmp_path / "VRCForge"
    theme = profile / "theme"
    theme.mkdir(parents=True)
    appearance = {"theme": "dark", "palette": "sakura"}
    (theme / "active-appearance.json").write_text(json.dumps(appearance), encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv("VRCFORGE_USER_DATA_DIR", raising=False)
    assert load_managed_theme_appearance() == {}
    assert load_managed_theme_appearance(profile) == appearance
    monkeypatch.setenv("VRCFORGE_USER_DATA_DIR", str(profile))
    assert load_managed_theme_appearance() == appearance


@pytest.mark.skipif(sys.platform != "win32", reason="Native overlay requires Win32")
def test_visible_static_overlay_updates_theme_and_keeps_explicitly_locked_appearance(tmp_path, monkeypatch):
    from desktop_overlay import WindowsDesktopActivityOverlay

    theme = tmp_path / "theme"
    theme.mkdir()
    snapshot = theme / "active-appearance.json"
    monkeypatch.setenv("VRCFORGE_USER_DATA_DIR", str(tmp_path))

    def save(**appearance):
        pending = theme / "appearance.tmp"
        pending.write_text(json.dumps(appearance), encoding="utf-8")
        pending.replace(snapshot)

    def settled(predicate):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.02)
        assert predicate()

    save(theme="light", palette="ocean", accent="#147c93", card="#f3fbfb")
    overlay = WindowsDesktopActivityOverlay()
    monkeypatch.setattr(overlay, "_client_animations_enabled", lambda: False)
    try:
        overlay.show(lambda: None, appearance={"accent": "#aabbcc"})
        assert overlay.diagnostics()["accent"] == "#aabbcc"
        overlay.update(state="running")
        settled(lambda: overlay._timer_id == 0 and overlay._managed_timer_id != 0)
        windows = tuple(overlay._windows)
        save(theme="dark", palette="custom", accent="#14b8a6", card="#32221b", primaryForeground="#141414")
        settled(lambda: overlay.diagnostics()["accent"] == "#14b8a6")
        assert overlay.diagnostics()["theme"] == "dark"
        assert overlay.diagnostics()["visible"]
        assert overlay._palette.surface == (50, 34, 27)
        assert overlay._palette.primary_foreground == (20, 20, 20)
        assert tuple(overlay._windows) == windows
        assert overlay._timer_id == 0

        overlay.show(lambda: None, appearance={"theme": "light", "accent": "#be2775"}, lock_appearance=True)
        save(theme="dark", palette="sunset", accent="#ffa74c")
        overlay.update(state="waiting_for_user")
        assert overlay._managed_timer_id == 0
        assert overlay.diagnostics()["accent"] == "#be2775"
    finally:
        overlay.hide()
    assert overlay._managed_timer_id == 0


@pytest.mark.skipif(sys.platform != "win32", reason="Window enumeration uses the Win32 callback ABI")
def test_error_buttons_restore_only_the_visible_owning_window(monkeypatch) -> None:
    from desktop_overlay import WindowsDesktopActivityOverlay
    from desktop_overlay_visuals import resolve_desktop_overlay_geometry

    overlay = WindowsDesktopActivityOverlay.__new__(WindowsDesktopActivityOverlay)
    overlay._lock = threading.RLock()
    overlay._dismissed = False
    overlay._confirm_callback = None
    overlay._open_app_callback = None
    overlay._state = "error"
    overlay._geometry = resolve_desktop_overlay_geometry(monitor_rect=(0, 0, 900, 500), state="error")
    calls = []
    monkeypatch.setenv("VRCFORGE_TAURI_PID", "42")
    monkeypatch.setattr("desktop_overlay.is_activity_window", lambda hwnd: hwnd == 11)

    def enumerate_windows(callback, param):
        for hwnd in range(10, 16):
            if not callback(hwnd, param):
                break

    def get_pid(hwnd, output):
        ctypes.cast(output, ctypes.POINTER(wintypes.DWORD))[0] = 99 if hwnd == 10 else 42

    overlay.user32 = SimpleNamespace(
        EnumWindows=enumerate_windows,
        IsWindowVisible=lambda hwnd: hwnd != 12,
        GetWindow=lambda hwnd, _: 1 if hwnd == 13 else 0,
        GetWindowLongPtrW=lambda hwnd, _: overlay.WS_EX_TOOLWINDOW if hwnd == 14 else 0,
        GetWindowThreadProcessId=get_pid,
        IsIconic=lambda hwnd: True,
        ShowWindow=lambda hwnd, mode: calls.append(("restore", hwnd, mode)),
        SetForegroundWindow=lambda hwnd: calls.append(("focus", hwnd)) or True,
    )
    overlay._dismiss = lambda: calls.append(("dismiss",))
    x, y, w, h = overlay._geometry.approve
    assert overlay._button_at(x, y) == "open_app"
    assert overlay._button_at(x + w, y + h - 1) is None
    x, y, _, _ = overlay._geometry.stop
    assert overlay._button_at(x, y) == "close"
    overlay._state = "running"
    overlay._request_open_app()
    assert calls == []
    overlay._state = "error"
    overlay._request_open_app()
    overlay._request_open_app()
    assert calls == [("restore", 15, overlay.SW_RESTORE), ("focus", 15), ("dismiss",)]

    calls.clear()
    overlay._dismissed = False
    overlay._open_app_callback = lambda: calls.append(("callback",))
    overlay._request_open_app()
    assert calls == [("callback",), ("dismiss",)]


@pytest.mark.parametrize("secondary", [
    ((1920, -240, 5760, 1920), (1920, -180, 5760, 1920), 144),
    ((-3840, -320, 0, 1840), (-3840, -240, 0, 1840), 144),
    ((-3840, 0, 0, 2160), (-3780, 0, 0, 2160), 192),
])
def test_overlay_follows_the_target_monitor_and_work_area(secondary):
    from desktop_overlay import WindowsDesktopActivityOverlay, _MONITORINFO, _RECT

    primary = ((0, 0, 1920, 1080), (0, 0, 1920, 1040), 96)
    monitors = {1: primary, 2: secondary}
    selected = {21: 1, 28: 1}
    calls = []

    def get_monitor_info(monitor, raw_info):
        info = ctypes.cast(raw_info, ctypes.POINTER(_MONITORINFO))[0]
        screen, work, _ = monitors[monitor]
        info.rcMonitor = _RECT(*screen)
        info.rcWork = _RECT(*work)
        return True

    def monitor_from_window(hwnd, flags):
        assert flags == 2
        return selected[hwnd]

    def get_monitor_dpi(monitor, mode, x, y):
        assert mode == 0
        ctypes.cast(x, ctypes.POINTER(wintypes.UINT))[0] = monitors[monitor][2]
        ctypes.cast(y, ctypes.POINTER(wintypes.UINT))[0] = monitors[monitor][2]
        return 0

    overlay = WindowsDesktopActivityOverlay.__new__(WindowsDesktopActivityOverlay)
    overlay.user32 = SimpleNamespace(
        MonitorFromWindow=monitor_from_window, GetMonitorInfoW=get_monitor_info,
        GetForegroundWindow=lambda: 21, IsWindow=lambda hwnd: hwnd in selected,
    )
    overlay.shcore = SimpleNamespace(GetDpiForMonitor=get_monitor_dpi)
    overlay._state = "waiting_for_user"
    overlay._banner_hwnd = 0
    overlay._target_hwnd = 0
    primary_geometry = overlay._display_geometry()
    assert primary_geometry.glow == (0, 0, 1920, 1080)
    assert primary_geometry.dpi == 96

    overlay._target_hwnd = 28
    overlay._target_hook = 7
    overlay._visible = True
    overlay._lock = threading.RLock()
    overlay._geometry = primary_geometry
    overlay._refresh = lambda: calls.append("refresh")
    overlay._on_window_event(7, overlay.EVENT_OBJECT_LOCATIONCHANGE, 28, 0, 0, 1, 0)
    assert not calls
    selected[28] = 2
    overlay._on_window_event(7, overlay.EVENT_OBJECT_LOCATIONCHANGE, 21, 0, 0, 1, 0)
    assert not calls
    overlay._on_window_event(7, overlay.EVENT_OBJECT_LOCATIONCHANGE, 28, 0, 0, 1, 0)
    assert calls == ["refresh"]
    geometry = overlay._display_geometry()
    (left, top, right, bottom), (work_left, work_top, work_right, work_bottom), dpi = secondary
    assert geometry.glow == (left, top, right - left, bottom - top)
    assert geometry.dpi == dpi
    assert geometry.scale == dpi / 96
    x, y, width, height = geometry.banner
    assert work_left <= x < x + width <= work_right
    assert work_top <= y < y + height <= work_bottom
    x_card, y_card, w_card, h_card = geometry.card
    assert x + x_card + w_card // 2 == (work_left + work_right) // 2
    assert y + y_card == work_top + round(12 * dpi / 96)
    assert h_card == round(64 * dpi / 96)


@unittest.skipUnless(sys.platform == "win32", "Native overlay requires Win32")
class WindowsDesktopOverlayTests(unittest.TestCase):
    def test_both_windows_fail_closed_before_either_is_shown(self) -> None:
        from desktop_overlay import DesktopOverlayError, WindowsDesktopActivityOverlay, is_activity_window

        overlay = WindowsDesktopActivityOverlay()
        affinity = overlay.user32.GetWindowDisplayAffinity
        handles = []

        def lose_affinity_on_second_layer(hwnd, result):
            handles.append(hwnd)
            if len(handles) == 4:
                ctypes.cast(result, ctypes.POINTER(wintypes.DWORD))[0] = 1
                return True
            return affinity(hwnd, result)

        with (
            patch.object(overlay.user32, "GetWindowDisplayAffinity", side_effect=lose_affinity_on_second_layer),
            patch.object(overlay.user32, "ShowWindow", wraps=overlay.user32.ShowWindow) as show,
            self.assertRaisesRegex(DesktopOverlayError, "read back 0x1"),
        ):
            overlay.show(lambda: None)
        self.assertEqual(len(set(handles)), 2)
        show.assert_not_called()
        self.assertFalse(overlay.diagnostics()["visible"])
        self.assertEqual(overlay.diagnostics()["windowCount"], 0)
        self.assertFalse(any(is_activity_window(hwnd) for hwnd in handles))

    def test_actual_window_styles_affinity_and_no_activation(self) -> None:
        from desktop_overlay import WindowsDesktopActivityOverlay, is_activity_window

        overlay = WindowsDesktopActivityOverlay()
        stopped = threading.Event()
        try:
            overlay.show(stopped.set)
            user32 = overlay.user32
            user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
            user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
            user32.GetForegroundWindow.restype = wintypes.HWND
            user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.SendMessageW.restype = ctypes.c_ssize_t
            before = user32.GetForegroundWindow()
            for hwnd in overlay._windows:
                self.assertTrue(is_activity_window(hwnd))
                style = user32.GetWindowLongPtrW(hwnd, overlay.GWL_EXSTYLE)
                mask = overlay.WS_EX_NOACTIVATE | overlay.WS_EX_LAYERED | overlay.WS_EX_TOPMOST | overlay.WS_EX_TOOLWINDOW
                self.assertEqual(style & mask, mask)
                self.assertEqual(bool(style & overlay.WS_EX_TRANSPARENT), hwnd == overlay._glow_hwnd)
                value = wintypes.DWORD()
                self.assertTrue(user32.GetWindowDisplayAffinity(hwnd, ctypes.byref(value)))
                self.assertEqual(value.value, 0x11)
                self.assertEqual(user32.SendMessageW(hwnd, overlay.WM_MOUSEACTIVATE, 0, 0), overlay.MA_NOACTIVATE)
            x, y, w, h = overlay._geometry.stop
            awareness = user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
            try:
                user32.SendMessageW(overlay._banner_hwnd, overlay.WM_LBUTTONUP, 0, ((y + h // 2) << 16) | (x + w // 2))
            finally:
                user32.SetThreadDpiAwarenessContext(awareness)
            self.assertTrue(stopped.wait(1))
            self.assertEqual(user32.GetForegroundWindow(), before)
        finally:
            overlay.hide()

    def test_pill_hit_testing_routes_buttons_and_hotkey_only(self) -> None:
        from desktop_overlay import WindowsDesktopActivityOverlay, _RECT

        overlay = WindowsDesktopActivityOverlay()
        stopped = threading.Event()
        confirmed = threading.Event()
        try:
            overlay.show(stopped.set, confirm_callback=confirmed.set)
            hwnd = overlay._banner_hwnd
            geometry = overlay._geometry
            self.assertTrue(overlay.diagnostics()["hotkeyAvailable"])
            user32 = overlay.user32
            user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.SendMessageW.restype = ctypes.c_ssize_t

            def packed(x: int, y: int) -> int:
                return ((y & 0xffff) << 16) | (x & 0xffff)

            awareness = user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
            try:
                rect = _RECT()
                self.assertTrue(user32.GetWindowRect(hwnd, ctypes.byref(rect)))

                def hit(x: int, y: int, window: int = hwnd) -> int:
                    return user32.SendMessageW(window, overlay.WM_NCHITTEST, 0, packed(rect.left + x, rect.top + y))

                x, y, w, h = geometry.stop
                self.assertEqual(hit(x + w // 2, y + h // 2), overlay.HTCLIENT)
                self.assertEqual(overlay._hovered, "stop")
                for px, py in ((x - 1, y), (x + w, y), (24, geometry.banner[3] // 2), (0, 0)):
                    self.assertEqual(hit(px, py), overlay.HTTRANSPARENT)
                self.assertIsNone(overlay._hovered)
                self.assertEqual(hit(x, y, overlay._glow_hwnd), overlay.HTTRANSPARENT)
                x, y, w, h = geometry.approve
                self.assertEqual(hit(x + w // 2, y + h // 2), overlay.HTCLIENT)
                user32.SendMessageW(hwnd, overlay.WM_LBUTTONUP, 0, packed(x + w // 2, y + h // 2))
                self.assertTrue(confirmed.wait(1))
                user32.SendMessageW(hwnd, overlay.WM_HOTKEY, overlay.HOTKEY_ID, 0)
                self.assertTrue(stopped.wait(1))
            finally:
                user32.SetThreadDpiAwarenessContext(awareness)
        finally:
            overlay.hide()

    def test_state_updates_reuse_both_windows_and_reduce_motion_has_no_frame_timer(self) -> None:
        from desktop_overlay import WindowsDesktopActivityOverlay

        overlay = WindowsDesktopActivityOverlay()
        hotkey = lambda: None
        try:
            with patch.object(overlay, "_client_animations_enabled", return_value=False):
                overlay.show(hotkey, theme="dark")
            windows = tuple(overlay._windows)
            self.assertEqual(len(windows), 2)
            overlay.update(state="running", app_name="Fixture", step_label="Open document")
            overlay.update(state="waiting_for_user", confirm_callback=hotkey)
            deadline = time.monotonic() + 3
            while overlay._geometry.approve is None and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertIsNotNone(overlay._geometry.approve)
            self.assertEqual(tuple(overlay._windows), windows)
            self.assertEqual(overlay._timer_id, 0)
            overlay.update(state="completed", steps=3)
            overlay.show(hotkey, theme="dark")
            self.assertEqual(overlay.diagnostics()["state"], "starting")
            self.assertTrue(overlay.diagnostics()["visible"])
            self.assertEqual(tuple(overlay._windows), windows)
        finally:
            overlay.hide()

    def test_native_overlay_is_capture_excluded_and_stop_only(self) -> None:
        from desktop_overlay import WindowsDesktopActivityOverlay

        cancelled = threading.Event()
        callback_count = 0

        def cancel() -> None:
            nonlocal callback_count
            callback_count += 1
            cancelled.set()

        overlay = WindowsDesktopActivityOverlay()
        try:
            overlay.show(cancel, theme="light")
            diagnostics = overlay.diagnostics()
            self.assertEqual(diagnostics["renderer"], "win32-layered-pillow")
            self.assertTrue(diagnostics["visible"])
            self.assertTrue(diagnostics["captureExcluded"])
            self.assertEqual(diagnostics["windowCount"], 2)
            self.assertEqual(diagnostics["glowWindowCount"], 1)
            self.assertEqual(diagnostics["fontFamily"], "Segoe UI")
            self.assertEqual(diagnostics["accentSource"], "theme")
            self.assertEqual(diagnostics["accent"], "#2563eb")

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
            user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
            user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.SendMessageW.restype = ctypes.c_ssize_t
            banner = overlay._banner_hwnd  # noqa: SLF001 - native smoke verifies the real hit target.
            stop_left, stop_top, stop_width, stop_height = overlay._geometry.stop  # noqa: SLF001
            previous_dpi_context = user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
            try:
                outside = (2 << 16) | 2
                user32.SendMessageW(banner, overlay.WM_LBUTTONUP, 0, outside)
                time.sleep(0.05)
                self.assertFalse(cancelled.is_set())

                stop_x = stop_left + stop_width // 2
                stop_y = stop_top + stop_height // 2
                inside = ((stop_y & 0xFFFF) << 16) | (stop_x & 0xFFFF)
                user32.SendMessageW(banner, overlay.WM_LBUTTONUP, 0, inside)
                self.assertTrue(cancelled.wait(1.0))
                user32.SendMessageW(banner, overlay.WM_LBUTTONUP, 0, inside)
                time.sleep(0.05)
            finally:
                if previous_dpi_context:
                    user32.SetThreadDpiAwarenessContext(previous_dpi_context)
            self.assertEqual(callback_count, 1)
            self.assertTrue(overlay.diagnostics()["stopping"])
        finally:
            overlay.hide()

        self.assertFalse(overlay.diagnostics()["visible"])
        self.assertEqual(overlay.diagnostics()["windowCount"], 0)


if __name__ == "__main__":
    unittest.main()
