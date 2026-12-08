from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request

from agent_skill_registry import AgentSkillRegistryService
from backend.application.external_agent import ExternalAgentRequests
from backend.approval.audit import AuditService
from backend.external.config import ExternalConfigStore
from backend.skills.packages import SkillPackages
from backend.tools.contracts import AgentGatewayError
from backend.transport.auth import authenticate_agent_request
from backend.transport.errors import runtime_http_error
from backend.transport.http.skills import skill_package_error_response
from dashboard_api_models import AgentSessionRequest, AgentToolRequest


def build_external_catalog_router(
    config: ExternalConfigStore, skills: AgentSkillRegistryService, *, manifest: Callable[[str], dict[str, Any]],
    tool_registry: Callable[..., dict[str, Any]], health: Callable[[], dict[str, Any]],
) -> APIRouter:
    router = APIRouter()

    @router.get("/api/app/tools/registry")
    def read_app_tool_registry(exposure_layer: Literal["planning", "execution"] = "execution") -> dict[str, Any]:
        return tool_registry(exposure_layer=exposure_layer)

    @router.get("/api/agent/manifest")
    def read_agent_manifest(request: Request, exposure_layer: Literal["planning", "execution"] = "planning") -> dict[str, Any]:
        authenticate_agent_request(request, config, allow_disabled=True)
        return manifest(exposure_layer)

    @router.get("/api/agent/tools/registry")
    def read_agent_tool_registry(request: Request, exposure_layer: Literal["planning", "execution"] = "planning") -> dict[str, Any]:
        authenticate_agent_request(request, config, allow_disabled=True)
        return tool_registry(exposure_layer=exposure_layer)

    @router.get("/api/agent/health")
    def read_agent_health(request: Request) -> dict[str, Any]:
        authenticate_agent_request(request, config, allow_disabled=True)
        return health()

    @router.get("/api/agent/skills")
    def read_agent_skills(request: Request, exposure_layer: Literal["planning", "execution"] = "planning") -> dict[str, Any]:
        authenticate_agent_request(request, config, allow_disabled=True)
        return skills.build_skill_registry(exposure_layer=exposure_layer)

    @router.get("/api/agent/skills/check")
    def read_agent_skills_check(request: Request) -> dict[str, Any]:
        authenticate_agent_request(request, config, allow_disabled=True)
        return skills.check_skill_registry()

    @router.post("/api/agent/session")
    def create_agent_session(request: Request, session_request: AgentSessionRequest) -> dict[str, Any]:
        authenticate_agent_request(request, config, allow_disabled=True)
        return {"ok": True, "agentName": session_request.agent_name, "manifest": manifest("planning")}

    return router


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


def build_external_logs_router(config: ExternalConfigStore, audit: AuditService) -> APIRouter:
    router = APIRouter()

    @router.get("/api/agent/logs")
    def read_agent_logs(request: Request, limit: int = 100) -> dict[str, Any]:
        authenticate_agent_request(request, config, allow_disabled=False)
        logs = audit.recent_audit_logs(limit=limit)
        return {"ok": True, "logs": logs, "count": len(logs)}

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
