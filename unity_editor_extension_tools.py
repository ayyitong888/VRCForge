"""Requests for Unity's discovered editor extension points, without plugin adapters."""
from __future__ import annotations

import ctypes
from copy import deepcopy
from ctypes import wintypes
import os
from pathlib import Path
from typing import Any, Callable

from desktop_capture import desktop_vision_size
from unity_shared_input_schemas import _PROJECT_PATH_PROPERTY


class _WinRect(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class _WinPoint(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


_DWMWA_EXTENDED_FRAME_BOUNDS = 9


def editor_menu_request(arguments: dict[str, Any]) -> dict[str, Any]:
    path = arguments.get("menuItemPath")
    selected = arguments.get("selectionGlobalObjectIds")
    if not isinstance(path, str) or not path.strip():
        raise ValueError("menuItemPath must be one exact discovered menu path.")
    if (not isinstance(selected, list)
            or any(not isinstance(item, str) or not item.strip() for item in selected)
            or len(set(selected)) != len(selected)):
        raise ValueError("selectionGlobalObjectIds must be an explicit array of unique exact object identities.")
    return {"menuItemPath": path.strip(), "selectionGlobalObjectIds": list(selected)}


EDITOR_CAPABILITIES_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["projectPath"],
    "properties": {
        "projectPath": {**_PROJECT_PATH_PROPERTY, "minLength": 1},
        "kind": {"type": "string", "enum": ["menus", "windows"], "default": "menus",
                 "description": "Select discovered menu entries or editor windows."},
        "search": {"type": "string"},
        "offset": {"type": "integer", "minimum": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": 200},
    },
}

EDITOR_UI_INSPECT_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["projectPath"],
    "properties": {
        "projectPath": {**_PROJECT_PATH_PROPERTY, "minLength": 1},
        "windowTitle": {"type": "string", "description": "Optional case-insensitive substring filter on EditorWindow/surface title."},
        "windowType": {"type": "string", "description": "Optional case-insensitive substring filter on EditorWindow/surface type (e.g. SceneView, Toolbar, DockArea)."},
        "search": {"type": "string", "description": "Optional case-insensitive substring filter on element text, name, tooltip, type, role, or USS classes."},
        "includeToolbar": {"type": "boolean", "default": True, "description": "Include Main Toolbar, AppStatusBar, and DockArea tab headers."},
        "includeHidden": {"type": "boolean", "default": False, "description": "Include hidden or zero-sized elements."},
        "includeNonInteractive": {"type": "boolean", "default": False, "description": "Include non-interactive layout/text elements alongside interactive controls and IMGUIContainer hosts."},
        "maxDepth": {"type": "integer", "minimum": 1, "maximum": 64, "default": 24},
        "offset": {"type": "integer", "minimum": 0, "default": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 150},
    },
}


def editor_ui_inspect_request(arguments: dict[str, Any]) -> dict[str, Any]:
    allowed = (
        "windowTitle", "windowType", "search", "includeToolbar",
        "includeHidden", "includeNonInteractive", "maxDepth", "offset", "limit",
    )
    return {key: arguments[key] for key in allowed if key in arguments}


def _enumerate_unity_process_window_rects(process_id: int) -> list[dict[str, Any]]:
    """Enumerate visible top-level Win32 windows and capture bounds for a Unity PID."""
    if os.name != "nt" or type(process_id) is not int or process_id <= 0:
        return []
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
    enum_callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [enum_callback, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_WinRect)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(_WinRect)]
    user32.GetClientRect.restype = wintypes.BOOL
    user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(_WinPoint)]
    user32.ClientToScreen.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    dwmapi.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    dwmapi.DwmGetWindowAttribute.restype = ctypes.HRESULT

    windows: list[dict[str, Any]] = []

    @enum_callback
    def collect(hwnd: int, _lparam: int) -> bool:
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if int(pid.value) != process_id or not user32.IsWindowVisible(hwnd):
            return True
        raw_rect = _WinRect()
        if not user32.GetWindowRect(hwnd, ctypes.byref(raw_rect)):
            return True
        frame_rect = _WinRect()
        rect_source = raw_rect
        if dwmapi.DwmGetWindowAttribute(
            hwnd, _DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(frame_rect), ctypes.sizeof(frame_rect)
        ) == 0 and frame_rect.right > frame_rect.left and frame_rect.bottom > frame_rect.top:
            rect_source = frame_rect
        width = int(rect_source.right - rect_source.left)
        height = int(rect_source.bottom - rect_source.top)
        if width <= 0 or height <= 0:
            return True

        client = _WinRect()
        client_origin = _WinPoint(0, 0)
        client_rect = {"left": int(rect_source.left), "top": int(rect_source.top), "width": width, "height": height}
        if user32.GetClientRect(hwnd, ctypes.byref(client)) and user32.ClientToScreen(hwnd, ctypes.byref(client_origin)):
            cw = int(client.right - client.left)
            ch = int(client.bottom - client.top)
            if cw > 0 and ch > 0:
                client_rect = {
                    "left": int(client_origin.x),
                    "top": int(client_origin.y),
                    "width": cw,
                    "height": ch,
                }

        title_len = min(max(int(user32.GetWindowTextLengthW(hwnd)), 0), 512)
        title_buf = ctypes.create_unicode_buffer(title_len + 1)
        user32.GetWindowTextW(hwnd, title_buf, len(title_buf))
        class_buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, class_buf, len(class_buf))
        windows.append(
            {
                "windowHandle": int(hwnd),
                "title": title_buf.value,
                "className": class_buf.value,
                "rect": {
                    "left": int(rect_source.left),
                    "top": int(rect_source.top),
                    "width": width,
                    "height": height,
                },
                "clientRect": client_rect,
            }
        )
        return True

    user32.EnumWindows(collect, 0)
    return windows


def _match_unity_window(
    container_rect_pt: dict[str, Any] | None,
    pixels_per_point: float,
    windows: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not windows:
        return None
    if not isinstance(container_rect_pt, dict) or len(windows) == 1:
        return windows[0]
    scale = pixels_per_point if pixels_per_point > 0 else 1.0
    cx = float(container_rect_pt.get("x") or 0) * scale
    cy = float(container_rect_pt.get("y") or 0) * scale
    cw = float(container_rect_pt.get("width") or 0) * scale
    ch = float(container_rect_pt.get("height") or 0) * scale

    def score(win: dict[str, Any]) -> tuple[float, float]:
        client = win.get("clientRect") if isinstance(win.get("clientRect"), dict) else win["rect"]
        rect = win["rect"]
        # Compare against both clientRect and DWM rect because ContainerWindow.position
        # tracks client area on main windows and window area on borderless popups.
        dist_client = (
            abs(float(client["left"]) - cx)
            + abs(float(client["top"]) - cy)
            + abs(float(client["width"]) - cw)
            + abs(float(client["height"]) - ch)
        )
        dist_rect = (
            abs(float(rect["left"]) - cx)
            + abs(float(rect["top"]) - cy)
            + abs(float(rect["width"]) - cw)
            + abs(float(rect["height"]) - ch)
        )
        return (min(dist_client, dist_rect), -float(rect["width"] * rect["height"]))

    return min(windows, key=score)


def _project_element_coordinates(
    screen_rect_pt: dict[str, Any] | None,
    pixels_per_point: float,
    matched_window: dict[str, Any],
) -> dict[str, Any]:
    win_rect = matched_window["rect"]
    win_w = max(1, int(win_rect["width"]))
    win_h = max(1, int(win_rect["height"]))
    vision_w, vision_h = desktop_vision_size(win_w, win_h)
    scale = pixels_per_point if pixels_per_point > 0 else 1.0
    src = screen_rect_pt if isinstance(screen_rect_pt, dict) else {}
    abs_left = float(src.get("x") or 0) * scale
    abs_top = float(src.get("y") or 0) * scale
    abs_w = max(1.0, float(src.get("width") or 1) * scale)
    abs_h = max(1.0, float(src.get("height") or 1) * scale)

    cap_left = round(abs_left - float(win_rect["left"]))
    cap_top = round(abs_top - float(win_rect["top"]))
    cap_w = max(1, round(abs_w))
    cap_h = max(1, round(abs_h))
    cap_cx = cap_left + cap_w // 2
    cap_cy = cap_top + cap_h // 2

    vis_left = round(cap_left * vision_w / win_w)
    vis_top = round(cap_top * vision_h / win_h)
    vis_w = max(1, round(cap_w * vision_w / win_w))
    vis_h = max(1, round(cap_h * vision_h / win_h))
    vis_cx = round(cap_cx * vision_w / win_w)
    vis_cy = round(cap_cy * vision_h / win_h)

    x_ratio = round(min(1.0, max(0.0, cap_cx / max(1, win_w - 1))), 6)
    y_ratio = round(min(1.0, max(0.0, cap_cy / max(1, win_h - 1))), 6)
    return {
        "windowHandle": matched_window["windowHandle"],
        "captureRect": {
            "left": cap_left,
            "top": cap_top,
            "width": cap_w,
            "height": cap_h,
            "centerX": cap_cx,
            "centerY": cap_cy,
        },
        "visionWidth": vision_w,
        "visionHeight": vision_h,
        "visionRect": {"left": vis_left, "top": vis_top, "width": vis_w, "height": vis_h},
        "visionCenter": {"x": vis_cx, "y": vis_cy},
        "xRatio": x_ratio,
        "yRatio": y_ratio,
    }


def enrich_editor_ui_with_window_handles(
    payload: dict[str, Any],
    project_path: str = "",
    *,
    window_enumerator: Callable[[int], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Attach Win32 windowHandle and desktop_capture/vision coordinates to Core UI items."""
    if not isinstance(payload, dict):
        return payload
    result = deepcopy(payload)
    pid = result.get("unityPid")
    if (not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0) and project_path:
        try:
            from unity_editor_window_probe import resolve_unity_project_process_id
            pid = resolve_unity_project_process_id(Path(project_path))
        except Exception:
            pid = None
    enumerate_fn = window_enumerator or _enumerate_unity_process_window_rects
    windows = enumerate_fn(int(pid)) if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 else []

    surfaces = result.get("surfaces") if isinstance(result.get("surfaces"), list) else []
    surface_window_map: dict[int, dict[str, Any]] = {}
    for surface in surfaces:
        if not isinstance(surface, dict):
            continue
        scale = float(surface.get("pixelsPerPoint") or result.get("fallbackPixelsPerPoint") or 1.0)
        matched = _match_unity_window(surface.get("containerWindowRectPt"), scale, windows)
        if matched is not None:
            surface_window_map[int(surface.get("surfaceIndex", -1))] = matched
            win_rect = matched["rect"]
            vw, vh = desktop_vision_size(max(1, int(win_rect["width"])), max(1, int(win_rect["height"])))
            surface["windowHandle"] = matched["windowHandle"]
            surface["windowRect"] = dict(win_rect)
            surface["visionWidth"] = vw
            surface["visionHeight"] = vh
        else:
            surface["windowHandle"] = None

    items = result.get("items") if isinstance(result.get("items"), list) else []
    for item in items:
        if not isinstance(item, dict):
            continue
        scale = float(item.get("pixelsPerPoint") or result.get("fallbackPixelsPerPoint") or 1.0)
        matched = surface_window_map.get(int(item.get("surfaceIndex", -1)))
        if matched is None:
            matched = _match_unity_window(item.get("containerWindowRectPt"), scale, windows)
        if matched is not None:
            item.update(_project_element_coordinates(item.get("screenRectPt"), scale, matched))
        else:
            item["windowHandle"] = None
    result["win32Windows"] = [
        {"windowHandle": w["windowHandle"], "title": w["title"], "className": w["className"], "rect": w["rect"]}
        for w in windows
    ]
    return result

MATERIAL_PROPERTIES_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["projectPath", "materialAssetPath"],
    "properties": {
        "projectPath": {**_PROJECT_PATH_PROPERTY, "minLength": 1},
        "materialAssetPath": {"type": "string", "pattern": "^Assets/.*\\.mat$", "description": "Exact project-relative Assets/... .mat path with forward slashes."},
        "search": {"type": "string"},
        "offset": {"type": "integer", "minimum": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": 256},
    },
}

EDITOR_MENU_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["projectPath", "menuItemPath", "selectionGlobalObjectIds"],
    "properties": {
        "projectPath": {**_PROJECT_PATH_PROPERTY, "minLength": 1},
        "menuItemPath": {"type": "string", "minLength": 1,
                         "description": "Exact menu path returned by vrcforge_inspect_editor_capabilities(kind='menus'), including its full prefix. This field is menuItemPath, not menuPath; do not guess a translated display label."},
        "selectionGlobalObjectIds": {"type": "array", "uniqueItems": True,
                                     "description": "Explicit selection for the callback: pass known target Unity object GlobalObjectIds from a current read when the discovered menu depends on current selection. Use [] only when no selection is intended; do not send hierarchy paths. Dispatch does not prove setup completed.",
                                     "items": {"type": "string", "minLength": 1}},
    },
}


def diagnostic_fix_request(arguments: dict[str, Any], *, preview: bool = False) -> dict[str, Any]:
    source, index, message = (arguments.get(key) for key in ("source", "index", "message"))
    project = arguments.get("projectPath")
    if source not in {"ndmf", "sdk"} or isinstance(index, bool) or not isinstance(index, int) or index < 0:
        raise ValueError("Select source and index from the current report autoFix.action.")
    if not isinstance(message, str) or not message or not isinstance(project, str) or not project.strip():
        raise ValueError("The exact diagnostic message from autoFix.action and projectPath are required.")
    request = {"projectPath": project, "source": source, "index": index, "message": message, "preview": preview}
    if source == "sdk":
        avatar = arguments.get("avatarPath")
        if not isinstance(avatar, str) or not avatar.strip():
            raise ValueError("SDK Auto Fix requires the report's exact selected avatarPath.")
        request["avatarPath"] = avatar
    return request


DIAGNOSTIC_FIX_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["projectPath", "source", "index", "message"],
    "properties": {
        "projectPath": {**_PROJECT_PATH_PROPERTY, "minLength": 1},
        "source": {"type": "string", "enum": ["ndmf", "sdk"], "description": "Exact report source for this diagnostic. sdk also requires avatarPath."},
        "index": {"type": "integer", "minimum": 0},
        "message": {"type": "string", "minLength": 1, "description": "Copy autoFix.action.message verbatim from the current diagnostic report. It identifies the native action."},
        "avatarPath": {"type": "string", "minLength": 1, "description": "Required for SDK: exact selected avatar hierarchy path from the report."},
    },
    "allOf": [{"if": {"properties": {"source": {"const": "sdk"}}}, "then": {"required": ["avatarPath"]}}],
}
