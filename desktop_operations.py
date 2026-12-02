from __future__ import annotations

import ntpath
import re
from typing import Any


WINDOWS_DESKTOP_OPERATIONS = {
    "list_apps",
    "launch_app",
    "list_windows",
    "get_window",
    "window_state",
    "inspect_window",
    "read_snapshot",
    "cursor_position",
    "screenshot",
    "focus_window",
    "move_pointer",
    "click",
    "drag",
    "scroll",
    "type_text",
    "key_press",
    "focus_element",
    "invoke_element",
    "set_value",
    "secondary_action",
    "wait",
    "sequence",
}

DESKTOP_OPERATION_ALIASES = {
    "get_window_state": "window_state",
    "activate_window": "focus_window",
    "capture": "screenshot",
    "move": "move_pointer",
    "drag_pointer": "drag",
    "type": "type_text",
    "press": "key_press",
    "press_key": "key_press",
    "invoke": "invoke_element",
    "set_element_value": "set_value",
    "perform_secondary_action": "secondary_action",
    "sleep": "wait",
}

DESKTOP_REPLAY_SAFE_OPERATIONS = {
    "list_apps",
    "list_windows",
    "get_window",
    "window_state",
    "inspect_window",
    "read_snapshot",
    "cursor_position",
    "screenshot",
    "wait",
}

DESKTOP_INTERACTIVE_OPERATIONS = {
    "launch_app",
    "focus_window",
    "move_pointer",
    "click",
    "drag",
    "scroll",
    "type_text",
    "key_press",
    "focus_element",
    "invoke_element",
    "set_value",
    "secondary_action",
}


_DESKTOP_REQUEST = re.compile(
    r"^(?:/desktop\s+\S|(?:(?:please\s+)?(?:use|operate|control|work (?:on|in)) (?:the )?(?:desktop|computer use|gui)\b)"
    r"|(?:请你?|帮我|幫我)?\s*(?:用|使用|通过|透過|操作)\s*(?:桌面|电脑|電腦|桌面操作|computer use|GUI))",
    re.IGNORECASE,
)
_NAMED_APP_REQUEST = re.compile(
    r"^(?:please\s+|(?:can|could|would) you\s+|help me\s+|请你?\s*|帮我\s*|幫我\s*|先\s*)*"
    r"(?:(?:open|launch|use|switch to|inspect in|check in)\s+(?:the\s+)?|(?:打开|打開|启动|啟動|切换到|切換到|使用|用|在)\s*)"
    r"(?P<apps>文件管理器|文件资源管理器|档案总管|檔案總管|资源管理器|資源管理器|"
    r"[A-Za-z][A-Za-z0-9.+_-]*(?:[ \t]+[A-Za-z0-9.+_-]+){0,4}?)"
    r"(?=[,、，。:：\s]*$|[，。；、]|\s+(?:to|for|in|then|and then)\b|\s*[\u3040-\u9fff])",
    re.IGNORECASE,
)
_APP_NAME_ALIASES = {
    "vcc": "creatorcompanion", "vrchatcreatorcompanion": "creatorcompanion",
    "fileexplorer": "explorer", "windowsexplorer": "explorer", "文件管理器": "explorer",
    "文件资源管理器": "explorer", "资源管理器": "explorer", "資源管理器": "explorer",
    "档案总管": "explorer", "檔案總管": "explorer",
}


def desktop_application_identity(value: str) -> str:
    filename = ntpath.basename(value.strip()).casefold().removesuffix(".exe")
    key = re.sub(r"[^\w]+|_", "", filename)
    return _APP_NAME_ALIASES.get(key, key)


def requested_desktop_applications(message: str) -> tuple[str, ...] | None:
    """Recognize an explicit Desktop request or directly named app in trusted text."""
    targets = set()
    in_code = False
    for line in message.splitlines():
        text = line.strip()
        if text.startswith(("```", "~~~")):
            in_code = not in_code
            continue
        if in_code or not text or text.startswith(">"):
            continue
        for clause in re.split(r"[。；！？;]|[.!?]\s+", text):
            clause = clause.strip()
            if _DESKTOP_REQUEST.match(clause):
                return ()  # Explicit Desktop Rescue delegates ordinary app choice to the task.
            match = _NAMED_APP_REQUEST.match(clause)
            if match:
                for label in re.split(r"\s+and\s+", match["apps"], flags=re.IGNORECASE):
                    if key := desktop_application_identity(label):
                        targets.add(key)
    return tuple(sorted(targets)) if targets else None


def canonical_desktop_operation(value: Any) -> str:
    operation = re.sub(r"[^a-z0-9_.-]+", "_", str(value or "").strip().lower()).strip("_")
    return DESKTOP_OPERATION_ALIASES.get(operation, operation)


def canonical_desktop_params(value: Any) -> dict[str, Any]:
    params = dict(value) if isinstance(value, dict) else {}
    operation = canonical_desktop_operation(params.get("operation"))
    if params.get("id") not in (None, "") and operation in {
        "get_window",
        "window_state",
        "inspect_window",
        "screenshot",
        "focus_window",
        "click",
        "drag",
        "scroll",
        "type_text",
        "key_press",
        "focus_element",
        "invoke_element",
        "set_value",
        "secondary_action",
    }:
        params.setdefault("windowHandle", params.get("id"))
    window = params.get("window")
    if isinstance(window, dict):
        if window.get("id") not in (None, ""):
            params.setdefault("windowHandle", window.get("id"))
        for key in ("app", "processId", "processPath", "title"):
            if window.get(key) not in (None, ""):
                target_key = "titleContains" if key == "title" else key
                params.setdefault(target_key, window.get(key))
    aliases = {
        "window_handle": "windowHandle",
        "process_id": "processId",
        "process_path": "processPath",
        "title_contains": "titleContains",
        "include_screenshot": "includeScreenshot",
        "include_text": "includeText",
        "element_index": "elementIndex",
        "automation_id": "automationId",
        "control_type": "controlType",
        "snapshot_id": "snapshotId",
        "text_offset": "textOffset",
        "text_limit": "textLimit",
        "click_count": "clicks",
        "mouse_button": "button",
        "screenshot_id": "screenshotId",
        "from_x": "fromX",
        "from_y": "fromY",
        "to_x": "toX",
        "to_y": "toY",
        "from_x_ratio": "fromXRatio",
        "from_y_ratio": "fromYRatio",
        "to_x_ratio": "toXRatio",
        "to_y_ratio": "toYRatio",
        "scroll_x": "scrollX",
        "scroll_y": "scrollY",
        "relative_to_window": "relativeToWindow",
        "duration_ms": "durationMs",
        "interval_ms": "intervalMs",
        "delay_ms": "delayMs",
        "timeout_ms": "timeoutMs",
        "allow_legacy_capture": "allowLegacyCapture",
    }
    for source, target in aliases.items():
        if source in params and target not in params:
            params[target] = params[source]
    return params
