"""HTTP transport for accepted memory and user instructions."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, HTTPException

from backend.application.memory import MemoryAccess
from backend.memory.instructions import UserInstructions
from backend.tools.contracts import AgentGatewayError
from backend.transport.errors import runtime_http_error
from backend.transport.ws import DashboardEventBus
from dashboard_api_models import AgentMemoryClearRequest, AgentMemoryCreateRequest, AgentMemoryDeleteRequest, AgentNotesRequest


def build_memory_routers(
    access: MemoryAccess, events: DashboardEventBus, *,
    delete_and_reconcile: Callable[..., Awaitable[dict[str, Any]]],
    clear_and_reconcile: Callable[..., Awaitable[dict[str, Any]]],
) -> tuple[APIRouter, APIRouter]:
    records = APIRouter()
    clearing = APIRouter()

    @records.get("/api/app/agent/memory")
    def app_agent_memory(limit: int = 50, projectRoot: str = "", scope: str = "") -> dict[str, Any]:
        return access.memory.list(limit=limit, project_root=projectRoot, scope=scope)

    @records.post("/api/app/agent/memory")
    async def app_create_agent_memory(request: AgentMemoryCreateRequest) -> dict[str, Any]:
        try:
            payload = access.create(request.model_dump(by_alias=True))
        except AgentGatewayError as exc:
            raise runtime_http_error("internal_error", exc.status_code, exc) from exc
        await events.broadcast("agentMemory", access.memory.list(limit=30, project_root=request.project_root or ""))
        return payload

    @records.delete("/api/app/agent/memory/{memory_id}")
    async def app_delete_agent_memory(memory_id: str, request: AgentMemoryDeleteRequest | None = None) -> dict[str, Any]:
        try:
            return await delete_and_reconcile(memory_id, reason=request.reason if request else "")
        except AgentGatewayError as exc:
            raise runtime_http_error("internal_error", exc.status_code, exc) from exc

    @clearing.post("/api/app/agent/memory/clear")
    async def app_clear_agent_memory(request: AgentMemoryClearRequest) -> dict[str, Any]:
        try:
            return await clear_and_reconcile(scope=request.scope, reason=request.reason, project_root=request.project_root)
        except AgentGatewayError as exc:
            raise runtime_http_error("internal_error", exc.status_code, exc) from exc

    return records, clearing


def build_notes_router(instructions: UserInstructions, events: DashboardEventBus) -> APIRouter:
    router = APIRouter()

    @router.get("/api/app/agent-notes")
    def read_agent_notes() -> dict[str, Any]:
        try:
            return instructions.read_notes()
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"无法读取 AGENTS.md: {exc}") from exc

    @router.post("/api/app/agent-notes")
    async def write_agent_notes(request: AgentNotesRequest) -> dict[str, Any]:
        try:
            payload = instructions.write_notes(request.content)
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"无法写入 AGENTS.md: {exc}") from exc
        await events.broadcast("agentNotesUpdated", {"path": payload["path"], "bytes": payload["bytes"]})
        return payload

    return router
