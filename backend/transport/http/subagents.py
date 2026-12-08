"""Read-only delegated task routes."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException

if TYPE_CHECKING:
    from sub_agent_collaboration_service import SubAgentCollaborationService

queries: SubAgentCollaborationService
collection = APIRouter()
detail = APIRouter()


@collection.get("/api/app/sub-agents")
def app_list_sub_agents(
    includeEvents: bool = False, limit: int = 50, parentChatId: str | None = None
) -> dict[str, Any]:
    return queries.list_tasks(
        include_events=includeEvents, limit=limit, parent_chat_id=parentChatId,
    )


@detail.get("/api/app/sub-agents/{task_id}")
def app_get_sub_agent(task_id: str) -> dict[str, Any]:
    payload = queries.get_task(task_id, include_events=True)
    if not payload.get("ok"):
        raise HTTPException(status_code=404, detail=payload.get("error") or "Sub-agent task was not found.")
    return payload
