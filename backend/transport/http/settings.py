"""HTTP endpoints for permissions, advanced settings and the data root."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query

from backend.application.settings import AppSettings
from backend.sessions.usage import UsageHistory
from backend.tools.contracts import AgentGatewayError
from backend.transport.errors import runtime_http_error
from backend.transport.models import DataRootUpdateRequest
from dashboard_api_models import AdvancedSettingsRequest, AgentPermissionRequest
from data_root_settings_service import data_root_settings_status, update_data_root_settings
from developer_options_guard import DeveloperOptionsChallengeError


def build_settings_router(settings: AppSettings, log_dir: Path, usage: UsageHistory) -> APIRouter:
    router = APIRouter()

    @router.get("/api/app/permission")
    def read_agentic_app_permission() -> dict[str, Any]:
        return {"ok": True, "permission": settings.permissions.permission_state()}

    @router.post("/api/app/permission")
    async def update_agentic_app_permission(request: AgentPermissionRequest) -> dict[str, Any]:
        try:
            return await settings.update_agentic_app_permission(
                request.execution_mode, acknowledge_roslyn_risk=request.acknowledge_roslyn_risk,
            )
        except AgentGatewayError as exc:
            raise runtime_http_error("approval_request_failed", exc.status_code, exc) from exc

    @router.get("/api/app/advanced-settings")
    def read_agentic_app_advanced_settings() -> dict[str, Any]:
        return settings.advanced_settings_payload()

    @router.post("/api/app/advanced-settings/developer-challenge")
    def create_developer_options_challenge() -> dict[str, object]:
        return settings.guard.create()

    @router.delete("/api/app/advanced-settings/developer-challenge/{challenge_id}")
    def cancel_developer_options_challenge(challenge_id: str) -> dict[str, Any]:
        if not settings.guard.valid_id(challenge_id):
            raise HTTPException(status_code=404, detail="Developer Options challenge was not found.")
        return {
            "ok": True,
            "schema": "vrcforge.developer_options_challenge.v1",
            "cancelled": settings.guard.cancel(challenge_id),
        }

    @router.post("/api/app/advanced-settings")
    async def update_agentic_app_advanced_settings(request: AdvancedSettingsRequest) -> dict[str, Any]:
        try:
            payload = await asyncio.to_thread(settings.update_agentic_app_advanced_settings_guarded, request)
        except DeveloperOptionsChallengeError as exc:
            raise runtime_http_error("internal_error", 409, exc) from exc
        await settings.broadcast("advancedSettings", payload["settings"])
        return payload

    @router.get("/api/app/settings/usage")
    def read_usage() -> dict[str, Any]:
        return usage.snapshot()

    @router.get("/api/app/settings/data-root")
    def read_agentic_app_data_root(includeRetained: Annotated[bool, Query(include_in_schema=False)] = True) -> dict[str, Any]:
        return data_root_settings_status(log_dir, include_retained=includeRetained)

    @router.post("/api/app/settings/data-root")
    async def update_agentic_app_data_root(request: DataRootUpdateRequest) -> dict[str, Any]:
        return await asyncio.to_thread(
            update_data_root_settings, request.path, log_dir, adopt_existing=request.adopt_existing,
        )

    return router
