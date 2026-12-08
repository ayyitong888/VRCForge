"""Supervised requests for Unity vision capture and the desktop screenshot action."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pydantic import ValidationError

from backend.approval.transactions import AgentApprovalTransactionService
from backend.tools.contracts import AgentGatewayError
from backend.unity import vision_audit
from dashboard_api_models import ManagedVisionAuditMultiRequest, VisionCaptureRequest


def request_supervised_vision_capture(
    target_tool: str,
    request: Any,
    *,
    approvals: AgentApprovalTransactionService,
    reason: str,
) -> dict[str, Any]:
    """Create a capture approval without exposing its approved execution handler."""

    return approvals.create_apply_request(
        {
            "target_tool": target_tool,
            "arguments": request.model_dump(by_alias=True),
            "reason": reason,
        },
        user_selected_operation=True,
    )


def request_app_desktop_screenshot(
    arguments: dict[str, Any], project_root: str, *, request_capture: Callable[[VisionCaptureRequest], dict[str, Any]],
) -> dict[str, Any]:
    arguments = dict(arguments)
    if project_root:
        arguments.pop("project_path", None)
        arguments["projectPath"] = project_root
    return request_capture(VisionCaptureRequest(**arguments))


def cancel_app_desktop_screenshot(approval_id: str, project_root: str, *, approvals: AgentApprovalTransactionService) -> None:
    rejected = approvals.reject(
        approval_id, expected_project_root=project_root, global_only=not project_root,
    )
    if not rejected.get("ok"):
        raise AgentGatewayError(str(rejected.get("message") or "Screenshot approval cannot be cancelled."), status_code=409)


def audit_managed_avatar_multi_screenshot_for_agent(
    params: dict[str, Any] | None = None, *, turn_scope,
) -> dict[str, Any]:
    """Consume a receipt only from the in-process task that owns it."""

    arguments = dict(params or {})
    task_seed, runtime_session_id = turn_scope.consume_runtime_task_link(arguments)
    if not task_seed or not runtime_session_id:
        raise RuntimeError("Managed visual evidence requires its owning Runtime task.")
    task_id = str(task_seed.get("taskId") or "").strip()
    seeded_session_id = str(task_seed.get("sessionId") or "").strip()
    capture_action_ids = [
        str(item or "").strip()
        for item in list(task_seed.get("managedVisualCaptureActionIds") or [])[:2]
        if str(item or "").strip()
    ]
    if not task_id or not seeded_session_id or seeded_session_id != runtime_session_id:
        raise RuntimeError("Managed visual evidence task identity is invalid.")
    if not capture_action_ids:
        raise RuntimeError("Managed visual evidence is not bound to a completed capture action.")
    try:
        request = ManagedVisionAuditMultiRequest(**arguments)
    except ValidationError as exc:
        return {
            "ok": False, "errorCode": "invalid_tool_arguments", "error": str(exc),
            "failurePhase": "argument_validation", "retryable": True,
            "captureReceiptConsumed": False,
            "mutationStarted": False, "committed": False, "commitState": "not_started",
        }
    return vision_audit.audit_managed_avatar_multi_screenshot_sync(
        request,
        task_binding={
            "taskId": task_id,
            "sessionId": runtime_session_id,
            "captureActionIds": capture_action_ids,
        },
    )
