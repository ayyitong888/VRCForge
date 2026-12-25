"""Interrupted apply recovery HTTP routes."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from dashboard_api_models import InterruptedApplyRecoveryResolveRequest
from backend.approval.recovery import AgentCheckpointRecoveryService
from backend.tools.contracts import AgentGatewayError
from backend.transport.errors import runtime_http_error


def build_router(
    recovery: AgentCheckpointRecoveryService, *,
    recheck, request_restore, broadcast_goal_state, broadcast_recoveries,
) -> APIRouter:
    router = APIRouter()

    @router.get("/api/app/recoveries")
    def app_list_interrupted_apply_recoveries(projectRoot: str = "", limit: int = 50, includeResolved: bool = False) -> dict[str, Any]:
        return recovery.list_interrupted_apply_recoveries(
            {"projectRoot": projectRoot, "limit": limit, "includeResolved": includeResolved}
        )

    @router.post("/api/app/recoveries/{recovery_id}/preview")
    def app_preview_interrupted_apply_recovery(recovery_id: str) -> dict[str, Any]:
        payload = recovery.preview_interrupted_apply_recovery({"recoveryId": recovery_id})
        if not payload.get("ok"):
            raise HTTPException(status_code=404, detail=payload.get("error") or "Interrupted apply recovery was not found.")
        return payload

    @router.post("/api/app/recoveries/{recovery_id}/recheck")
    def app_recheck_interrupted_apply_recovery(recovery_id: str) -> dict[str, Any]:
        try:
            return recheck({"recoveryId": recovery_id})
        except AgentGatewayError as exc:
            raise runtime_http_error("checkpoint_request_failed", exc.status_code, exc) from exc

    @router.post("/api/app/recoveries/{recovery_id}/restore")
    async def app_request_restore_interrupted_apply_recovery(recovery_id: str) -> dict[str, Any]:
        try:
            payload = await request_restore(recovery_id)
        except ValueError as exc:
            raise runtime_http_error("checkpoint_request_failed", 400, exc) from exc
        except AgentGatewayError as exc:
            raise runtime_http_error("checkpoint_request_failed", exc.status_code, exc) from exc
        except LookupError as exc:
            raise runtime_http_error("checkpoint_request_failed", 404, exc) from exc
        denied_goal = payload.get("goalDelivery")
        if denied_goal is not None:
            await broadcast_goal_state({})
        return payload

    @router.post("/api/app/recoveries/{recovery_id}/resolve")
    async def app_request_resolve_interrupted_apply_recovery(
        recovery_id: str, request: InterruptedApplyRecoveryResolveRequest,
    ) -> dict[str, Any]:
        payload = recovery.dismiss_apply_recovery_reminder(recovery_id, note=str(request.note or ""))
        if payload is None:
            raise HTTPException(status_code=404, detail="Interrupted apply recovery was not found.")
        await broadcast_recoveries(recovery.list_interrupted_apply_recoveries())
        return payload

    @router.post("/api/app/recoveries/{recovery_id}/incident-bundle")
    def app_export_interrupted_apply_incident_bundle(recovery_id: str) -> dict[str, Any]:
        payload = recovery.export_interrupted_apply_incident_bundle({"recoveryId": recovery_id})
        if not payload.get("ok"):
            raise HTTPException(status_code=404, detail=payload.get("error") or "Interrupted apply recovery was not found.")
        return payload

    return router
