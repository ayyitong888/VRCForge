"""HTTP endpoints for clothing and avatar parameters."""

import asyncio
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter

from backend.transport.errors import to_http_exception
from backend.unity import parameters
from dashboard_api_models import (
    AvatarScopedConnectionRequest,
    ClothingApplyFxRequest,
    ClothingToggleRequest,
    ParameterApplyOptimizationRequest,
    ParameterRollbackRequest,
)
from wardrobe_outfit_workflow_service import WardrobeOutfitWorkflowService


def build_wardrobe_http_router(
    workflow: Callable[[], WardrobeOutfitWorkflowService], *, request_write: Callable[..., dict[str, Any]],
) -> APIRouter:
    router = APIRouter()

    @router.post("/api/clothes/scan")
    async def scan_clothes(request: AvatarScopedConnectionRequest) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(workflow().scan_clothes, request)
        except RuntimeError as exc:
            raise to_http_exception(exc) from exc

    @router.post("/api/clothes/toggle")
    async def toggle_clothing(request: ClothingToggleRequest) -> dict[str, Any]:
        return await asyncio.to_thread(workflow().request_toggle_clothing, request)

    @router.post("/api/clothes/generate-fx")
    async def generate_clothing_fx(request: AvatarScopedConnectionRequest) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(workflow().generate_clothing_fx, request)
        except RuntimeError as exc:
            raise to_http_exception(exc) from exc

    @router.post("/api/clothes/apply-fx")
    async def apply_clothing_fx(request: ClothingApplyFxRequest) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                workflow().request_apply_clothing_fx,
                request,
            )
        except RuntimeError as exc:
            raise to_http_exception(exc) from exc

    @router.post("/api/parameters/scan")
    async def scan_avatar_parameters(request: AvatarScopedConnectionRequest) -> dict[str, Any]:
        return await asyncio.to_thread(parameters.scan_avatar_parameters_sync, request)

    @router.post("/api/parameters/optimize")
    async def optimize_avatar_parameters(request: AvatarScopedConnectionRequest) -> dict[str, Any]:
        return await asyncio.to_thread(parameters.optimize_avatar_parameters_sync, request)

    @router.post("/api/parameters/apply-optimization")
    async def apply_parameter_optimization(request: ParameterApplyOptimizationRequest) -> dict[str, Any]:
        return await asyncio.to_thread(
            request_write,
            "vrcforge_apply_parameter_optimization",
            request,
            reason="Apply the selected parameter optimization to the Unity avatar.",
            preview_callback=lambda: parameters.apply_parameter_optimization_sync(request),
        )

    @router.post("/api/parameters/rollback")
    async def rollback_parameter_optimization(request: ParameterRollbackRequest) -> dict[str, Any]:
        return await asyncio.to_thread(
            request_write,
            "vrcforge_rollback_parameters",
            request,
            reason="Restore the selected Unity avatar parameter snapshot.",
        )

    return router
