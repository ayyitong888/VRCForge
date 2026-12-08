"""Persistent goals and delivery acknowledgements."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from backend.application.goals import BackgroundGoalActions, GoalWakeTimedOut
from backend.tasks.goals import AgentGoalService, AgentGoalServiceError
from backend.transport.errors import runtime_http_error
from backend.transport.ws import DashboardEventBus
from dashboard_api_models import (
    AgentGoalBackgroundAcknowledgeRequest, AgentGoalCreateRequest, AgentGoalDeliveryDeferRequest,
    AgentGoalDeliveryMaterializeRequest, AgentGoalOwnerBindRequest, AgentGoalUpdateRequest, AgentGoalWakeRequest,
)

goals: AgentGoalService
events: DashboardEventBus
background: BackgroundGoalActions
collection = APIRouter()
deliveries = APIRouter()


@collection.get("/api/app/agent/goals")
def app_agent_goals(limit: int = 50, sessionId: str = "", projectRoot: str = "") -> dict[str, Any]:
    return goals.list_agent_goals(limit=limit, session_id=sessionId, project_root=projectRoot)


@collection.get("/api/app/agent/goals/due")
def app_due_agent_goals(limit: int = 20, sessionId: str = "", projectRoot: str = "") -> dict[str, Any]:
    return goals.list_due_agent_goals(limit=limit, session_id=sessionId, project_root=projectRoot)


@collection.post("/api/app/agent/goals")
async def app_create_agent_goal(request: AgentGoalCreateRequest) -> dict[str, Any]:
    params: dict[str, Any] = {
        "title": request.title,
        "goal": request.goal,
        "summary": request.summary,
        "sessionId": request.session_id,
        "chatId": request.chat_id,
        "projectPath": request.project_path,
        "projectRoot": request.project_root,
    }
    # 只有显式提供时才透传唤醒字段：Goal owner 用“键是否存在”区分“清除”与“保持不变”。
    if "wake_at" in request.model_fields_set:
        params["wakeAt"] = request.wake_at
    if "wake_every_minutes" in request.model_fields_set:
        params["wakeEveryMinutes"] = request.wake_every_minutes
    if request.source_message_id:
        params["sourceMessageId"] = request.source_message_id
    if request.acceptance_checks is not None:
        params["acceptanceChecks"] = request.acceptance_checks
    try:
        payload = goals.create_agent_goal(params)
    except AgentGoalServiceError as exc:
        raise runtime_http_error("agent_goal_request_failed", exc.status_code, exc) from exc
    await events.broadcast("agentGoals", goals.list_agent_goals(limit=30, session_id=request.session_id or ""))
    return payload


@deliveries.post("/api/app/agent/goals/{goal_id}/bind-owner")
async def app_bind_agent_goal_owner(goal_id: str, request: AgentGoalOwnerBindRequest) -> dict[str, Any]:
    try:
        payload = goals.bind_agent_goal_owner(
            goal_id,
            {
                "sessionId": request.session_id,
                "chatId": request.chat_id,
                "projectRoot": request.project_root,
            },
        )
    except AgentGoalServiceError as exc:
        raise runtime_http_error("agent_goal_request_failed", exc.status_code, exc) from exc
    await events.broadcast("agentGoals", goals.list_agent_goals(limit=30, session_id=request.session_id or ""))
    return payload


@deliveries.get("/api/app/agent/goals/deliveries/recoverable")
def app_recoverable_agent_goal_deliveries(limit: int = 20, chatId: str = "") -> dict[str, Any]:
    return goals.list_recoverable_agent_goal_deliveries(limit=limit, chat_id=chatId)


@deliveries.get("/api/app/agent/goals/background")
def app_agent_goal_background_state(chatId: str = "") -> dict[str, Any]:
    return goals.agent_goal_background_state(chat_id=chatId)


@deliveries.post("/api/app/agent/goals/background/ack")
async def app_acknowledge_agent_goal_background_state(
    request: AgentGoalBackgroundAcknowledgeRequest,
) -> dict[str, Any]:
    try:
        payload = goals.acknowledge_agent_goal_background_state(
            chat_id=request.chat_id,
            delivery_ids=[
                {
                    "deliveryId": item.delivery_id,
                    "expectedRevision": item.expected_revision,
                }
                for item in request.deliveries
            ]
            or request.delivery_ids,
            kind=request.kind,
        )
    except AgentGoalServiceError as exc:
        raise runtime_http_error("agent_goal_request_failed", exc.status_code, exc) from exc
    await events.broadcast("agentGoalBackground", payload)
    return payload


@deliveries.post("/api/app/agent/goals/deliveries/{delivery_id}/materialized")
async def app_materialize_agent_goal_delivery(
    delivery_id: str,
    request: AgentGoalDeliveryMaterializeRequest,
) -> dict[str, Any]:
    try:
        payload = goals.materialize_agent_goal_delivery(
            delivery_id,
            {"chatId": request.chat_id, "expectedRevision": request.expected_revision},
        )
    except AgentGoalServiceError as exc:
        raise runtime_http_error("agent_goal_request_failed", exc.status_code, exc) from exc
    return payload


@deliveries.post("/api/app/agent/goals/deliveries/{delivery_id}/defer")
async def app_defer_agent_goal_delivery(
    delivery_id: str,
    request: AgentGoalDeliveryDeferRequest,
) -> dict[str, Any]:
    try:
        payload = goals.defer_agent_goal_delivery_handoff(
            delivery_id,
            expected_revision=request.expected_revision,
        )
    except AgentGoalServiceError as exc:
        raise runtime_http_error("agent_goal_request_failed", exc.status_code, exc) from exc
    await background.broadcast_background_goal_state({})
    return payload


@deliveries.post("/api/app/agent/goals/{goal_id}")
async def app_update_agent_goal(goal_id: str, request: AgentGoalUpdateRequest) -> dict[str, Any]:
    params: dict[str, Any] = {
        "status": request.status,
        "summary": request.summary,
        "note": request.note,
        "sessionId": request.session_id,
        "chatId": request.chat_id,
        "projectRoot": request.project_root,
    }
    if "wake_at" in request.model_fields_set:
        params["wakeAt"] = request.wake_at
    if "wake_every_minutes" in request.model_fields_set:
        params["wakeEveryMinutes"] = request.wake_every_minutes
    try:
        payload = goals.update_agent_goal(goal_id, params)
    except AgentGoalServiceError as exc:
        raise runtime_http_error("agent_goal_request_failed", exc.status_code, exc) from exc
    await events.broadcast("agentGoals", goals.list_agent_goals(limit=30, session_id=request.session_id or ""))
    return payload


@collection.post("/api/app/agent/goals/{goal_id}/wake")
async def app_wake_agent_goal(goal_id: str, request: AgentGoalWakeRequest) -> dict[str, Any]:
    try:
        return await background.wake(goal_id, request)
    except GoalWakeTimedOut as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except AgentGoalServiceError as exc:
        raise runtime_http_error("agent_goal_request_failed", exc.status_code, exc) from exc
