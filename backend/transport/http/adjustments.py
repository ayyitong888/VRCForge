"""Adjustment checkpoint HTTP routes."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from dashboard_api_models import (
    AdjustmentCheckpointCreateRequest,
    AdjustmentCheckpointOverwriteRequest,
    AdjustmentCheckpointSelectRequest,
    AdjustmentCheckpointUpdateRequest,
)
from backend.approval.recovery import AgentCheckpointRecoveryService
from backend.tools.contracts import AgentGatewayError
from backend.transport.errors import runtime_http_error


def build_router(
    recovery: AgentCheckpointRecoveryService, *,
    apply_restore, request_restore,
) -> APIRouter:
    router = APIRouter()

    @router.get("/api/app/adjustment-checkpoints")
    def app_list_adjustment_checkpoints(kind: str = "", projectRoot: str = "", avatarPath: str = "", limit: int = 50, includeDeleted: bool = False) -> dict[str, Any]:
        return recovery.list_adjustment_checkpoints({"kind": kind, "projectRoot": projectRoot, "avatarPath": avatarPath, "limit": limit, "includeDeleted": includeDeleted})

    @router.post("/api/app/adjustment-checkpoints")
    def app_create_adjustment_checkpoint(request: AdjustmentCheckpointCreateRequest) -> dict[str, Any]:
        try:
            payload = recovery.create_adjustment_checkpoint(request.model_dump(by_alias=True, exclude_none=True))
        except AgentGatewayError as exc:
            raise runtime_http_error("checkpoint_request_failed", exc.status_code, exc) from exc
        if not payload.get("ok"):
            raise HTTPException(status_code=400, detail=payload.get("error") or "Adjustment checkpoint could not be created.")
        return payload

    @router.get("/api/app/adjustment-checkpoints/selection")
    def app_get_selected_adjustment_checkpoints(kind: str = "", compareGroup: str = "") -> dict[str, Any]:
        return recovery.get_selected_adjustment_checkpoints({"kind": kind, "compareGroup": compareGroup})

    @router.get("/api/app/adjustment-checkpoints/{entry_id}")
    def app_get_adjustment_checkpoint(entry_id: str) -> dict[str, Any]:
        payload = recovery.get_adjustment_checkpoint(entry_id)
        if not payload.get("ok"):
            raise HTTPException(status_code=404, detail=payload.get("error") or "Adjustment checkpoint was not found.")
        return payload

    @router.put("/api/app/adjustment-checkpoints/{entry_id}")
    def app_update_adjustment_checkpoint(entry_id: str, request: AdjustmentCheckpointUpdateRequest) -> dict[str, Any]:
        try:
            payload = recovery.update_adjustment_checkpoint(entry_id, request.model_dump(by_alias=True, exclude_none=True))
        except AgentGatewayError as exc:
            raise runtime_http_error("checkpoint_request_failed", exc.status_code, exc) from exc
        if not payload.get("ok"):
            raise HTTPException(status_code=404, detail=payload.get("error") or "Adjustment checkpoint was not found.")
        return payload

    @router.delete("/api/app/adjustment-checkpoints/{entry_id}")
    def app_delete_adjustment_checkpoint(entry_id: str, hardDelete: bool = False) -> dict[str, Any]:
        payload = recovery.delete_adjustment_checkpoint(entry_id, {"hardDelete": hardDelete})
        if not payload.get("ok"):
            raise HTTPException(status_code=404, detail=payload.get("error") or "Adjustment checkpoint was not found.")
        return payload

    @router.post("/api/app/adjustment-checkpoints/{entry_id}/select")
    def app_select_adjustment_checkpoint(entry_id: str, request: AdjustmentCheckpointSelectRequest) -> dict[str, Any]:
        try:
            payload = recovery.select_adjustment_checkpoint(entry_id, request.model_dump(by_alias=True, exclude_none=True))
        except AgentGatewayError as exc:
            raise runtime_http_error("checkpoint_request_failed", exc.status_code, exc) from exc
        if not payload.get("ok"):
            raise HTTPException(status_code=404, detail=payload.get("error") or "Adjustment checkpoint was not found.")
        return payload

    @router.post("/api/app/adjustment-checkpoints/{entry_id}/overwrite")
    def app_overwrite_adjustment_checkpoint(entry_id: str, request: AdjustmentCheckpointOverwriteRequest) -> dict[str, Any]:
        try:
            payload = recovery.overwrite_adjustment_checkpoint(entry_id, request.model_dump(by_alias=True, exclude_none=True))
        except AgentGatewayError as exc:
            raise runtime_http_error("checkpoint_request_failed", exc.status_code, exc) from exc
        if not payload.get("ok"):
            raise HTTPException(status_code=400, detail=payload.get("error") or "Adjustment checkpoint could not be overwritten.")
        return payload

    @router.post("/api/app/adjustment-checkpoints/{entry_id}/apply")
    async def app_apply_adjustment_checkpoint(entry_id: str) -> dict[str, Any]:
        try:
            return await apply_restore(entry_id)
        except AgentGatewayError as exc:
            raise runtime_http_error("checkpoint_request_failed", exc.status_code, exc) from exc
        except ValueError as exc:
            raise runtime_http_error("checkpoint_request_failed", 400, exc) from exc

    @router.post("/api/app/adjustment-checkpoints/{entry_id}/preview")
    def app_preview_adjustment_checkpoint_restore(entry_id: str) -> dict[str, Any]:
        payload = recovery.preview_restore_adjustment_checkpoint(entry_id)
        if not payload.get("ok"):
            raise HTTPException(status_code=400, detail=payload.get("error") or "Adjustment checkpoint is not restorable.")
        return payload

    @router.post("/api/app/adjustment-checkpoints/{entry_id}/restore")
    async def app_request_restore_adjustment_checkpoint(entry_id: str) -> dict[str, Any]:
        try:
            return await request_restore(entry_id)
        except AgentGatewayError as exc:
            raise runtime_http_error("checkpoint_request_failed", exc.status_code, exc) from exc
        except ValueError as exc:
            raise runtime_http_error("checkpoint_request_failed", 400, exc) from exc

    return router
