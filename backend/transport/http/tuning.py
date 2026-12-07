"""HTTP endpoints for Avatar tuning and local presets."""

from __future__ import annotations

import asyncio
from functools import wraps
from typing import Any, Callable

from fastapi import APIRouter

from avatar_tuning_workflow_service import AvatarTuningError
from backend.transport.errors import runtime_http_error, to_http_exception
from backend.workspace.connection import build_agent_dashboard_request
from backend.unity import tuning
from dashboard_api_models import (
    AvatarBlendshapeListRequest,
    AvatarSceneScanRequest,
    DashboardRequest,
    DashboardStateRequest,
    TuningLocksAiSelectRequest,
    TuningLocksUpdateRequest,
    TuningPresetCreateRequest,
    TuningPresetDuplicateRequest,
    TuningPresetRenameRequest,
)


# Kept in registration order around the supervised write endpoints.
app_avatars = APIRouter()
avatar_reads = APIRouter()
history = APIRouter()
presets = APIRouter()
preset_management = APIRouter()


def with_tuning_http_errors[**P, R](operation: Callable[P, R]) -> Callable[P, R]:
    """Preserve the error contract of the HTTP and registered tool adapters."""
    @wraps(operation)
    def call(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return operation(*args, **kwargs)
        except RuntimeError as exc:
            raise to_http_exception(exc) from exc

    return call


@app_avatars.post("/api/app/avatars")
def app_list_avatars(request: DashboardStateRequest) -> dict[str, Any]:
    params = request.model_dump(by_alias=True)
    return tuning.AVATAR_TUNING_WORKFLOWS.read_avatars(build_agent_dashboard_request(params))


@avatar_reads.post("/api/scene/avatars")
async def read_scene_avatars(request: AvatarSceneScanRequest) -> dict[str, Any]:
    return await asyncio.to_thread(tuning.AVATAR_TUNING_WORKFLOWS.scan_scene_avatars, request)


@avatar_reads.post("/api/avatars")
async def read_avatars(request: DashboardRequest) -> dict[str, Any]:
    return await asyncio.to_thread(tuning.AVATAR_TUNING_WORKFLOWS.read_avatars, request)


@avatar_reads.post("/api/avatar/blendshapes")
async def read_avatar_blendshapes(request: AvatarBlendshapeListRequest) -> dict[str, Any]:
    return await asyncio.to_thread(tuning.AVATAR_TUNING_WORKFLOWS.read_avatar_blendshapes, request)


@avatar_reads.post("/api/pipeline/plan")
async def build_pipeline_plan(request: DashboardRequest) -> dict[str, Any]:
    return await asyncio.to_thread(tuning.AVATAR_TUNING_WORKFLOWS.plan_face_tuning, request)


@history.get("/api/tuning/history")
def read_tuning_history(avatar_path: str | None = None) -> dict[str, Any]:
    return tuning.AVATAR_TUNING_WORKFLOWS.list_tuning_history(avatar_path)


@presets.get("/api/tuning/presets")
def read_tuning_presets(avatar_path: str | None = None) -> dict[str, Any]:
    return tuning.AVATAR_TUNING_WORKFLOWS.list_tuning_presets(avatar_path)


async def _run_avatar_tuning_local_store_write(
    handler: Callable[..., dict[str, Any]],
    *args: Any,
    map_all_runtime_errors: bool = False,
) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(handler, *args)
    except AvatarTuningError as exc:
        raise runtime_http_error("internal_error", exc.status_code, exc) from exc
    except RuntimeError as exc:
        if map_all_runtime_errors:
            raise to_http_exception(exc) from exc
        raise


@presets.post("/api/tuning/presets")
async def create_tuning_preset(request: TuningPresetCreateRequest) -> dict[str, Any]:
    return await _run_avatar_tuning_local_store_write(
        tuning.AVATAR_TUNING_WORKFLOWS.create_tuning_preset,
        request,
        map_all_runtime_errors=True,
    )


@preset_management.post("/api/tuning/presets/{preset_id}/rename")
async def rename_tuning_preset(preset_id: str, request: TuningPresetRenameRequest) -> dict[str, Any]:
    return await _run_avatar_tuning_local_store_write(
        tuning.AVATAR_TUNING_WORKFLOWS.rename_tuning_preset,
        preset_id,
        request,
        map_all_runtime_errors=True,
    )


@preset_management.post("/api/tuning/presets/{preset_id}/duplicate")
async def duplicate_tuning_preset(preset_id: str, request: TuningPresetDuplicateRequest) -> dict[str, Any]:
    return await _run_avatar_tuning_local_store_write(
        tuning.AVATAR_TUNING_WORKFLOWS.duplicate_tuning_preset,
        preset_id,
        request,
        map_all_runtime_errors=True,
    )


@preset_management.post("/api/tuning/presets/{preset_id}/delete")
async def delete_tuning_preset(preset_id: str) -> dict[str, Any]:
    return await _run_avatar_tuning_local_store_write(
        tuning.AVATAR_TUNING_WORKFLOWS.delete_tuning_preset,
        preset_id,
    )


@preset_management.get("/api/tuning/locks")
def read_tuning_locks(avatar_path: str | None = None) -> dict[str, Any]:
    return tuning.AVATAR_TUNING_WORKFLOWS.read_tuning_locks(avatar_path)


@preset_management.post("/api/tuning/locks")
async def update_tuning_locks(request: TuningLocksUpdateRequest) -> dict[str, Any]:
    return await _run_avatar_tuning_local_store_write(
        tuning.AVATAR_TUNING_WORKFLOWS.update_tuning_locks,
        request,
    )


@preset_management.post("/api/tuning/locks/ai-select")
async def ai_select_tuning_locks(request: TuningLocksAiSelectRequest) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(tuning.AVATAR_TUNING_WORKFLOWS.ai_select_tuning_locks, request)
    except AvatarTuningError as exc:
        raise to_http_exception(exc) from exc
