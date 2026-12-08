"""HTTP endpoints for vision captures, status and audits."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter

from dashboard_api_models import (
    VisionAuditMultiRequest,
    VisionAuditRequest,
    VisionCaptureMultiRequest,
    VisionCaptureRequest,
    VisionCaptureStatusRequest,
)
from shader_vision_protection_service import ShaderVisionProtectionService


ServiceProvider = Callable[[], ShaderVisionProtectionService]


def build_vision_http_router(service: ServiceProvider) -> APIRouter:
    router = APIRouter()

    @router.post("/api/vision/capture")
    async def capture_avatar_screenshot(request: VisionCaptureRequest) -> dict[str, Any]:
        return await asyncio.to_thread(service().request_avatar_screenshot, request)

    @router.post("/api/vision/capture-status")
    async def read_vision_capture_status(request: VisionCaptureStatusRequest) -> dict[str, Any]:
        return await asyncio.to_thread(service().read_vision_capture_status, request)

    @router.post("/api/vision/capture-multi")
    async def capture_avatar_multi_screenshot(request: VisionCaptureMultiRequest) -> dict[str, Any]:
        return await asyncio.to_thread(
            service().request_avatar_multi_screenshot,
            request,
        )

    @router.post("/api/vision/audit")
    async def audit_avatar_screenshot(request: VisionAuditRequest) -> dict[str, Any]:
        return await asyncio.to_thread(service().audit_avatar_screenshot, request)

    @router.post("/api/vision/audit-multi")
    async def audit_avatar_multi_screenshot(request: VisionAuditMultiRequest) -> dict[str, Any]:
        return await asyncio.to_thread(service().audit_avatar_multi_screenshot, request)

    return router
