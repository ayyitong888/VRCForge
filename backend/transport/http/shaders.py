"""HTTP endpoints for shader inspection, tuning, supervised writes and local stores."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter

from dashboard_api_models import (
    ShaderMaterialApplyRequest,
    ShaderMaterialRestoreRequest,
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


def build_shader_http_router(service: ServiceProvider) -> APIRouter:
    router = APIRouter()

    @router.post("/api/shader/materials/scan")
    async def scan_shader_materials(request: ShaderMaterialScanRequest) -> dict[str, Any]:
        return await asyncio.to_thread(service().scan_shader_materials, request)

    @router.post("/api/shader/plan")
    async def generate_shader_material_plan(request: ShaderMaterialPlanRequest) -> dict[str, Any]:
        return await asyncio.to_thread(service().generate_shader_material_plan, request)

    @router.post("/api/shader/apply")
    async def apply_shader_material_plan(request: ShaderMaterialApplyRequest) -> dict[str, Any]:
        return await asyncio.to_thread(
            service().request_shader_material_apply,
            request,
        )

    @router.post("/api/shader/restore")
    async def restore_shader_material_plan(request: ShaderMaterialRestoreRequest) -> dict[str, Any]:
        return await asyncio.to_thread(
            service().request_shader_material_restore,
            request,
        )

    @router.get("/api/shader/history")
    def read_shader_tuning_history(avatar_path: str | None = None) -> dict[str, Any]:
        return service().read_shader_tuning_history(avatar_path)

    @router.post("/api/shader/history/{history_id}/reapply")
    async def reapply_shader_tuning_history(history_id: str, request: ShaderMaterialPlanRequest) -> dict[str, Any]:
        return await asyncio.to_thread(
            service().request_shader_history_reapply,
            history_id,
            request,
        )

    @router.get("/api/shader/presets")
    def read_shader_tuning_presets(avatar_path: str | None = None) -> dict[str, Any]:
        return service().read_shader_tuning_presets(avatar_path)

    @router.post("/api/shader/presets")
    async def create_shader_tuning_preset(request: ShaderTuningPresetCreateRequest) -> dict[str, Any]:
        return await asyncio.to_thread(service().create_shader_tuning_preset, request)

    @router.post("/api/shader/presets/{preset_id}/apply")
    async def apply_shader_tuning_preset(preset_id: str, request: ShaderMaterialPlanRequest) -> dict[str, Any]:
        return await asyncio.to_thread(
            service().request_shader_preset_apply,
            preset_id,
            request,
        )

    @router.post("/api/shader/presets/{preset_id}/rename")
    async def rename_shader_tuning_preset(
        preset_id: str,
        request: ShaderTuningPresetRenameRequest,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(service().rename_shader_tuning_preset, preset_id, request)

    @router.post("/api/shader/presets/{preset_id}/duplicate")
    async def duplicate_shader_tuning_preset(
        preset_id: str,
        request: ShaderTuningPresetDuplicateRequest,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(service().duplicate_shader_tuning_preset, preset_id, request)

    @router.post("/api/shader/presets/{preset_id}/delete")
    async def delete_shader_tuning_preset(preset_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(service().delete_shader_tuning_preset, preset_id)

    @router.get("/api/shader/locks")
    def read_shader_tuning_locks(avatar_path: str | None = None) -> dict[str, Any]:
        return service().read_shader_tuning_locks(avatar_path)

    @router.post("/api/shader/locks")
    async def update_shader_tuning_locks(request: ShaderTuningLocksUpdateRequest) -> dict[str, Any]:
        return await asyncio.to_thread(service().update_shader_tuning_locks, request)

    @router.post("/api/shader/vision-review")
    async def review_shader_material_vision(request: ShaderVisionReviewRequest) -> dict[str, Any]:
        return await asyncio.to_thread(service().review_shader_material_vision, request)

    return router
