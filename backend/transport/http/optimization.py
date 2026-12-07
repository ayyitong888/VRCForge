"""Read-only HTTP endpoints for optimizer validation deltas and proofs."""

import mimetypes
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from backend.transport.errors import runtime_http_error
from dashboard_api_models import OptimizationValidationDeltaRequest
from optimization_workflow_service import OptimizationWorkflowService


def build_optimization_router(workflow: Callable[[], OptimizationWorkflowService]) -> APIRouter:
    router = APIRouter()

    @router.post("/api/app/optimization/validation-delta")
    def app_optimization_validation_delta(request: OptimizationValidationDeltaRequest) -> dict[str, Any]:
        return workflow().build_validation_delta(
            request.model_dump(by_alias=True)
        )

    @router.get("/api/app/optimization/proofs")
    def app_optimization_proof_index(limit: int = 10) -> dict[str, Any]:
        return workflow().list_proofs(limit=limit)

    @router.get("/api/app/optimization/proofs/{run_id}")
    def app_optimization_proof_detail(run_id: str) -> dict[str, Any]:
        try:
            return workflow().read_proof(run_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Optimizer proof was not found.") from exc
        except ValueError as exc:
            raise runtime_http_error("workflow_request_failed", 400, exc) from exc

    @router.get("/api/app/optimization/proofs/{run_id}/screenshots/{stage}")
    def app_optimization_proof_screenshot(run_id: str, stage: str) -> FileResponse:
        try:
            path = workflow().proof_screenshot_path(run_id, stage)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Optimizer proof screenshot was not found.") from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail="Optimizer proof screenshot is outside the artifacts directory.") from exc
        except ValueError as exc:
            raise runtime_http_error("workflow_request_failed", 400, exc) from exc
        return FileResponse(path, media_type=mimetypes.guess_type(str(path))[0] or "application/octet-stream")

    return router
