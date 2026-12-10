from types import SimpleNamespace

from PIL import Image
import pytest

from backend.unity import window_captures
from native_tool_images import collect_tool_images
from unity_mcp_core_auth import UnityMcpCoreError


def test_only_new_unity_windows_are_captured_and_sent_with_receipt(monkeypatch):
    existing = {"windowHandle": 1, "title": "Editor", "className": "UnityWndClass"}
    popup = {"windowHandle": 2, "title": "Plugin setup", "className": "UnityContainerWndClass"}
    departed = {"windowHandle": 3, "title": "Closed dialog", "className": "#32770"}
    snapshots = iter([[existing], [existing, popup, departed], [existing, popup], [existing, popup]])
    captures = []

    def enumerate_windows(pid):
        assert pid == 77
        return [dict(window) for window in next(snapshots)]

    def controller(staging):
        def execute(action, cancel_check):
            params = action["params"]
            assert params["operation"] == "screenshot" and params["processId"] == 77
            captures.append(params["windowHandle"])
            path = staging / "popup.png"
            Image.new("RGB", (48, 32), "green").save(path)
            return {"artifactPath": str(path), "captureBackend": "test", "frameWarning": ""}
        return SimpleNamespace(execute=execute)

    monkeypatch.setattr(window_captures, "_enumerate_unity_process_window_rects", enumerate_windows)
    monkeypatch.setattr(window_captures, "WindowsDesktopController", controller)
    result = window_captures.observe_invocation_windows(77, lambda: {"ok": False, "status": "failed"})

    assert captures == [2]
    assert result["newUnityWindows"]["windows"] == [
        dict(popup, captureStatus="captured", imageWidth=48, imageHeight=32, captureBackend="test", frameWarning=""),
        dict(departed, captureStatus="closed_before_capture"),
    ]
    parts = collect_tool_images([{"tool": "unity_menu", "result": result, "toolCallId": "g-menu"}], None, "G")
    assert '"windowTitle":"Plugin setup"' in parts[0]["text"]
    assert '"toolCallId":"g-menu"' in parts[0]["text"]
    assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_nonobject_core_receipt_preserves_an_open_window_observation(monkeypatch):
    observation = {"windows": [{"windowHandle": 42, "captureStatus": "unavailable"}]}
    monkeypatch.setattr(window_captures, "window_snapshot", lambda process_id: {})
    monkeypatch.setattr(window_captures, "capture_new_windows", lambda *args: observation)
    with pytest.raises(UnityMcpCoreError, match="invalid result") as exc:
        window_captures.observe_invocation_windows(77, lambda: "unexpected reply")
    assert exc.value.details["newUnityWindows"] == observation
