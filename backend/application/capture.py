"""Supervised requests for Unity vision capture and the desktop screenshot action."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from backend.approval.transactions import AgentApprovalTransactionService
from dashboard_api_models import VisionCaptureRequest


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
        }
    )


def request_app_desktop_screenshot(
    arguments: dict[str, Any], project_root: str, *, request_capture: Callable[[VisionCaptureRequest], dict[str, Any]],
) -> dict[str, Any]:
    arguments = dict(arguments)
    if project_root:
        arguments.pop("project_path", None)
        arguments["projectPath"] = project_root
    return request_capture(VisionCaptureRequest(**arguments))
