"""App desktop bridge, action and per-turn grant endpoints."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter

from backend.common.values import ensure_dict
from backend.tools.contracts import AgentGatewayError
from backend.transport.errors import runtime_http_error
from backend.transport.ws import DashboardEventBus
from dashboard_api_models import (
    AgentDesktopActionRequest,
    ComputerUseTurnGrantRequest,
    DesktopActionCancelRequest,
    DesktopActionClaimRequest,
    DesktopActionCompleteRequest,
    DesktopBridgeHeartbeatRequest,
    DesktopBridgeRegisterRequest,
)
from desktop_computer_use_service import DESKTOP_BRIDGE_ACTION_TYPES, DesktopComputerUseService


def build_computer_use_grants_router(desktop: DesktopComputerUseService) -> APIRouter:
    router = APIRouter()

    @router.post("/api/app/agent/computer-use/grants")
    def app_issue_computer_use_turn_grant(request: ComputerUseTurnGrantRequest) -> dict[str, Any]:
        try:
            return desktop.issue_computer_use_turn_grant(request.model_dump(by_alias=True))
        except AgentGatewayError as exc:
            raise runtime_http_error("desktop_request_failed", exc.status_code, exc) from exc

    return router


def build_desktop_actions_router(
    desktop: DesktopComputerUseService,
    events: DashboardEventBus,
    *,
    request_screenshot: Callable[[dict[str, Any], str], dict[str, Any]],
    cancel_screenshot: Callable[[str, str], None],
    list_display_approvals: Callable[[], list[dict[str, Any]]],
) -> APIRouter:
    router = APIRouter()

    @router.get("/api/app/agent/desktop-actions")
    def app_agent_desktop_actions(
        limit: int = 50,
        sessionId: str = "",
        projectRoot: str = "",
        activeOnly: bool = False,
    ) -> dict[str, Any]:
        if activeOnly:
            return desktop.list_active_desktop_actions(limit=limit)
        return desktop.list_desktop_actions(limit=limit, session_id=sessionId, project_root=projectRoot)

    @router.get("/api/app/agent/desktop-actions/{action_id}/result")
    def app_agent_desktop_action_result(action_id: str) -> dict[str, Any]:
        try:
            return desktop.get_desktop_action_result(action_id)
        except AgentGatewayError as exc:
            raise runtime_http_error("desktop_request_failed", exc.status_code, exc) from exc

    @router.post("/api/app/agent/desktop-actions")
    async def app_agent_desktop_action(request: AgentDesktopActionRequest) -> dict[str, Any]:
        try:
            if request.action in DESKTOP_BRIDGE_ACTION_TYPES:
                desktop.require_computer_use_enabled()
            payload = await asyncio.to_thread(
                desktop.request_desktop_action,
                request.model_dump(by_alias=True),
                **({"request_screenshot": request_screenshot} if request.action == "screenshot" else {}),
            )
        except AgentGatewayError as exc:
            raise runtime_http_error("desktop_request_failed", exc.status_code, exc) from exc
        if payload.get("approvalId"):
            await events.broadcast("agentApprovals", {"approvals": list_display_approvals()})
        await events.broadcast("agentDesktopActions", desktop.list_desktop_actions(limit=30, session_id=request.session_id or ""))
        return payload

    @router.get("/api/app/agent/desktop-bridge")
    def app_agent_desktop_bridge_status() -> dict[str, Any]:
        return {**desktop.desktop_bridge_status(), "embeddedExecutor": desktop.embedded_worker_status()}

    @router.post("/api/app/agent/desktop-bridge/register")
    async def app_agent_desktop_bridge_register(request: DesktopBridgeRegisterRequest) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(desktop.register_desktop_bridge, request.model_dump(by_alias=True))
        except AgentGatewayError as exc:
            raise runtime_http_error("desktop_request_failed", exc.status_code, exc) from exc

    @router.post("/api/app/agent/desktop-bridge/heartbeat")
    async def app_agent_desktop_bridge_heartbeat(request: DesktopBridgeHeartbeatRequest) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(desktop.heartbeat_desktop_bridge, request.model_dump(by_alias=True))
        except AgentGatewayError as exc:
            raise runtime_http_error("desktop_request_failed", exc.status_code, exc) from exc

    @router.post("/api/app/agent/desktop-actions/claim")
    async def app_agent_desktop_action_claim(request: DesktopActionClaimRequest) -> dict[str, Any]:
        try:
            payload = await asyncio.to_thread(desktop.claim_desktop_action, request.model_dump(by_alias=True))
        except AgentGatewayError as exc:
            raise runtime_http_error("desktop_request_failed", exc.status_code, exc) from exc
        if payload.get("action"):
            await events.broadcast("agentDesktopActions", desktop.list_desktop_actions(limit=30))
        return payload

    @router.post("/api/app/agent/desktop-actions/complete")
    async def app_agent_desktop_action_complete(request: DesktopActionCompleteRequest) -> dict[str, Any]:
        try:
            payload = await asyncio.to_thread(desktop.complete_desktop_action, request.model_dump(by_alias=True))
        except AgentGatewayError as exc:
            raise runtime_http_error("desktop_request_failed", exc.status_code, exc) from exc
        await events.broadcast("agentDesktopActions", desktop.list_desktop_actions(limit=30))
        return payload

    @router.post("/api/app/agent/desktop-actions/{action_id}/cancel")
    async def app_agent_desktop_action_cancel(action_id: str, request: DesktopActionCancelRequest) -> dict[str, Any]:
        try:
            payload = await asyncio.to_thread(
                desktop.request_desktop_action_cancel, action_id, {"reason": request.reason}, cancel_screenshot=cancel_screenshot,
            )
        except AgentGatewayError as exc:
            raise runtime_http_error("desktop_request_failed", exc.status_code, exc) from exc
        if ensure_dict(payload.get("action")).get("approvalId"):
            await events.broadcast("agentApprovals", {"approvals": list_display_approvals()})
        await events.broadcast("agentDesktopActions", desktop.list_desktop_actions(limit=30))
        return payload

    return router
