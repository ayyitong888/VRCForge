"""HTTP endpoints for outfit inspection, import planning and approval."""

from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter

from backend.tools.contracts import AgentGatewayError
from backend.transport.errors import runtime_http_error
from dashboard_api_models import OutfitImportPlanRequest, OutfitPackageInspectRequest
from wardrobe_outfit_workflow_service import WardrobeOutfitWorkflowError, WardrobeOutfitWorkflowService


def build_outfits_router(
    workflow: Callable[[], WardrobeOutfitWorkflowService], *, broadcast_approvals: Callable[[], Awaitable[None]],
) -> APIRouter:
    router = APIRouter()

    @router.post("/api/app/outfit-packages/inspect")
    def app_outfit_package_inspect(request: OutfitPackageInspectRequest) -> dict[str, Any]:
        try:
            return workflow().inspect_outfit_package(
                request.model_dump(by_alias=True)
            )
        except WardrobeOutfitWorkflowError as exc:
            raise runtime_http_error("workflow_request_failed", exc.status_code, exc) from exc

    @router.post("/api/app/outfit-imports/plan")
    def app_outfit_import_plan(request: OutfitImportPlanRequest) -> dict[str, Any]:
        try:
            return workflow().plan_outfit_import(
                request.model_dump(by_alias=True)
            )
        except WardrobeOutfitWorkflowError as exc:
            raise runtime_http_error("workflow_request_failed", exc.status_code, exc) from exc

    @router.post("/api/app/outfit-imports/request")
    async def app_request_outfit_import(request: OutfitImportPlanRequest) -> dict[str, Any]:
        params = request.model_dump(by_alias=True)
        try:
            payload = workflow().request_outfit_import(
                params,
                agent_name="desktop-agent",
            )
        except (AgentGatewayError, WardrobeOutfitWorkflowError) as exc:
            raise runtime_http_error("workflow_request_failed", exc.status_code, exc) from exc
        await broadcast_approvals()
        return payload

    return router
