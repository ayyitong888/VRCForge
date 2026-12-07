from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Request

from agent_skill_registry import AgentSkillRegistryService
from backend.external.config import ExternalConfigStore
from backend.skills.packages import SkillPackages
from backend.transport.auth import authenticate_agent_request
from backend.transport.http.skills import skill_package_error_response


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
