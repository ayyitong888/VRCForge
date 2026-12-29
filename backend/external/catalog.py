"""External tool exposure policy and client-visible status projections."""
from __future__ import annotations

from typing import Any, Mapping

from backend.tools.catalog import EXTERNAL_AGENT_INTERNAL_TOOLS
from backend.tools.contracts import AgentWriteHandler
from backend.unity.transaction_contract import public_scope
from backend.workspace.guard import PROJECT_PATH_KEYS
from external_tool_result_contract import build_external_tool_error, tool_argument_recovery


CONTEXT_PROPERTY = {
    "type": "string", "minLength": 1,
    "description": "Optional contextId returned for this task. Omit it when starting a separate topic.",
}

EXTERNAL_MCP_INTERNAL_LOOP_TOOLS = EXTERNAL_AGENT_INTERNAL_TOOLS | {
    "vrcforge_exit_skill",
    "vrcforge_ask_user",
    "vrcforge_request_project_selection",
    "vrcforge_classify_shell",
    "vrcforge_create_goal",
    "vrcforge_delegate_subagent",
    "vrcforge_read_subagent",
    "vrcforge_execute_shell",
    "vrcforge_get_goal",
    "vrcforge_request_apply",
    "vrcforge_shell_process",
    "vrcforge_tool_registry",
    "vrcforge_update_goal",
}


# This handler already owns a typed no-write preparer that seals one vrc-get
# binary, argv, package version, project identity, bounded process policy, and
# post-install readback.  The external MCP facade may therefore use it as a
# real tool while every generic/internal wrapper remains hidden.
EXTERNAL_MCP_TYPED_WRAPPER_CAPABILITIES = {
    "vrcforge_install_vpm_package": "sealed_vrc_get_install_v1",
    "vrcforge_repair_project_chat_store": "digest_bound_chat_store_repair_v1",
}
EXTERNAL_MCP_TYPED_WRAPPER_WRITES = frozenset(EXTERNAL_MCP_TYPED_WRAPPER_CAPABILITIES)


def external_mcp_typed_wrapper_allowed(handler: AgentWriteHandler) -> bool:
    required_capability = EXTERNAL_MCP_TYPED_WRAPPER_CAPABILITIES.get(handler.name, "")
    return bool(
        required_capability
        and handler.external_mcp_capability == required_capability
    )


def external_tool_validation_input(
    arguments: Mapping[str, Any], schema: dict[str, Any], *, write: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    fields = schema.get("properties", {})
    normalized = {
        key: value for key, value in arguments.items()
        if key in fields or key not in {
            *PROJECT_PATH_KEYS, "executionTarget", "_externalQuestionProjectBound",
        }
    }
    # The existing target guard owns reference presence and validity.
    if write and "executionTarget" not in normalized and "executionTarget" in schema.get("required", ()):
        schema = {**schema, "required": [key for key in schema["required"] if key != "executionTarget"]}
    return schema, normalized


def external_tool_argument_rejection(name: str, validation: dict[str, Any], *, write: bool) -> dict[str, Any] | None:
    issues = validation["issues"]
    if not issues:
        return None
    error = build_external_tool_error(
        error="Correct the indicated tool arguments and retry.",
        error_code="external_tool_arguments_invalid",
        failure_layer="gateway_validation",
        failure_phase="tool_argument_validation",
        operation_kind="write" if write else "read",
        tool=name,
        tool_routing_started=False,
        mutation_started=False,
        committed=False,
        retryable=True,
    )
    return {
        **tool_argument_recovery(issues),
        "status": "not_executed" if write else "failed",
        "reason": "invalid_arguments",
        "tool": name,
        "error": error["error"],
        "errorCode": error["errorCode"],
        "errorDetails": error,
        "retryable": True,
        **({"nextRequest": validation["nextRequest"]} if "nextRequest" in validation else {}),
    }


def external_mcp_visible_value(value: Any) -> Any:
    forbidden = {
        "archiveId",
        "approval",
        "approvalId",
        "approval_id",
        "fullPermission",
        "permissionLabel",
        "permissionMode",
        "plannerObservation",
        "taskCompletion",
        "taskContinuation",
        "terminalPlan",
    }
    if isinstance(value, Mapping):
        return {
            str(key): external_mcp_visible_value(public_scope(item) if key == "scope" else item)
            for key, item in value.items()
            if str(key) not in forbidden
        }
    if isinstance(value, list):
        return [external_mcp_visible_value(item) for item in value]
    return value


def external_mcp_activity_status(enabled: bool, activity: Mapping[str, Any]) -> dict[str, Any]:
    return {**activity, "gatewayEnabled": enabled, "connected": bool(enabled and activity["connected"])}
