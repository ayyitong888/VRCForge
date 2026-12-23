"""Checkpoint HTTP routes."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from backend.tools.contracts import AgentGatewayError
from backend.transport.errors import runtime_http_error


def build_router(*, list_checkpoints, preview_restore_checkpoint, request_restore_checkpoint) -> APIRouter:
    router = APIRouter()

    @router.get("/api/app/checkpoints")
    def app_list_checkpoints(projectRoot: str = "", limit: int = 50) -> dict[str, Any]:
        return list_checkpoints({"projectRoot": projectRoot, "limit": limit})

    @router.post("/api/app/checkpoints/{checkpoint_id}/preview")
    def app_preview_restore_checkpoint(checkpoint_id: str, history: bool = False) -> dict[str, Any]:
        return preview_restore_checkpoint({"checkpointId": checkpoint_id, **({"restoreMode": "history"} if history else {})})

    @router.post("/api/app/checkpoints/{checkpoint_id}/restore")
    async def app_request_restore_checkpoint(checkpoint_id: str, history: bool = False) -> dict[str, Any]:
        try:
            return await request_restore_checkpoint(checkpoint_id, history=True) if history else await request_restore_checkpoint(checkpoint_id)
        except AgentGatewayError as exc:
            raise runtime_http_error("checkpoint_request_failed", exc.status_code, exc) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return router


def build_archive_router(*, archive_usage) -> APIRouter:
    router = APIRouter()

    @router.get("/api/app/checkpoint-archive-usage")
    def app_checkpoint_archive_usage() -> dict[str, Any]:
        return archive_usage()

    return router
