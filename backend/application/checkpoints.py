"""Application orchestration for checkpoint restore requests."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from backend.common.values import ensure_dict


async def request_restore_checkpoint(
    checkpoint_id: str,
    *,
    checkpoint_recovery: Any,
    create_apply_request: Callable[[dict[str, Any]], dict[str, Any]],
    display_approval: Callable[[dict[str, Any]], dict[str, Any]],
    list_approvals: Callable[[], list[dict[str, Any]]],
    broadcast: Callable[[str, dict[str, Any]], Awaitable[Any]],
) -> dict[str, Any]:
    preview = checkpoint_recovery.preview_restore_checkpoint({"checkpointId": checkpoint_id})
    if not preview.get("ok"):
        raise ValueError(preview.get("error") or "Checkpoint is not restorable.")
    checkpoint = ensure_dict(preview.get("checkpoint"))
    arguments = {"checkpointId": checkpoint_id, "preview": False}
    if checkpoint.get("projectRoot"):
        arguments["projectRoot"] = str(checkpoint.get("projectRoot"))
    payload = create_apply_request(
        {
            "target_tool": "vrcforge_restore_checkpoint",
            "arguments": arguments,
            "reason": "Restore Unity project files from a VRCForge checkpoint.",
            "preview": preview,
            "agent_name": "desktop-agent",
        }
    )
    await broadcast("agentApprovals", {"approvals": [display_approval(row) for row in list_approvals()]})
    return payload
