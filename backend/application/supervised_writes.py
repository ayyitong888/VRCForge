"""Prepare and request supervised Unity writes with the active approval owner."""
from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel

from backend.approval.transactions import AgentApprovalTransactionService
from backend.common.values import ensure_dict
from backend.tools.contracts import AgentGatewayError, PreparedWritePreview
from backend.unity import tuning as avatar_tuning
from backend.workspace import selection as workspace_selection


class SupervisedWriteRejected(Exception):
    """An approval submission failed after the preview-only branch."""

    def __init__(self, error: AgentGatewayError) -> None:
        super().__init__(str(error))
        self.error = error


def request_model_to_dict(request: Any) -> dict[str, Any]:
    if isinstance(request, BaseModel):
        return request.model_dump(by_alias=True)
    if isinstance(request, dict):
        return dict(request)
    return {}


def is_unity_write_preview_request(request: Any, *, allow_mock_execute: bool) -> bool:
    if bool(getattr(request, "dry_run", False)):
        return True
    if allow_mock_execute and bool(getattr(request, "mock_execute", False)):
        return True
    return False


def build_supervised_unity_write_arguments(request: Any, extra_arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    arguments = request_model_to_dict(request)
    if not any(arguments.get(key) for key in ("project_root", "projectRoot", "project_path", "projectPath")):
        selected_project = str(getattr(workspace_selection.DASHBOARD_STATE, "selected_project_path", "") or "").strip()
        if selected_project:
            arguments["project_path"] = selected_project
    if extra_arguments:
        arguments.update(extra_arguments)
    return arguments


def prepare_avatar_scoped_tuning_write_request(
    arguments: dict[str, Any],
    caller_preview: Any,
    *,
    request_type: type[BaseModel],
    preview_callback: Callable[[Any], dict[str, Any]],
) -> tuple[dict[str, Any], Any]:
    """Freeze the avatar fallback before approval for deterministic tuning writes."""
    prepared = copy.deepcopy(arguments or {})
    snake_avatar = prepared.get("avatar_path")
    camel_avatar = prepared.get("avatarPath")
    if snake_avatar and camel_avatar and str(snake_avatar).strip() != str(camel_avatar).strip():
        raise AgentGatewayError("Conflicting avatar_path and avatarPath values.", status_code=400)
    avatar_path = str(
        camel_avatar
        or snake_avatar
        or getattr(avatar_tuning.DASHBOARD_RUNTIME, "current_avatar_path", "")
        or ""
    ).strip()
    if not avatar_path:
        raise AgentGatewayError(
            "The exact avatar path must be known before approval.",
            status_code=409,
        )
    prepared.pop("avatar_path", None)
    prepared["avatarPath"] = avatar_path
    request = request_type(**prepared)
    if "dry_run" in prepared:
        prepared.pop("dryRun", None)
    if is_unity_write_preview_request(request, allow_mock_execute=False):
        result = preview_callback(request)
        if result.get("ok") is not True:
            raise AgentGatewayError(str(result.get("error") or "Preview failed."), details=result)
        return prepared, PreparedWritePreview(result)
    return prepared, caller_preview


def request_supervised_unity_write(
    target_tool: str,
    request: Any,
    *,
    approvals: AgentApprovalTransactionService,
    reason: str,
    preview_callback: Callable[[], dict[str, Any]] | None = None,
    allow_mock_execute: bool = False,
    extra_arguments: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Queue a live Unity write; only the approved gateway handler may execute it.

    Preview-only requests deliberately retain their existing no-Unity-write path.
    The gateway creates the pre-write checkpoint immediately before the approved
    handler, so a request cannot create a checkpoint and then bypass approval.
    """
    if preview_callback is not None and is_unity_write_preview_request(
        request,
        allow_mock_execute=allow_mock_execute,
    ):
        return preview_callback()

    arguments = build_supervised_unity_write_arguments(request, extra_arguments)
    try:
        created = approvals.create_apply_request(
            {
                "target_tool": target_tool,
                "arguments": arguments,
                "reason": reason,
                "agent_name": "dashboard",
            }
        )
    except AgentGatewayError as exc:
        raise SupervisedWriteRejected(exc) from exc
    approval = ensure_dict(created.get("approval"))
    if created.get("autoApproved"):
        execution_result = created.get("result")
        if isinstance(execution_result, dict):
            return {
                **execution_result,
                "status": str(created.get("status") or "executed"),
                "autoApproved": True,
                "approval": approval,
                "approvalId": str(created.get("approvalId") or approval.get("id") or ""),
                "execution": created,
            }
        return {
            **created,
            "approval": approval,
            "approvalId": str(created.get("approvalId") or approval.get("id") or ""),
            "execution": created,
        }
    return {
        "ok": bool(created.get("ok", True)),
        "status": "pending_approval",
        "approval": approval,
        "approvalId": str(approval.get("id") or ""),
        "message": "Unity write is waiting for approval. A checkpoint will be created immediately before execution.",
    }
