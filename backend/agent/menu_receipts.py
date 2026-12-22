"""Keep a confirmed Unity menu invocation distinct from its unverified effects."""
from __future__ import annotations

from collections.abc import Mapping

TOOL = "vrcforge_execute_unity_editor_menu"


def bind_invocation(outcome: dict, receipt: Mapping | None) -> None:
    outcome.pop("invocationWindow", None)
    outcome.pop("invokedMenuItemPath", None)
    if outcome.get("status") != "pending" or not receipt or receipt.get("triggered") is not True:
        return
    if receipt.get("checkpointRecoveryRequired") is not False or outcome.get("checkpointRecoveryRequired"):
        return
    opened = receipt.get("newUnityWindows")
    if not opened or isinstance(opened, Mapping) and not opened.get("windows"):
        outcome["invokedMenuItemPath"] = receipt.get("menuItemPath")
        return
    # Only attribute a captured window to its actual owning process and handle.
    if not isinstance(opened, Mapping) or type(opened.get("processId")) is not int or opened["processId"] <= 0:
        return
    for window in opened.get("windows") or ():
        if not isinstance(window, Mapping) or window.get("captureStatus") != "captured":
            continue
        handle = window.get("windowHandle")
        if (type(handle) is int and handle > 0 and window.get("processId", opened["processId"]) == opened["processId"]
                and any(isinstance(item, Mapping) and item.get("type") == "image" and item.get("data")
                        and isinstance(capture := item.get("windowCapture"), Mapping)
                        and capture.get("windowHandle") == handle
                        and capture.get("processId", opened["processId"]) == opened["processId"]
                        for item in receipt.get("content") or ())):
            outcome["invocationWindow"] = {"processId": opened["processId"], "windowHandle": handle,
                                           "menuItemPath": receipt.get("menuItemPath")}
            return


def record_invocation(action: dict) -> None:
    if action["tool"] != TOOL or action["status"] not in {"pending", "running"}:
        return
    outcome = action["outcome"]
    invoked = outcome.get("invokedMenuItemPath") or (outcome.get("invocationWindow") or {}).get("menuItemPath")
    if invoked and invoked == action.get("target", {}).get("menuItemPath") and not outcome.get("checkpointRecoveryRequired"):
        action["status"] = "completed"


def unverified_notice(actions) -> str:
    paths = []
    for action in actions:
        if action.get("tool") != TOOL or action.get("status") != "completed":
            continue
        outcome = action.get("outcome") or {}
        if outcome.get("resultVerification") == "pending":
            paths.append((action.get("target") or {}).get("menuItemPath") or action["actionId"])
    if not paths:
        return ""
    return "以下 Unity 菜单操作已触发，结果未验证，不计入已验证项。\n" + "\n".join(f"- {path}" for path in paths)
