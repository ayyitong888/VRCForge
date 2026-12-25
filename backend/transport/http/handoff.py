"""Authenticated app reads and forks for session handoffs."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from backend.application import handoff as handoff_application
from backend.sessions import handoff
from backend.transport.auth import DashboardAuth
from backend.transport.errors import runtime_http_error
from dashboard_api_models import SessionForkRequest, SessionHandoffSendRequest
from session_handoff_service import SessionHandoffService


def build_handoff_fork_router(auth: DashboardAuth, actions: handoff_application.HandoffActions) -> APIRouter:
    router = APIRouter()

    @router.post("/api/app/session-handoff/fork")
    def app_session_fork(request: Request, body: SessionForkRequest) -> dict[str, Any]:
        auth.validate_app_session_handshake_request(request, dev_only=False)
        try:
            result = actions.fork(
                body.source_chat_id, body.model_dump(by_alias=True, exclude_none=True),
            )
        except handoff_application.HandoffForkConflict as exc:
            raise runtime_http_error("workflow_request_failed", 409, exc) from exc
        if result is None:
            raise HTTPException(status_code=404, detail="Source conversation is unavailable.")
        return result

    return router


def build_handoff_read_router(
    auth: DashboardAuth, service: Callable[[], SessionHandoffService],
) -> APIRouter:
    router = APIRouter()

    @router.get("/api/app/session-handoff/{handoff_id}")
    def app_session_handoff_get(request: Request, handoff_id: str, chatId: str, scope: str = "") -> dict[str, Any]:
        auth.validate_app_session_handshake_request(request, dev_only=False)
        result = handoff.read_handoff(handoff_id, chatId, scope, service=service)
        if result is None:
            raise HTTPException(status_code=404, detail="Chat unavailable.")
        return result

    return router


def build_handoff_send_router(auth: DashboardAuth, actions: handoff_application.HandoffActions) -> APIRouter:
    router = APIRouter()

    @router.post("/api/app/session-handoff/send")
    def app_session_handoff_send(request: Request, body: SessionHandoffSendRequest) -> dict[str, Any]:
        auth.validate_app_session_handshake_request(request, dev_only=False)
        try:
            return actions.send(body)
        except handoff_application.HandoffUnavailable as exc:
            raise runtime_http_error("workflow_request_failed", exc.status_code, exc) from exc

    return router


def build_handoff_action_router(auth: DashboardAuth, actions: handoff_application.HandoffActions) -> APIRouter:
    router = APIRouter()

    @router.post("/api/app/session-handoff/consume")
    def app_session_handoff_consume(request: Request, chatId: str, clientTurnId: str = "") -> dict[str, Any]:
        auth.validate_app_session_handshake_request(request, dev_only=False)
        return {"ok": True, "context": handoff._consume_handoff_context(chatId, clientTurnId)}

    def action_route(action: str):
        def route(request: Request, handoff_id: str) -> dict[str, Any]:
            auth.validate_app_session_handshake_request(request, dev_only=False)
            try:
                return actions.action(handoff_id, action)
            except handoff_application.HandoffUnavailable as exc:
                raise runtime_http_error("workflow_request_failed", exc.status_code, exc) from exc
        route.__name__ = "<lambda>"
        return route

    for action in ("deliver", "accept", "dismiss", "cancel", "pause", "resume"):
        router.add_api_route(f"/api/app/session-handoff/{{handoff_id}}/{action}", action_route(action), methods=["POST"])
    return router
