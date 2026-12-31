"""Pure approval policy values and predicates.

This module deliberately has no Gateway import.  The approval services receive
the shared state lock and callbacks from the composition root.
"""

from __future__ import annotations

from typing import Any, Mapping

from backend.common.values import normalize_risk_level
from backend.tools.contracts import AgentWriteHandler

AUTO_APPROVAL_MANUAL_WRITE_TOKENS = ("delete", "remove", "restore", "reset", "clear", "prune", "uninstall")
WRITE_PATH_KEY_MARKERS = ("path", "root", "file", "dir", "directory", "folder")
SCOPED_ALLOW_RULE_FORBIDDEN_TOKENS = ("delete", "remove", "restore", "shell", "package", "uninstall")
_SCENE_SAVE_TARGETS = frozenset({
    "vrcforge_scene_save", "vrcforge_save_new_scene", "vrcforge_save_current_scene", "vrcforge_start_lightmap_bake",
})
_CORE_SCENE_SAVE_TOOLS = frozenset({"vrc_scene_save", "vrc_save_new_scene", "vrc_save_current_scene"})


def _requires_pre_write_checkpoint(handler: AgentWriteHandler, arguments: Mapping[str, Any]) -> bool:
    policy = handler.pre_write_checkpoint_required
    if callable(policy):
        try:
            value = policy(arguments)
        except Exception:  # Preserve protection if a dynamic handler policy fails.
            return True
        return value if isinstance(value, bool) else True
    return bool(policy)


def unity_undo_receipt() -> dict[str, Any]:
    return {"checkpointSkipped": True, "checkpointSkipReason": "unity_undo"}


def is_unity_undo_write(
    handler: AgentWriteHandler,
    plan: Mapping[str, Any] | None,
    handlers: Mapping[str, AgentWriteHandler],
) -> bool:
    if handler.unity_undo_tool:
        return True
    if handler.name == "vrcforge_unity_mcp_write":
        calls = (plan or {}).get("calls") or ()
        core = calls[0].get("toolName") if len(calls) == 1 else None
        return bool(core and any(h.unity_undo_tool == core for h in handlers.values()))
    return False


def automatic_checkpoint(
    handler: AgentWriteHandler, arguments: Mapping[str, Any], plan: Mapping[str, Any],
    handlers: Mapping[str, AgentWriteHandler], *, enabled: bool,
) -> tuple[bool, dict[str, Any]]:
    """Use the registered operation and the host's setting, never a tool argument."""
    if is_unity_undo_write(handler, plan, handlers):
        return False, unity_undo_receipt()
    if not _requires_pre_write_checkpoint(handler, arguments):
        return False, {}
    if not enabled:
        return False, {"checkpointSkipped": True, "checkpointSkipReason": "disabled_in_settings",
                       "rollbackAvailable": False}
    return True, {}


def saves_scene(target: str, arguments: Mapping[str, Any], execution_plan: Mapping[str, Any] | None = None) -> bool:
    if target == "vrcforge_execute_transaction":
        scope = (arguments.get("_authoring") or {}).get("scope") or {}
        if "members" in (arguments.get("_authoring") or {}):
            return scope.get("saveScene") is True
        return bool(scope.get("scene") and scope["scene"] in scope.get("existing", ()))
    if target in _SCENE_SAVE_TARGETS:
        return True
    core_tool = arguments.get("toolName") or arguments.get("tool_name")
    if target == "vrcforge_unity_mcp_write" and str(core_tool or "") in _CORE_SCENE_SAVE_TOOLS:
        return True
    return any(call["toolName"] in _CORE_SCENE_SAVE_TOOLS for call in (execution_plan or {}).get("calls", ()))


def write_handler_allows_future_category(
    write_handler: AgentWriteHandler, approval: dict[str, Any]
) -> bool:
    if approval.get("requiresExplicitApproval") and ("writeAuthorization" in approval or saves_scene(
        write_handler.name, approval.get("arguments") or {}, approval.get("approvedUnityExecutionPlan"),
    )):
        return False
    if not write_handler.allow_future_category or not write_handler.approval_category:
        return False
    target_tool = str(approval.get("targetTool") or write_handler.name).lower()
    general_file_category = write_handler.approval_category.startswith("general-file-")
    if (
        not general_file_category
        and any(token in target_tool for token in SCOPED_ALLOW_RULE_FORBIDDEN_TOKENS)
    ):
        return False
    if normalize_risk_level(str(approval.get("riskLevel") or write_handler.risk_level)) in {"high", "critical"}:
        return False
    return True


def extract_approval_id(obj: Any) -> str:
    """Recursively search a tool result for an approval id (approval_id/approvalId)."""
    found = ""

    def _visit(node: Any) -> None:
        nonlocal found
        if found:
            return
        if isinstance(node, dict):
            for key, value in node.items():
                if found:
                    return
                if key in ("approval_id", "approvalId") and str(value or "").strip():
                    found = str(value).strip()
                    return
                _visit(value)
        elif isinstance(node, list):
            for item in node:
                if found:
                    return
                _visit(item)

    _visit(obj)
    return found
