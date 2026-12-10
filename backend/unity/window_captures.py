"""Capture newly visible native windows of the exact connected Unity editor."""

from pathlib import Path
from tempfile import TemporaryDirectory
from collections.abc import Callable
from typing import Any

from backend.common.media import MAX_IMAGE_SOURCE_BYTES, MAX_PREVIEW_EDGE, make_image_content, read_image_source
from desktop_executor import DesktopExecutorError, WindowsDesktopController
from unity_editor_extension_tools import _enumerate_unity_process_window_rects
from unity_mcp_core_auth import UnityMcpCoreError


def window_snapshot(process_id: int) -> dict[int, dict[str, Any]]:
    return {window["windowHandle"]: window for window in _enumerate_unity_process_window_rects(process_id)}


def capture_new_windows(process_id: int, before: dict[int, dict[str, Any]]) -> dict[str, Any] | None:
    visible = window_snapshot(process_id)
    opened = [window for handle, window in visible.items() if handle not in before]
    if not opened:
        return None

    with TemporaryDirectory(prefix="vrcforge-unity-popup-") as staging:
        capture = WindowsDesktopController(Path(staging))
        for window in opened[:4]:
            handle = window["windowHandle"]
            if handle not in window_snapshot(process_id):
                window["captureStatus"] = "closed_before_capture"
                continue
            try:
                frame = capture.execute({"params": {"operation": "screenshot", "windowHandle": handle, "processId": process_id}}, lambda: False)
                source = read_image_source(Path(frame["artifactPath"]), MAX_IMAGE_SOURCE_BYTES)
                image, _, width, height = make_image_content(source, MAX_PREVIEW_EDGE)
            except (DesktopExecutorError, OSError, ValueError):
                window["captureStatus"] = "unavailable"
                continue
            window.update(captureStatus="captured", imageWidth=width, imageHeight=height, image=image,
                          captureBackend=frame.get("captureBackend"), frameWarning=frame.get("frameWarning"))
    for window in opened[4:]:
        window["captureStatus"] = "image_limit"
    return {"processId": process_id, "windows": opened}


def observe_invocation_windows(process_id: int | None, invoke: Callable[[], Any], *, tool_result=True) -> Any:
    if process_id is None:
        return invoke()
    try:
        before = window_snapshot(process_id)
    except OSError:
        before = None
    try:
        result = invoke()
    except UnityMcpCoreError as error:
        existing = getattr(error, "details", None)
        details = dict(existing) if isinstance(existing, dict) else {}
        _attach_window_change(details, process_id, before)
        if details:
            error.details = details
        raise

    if not isinstance(result, dict):
        error = UnityMcpCoreError("Unity MCP Core returned an invalid result.")
        error.details = {}
        _attach_window_change(error.details, process_id, before)
        raise error
    payload = result.get("structuredContent") if tool_result else result.get("result")
    if isinstance(payload, dict) and tool_result and isinstance(payload.get("data"), dict):
        payload = payload["data"]
    _attach_window_change(payload if isinstance(payload, dict) else result, process_id, before)
    return result


def _attach_window_change(payload: dict[str, Any], process_id: int, before: dict[int, dict[str, Any]] | None) -> None:
    try:
        changes = {"available": False} if before is None else capture_new_windows(process_id, before)
    except OSError:
        changes = {"available": False}
    if changes is None:
        return
    content = list(payload["content"]) if isinstance(payload.get("content"), list) else []
    for window in changes.get("windows", ()):
        if image := window.pop("image", None):
            content.append({**image, "windowCapture": {
                key: window[key] for key in ("windowHandle", "title", "className")
            }})
    payload["newUnityWindows"] = changes
    if content:
        payload["content"] = content
