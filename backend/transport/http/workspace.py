"""HTTP entry points for workspace health, bootstrap, updates and snapshots."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Request

from app_update_service import AppUpdateService, UpdateChannel
from backend.application import workspace
from backend.transport.auth import DashboardAuth


def build_health_router(snapshots: workspace.WorkspaceSnapshots, auth: DashboardAuth) -> APIRouter:
    router = APIRouter()

    @router.get("/api/health")
    def read_health(request: Request) -> dict[str, Any]:
        if not auth.health_request_has_app_auth(request):
            return snapshots.build_public_health_payload()
        return snapshots.build_full_health_payload()

    return router


def build_bootstrap_router(snapshots: workspace.WorkspaceSnapshots) -> APIRouter:
    router = APIRouter()

    @router.get("/api/app/bootstrap")
    def read_agentic_app_bootstrap(
        refreshProjects: bool = False,  # noqa: N803 - query param is camelCase for the app API.
        deferAgentCatalog: bool = False,  # noqa: N803 - query param is camelCase for the app API.
        includeContinuations: bool = True,  # noqa: N803
    ) -> dict[str, Any]:
        return snapshots.build_agentic_app_bootstrap_payload(
            refresh_projects=refreshProjects,
            defer_agent_catalog=deferAgentCatalog,
            include_continuations=includeContinuations,
        )

    return router


def build_workspace_router(
    snapshots: workspace.WorkspaceSnapshots, update_service: Callable[[], AppUpdateService],
) -> APIRouter:
    router = APIRouter()

    @router.get("/api/app/update")
    async def check_agentic_app_update(
        refresh: bool = False, channel: UpdateChannel | None = None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(update_service().check, refresh=refresh, channel=channel)

    @router.get("/api/app/workspace/diff")
    def read_workspace_diff(root: str = "", includePatch: bool = False) -> dict[str, Any]:
        return workspace.build_workspace_diff_summary(root, include_patch=includePatch)

    @router.get("/api/app/runtime/snapshot")
    async def read_app_runtime_snapshot(
        sessionId: str = "",
        projectRoot: str = "",
        includePatch: bool = False,
        globalOnly: bool = False,
    ) -> dict[str, Any]:
        return await snapshots.read_runtime_view(sessionId, projectRoot, includePatch)

    return router
