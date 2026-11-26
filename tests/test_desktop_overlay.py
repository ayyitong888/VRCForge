from __future__ import annotations

import ctypes
import sys
import threading
import time
import unittest
from ctypes import wintypes

from pathlib import Path
from unittest.mock import patch

import pytest

from desktop_overlay import _activity_frame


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
