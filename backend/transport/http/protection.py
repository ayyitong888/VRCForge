"""HTTP endpoints for avatar-protection research, previews and supervised requests."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter

from dashboard_api_models import (
    AvatarEncryptionApplyRequest,
    AvatarEncryptionRemoveRequest,
    AvatarEncryptionPlanRequest,
    AvatarEncryptionPreviewRequest,
    AvatarEncryptionResearchRequest,
    AvatarEncryptionScanRequest,
)
from shader_vision_protection_service import ShaderVisionProtectionService


ServiceProvider = Callable[[], ShaderVisionProtectionService]


def build_protection_http_router(service: ServiceProvider) -> APIRouter:
    router = APIRouter()

    @router.post("/api/avatar-encryption/research-report")
    async def avatar_encryption_research_report(
        request: AvatarEncryptionResearchRequest,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(service().build_protection_research_report, request)

    @router.post("/api/avatar-encryption/scan")
    async def avatar_encryption_scan(request: AvatarEncryptionScanRequest) -> dict[str, Any]:
        return await asyncio.to_thread(service().scan_protection_candidates, request)

    @router.post("/api/avatar-encryption/plan")
    async def avatar_encryption_plan(request: AvatarEncryptionPlanRequest) -> dict[str, Any]:
        return await asyncio.to_thread(service().plan_protection, request)

    @router.post("/api/avatar-encryption/preview")
    async def avatar_encryption_preview(request: AvatarEncryptionPreviewRequest) -> dict[str, Any]:
        return await asyncio.to_thread(service().preview_protection, request)

    @router.post("/api/avatar-encryption/apply-request")
    async def avatar_encryption_apply_request(request: AvatarEncryptionApplyRequest) -> dict[str, Any]:
        return await asyncio.to_thread(
            service().request_protection_apply,
            request.model_dump(by_alias=True),
            request.target_shader_family,
            agent_name="desktop-agent",
        )

    @router.post("/api/avatar-encryption/remove-request")
    async def avatar_encryption_remove_request(request: AvatarEncryptionRemoveRequest) -> dict[str, Any]:
        return await asyncio.to_thread(
            service().request_protection_remove,
            request.model_dump(by_alias=True),
            agent_name="desktop-agent",
        )

    return router
