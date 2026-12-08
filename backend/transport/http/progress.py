"""Read and update durable progress items for a session."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from backend.application.progress import ProgressWrites
from backend.tasks.progress import AgentProgressDomain
from backend.tools.contracts import AgentGatewayError
from backend.transport.errors import runtime_http_error
from backend.transport.ws import DashboardEventBus
from dashboard_api_models import AgentProgressItemRequest, AgentProgressReplaceRequest


def build_progress_router(progress: AgentProgressDomain, writes: ProgressWrites, events: DashboardEventBus) -> APIRouter:
    router = APIRouter()

    @router.get("/api/app/agent/progress")
    def app_agent_progress(limit: int = 50, sessionId: str = "", projectRoot: str = "") -> dict[str, Any]:
        return progress.list(limit=limit, session_id=sessionId, project_root=projectRoot)

    @router.post("/api/app/agent/progress/replace")
    async def app_replace_agent_progress(request: AgentProgressReplaceRequest) -> dict[str, Any]:
        try:
            payload = writes.replace(request.model_dump(by_alias=True))
        except AgentGatewayError as exc:
            raise runtime_http_error("agent_goal_request_failed", exc.status_code, exc) from exc
        await events.broadcast("agentProgress", progress.list(limit=30, session_id=request.session_id or "", project_root=request.project_root or ""))
        return payload

    @router.post("/api/app/agent/progress")
    async def app_create_agent_progress(request: AgentProgressItemRequest) -> dict[str, Any]:
        try:
            payload = writes.create(
                request.model_dump(by_alias=True, exclude_unset=True),
            )
        except AgentGatewayError as exc:
            raise runtime_http_error("agent_goal_request_failed", exc.status_code, exc) from exc
        await events.broadcast("agentProgress", progress.list(limit=30, session_id=request.session_id or "", project_root=request.project_root or ""))
        return payload

    @router.post("/api/app/agent/progress/{progress_id}")
    async def app_update_agent_progress(progress_id: str, request: AgentProgressItemRequest) -> dict[str, Any]:
        try:
            payload = writes.update(
                progress_id,
                request.model_dump(by_alias=True, exclude_unset=True),
            )
        except AgentGatewayError as exc:
            raise runtime_http_error("agent_goal_request_failed", exc.status_code, exc) from exc
        await events.broadcast("agentProgress", progress.list(limit=30, session_id=request.session_id or "", project_root=request.project_root or ""))
        return payload

    @router.delete("/api/app/agent/progress/{progress_id}")
    async def app_delete_agent_progress(progress_id: str, sessionId: str = "", projectRoot: str = "") -> dict[str, Any]:
        try:
            payload = progress.delete(progress_id, {"sessionId": sessionId, "projectRoot": projectRoot})
        except AgentGatewayError as exc:
            raise runtime_http_error("agent_goal_request_failed", exc.status_code, exc) from exc
        await events.broadcast("agentProgress", progress.list(limit=30, session_id=sessionId or "", project_root=projectRoot or ""))
        return payload

    return router
