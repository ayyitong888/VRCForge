from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request

from agent_skill_registry import AgentSkillRegistryService
from backend.application.external_agent import ExternalAgentRequests
from backend.external.config import ExternalConfigStore
from backend.skills.packages import SkillPackages
from backend.tools.contracts import AgentGatewayError
from backend.transport.auth import authenticate_agent_request
from backend.transport.errors import runtime_http_error
from backend.transport.http.skills import skill_package_error_response
from dashboard_api_models import AgentToolRequest


def build_external_packages_router(config: ExternalConfigStore, packages: SkillPackages) -> APIRouter:
    router = APIRouter()

    @router.get("/api/agent/skill-packages")
    def read_agent_skill_packages(request: Request) -> dict[str, Any]:
        authenticate_agent_request(request, config, allow_disabled=True)
        try:
            return packages.list_skill_packages_sync({})
        except Exception as exc:
            raise skill_package_error_response(exc) from exc

    return router


def build_external_skills_router(config: ExternalConfigStore, registry: AgentSkillRegistryService) -> APIRouter:
    router = APIRouter()

    @router.get("/api/agent/skills")
    def read_agent_skills(request: Request, exposure_layer: Literal["planning", "execution"] = "planning") -> dict[str, Any]:
        authenticate_agent_request(request, config, allow_disabled=True)
        return registry.build_skill_registry(exposure_layer=exposure_layer)

    @router.get("/api/agent/skills/check")
    def read_agent_skills_check(request: Request) -> dict[str, Any]:
        authenticate_agent_request(request, config, allow_disabled=True)
        return registry.check_skill_registry()

    return router


def build_external_tools_router(config: ExternalConfigStore, actions: ExternalAgentRequests) -> APIRouter:
    router = APIRouter()

    def authenticate_agent_approval_request(request: Request):
        try:
            return actions.transactions.authenticate_approval(
                headers=dict(request.headers),
                query_params=dict(request.query_params),
                client_host=request.client.host if request.client else "",
            )
        except AgentGatewayError as exc:
            raise runtime_http_error("approval_request_failed", exc.status_code, exc) from exc

    @router.post("/api/agent/tool/{tool_name}")
    async def call_agent_tool(tool_name: str, request: Request, tool_request: AgentToolRequest) -> dict[str, Any]:
        authenticate_agent_request(request, config, allow_disabled=False)
        try:
            return await actions.call_scoped_tool(tool_name, dict(tool_request.params or {}), tool_request.agent_name)
        except AgentGatewayError as exc:
            if exc.failure_phase == "external_mcp_project_scope_validation" and exc.external_error.get("status") == "not_executed":
                raise HTTPException(status_code=exc.status_code, detail=exc.external_error) from exc
            raise runtime_http_error("internal_error", exc.status_code, exc) from exc

    @router.get("/api/agent/approvals")
    def read_agent_approvals(request: Request) -> dict[str, Any]:
        authenticate_agent_request(request, config, allow_disabled=False)
        approvals = actions.transactions.list_approvals()
        return {"ok": True, "approvals": approvals, "count": len(approvals)}

    @router.post("/api/agent/approvals/{approval_id}/approve")
    async def approve_agent_approval(approval_id: str, request: Request) -> dict[str, Any]:
        authenticate_agent_approval_request(request)
        try:
            return await actions.approve(approval_id)
        except AgentGatewayError as exc:
            raise runtime_http_error("approval_request_failed", exc.status_code, exc) from exc

    @router.post("/api/agent/approvals/{approval_id}/reject")
    async def reject_agent_approval(approval_id: str, request: Request) -> dict[str, Any]:
        authenticate_agent_approval_request(request)
        try:
            return await actions.reject(approval_id)
        except AgentGatewayError as exc:
            raise runtime_http_error("approval_request_failed", exc.status_code, exc) from exc

    return router
