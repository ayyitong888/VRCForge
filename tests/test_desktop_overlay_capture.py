from __future__ import annotations

import ctypes
from io import BytesIO
import os
import sys
import time
from ctypes import wintypes

import pytest
from PIL import Image

from desktop_executor import WindowsDesktopController
from desktop_overlay import WindowsDesktopActivityOverlay, _POINT, _WNDCLASSW, _WNDPROC


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Win32 capture")
def test_win32_capture_leaves_the_fixture_pixels_unchanged_under_both_windows(tmp_path):
    overlay = WindowsDesktopActivityOverlay()
    user32 = overlay.user32
    user32.WindowFromPoint.argtypes = [_POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    user32.UpdateWindow.argtypes = [wintypes.HWND]
    user32.UpdateWindow.restype = wintypes.BOOL
    user32.GetSysColorBrush.argtypes = [ctypes.c_int]
    user32.GetSysColorBrush.restype = wintypes.HBRUSH
    user32.GetSysColor.argtypes = [ctypes.c_int]
    user32.GetSysColor.restype = wintypes.DWORD
    previous_dpi = user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
    instance = overlay.kernel32.GetModuleHandleW(None)
    name = f"VRCForgeOverlayCaptureFixture_{os.getpid()}"
    callback = _WNDPROC(user32.DefWindowProcW)
    window_class = _WNDCLASSW()
    window_class.hInstance = instance
    window_class.lpfnWndProc = callback
    window_class.lpszClassName = name
    window_class.hbrBackground = user32.GetSysColorBrush(13)  # COLOR_HIGHLIGHT
    hwnd = 0
    registered = False
    try:
        assert user32.RegisterClassW(ctypes.byref(window_class))
        registered = True
        geometry = overlay._display_geometry()
        x = geometry.banner[0] + geometry.banner[2] // 2
        top = geometry.glow[1]
        card_y = geometry.banner[1] + geometry.card[1] + 7
        height = card_y - top + 20
        hwnd = user32.CreateWindowExW(
            overlay.WS_EX_TOOLWINDOW | overlay.WS_EX_NOACTIVATE, name, "Overlay capture fixture",
            overlay.WS_POPUP, x - 50, top, 100, height, 0, 0, instance, None,
        )
        assert hwnd
        assert user32.SetWindowPos(
            hwnd, -1, x - 50, top, 100, height, overlay.SWP_NOACTIVATE | overlay.SWP_SHOWWINDOW,
        )
        user32.UpdateWindow(hwnd)
        boxes = [(x - 2, top + 2, 4, 2), (x - 2, card_y, 4, 2)]
        for left, y, width, sample_height in boxes:
            if any(user32.WindowFromPoint(_POINT(px, py)) != hwnd
                   for px in (left, left + width - 1) for py in (y, y + sample_height - 1)):
                pytest.skip("The interactive desktop did not expose the painted capture fixture.")
        controller = WindowsDesktopController(tmp_path)
        color = user32.GetSysColor(13)
        rgb = bytes((color & 255, (color >> 8) & 255, (color >> 16) & 255))
        expected = [rgb * (width * sample_height) for _, _, width, sample_height in boxes]

        def screen_pixels():
            images = []
            for box in boxes:
                with Image.open(BytesIO(controller._capture_bitmap(*box))) as image:
                    images.append(image.convert("RGB").tobytes())
            return images

        deadline = time.monotonic() + 1
        while screen_pixels() != expected:
            if time.monotonic() >= deadline:
                pytest.skip("The desktop compositor did not present the fixture pixels.")
            time.sleep(0.02)
        before_window = controller._capture_bitmap(x - 50, top, 100, height, hwnd=hwnd)
        with Image.open(BytesIO(before_window)) as image:
            assert bytes(image.convert("RGB").getpixel((50, 2))) == rgb
        overlay.show(lambda: None, confirm_callback=lambda: None)
        assert overlay.diagnostics()["captureExcluded"]
        assert screen_pixels() == expected
        assert controller._capture_bitmap(x - 50, top, 100, height, hwnd=hwnd) == before_window
    finally:
        overlay.hide()
        if hwnd:
            user32.DestroyWindow(hwnd)
        if registered:
            user32.UnregisterClassW(name, instance)
        user32.SetThreadDpiAwarenessContext(previous_dpi)
