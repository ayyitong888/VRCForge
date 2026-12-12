"""Unity compile and asynchronous job status readers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from backend.common import values as backend_values
from backend.common.values import ensure_dict_payload
from backend.tools.contracts import AgentTool, AgentWriteHandler
from backend.workspace.connection import build_agent_connection_request
from tool_effect import ToolEffect
from unity_mcp_core_client import APP_UNITYPACKAGE_IMPORT_POLL_LANE
from vrchat_blendshape_agent import Settings, UnityMcpError, invoke_unity_mcp

load_dashboard_settings: Callable[[Any], Settings]
wait_out_unity_core_reload: Callable[..., Any]


@dataclass(frozen=True)
class AsyncJobWriter:
    """A registered producer declares its own read-only job status tool."""

    execute: Callable[[dict[str, Any]], Any]
    status_reader: AgentTool | None

    def status_receipt(self, job, project_path, session_id):
        reader = self.status_reader
        job_id = (job or {}).get("jobId", (job or {}).get("job_id"))
        if not (reader and reader.polling and reader.effective_effect is ToolEffect.READ and project_path and session_id and job_id):
            return {}
        return {"sessionId": session_id, "tool": reader.name, "status": "unconfirmed",
                "arguments": {"projectPath": str(project_path), "jobId": job_id}}

    def __call__(self, arguments: dict[str, Any]) -> Any:
        return self.execute(arguments)


def write_job_status(writer: AgentWriteHandler | None, pending, project_path, session_id):
    if pending and writer and isinstance(writer.handler, AsyncJobWriter):
        return writer.handler.status_receipt(pending, project_path, session_id)
    return {}


def read_agent_compile_errors(params: dict[str, Any]) -> dict[str, Any]:
    request_params = dict(params)
    verifier_timeout = request_params.pop("_completionVerifierTimeoutSeconds", None)
    settings = load_dashboard_settings(build_agent_connection_request(request_params))
    if isinstance(verifier_timeout, int) and not isinstance(verifier_timeout, bool):
        settings.unity_mcp_retries = 1
        settings.unity_mcp_retry_backoff_seconds = 0.0
        settings.unity_mcp_timeout_seconds = max(1, min(verifier_timeout, 20))
    arguments: dict[str, Any] = {}
    if request_params.get("maxErrors") is not None:
        arguments["maxErrors"] = int(request_params["maxErrors"])
    if request_params.get("includeConsoleFallback") is not None:
        arguments["includeConsoleFallback"] = bool(request_params["includeConsoleFallback"])
    result = invoke_unity_mcp(settings, "vrc_get_compile_errors", arguments)
    return ensure_dict_payload(backend_values.extract_tool_result_payload(result), "compile diagnostics")


def read_agent_ndmf_errors(params: dict[str, Any]) -> dict[str, Any]:
    settings = load_dashboard_settings(build_agent_connection_request(params))
    result = invoke_unity_mcp(settings, "vrc_get_ndmf_errors", {})
    return ensure_dict_payload(backend_values.extract_tool_result_payload(result), "NDMF diagnostics")


def _require_unity_job_identity(snapshot: dict[str, Any], job_id: str, core_tool: str, key: str = "jobId") -> None:
    if str(snapshot.get(key) or "").strip().lower() != job_id:
        raise UnityMcpError(
            f"{core_tool} returned no matching receipt for job {job_id}.",
            cause_code="async_job_identity_mismatch", core_tool=core_tool,
        )


def _read_unitypackage_import_status_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    job_id = str(params.get("jobId") or params.get("job_id") or "").strip().lower()
    if len(job_id) != 32 or any(character not in "0123456789abcdef" for character in job_id):
        reason = "jobId must be exactly 32 lowercase hexadecimal characters."
        return {
            "ok": False,
            "status": "invalid_request",
            "errorCode": "unitypackage_import_job_id_invalid",
            "error": reason, "why": reason, "what": "The import status request was rejected.",
            "next": {"action": "follow_instruction", "instruction": "Use the jobId from the submitted import receipt to query its status."},
        }
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            wait_out_unity_core_reload(
                lambda: invoke_unity_mcp(
                    settings, "vrc_import_unitypackage", {"jobId": job_id},
                    execution_context={"lane": APP_UNITYPACKAGE_IMPORT_POLL_LANE},
                ),
            )
        ),
        "UnityPackage import status",
    )
    _require_unity_job_identity(payload, job_id, "vrc_import_unitypackage")
    payload.setdefault("ok", True)
    failed_path = payload.get("readbackFailurePath")
    if payload["ok"] is False and payload.get("pending") is False and failed_path:
        payload.update(
            what="Unity could not verify an expected asset for this import job.",
            why=payload.get("readbackFailureReason") or payload.get("reason"),
            next={"action": "call_tool", "tool": "vrcforge_get_asset_info",
                  "arguments": {"projectPath": payload.get("projectPath") or params.get("projectPath"),
                                "assetPath": failed_path}},
        )
    return payload


def get_setup_outfit_status_sync(params: dict[str, Any]) -> dict[str, Any]:
    """Read one existing Setup Outfit job through the backend-owned poll lane."""
    params = params or {}
    job_id = str(params.get("jobId") or params.get("job_id") or "").strip().lower()
    if len(job_id) != 32 or any(character not in "0123456789abcdef" for character in job_id):
        return {"ok": False, "status": "invalid_request", "errorCode": "setup_outfit_job_id_invalid", "error": "jobId must be exactly 32 lowercase hexadecimal characters."}
    project_path = str(params.get("projectPath") or params.get("project_path") or "").strip()
    if not project_path:
        return {"ok": False, "status": "invalid_request", "errorCode": "setup_outfit_project_path_required", "error": "projectPath is required for Setup Outfit job polling."}
    target = params.get("executionTarget")
    if target is not None:
        if not isinstance(target, dict):
            return {"ok": False, "status": "invalid_request", "errorCode": "setup_outfit_execution_target_invalid", "error": "executionTarget must be an object when supplied."}
        try:
            from execution_target import validate_execution_target
            validate_execution_target(target, project_root=project_path, required_scope="project")
        except Exception as exc:  # noqa: BLE001 - preserve the read-tool error boundary.
            return {"ok": False, "status": "invalid_request", "errorCode": str(getattr(exc, "code", "") or "setup_outfit_execution_target_invalid"), "error": str(exc)}
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(settings, "vrc_setup_outfit", {"jobId": job_id}, execution_context={"lane": "app_setup_outfit_poll"}, preserve_tool_error=True)
        ),
        "Setup Outfit job status",
    )
    _require_unity_job_identity(payload, job_id, "vrc_setup_outfit")
    payload.setdefault("ok", True)
    return payload
