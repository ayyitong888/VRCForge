"""Doctor, diagnostics and local support HTTP endpoints."""
from __future__ import annotations

import asyncio
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from backend.application.chats import read_request_details
from backend.application.diagnostics import Diagnostics, TraceLoggingRequiresDeveloperOptions
from backend.transport.auth import DashboardAuth
from backend.transport.errors import http_error_detail, runtime_http_error
from dashboard_api_models import DiagnosticsConfigRequest, DoctorFixRequest, SupportBundleRequest, SupportFeedbackPreviewRequest, UnityMcpRepairRequest
from doctor_service import DoctorServiceError


UnityStatus = Literal["ok", "warning", "error", "unknown"]
UnityNotice = Literal["checking", "unavailable", "blocked", "none"]


class RequestDetailsQuery(BaseModel):
    chatId: str
    sessionId: str
    projectPath: str
    clientTurnId: str
    localDispatchId: str = ""
    export: bool = False


class SidebarReceipt(BaseModel):
    requestId: str
    projectPath: str
    panel: Literal["visible", "collapsed", "hidden", "different_project"]
    previousStatus: UnityStatus | None = None
    currentStatus: UnityStatus | None = None
    previousNotice: UnityNotice | None = None
    currentNotice: UnityNotice | None = None


def build_router(diagnostics: Diagnostics, auth: DashboardAuth) -> APIRouter:
    router = APIRouter()

    @router.get("/api/app/doctor")
    def read_agentic_app_doctor(projectPath: str | None = None) -> dict[str, Any]:
        return diagnostics.read_agentic_app_doctor(projectPath)

    @router.post("/api/app/doctor/sidebar")
    async def acknowledge_doctor_sidebar(request: Request, receipt: SidebarReceipt) -> dict[str, bool]:
        if auth.request_transport_component(request) != "ipc":
            raise HTTPException(status_code=403, detail="A desktop sidebar receipt is required.")
        return {"ok": diagnostics.sidebar.acknowledge(receipt.model_dump(exclude_none=True))}

    @router.post("/api/app/doctor/unity-mcp/repair")
    async def repair_agentic_app_unity_mcp(request: UnityMcpRepairRequest) -> dict[str, Any]:
        return await diagnostics.repair_agentic_app_unity_mcp(request)

    @router.post("/api/app/doctor/fix/{check_id}")
    async def fix_agentic_app_doctor_check(check_id: str, request: DoctorFixRequest) -> dict[str, Any]:
        await diagnostics.logs.emit_log_async(
            "info",
            "doctor",
            "Doctor repair requested.",
            {"checkId": check_id, "mode": request.mode},
        )
        try:
            result = await asyncio.to_thread(
                diagnostics._run_doctor_fix_sync,
                check_id,
                request.mode,
                project_path=request.project_path,
            )
        except DoctorServiceError as exc:
            await diagnostics.logs.emit_log_async(
                "warn" if exc.status_code < 500 else "error",
                "doctor",
                "Doctor repair was not applied.",
                {"checkId": check_id, "mode": request.mode, "statusCode": exc.status_code},
            )
            raise HTTPException(status_code=exc.status_code, detail=http_error_detail(exc)) from exc
        result_status = str(result.get("status") or "failed")
        audit_level = (
            "success"
            if result_status in {"healthy", "repaired"}
            else "error"
            if result_status in {"failed", "error"}
            else "warn"
        )
        await diagnostics.logs.emit_log_async(
            audit_level,
            "doctor",
            "Doctor repair finished." if audit_level == "success" else "Doctor repair requires follow-up.",
            {
                "checkId": check_id,
                "mode": request.mode,
                "status": result.get("status"),
                "changed": bool(result.get("changed")),
            },
        )
        return result

    @router.post("/api/app/diagnostics/requests")
    def provider_requests(query: RequestDetailsQuery):
        from fastapi.responses import JSONResponse

        return JSONResponse(read_request_details(query, diagnostics), headers={"Cache-Control": "no-store"})

    @router.get("/api/app/diagnostics")
    def read_app_diagnostics() -> dict[str, Any]:
        return diagnostics.settings.diagnostics_state()

    @router.post("/api/app/diagnostics")
    async def update_app_diagnostics(request: DiagnosticsConfigRequest) -> dict[str, Any]:
        try:
            payload = await asyncio.to_thread(diagnostics.settings.update_app_diagnostics_guarded, request)
        except TraceLoggingRequiresDeveloperOptions as exc:
            raise runtime_http_error("config_request_failed", 409, exc) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Unsupported diagnostic log level.") from exc
        await diagnostics.logs.emit_log_async(
            "success",
            "diagnostics",
            "Diagnostics settings updated.",
            {"debugLogging": payload["debugLogging"], "logLevel": payload["logLevel"]},
        )
        return payload

    @router.post("/api/app/support-bundle")
    def create_app_support_bundle(request: SupportBundleRequest) -> dict[str, Any]:
        return diagnostics.build_support_bundle(request)

    @router.post("/api/app/support-feedback/preview")
    def preview_app_support_feedback(request: SupportFeedbackPreviewRequest) -> dict[str, Any]:
        """Build a redacted local draft; this route performs no external submission."""
        return diagnostics.archive.preview_feedback(request.model_dump(by_alias=True))

    @router.get("/api/app/support-feedback/bundle-preview")
    def preview_app_support_bundle() -> dict[str, Any]:
        """Return bounded, redacted excerpts from the newest local support bundle."""
        return diagnostics.archive.preview_bundle()

    return router
