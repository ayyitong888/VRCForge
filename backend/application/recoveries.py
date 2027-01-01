"""Application orchestration for interrupted-apply recovery."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from apply_recovery_recheck import probe_recovery_recheck
from backend.approval.transactions import AgentApprovalTransactionService
from backend.common import values as backend_values
from backend.common.values import ensure_dict, ensure_dict_payload
from backend.tools.contracts import AgentGatewayError
from backend.unity import import_jobs, job_status as unity_job_status
from backend.workspace.connection import build_agent_connection_request
from dashboard_api_models import ConnectionRequest
from vrchat_blendshape_agent import Settings, invoke_unity_mcp


def recheck_interrupted_apply_recovery_sync(
    params: dict[str, Any] | None = None, *,
    approval_transactions: AgentApprovalTransactionService,
    load_settings: Callable[[ConnectionRequest], Settings],
    read_archive: Callable[..., Any],
    probe_import: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    params = dict(params or {})
    recovery_id = str(params.get("recoveryId") or params.get("recovery_id") or "").strip()
    if not recovery_id:
        raise AgentGatewayError("recoveryId is required.", status_code=400)

    def read_asset(read_params: dict[str, Any]) -> dict[str, Any]:
        settings = load_settings(build_agent_connection_request(read_params))
        request = {key: read_params[key] for key in ("assetPath", "guid", "includeRecoveryEvidence") if key in read_params}
        result = invoke_unity_mcp(settings, "vrc_get_asset_info", request, preserve_tool_error=True)
        data = ensure_dict_payload(backend_values.extract_tool_result_payload(result), "recovery asset readback")
        if result.exit_code == 0 and not ensure_dict(result.payload).get("isError"):
            data.setdefault("ok", True)
        return data

    def probe(recovery: dict[str, Any]) -> dict[str, Any]:
        if recovery.get("importOperation") or recovery.get("targetTool") == "vrcforge_import_outfit_package":
            result = probe_import(recovery)
            if result.get("resolution") in {"verified_partial_import", "verified_import"}:
                return {"status": "verified", "reason": result["why"], "evidence": result["readback"]}
            if result.get("status") == "job_unavailable":
                return {
                    "status": "unavailable",
                    "reason": result.get("reason") or "unitypackage_import_job_not_found",
                    "importJobUnavailable": True,
                }
            return {"status": "unverified", "reason": result.get("reason") or "The import has no successful readback yet."}
        return probe_recovery_recheck(
            recovery, read_asset=read_asset,
            read_archive=read_archive,
        )

    payload = approval_transactions.recheck_apply_recovery(recovery_id, probe)
    if payload is None:
        raise AgentGatewayError("Active write recovery was not found.", status_code=404)
    return payload


async def request_interrupted_recovery_restore(
    recovery_id: str, *, preview_recovery: Callable[[dict[str, Any]], dict[str, Any]],
    create_apply_request: Callable[[dict[str, Any]], dict[str, Any]],
    list_approvals: Callable[[], list[dict[str, Any]]], display_approval: Callable[[dict[str, Any]], dict[str, Any]],
    broadcast: Callable[[str, dict[str, Any]], Any],
) -> dict[str, Any]:
    preview = preview_recovery({"recoveryId": recovery_id})
    if not preview.get("ok"):
        raise LookupError(preview.get("error") or "Interrupted apply recovery was not found.")
    impact = ensure_dict(preview.get("checkpointPreview"))
    if not impact.get("ok"):
        raise ValueError(impact.get("error") or "Interrupted apply recovery has no restorable checkpoint.")
    checkpoint = ensure_dict(impact.get("checkpoint"))
    checkpoint_id = str(checkpoint.get("id") or "")
    if not checkpoint_id:
        raise ValueError("Interrupted apply recovery has no restorable checkpoint.")
    arguments = {"checkpointId": checkpoint_id, "preview": False}
    if checkpoint.get("restoreMode") == "history":
        arguments["restoreMode"] = "history"
    if checkpoint.get("projectRoot"):
        arguments["projectRoot"] = str(checkpoint.get("projectRoot"))
    payload = create_apply_request({
        "target_tool": "vrcforge_restore_checkpoint", "arguments": arguments,
        "reason": "Restore Unity project files after an interrupted or failed approved write.",
        "preview": preview, "agent_name": "desktop-agent",
    })
    await broadcast("agentApprovals", {"approvals": [display_approval(row) for row in list_approvals()]})
    return payload


def get_refresh_asset_database_status_sync(params: dict[str, Any], *, approvals: AgentApprovalTransactionService) -> dict[str, Any]:
    payload = import_jobs.get_refresh_asset_database_status_sync(params)
    if payload.get("completionKnown") is True:
        reconciled = approvals.reconcile_unitypackage_import_recovery(params, payload)
        if reconciled:
            payload["reconciledRecoveries"] = reconciled
    return payload


def get_unitypackage_import_status_sync(params: dict[str, Any], *, approvals: AgentApprovalTransactionService) -> dict[str, Any]:
    payload = unity_job_status._read_unitypackage_import_status_sync(params)
    if payload.get("status") == "completed":
        reconciled = approvals.reconcile_unitypackage_import_recovery(params, payload)
        if reconciled:
            payload["reconciledRecoveries"] = reconciled
    return payload
