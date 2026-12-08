"""Authenticated internal desktop runtime shutdown."""
from __future__ import annotations

import hmac
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request

from backend.transport.auth import DashboardAuth, extract_bearer_token


APP_INTERNAL_SHUTDOWN_PATH = "/api/app/runtime/shutdown"


def build_router(auth: DashboardAuth, request_shutdown: Callable[[], Callable[[], bool] | None]) -> APIRouter:
    router = APIRouter()

    @router.post(APP_INTERNAL_SHUTDOWN_PATH, status_code=202)
    def request_internal_runtime_shutdown(request: Request, background_tasks: BackgroundTasks) -> dict[str, Any]:
        supplied_token = extract_bearer_token(request)
        if (
            not auth.session_token
            or not supplied_token
            or not hmac.compare_digest(supplied_token, auth.session_token)
        ):
            raise HTTPException(status_code=401, detail="App session token is missing or invalid.")
        if auth.request_transport_component(request) != "ipc":
            raise HTTPException(status_code=403, detail="Runtime shutdown requires a valid Tauri bridge request proof.")
        shutdown = request_shutdown()
        if shutdown is None:
            raise HTTPException(status_code=503, detail="The managed runtime server is unavailable.")
        # Starlette executes response background tasks only after the response body
        # has been sent, so the shell can receive the acknowledgement before the
        # owned server begins its normal shutdown lifecycle.
        background_tasks.add_task(shutdown)
        return {
            "ok": True,
            "schema": "vrcforge.runtime_shutdown.v1",
            "scheduled": True,
        }

    return router
