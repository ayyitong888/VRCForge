"""Application orchestration for approval projections and restore requests."""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from backend.common.values import public_runtime_payload
from chat_display_projection import pick, public_result, shell_summary
from backend.sessions import timeline as run_timeline


def display_approval(approval: dict[str, Any]) -> dict[str, Any]:
    projected = {key: val for key, val in approval.items() if key not in ("lastExecutionReceipt", "taskContext")}
    if isinstance(approval.get("taskContext"), dict):
        projected["taskContext"] = pick(approval["taskContext"], "taskId sessionId turnId clientTurnId actionId approvalRevisionUsed checkpointUserPolicy")
    if projected.get("status") not in ("pending", "approved", "applying", "partial"):
        for key in ("arguments", "resultSummary", "paramsSummary", "preview"):
            projected.pop(key, None)
    return projected


def broadcast_current_approvals(
    *, list_approvals: Callable[[], list[dict[str, Any]]], broadcast: Callable[..., Awaitable[None]],
) -> Awaitable[None]:
    return broadcast("agentApprovals", {"approvals": [display_approval(row) for row in list_approvals()]})


def public_approval_http_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Project approval responses without exposing native continuation state."""
    projected = public_runtime_payload(payload)
    if isinstance(projected, dict) and isinstance(projected.get("continuation"), dict):
        projected["continuation"] = run_timeline._desktop_turn(projected["continuation"])
    if isinstance(projected, dict) and isinstance(projected.get("execution"), dict):
        execution = projected["execution"]
        result = execution.get("result")
        approval_id = (projected.get("approval") or {}).get("id")
        brief = pick(execution, "ok status targetTool checkpoint executionId error")
        if isinstance(execution.get("next"), dict):
            brief["next"] = pick(execution["next"], "action instruction tool")
        if outcome := execution.get("outcome"):
            brief["outcome"] = pick(outcome, "status summary")
        if isinstance(result, dict):
            brief["result"] = shell_summary(result) if "exitCode" in result and "command" in result else public_result(result)
            if "resolvedApplyRecoveries" in result:
                brief["result"]["resolvedApplyRecoveries"] = [pick(row, "id") for row in result["resolvedApplyRecoveries"] if isinstance(row, dict)]
            if approval_id:
                brief["detailRef"] = {"approvalId": approval_id}
        projected["execution"] = brief
    if isinstance(projected, dict) and isinstance(projected.get("approval"), dict):
        projected["approval"] = display_approval(projected["approval"])
    return dict(projected) if isinstance(projected, Mapping) else {}


def request_agent_restore_last_backup(
    params: dict[str, Any], *, create_apply_request: Callable[[dict[str, Any]], dict[str, Any]]
) -> dict[str, Any]:
    kind = str(params.get("kind") or params.get("restoreKind") or "shader").strip().lower()
    arguments = dict(params)
    if kind in {"shader", "material", "materials"}:
        target_tool = "vrcforge_restore_shader_tuning"
    elif kind in {"blendshape", "blendshapes", "face"}:
        target_tool = "vrcforge_undo_blendshapes"
    else:
        raise RuntimeError("kind must be shader or blendshape.")
    arguments.pop("kind", None)
    arguments.pop("restoreKind", None)
    return create_apply_request(
        {
            "target_tool": target_tool,
            "arguments": arguments,
            "reason": f"Restore last {kind} backup requested by external agent.",
            "preview": {"kind": kind, "targetTool": target_tool},
        }
    )
