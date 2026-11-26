from __future__ import annotations

import ctypes
import sys
import threading
import time
import unittest
from ctypes import wintypes

from pathlib import Path


def test_native_overlay_uses_one_layered_bitmap_per_window() -> None:
    source = Path(__file__).resolve().parents[1].joinpath("desktop_overlay.py").read_text(encoding="utf-8")
    assert "UpdateLayeredWindow" in source
    assert "CreateRoundRectRgn" not in source
    assert "SetWindowRgn" not in source


@unittest.skipUnless(sys.platform == "win32", "Native overlay requires Win32")
class WindowsDesktopOverlayTests(unittest.TestCase):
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
