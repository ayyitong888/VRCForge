from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from backend.transport.auth import DashboardAuth, normalize_app_session_challenge_nonce


def build_router(auth: DashboardAuth) -> APIRouter:
    router = APIRouter()

    @router.get("/api/app/session")
    def read_app_session(request: Request) -> dict[str, Any]:
        auth.validate_app_session_handshake_request(request, dev_only=True)
        return {
            "ok": True,
            "authRequired": auth.required,
            "appSessionToken": auth.session_token,
        }

    @router.get("/api/app/session-challenge")
    def read_app_session_challenge(request: Request, nonce: str = "") -> dict[str, Any]:
        auth.validate_app_session_handshake_request(request, dev_only=False)
        nonce_value = normalize_app_session_challenge_nonce(nonce)
        return {
            "ok": True,
            "schema": "vrcforge.app_session_challenge.v1",
            "signature": auth.app_session_challenge_signature(nonce_value),
        }

    return router
