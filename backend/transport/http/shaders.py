"""HTTP endpoints for shader/material inspection, planning and local stores."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter

from dashboard_api_models import (
    ShaderMaterialPlanRequest,
    ShaderMaterialScanRequest,
    ShaderTuningLocksUpdateRequest,
    ShaderTuningPresetCreateRequest,
    ShaderTuningPresetDuplicateRequest,
    ShaderTuningPresetRenameRequest,
    ShaderVisionReviewRequest,
)
from shader_vision_protection_service import ShaderVisionProtectionService


ServiceProvider = Callable[[], ShaderVisionProtectionService]


@dataclass(frozen=True, slots=True)
class ShaderHttpRoutes:
    """The route groups needed to retain the old write-route interleaving."""

    scan_plan: APIRouter
    history: APIRouter
    presets: APIRouter
    preset_management: APIRouter


def build_shader_http_routes(service: ServiceProvider) -> ShaderHttpRoutes:
    scan_plan = APIRouter()
    history = APIRouter()
    presets = APIRouter()
    preset_management = APIRouter()

    @scan_plan.post("/api/shader/materials/scan")
    async def scan_shader_materials(request: ShaderMaterialScanRequest) -> dict[str, Any]:
        return await asyncio.to_thread(service().scan_shader_materials, request)

    @scan_plan.post("/api/shader/plan")
    async def generate_shader_material_plan(request: ShaderMaterialPlanRequest) -> dict[str, Any]:
        return await asyncio.to_thread(service().generate_shader_material_plan, request)

    @history.get("/api/shader/history")
    def read_shader_tuning_history(avatar_path: str | None = None) -> dict[str, Any]:
        return service().read_shader_tuning_history(avatar_path)

    @presets.get("/api/shader/presets")
    def read_shader_tuning_presets(avatar_path: str | None = None) -> dict[str, Any]:
        return service().read_shader_tuning_presets(avatar_path)

    @presets.post("/api/shader/presets")
    async def create_shader_tuning_preset(request: ShaderTuningPresetCreateRequest) -> dict[str, Any]:
        return await asyncio.to_thread(service().create_shader_tuning_preset, request)

    @preset_management.post("/api/shader/presets/{preset_id}/rename")
    async def rename_shader_tuning_preset(
        preset_id: str,
        request: ShaderTuningPresetRenameRequest,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(service().rename_shader_tuning_preset, preset_id, request)

    @preset_management.post("/api/shader/presets/{preset_id}/duplicate")
    async def duplicate_shader_tuning_preset(
        preset_id: str,
        request: ShaderTuningPresetDuplicateRequest,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(service().duplicate_shader_tuning_preset, preset_id, request)

    @preset_management.post("/api/shader/presets/{preset_id}/delete")
    async def delete_shader_tuning_preset(preset_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(service().delete_shader_tuning_preset, preset_id)

    @preset_management.get("/api/shader/locks")
    def read_shader_tuning_locks(avatar_path: str | None = None) -> dict[str, Any]:
        return service().read_shader_tuning_locks(avatar_path)

    @preset_management.post("/api/shader/locks")
    async def update_shader_tuning_locks(request: ShaderTuningLocksUpdateRequest) -> dict[str, Any]:
        return await asyncio.to_thread(service().update_shader_tuning_locks, request)

    @preset_management.post("/api/shader/vision-review")
    async def review_shader_material_vision(request: ShaderVisionReviewRequest) -> dict[str, Any]:
        return await asyncio.to_thread(service().review_shader_material_vision, request)

    return ShaderHttpRoutes(
        scan_plan=scan_plan,
        history=history,
        presets=presets,
        preset_management=preset_management,
    )
