"""Delegated task lifecycle and query routes."""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException

from backend.application import subagents as workflow
from backend.transport.errors import runtime_http_error
from dashboard_api_models import SubAgentCreateRequest, SubAgentHandoffAckRequest, SubAgentMergeRequest, SubAgentResumeRequest

if TYPE_CHECKING:
    from sub_agent_collaboration_service import SubAgentCollaborationService

events: Any
queries: SubAgentCollaborationService
collection = APIRouter()
detail = APIRouter()


@collection.get("/api/app/sub-agents")
def app_list_sub_agents(
    includeEvents: bool = False, limit: int = 50, parentChatId: str | None = None
) -> dict[str, Any]:
    return queries.list_desktop_tasks(
        include_events=includeEvents, limit=limit, parent_chat_id=parentChatId,
    )


@detail.get("/api/app/sub-agents/{task_id}")
def app_get_sub_agent(task_id: str) -> dict[str, Any]:
    payload = queries.get_task(task_id, include_events=True)
    if not payload.get("ok"):
        raise HTTPException(status_code=404, detail=payload.get("error") or "Sub-agent task was not found.")
    return payload


@collection.post("/api/app/sub-agents")
async def app_create_sub_agent(request: SubAgentCreateRequest) -> dict[str, Any]:
    if not request.parent_chat_id.strip():
        raise HTTPException(status_code=400, detail="Sub-agent tasks require a durable parentChatId.")
    try:
        return workflow.create_task(queries, request)
    except (RuntimeError, ValueError) as exc:
        raise runtime_http_error("sub_agent_request_failed", 400, exc) from exc


@detail.post("/api/app/sub-agents/{task_id}/cancel")
async def app_cancel_sub_agent(task_id: str) -> dict[str, Any]:
    payload = await asyncio.to_thread(queries.cancel_task, task_id)
    if not payload.get("ok"):
        if payload.get("task"):
            raise HTTPException(status_code=409, detail=payload.get("error") or "Sub-agent could not be cancelled.")
        raise HTTPException(status_code=404, detail=payload.get("error") or "Sub-agent task was not found.")
    return payload


@detail.post("/api/app/sub-agents/{task_id}/retry")
async def app_retry_sub_agent(task_id: str) -> dict[str, Any]:
    payload = queries.retry_task(task_id)
    if not payload.get("ok"):
        raise HTTPException(status_code=404, detail=payload.get("error") or "Sub-agent task was not found.")
    return payload


@detail.post("/api/app/sub-agents/{task_id}/resume")
async def app_resume_sub_agent(task_id: str, request: SubAgentResumeRequest) -> dict[str, Any]:
    try:
        payload = queries.resume_task(
            task_id, task=request.task, display_name=request.display_name,
        )
    except (RuntimeError, ValueError) as exc:
        raise runtime_http_error("sub_agent_request_failed", 400, exc) from exc
    if not payload.get("ok"):
        raise HTTPException(status_code=409, detail=payload.get("error") or "Sub-agent could not be resumed.")
    return payload


@detail.post("/api/app/sub-agents/{task_id}/merge")
async def app_merge_sub_agent(task_id: str, request: SubAgentMergeRequest) -> dict[str, Any]:
    payload = await workflow.merge_task(queries, events.broadcast, task_id, request)
    if not payload.get("ok"):
        error_text = str(payload.get("error") or "Sub-agent task was not found.")
        status_code = 404 if "not found" in error_text else 409
        raise HTTPException(status_code=status_code, detail=error_text)
    return payload


@detail.post("/api/app/sub-agents/{task_id}/handoff-ack")
async def app_acknowledge_sub_agent_handoff(task_id: str, request: SubAgentHandoffAckRequest) -> dict[str, Any]:
    payload = await workflow.acknowledge_handoff(queries, events.broadcast, task_id, request)
    if not payload.get("ok"):
        error_text = str(payload.get("error") or "Sub-agent task was not found.")
        status_code = 404 if "not found" in error_text else 409
        raise HTTPException(status_code=status_code, detail=error_text)
    return payload
