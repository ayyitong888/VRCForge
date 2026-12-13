"""Authoritative Unity preview invocation helpers."""

from __future__ import annotations

from typing import Any, Callable

from backend.common import values as backend_values
from backend.common.values import ensure_dict_payload, normalize_bool
from backend.workspace.connection import build_agent_connection_request
from scene_object_copy import (
    DUPLICATE_TOOL_NAME as DUPLICATE_SCENE_OBJECT_TOOL,
    RESULT_SCHEMA as SCENE_OBJECT_COPY_RESULT_SCHEMA,
)
from unity_mcp_tool_contract import CORE_UPDATE_REQUIRED_CAUSE
from vrchat_blendshape_agent import Settings, UnityMcpError, invoke_unity_mcp

load_dashboard_settings: Callable[[Any], Settings]


def _invoke_authoritative_unity_preview(
    params: dict[str, Any],
    tool_name: str,
    preview_arguments: dict[str, Any],
) -> Any:
    settings = load_dashboard_settings(build_agent_connection_request(params))
    try:
        result = invoke_unity_mcp(
            settings,
            tool_name,
            preview_arguments,
            execution_context={"lane": "app_preview"},
            preserve_tool_error=True,
        )
    except UnityMcpError as exc:
        if exc.cause_code != CORE_UPDATE_REQUIRED_CAUSE:
            raise
        return {"ok": False, "code": exc.cause_code, "error": str(exc)}
    envelope = result.payload if isinstance(result.payload, dict) else {}
    structured = (
        envelope.get("structuredContent")
        if isinstance(envelope.get("structuredContent"), dict)
        else envelope
    )
    if (
        envelope.get("isError") is True
        or structured.get("success") is False
        or structured.get("ok") is False
        or ("code" in structured and "schema" not in structured)
    ):
        return envelope
    if result.exit_code != 0:
        raise RuntimeError("Authoritative Unity preview failed.")
    return backend_values.extract_tool_result_payload(result)


def classify_duplicate_scene_object_risk(params: dict[str, Any]) -> str:
    """Keep create-new duplication medium risk; replacement remains high-risk."""

    nested = params.get("arguments") if isinstance(params.get("arguments"), dict) else params
    return "high" if normalize_bool(nested.get("overwrite")) else "medium"


def duplicate_scene_object_sync(params: dict[str, Any]) -> dict[str, Any]:
    """Execute the bound duplicate Core tool without exposing the generic wrapper."""

    request = dict(params or {})
    tool_name = str(request.get("toolName") or request.get("tool_name") or "").strip()
    if tool_name != DUPLICATE_SCENE_OBJECT_TOOL:
        return {
            "ok": False,
            "schema": SCENE_OBJECT_COPY_RESULT_SCHEMA,
            "failureLayer": "gateway_validation",
            "errorCode": "invalid_tool_name",
            "error": "Duplicate scene object requires the vrc_duplicate_scene_object binding.",
            "mutationStarted": False,
            "committed": False,
            "commitState": "not_started",
            "requestMayHaveCommitted": False,
            "checkpointRecoveryRequired": False,
        }
    arguments = request.get("arguments") if isinstance(request.get("arguments"), dict) else {}
    settings = load_dashboard_settings(build_agent_connection_request(request))
    try:
        result = invoke_unity_mcp(settings, tool_name, arguments)
    except UnityMcpError as exc:
        if exc.cause_code == "approved_execution_claim_rejected":
            return {
                "ok": False,
                "schema": SCENE_OBJECT_COPY_RESULT_SCHEMA,
                "failureLayer": "gateway_execution_plan",
                "errorCode": exc.cause_code,
                "error": str(exc),
                "mutationStarted": False,
                "committed": False,
                "commitState": "not_started",
                "requestMayHaveCommitted": False,
                "checkpointRecoveryRequired": False,
            }
        return {
            "ok": False,
            "schema": SCENE_OBJECT_COPY_RESULT_SCHEMA,
            "failureLayer": "unity_mcp_transport",
            "errorCode": exc.cause_code,
            "error": str(exc) or "The Unity MCP transport failed.",
            "mutationStarted": None,
            "committed": None,
            "commitState": "unknown",
            "requestMayHaveCommitted": True,
            "checkpointRecoveryRequired": True,
        }
    except Exception as exc:  # noqa: BLE001 - transport state is necessarily unknown.
        return {
            "ok": False,
            "schema": SCENE_OBJECT_COPY_RESULT_SCHEMA,
            "failureLayer": "unity_mcp_transport",
            "errorCode": "transport_exception",
            "error": str(exc) or "The Unity MCP transport failed.",
            "mutationStarted": None,
            "committed": None,
            "commitState": "unknown",
            "requestMayHaveCommitted": True,
            "checkpointRecoveryRequired": True,
        }
    if result.exit_code != 0:
        return {
            "ok": False,
            "schema": SCENE_OBJECT_COPY_RESULT_SCHEMA,
            "failureLayer": "unity_mcp_transport",
            "errorCode": "transport_failed",
            "error": str(result.stderr or result.stdout or "The Unity MCP transport failed."),
            "mutationStarted": None,
            "committed": None,
            "commitState": "unknown",
            "requestMayHaveCommitted": True,
            "checkpointRecoveryRequired": True,
        }
    try:
        payload = ensure_dict_payload(backend_values.extract_tool_result_payload(result), "duplicate scene object")
    except Exception as exc:  # noqa: BLE001 - malformed Core response is not a commit proof.
        return {
            "ok": False,
            "schema": SCENE_OBJECT_COPY_RESULT_SCHEMA,
            "failureLayer": "unity_core_result",
            "errorCode": "invalid_result",
            "error": str(exc) or "Unity returned an invalid duplicate result.",
            "mutationStarted": None,
            "committed": None,
            "commitState": "unknown",
            "requestMayHaveCommitted": True,
            "checkpointRecoveryRequired": True,
        }
    payload.setdefault("schema", SCENE_OBJECT_COPY_RESULT_SCHEMA)
    payload.setdefault("mutationStarted", bool(payload.get("changed") or payload.get("saved")))
    payload.setdefault("committed", bool(payload.get("saved") and payload.get("verified")))
    payload.setdefault("commitState", "committed" if payload["committed"] else ("not_started" if not payload["mutationStarted"] else "unknown"))
    payload.setdefault("requestMayHaveCommitted", bool(payload["mutationStarted"]))
    payload.setdefault("checkpointRecoveryRequired", bool(payload.get("requestMayHaveCommitted") and not payload.get("committed")))
    return payload
