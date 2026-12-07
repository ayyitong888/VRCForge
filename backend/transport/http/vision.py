"""HTTP endpoints for vision capture status and screenshot audits."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter

from dashboard_api_models import VisionAuditMultiRequest, VisionAuditRequest, VisionCaptureStatusRequest
from shader_vision_protection_service import ShaderVisionProtectionService


ServiceProvider = Callable[[], ShaderVisionProtectionService]


@dataclass(frozen=True, slots=True)
class VisionHttpRoutes:
    """Route groups split around the still-hosted supervised capture endpoints."""

    capture_status: APIRouter
    audits: APIRouter


def build_vision_http_routes(service: ServiceProvider) -> VisionHttpRoutes:
    capture_status = APIRouter()
    audits = APIRouter()

    @capture_status.post("/api/vision/capture-status")
    async def read_vision_capture_status(request: VisionCaptureStatusRequest) -> dict[str, Any]:
        return await asyncio.to_thread(service().read_vision_capture_status, request)

    @audits.post("/api/vision/audit")
    async def audit_avatar_screenshot(request: VisionAuditRequest) -> dict[str, Any]:
        return await asyncio.to_thread(service().audit_avatar_screenshot, request)

    @audits.post("/api/vision/audit-multi")
    async def audit_avatar_multi_screenshot(request: VisionAuditMultiRequest) -> dict[str, Any]:
        return await asyncio.to_thread(service().audit_avatar_multi_screenshot, request)

    return VisionHttpRoutes(capture_status=capture_status, audits=audits)
