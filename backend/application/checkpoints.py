"""Application orchestration for checkpoint restore requests."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from backend.common.values import ensure_dict


async def request_restore_checkpoint(
    checkpoint_id: str,
    *,
    history: bool = False,
    checkpoint_recovery: Any,
    create_apply_request: Callable[[dict[str, Any]], dict[str, Any]],
    display_approval: Callable[[dict[str, Any]], dict[str, Any]],
    list_approvals: Callable[[], list[dict[str, Any]]],
    broadcast: Callable[[str, dict[str, Any]], Awaitable[Any]],
) -> dict[str, Any]:
    selection = {"checkpointId": checkpoint_id, **({"restoreMode": "history"} if history else {})}
    preview = checkpoint_recovery.preview_restore_checkpoint(selection)
    if not preview.get("ok"):
        raise ValueError(preview.get("error") or "Checkpoint is not restorable.")
    checkpoint = ensure_dict(preview.get("checkpoint"))
    arguments = {**selection, "preview": False}
    if checkpoint.get("projectRoot"):
        arguments["projectRoot"] = str(checkpoint.get("projectRoot"))
    in_memory_scene = (
        checkpoint.get("strategy") == "scene_precision"
        or checkpoint.get("rollbackScope") == "scene_in_memory"
        or preview.get("strategy") == "scene_precision"
        or preview.get("rollbackScope") == "scene_in_memory"
    )
    payload = create_apply_request(
        {
            "target_tool": "vrcforge_restore_checkpoint",
            "arguments": arguments,
            "reason": ("Replace the selected snapshot scope, including later edits." if history else
                       "Undo in-memory Unity scene changes from a VRCForge checkpoint without modifying disk files."
                       if in_memory_scene else
                       "Restore Unity project files from a VRCForge checkpoint."),
            "preview": preview,
            "agent_name": "desktop-agent",
        }
    )
    await broadcast("agentApprovals", {"approvals": [display_approval(row) for row in list_approvals()]})
    return payload
