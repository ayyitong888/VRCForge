"""Read host evidence when a connected Unity Editor cannot service Core reads."""

from __future__ import annotations

import os
from pathlib import Path
import re
import time
from typing import Any

from unity_editor_dialog_tools import inspect_unity_editor_dialogs
from unity_editor_window_probe import read_editor_window_response
from unity_host_diagnostics import _text_page, read_unity_log


_PROGRESS = re.compile(
    r"\b(?:compiling|importing|refreshing|reloading|building|please wait|hold on)\b",
    re.IGNORECASE,
)
_WORK_EVENTS = re.compile(
    r"^(?:\[ScriptCompilation\] (?:Starting|Started)(?: script)? compil(?:ation|ing)"
    r"|Starting script compilation|Start importing .+|Asset Pipeline Refresh \(.*?\):"
    r"|(?:Finished script compilation|Script compilation time:).*)",
    re.IGNORECASE,
)


def _editor_log_tail(process_id: int | None) -> dict[str, Any]:
    # A process-specific -logFile can be associated with the selected Editor.
    # The default Editor.log is shared. Its latest lines are clues only.
    explicit_path = None
    if process_id is not None:
        try:
            import psutil

            process = psutil.Process(process_id)
            args = process.cmdline()[1:]
            for flag, value in zip(args, args[1:]):
                if flag.casefold() == "-logfile" and value != "-":
                    candidate = Path(value)
                    explicit_path = candidate if candidate.is_absolute() else Path(process.cwd()) / candidate
                    break
        except (ImportError, OSError, RuntimeError, ValueError):
            pass
        except psutil.Error:
            pass
    try:
        log = (
            _text_page(explicit_path, {}, "vrcforge_read_unity_log", {})
            if explicit_path is not None else read_unity_log({})
        )
        if log.get("ok") is not True:
            return {"status": "unavailable"}
        content = str(log.get("content") or "")
        matches = [line.strip() for line in content.splitlines() if _WORK_EVENTS.match(line.strip())]
        observed_at = Path(str(log["path"])).stat().st_mtime
    except (OSError, KeyError, ValueError):
        return {"status": "unavailable"}
    latest = matches[-1] if matches else ""
    activity = None
    if explicit_path is not None and 0 <= time.time() - observed_at <= 15:
        token = latest.casefold()
        if token.startswith("start importing ") and not re.search(r"\bdone\b", token):
            activity = "importing"
        elif "start" in token and "compil" in token:
            activity = "compiling"
    return {
        "status": "activity_hint" if activity else "no_live_cause_confirmed",
        "projectAssociation": "editor_process" if explicit_path is not None else "not_inferred",
        "path": log.get("path"),
        "truncated": bool(log.get("hasEarlier") or log.get("hasMore")),
        "latestActivityLine": latest[:256],
        "activity": activity,
    }


def diagnose_unity_editor_wait(
    project_root: str | Path, core_info: dict[str, Any] | None, *, modal_only: bool = False,
) -> dict[str, Any] | None:
    """Observe once without invoking the Unity main thread or dispatching an action."""
    project = Path(project_root)
    # The native probe resolves the project from the running Editor command line,
    # independently of Core, and never enumerates another process's controls.
    snapshot = inspect_unity_editor_dialogs(project)
    pid = snapshot.get("unityProcessId")
    expected_pid = (core_info or {}).get("processId")
    if type(expected_pid) is int and pid != expected_pid:
        pid = None
    dialogs = snapshot.get("dialogs", []) if pid is not None else []
    menus = snapshot.get("menus", []) if pid is not None else []
    native = [d for d in dialogs if d.get("className") == "#32770"]
    progress = next((d for d in dialogs if
        any(c.get("className", "").casefold() == "msctls_progress32" for c in d["controls"])
        or (_PROGRESS.search(d["text"]) and not d.get("supported"))
    ), None)
    modal = next((d for d in native if d.get("supported") and d is not progress), None)
    if modal_only and modal is None:
        return None
    response = read_editor_window_response(pid)
    editor_log = _editor_log_tail(pid)
    compilation = (core_info or {}).get("compileSnapshot")
    is_compiling = isinstance(compilation, dict) and compilation.get("isCompiling") is True
    if modal:
        state = "native_dialog"
        reason = f"Unity is showing a native dialog requiring a response: {modal['title'] or '(untitled)'}."
        instruction = (
            "Read the dialog text and choose the appropriate button. Ask the user to handle it, "
            "or use vrcforge_handle_unity_editor_dialog only if this exact interaction is authorized. "
            "After it closes, retry the original read once."
        )
    elif is_compiling or progress or editor_log.get("activity"):
        state = "compiling" if is_compiling else str(editor_log.get("activity") or "editor_progress")
        progress_title = (progress or {}).get("title")
        activity = {"compiling": "compilation", "importing": "asset import"}.get(state, "editor progress")
        reason = f"Unity is in {activity}" + (f" ({progress_title})." if progress_title else ".")
        instruction = "Wait for the reported work to finish, then retry the original read."
    elif response is False:
        state = "editor_not_responding"
        reason = "Windows reports that the selected Unity Editor window is not responding."
        instruction = "If the Editor stays unresponsive, ask the user before considering a restart."
    elif menus:
        state = "native_popup_menu"
        reason = "An open native popup menu was observed; the cause of the Core wait is unconfirmed."
        instruction = "Read the menu items and capture evidence in checks.menus."
    else:
        state = "unknown"
        reason = (
            "No cause was established. See the native dialog, Editor window response, "
            "and Editor.log checks in editorDiagnostics."
        )
        instruction = "Check the returned evidence, then decide whether to retry the read or ask the user."
    return {
        "state": state,
        "reason": reason,
        "next": {"action": "follow_instruction", "instruction": instruction},
        "editorProcessId": pid,
        "checks": {
            "nativeDialogs": "observed" if pid is not None and snapshot.get("available") else "unavailable",
            "nativeDialogProbeError": snapshot.get("probeError"),
            "menus": menus,
            "editorResponding": response,
            "editorLog": editor_log,
        },
        "dialog": _dialog_receipt(modal or progress),
    }


def _dialog_receipt(dialog: dict[str, Any] | None) -> dict[str, Any] | None:
    if dialog is None:
        return None
    text = dialog["text"]
    buttons = [button for button in dialog["buttons"] if button["visible"]]
    return {
        **{key: dialog[key] for key in ("dialogId", "windowHandle", "title")},
        "text": text[:2048],
        "textTruncated": dialog["textTruncated"] or len(text) > 2048,
        "buttons": buttons[:12],
        "buttonsOmitted": max(0, len(buttons) - 12),
    }
