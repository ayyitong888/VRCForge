"""HTTP endpoints for package installation diagnostics and planning."""

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter

from dashboard_api_models import PackageInstallDiagnosticsRequest, PackageInstallPlanRequest
from package_install_workflow_service import PackageInstallWorkflowService


def build_packages_router(workflow: Callable[[], PackageInstallWorkflowService]) -> APIRouter:
    router = APIRouter()

    @router.post("/api/app/package-install/diagnose")
    def app_package_install_diagnostics(request: PackageInstallDiagnosticsRequest) -> dict[str, Any]:
        return workflow().diagnose_install(request.model_dump(by_alias=True))

    @router.post("/api/app/package-install/plan")
    def app_package_install_plan(request: PackageInstallPlanRequest) -> dict[str, Any]:
        return workflow().plan_install(request.model_dump(by_alias=True))

    return router
