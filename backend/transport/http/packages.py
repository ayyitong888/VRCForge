"""HTTP endpoints for package installation diagnostics, planning and approval."""

from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, HTTPException

from dashboard_api_models import PackageInstallDiagnosticsRequest, PackageInstallPlanRequest
from package_install_workflow_service import PackageInstallWorkflowService


def build_packages_router(
    workflow: Callable[[], PackageInstallWorkflowService], *, broadcast_approvals: Callable[[], Awaitable[None]],
) -> APIRouter:
    router = APIRouter()

    @router.post("/api/app/package-install/diagnose")
    def app_package_install_diagnostics(request: PackageInstallDiagnosticsRequest) -> dict[str, Any]:
        return workflow().diagnose_install(request.model_dump(by_alias=True))

    @router.post("/api/app/package-install/plan")
    def app_package_install_plan(request: PackageInstallPlanRequest) -> dict[str, Any]:
        return workflow().plan_install(request.model_dump(by_alias=True))

    @router.post("/api/app/package-install/request")
    async def app_package_install_request(request: PackageInstallPlanRequest) -> dict[str, Any]:
        payload = workflow().request_install(
            request.model_dump(by_alias=True),
            agent_name="desktop-agent",
        )
        if not payload.get("ok"):
            raise HTTPException(status_code=400, detail=payload)
        await broadcast_approvals()
        return payload

    return router
