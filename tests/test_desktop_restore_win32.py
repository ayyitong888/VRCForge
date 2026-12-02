from __future__ import annotations

import os
import subprocess
import sys
import time

import pytest

from desktop_executor import DesktopExecutorError, WindowsDesktopController


@pytest.mark.skipif(sys.platform != "win32" or os.getenv("VRCFORGE_RUN_REAL_DESKTOP_TESTS") != "1",
                    reason="requires an opted-in interactive Windows desktop")
@pytest.mark.parametrize("operation", ["screenshot", "window_state"])
def test_scoped_unity_observation_restores_the_minimized_win32_target(tmp_path, operation):
    title = f"VRCForge minimized-window test {os.getpid()}"
    script = """
import tkinter as tk
import sys
from pathlib import Path
root = tk.Tk()
root.title(sys.argv[1])
root.geometry('310x190+100+100')
tk.Label(root, text='Isolated minimized-window test', fg='white', bg='navy').pack(fill='both', expand=True)
root.update()
root.iconify()
root.update()
Path(sys.argv[2]).touch()
root.mainloop()
"""
    ready = tmp_path / "ready"
    process = subprocess.Popen([sys.executable, "-c", script, title, str(ready)],
                               creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        deadline = time.monotonic() + 10
        while not ready.exists():
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        controller = WindowsDesktopController(tmp_path / "captures")
        [window] = [w for w in controller._enumerate_windows(include_untitled=True)
                    if w["processId"] == process.pid and w["title"] == title]
        controller._is_unity_window = lambda window: window["processId"] == process.pid
        assert window["minimized"]
        hwnd = window["windowHandle"]
        helper_available = controller.capture.available_helper() is not None
        params = {"operation": operation, "windowHandle": hwnd, "allowLegacyCapture": not helper_available}
        with pytest.raises(DesktopExecutorError, match="minimized"):
            controller.execute({"params": params}, lambda: False)
        assert controller.user32.IsIconic(hwnd)

        with pytest.raises(DesktopExecutorError, match="blocked while user confirmation is pending") as blocked:
            controller.execute({"params": params, "requiredUnityProcessId": process.pid,
                                "_captureGuard": lambda: None}, lambda: False)
        assert blocked.value.mutation_started is False
        assert controller.user32.IsIconic(hwnd)

        result = controller.execute({"params": params, "requiredUnityProcessId": process.pid}, lambda: False)

        assert not controller.user32.IsIconic(hwnd)
        screenshot = result["screenshot"] if operation == "window_state" else result
        if operation == "window_state":
            assert result["window"]["minimized"] is False
        assert screenshot["windowRestored"] is True
        if helper_available:
            assert screenshot["captureBackend"] == "windows_graphics_capture"
        assert screenshot["width"] > 100 and screenshot["height"] > 100
        assert any((tmp_path / "captures").iterdir())
    finally:
        process.terminate()
        process.wait(timeout=5)
