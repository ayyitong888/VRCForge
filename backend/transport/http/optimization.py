"""HTTP endpoints for avatar validation, Build & Test readiness and optimization workflows."""

import mimetypes
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from backend.application.diagnostics import ValidationDiagnostics
from backend.tools.contracts import AgentGatewayError
from backend.transport.errors import runtime_http_error
from dashboard_api_models import (
    BuildTestReadinessRequest, OptimizationApplyRequest, OptimizationPlanRequest,
    OptimizationToolRequest, OptimizationValidationDeltaRequest, ValidationReportRequest,
)
from optimization_workflow_service import OptimizationWorkflowService


def build_validation_router(diagnostics: Callable[[], ValidationDiagnostics]) -> APIRouter:
    router = APIRouter()

    @router.post("/api/app/validation/report")
    def app_validation_report(request: ValidationReportRequest) -> dict[str, Any]:
        return diagnostics().build_validation_report_sync(request.model_dump(by_alias=True))

    @router.post("/api/app/build-test/readiness")
    def app_build_test_readiness(request: BuildTestReadinessRequest) -> dict[str, Any]:
        return diagnostics().build_test_readiness_sync(request.model_dump(by_alias=True))

    return router


def build_optimization_router(
    workflow: Callable[[], OptimizationWorkflowService], *, broadcast_approvals: Callable[[], Awaitable[None]],
) -> APIRouter:
    router = APIRouter()

    @router.post("/api/app/optimization/plan")
    def app_optimization_plan(request: OptimizationPlanRequest) -> dict[str, Any]:
        return workflow().build_plan(request.model_dump(by_alias=True))

    @router.post("/api/app/optimization/tool")
    def app_optimization_tool(request: OptimizationToolRequest) -> dict[str, Any]:
        params = request.model_dump(by_alias=True)
        tool_name = str(params.pop("tool", "") or "")
        return workflow().build_tool(tool_name, params)

    @router.post("/api/app/optimization/apply-request")
    async def app_optimization_apply_request(request: OptimizationApplyRequest) -> dict[str, Any]:
        params = request.model_dump(by_alias=True)
        try:
            payload = workflow().request_apply(
                params,
                agent_name="desktop-agent",
            )
        except (AgentGatewayError, ValueError) as exc:
            status_code = exc.status_code if isinstance(exc, AgentGatewayError) else 400
            raise runtime_http_error("workflow_request_failed", status_code, exc) from exc
        if not payload.get("ok"):
            raise HTTPException(status_code=400, detail=payload)
        await broadcast_approvals()
        return payload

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
