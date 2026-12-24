"""Application orchestration for adjustment checkpoint restore requests."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from backend.common.values import ensure_dict


async def request_adjustment_restore(
    entry_id: str,
    *,
    checkpoint_recovery: Any,
    create_apply_request: Callable[[dict[str, Any]], dict[str, Any]],
    display_approval: Callable[[dict[str, Any]], dict[str, Any]],
    list_approvals: Callable[[], list[dict[str, Any]]],
    broadcast: Callable[[str, dict[str, Any]], Awaitable[Any]],
    reason: str,
) -> dict[str, Any]:
    preview = checkpoint_recovery.preview_restore_adjustment_checkpoint(entry_id)
    if not preview.get("ok"):
        raise ValueError(preview.get("error") or "Adjustment checkpoint is not restorable.")
    checkpoint = ensure_dict(preview.get("checkpoint"))
    arguments = {"checkpointId": str(checkpoint.get("id") or ""), "restoreMode": "history", "preview": False}
    if checkpoint.get("projectRoot"):
        arguments["projectRoot"] = str(checkpoint.get("projectRoot"))
    payload = create_apply_request(
        {
            "target_tool": "vrcforge_restore_checkpoint",
            "arguments": arguments,
            "reason": reason,
            "preview": preview,
            "agent_name": "desktop-agent",
        }
    )
    await broadcast("agentApprovals", {"approvals": [display_approval(row) for row in list_approvals()]})
    return payload
