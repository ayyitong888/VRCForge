"""Authenticated app reads and forks for session handoffs."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from backend.application import handoff as handoff_application
from backend.sessions import handoff
from backend.transport.auth import DashboardAuth
from dashboard_api_models import SessionForkRequest
from session_handoff_service import SessionHandoffService


def build_handoff_fork_router(
    auth: DashboardAuth,
    conversation_context: Callable[[Mapping[str, Any]], dict[str, Any]],
    fork: Callable[[Mapping[str, Any]], dict[str, Any]],
) -> APIRouter:
    router = APIRouter()

    @router.post("/api/app/session-handoff/fork")
    def app_session_fork(request: Request, body: SessionForkRequest) -> dict[str, Any]:
        auth.validate_app_session_handshake_request(request, dev_only=False)
        try:
            result = handoff_application.fork_conversation(
                body.source_chat_id, body.model_dump(by_alias=True, exclude_none=True), conversation_context, fork,
            )
        except handoff_application.HandoffForkConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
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
