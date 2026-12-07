"""Clothing and parameter routes grouped around their supervised write endpoints."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter

from backend.transport.errors import to_http_exception
from backend.unity import parameters
from dashboard_api_models import AvatarScopedConnectionRequest
from wardrobe_outfit_workflow_service import WardrobeOutfitWorkflowService


@dataclass(frozen=True, slots=True)
class WardrobeHttpRoutes:
    scan: APIRouter
    generate_fx: APIRouter
    parameters: APIRouter


def build_wardrobe_http_routes(workflow: Callable[[], WardrobeOutfitWorkflowService]) -> WardrobeHttpRoutes:
    scan = APIRouter()
    generate_fx = APIRouter()
    parameter_reads = APIRouter()

    @scan.post("/api/clothes/scan")
    async def scan_clothes(request: AvatarScopedConnectionRequest) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(workflow().scan_clothes, request)
        except RuntimeError as exc:
            raise to_http_exception(exc) from exc

    @generate_fx.post("/api/clothes/generate-fx")
    async def generate_clothing_fx(request: AvatarScopedConnectionRequest) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(workflow().generate_clothing_fx, request)
        except RuntimeError as exc:
            raise to_http_exception(exc) from exc

    @parameter_reads.post("/api/parameters/scan")
    async def scan_avatar_parameters(request: AvatarScopedConnectionRequest) -> dict[str, Any]:
        return await asyncio.to_thread(parameters.scan_avatar_parameters_sync, request)

    @parameter_reads.post("/api/parameters/optimize")
    async def optimize_avatar_parameters(request: AvatarScopedConnectionRequest) -> dict[str, Any]:
        return await asyncio.to_thread(parameters.optimize_avatar_parameters_sync, request)

    return WardrobeHttpRoutes(scan, generate_fx, parameter_reads)
