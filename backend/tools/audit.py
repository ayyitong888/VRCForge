"""Project tool parameters for audit logs."""
from __future__ import annotations
from typing import Any
from agent_memory_tools import MEMORY_TOOL_NAMES
from backend.common.redaction import summarize_params
from backend.desktop import actions as desktop_actions
from agent_task_loop import SUB_AGENT_TASK_TOOLS


def tool_params_audit(tool_name: str, params: dict[str, Any]) -> dict[str, Any]:
    if tool_name in MEMORY_TOOL_NAMES:
        return {"memoryId": str(params.get("memoryId") or "")[:200], "textLength": len(str(params.get("text") or ""))}
    if tool_name in SUB_AGENT_TASK_TOOLS:
        params = {key: value for key, value in params.items() if key != "_runtimeTaskLinkAuthority"}
    if tool_name != "vrcforge_agent_desktop_action":
        return summarize_params(params)
    return desktop_actions.desktop_tool_params_audit(params)
