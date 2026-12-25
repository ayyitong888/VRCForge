"""Project discovery, selection, Editor launch and Unity connection endpoints."""

from __future__ import annotations

import asyncio
import hmac
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from backend.application.workspace import WorkspaceSnapshots
from backend.common.redaction import _redact_dashboard_text
from backend.diagnostics.logs import DashboardLogs
from backend.tools.contracts import AgentGatewayError
from backend.transport.auth import DashboardAuth, extract_bearer_token
from backend.transport.errors import runtime_http_error
from backend.transport.models import DesktopCreateProjectRequest, DesktopRegisterProjectManagersRequest, ProjectRecycleRequest
from backend.transport.ws import DashboardEventBus
from backend.unity import core_install
from backend.workspace import connection, processes, projects, selection
from dashboard_api_models import (
    ConnectionRequest, DashboardStateRequest, ProjectActionRequest, ProjectIndexScanRequest, ProjectInstallRequest, ProjectPrefsRequest,
)
from project_catalog_registration_service import ProjectCatalogRegistrationError
from project_lifecycle_service import ProjectPathExistsError
from unity_status_service import UnityStatusService
from vrchat_blendshape_agent import Settings


def build_readiness_router(workspace: WorkspaceSnapshots, events: DashboardEventBus) -> APIRouter:
    router = APIRouter()

    @router.post("/api/app/unity/readiness/refresh")
    async def refresh_app_unity_readiness(request: ProjectActionRequest | None = None) -> dict[str, Any]:
        project_root = None
        if request is not None and request.project_path is not None:
            project_path = request.project_path.strip()
            if not project_path or not Path(project_path).is_absolute():
                raise runtime_http_error("invalid_project_path", 422, message="An absolute Unity project path is required.")
            project_root = Path(project_path)
        return await workspace.refresh_unity_readiness(project_root, events.broadcast)

    return router


def build_project_prefs_router(prefs_path: Callable[[], Path], events: DashboardEventBus) -> APIRouter:
    router = APIRouter()

    @router.get("/api/app/projects/prefs")
    def read_project_prefs() -> dict[str, Any]:
        path = prefs_path()
        return {"ok": True, "path": str(path), **projects.load_project_prefs(path)}

    @router.post("/api/app/projects/prefs")
    async def write_project_prefs(request: ProjectPrefsRequest) -> dict[str, Any]:
        try:
            result = projects.save_project_prefs(
                prefs_path(), request.custom_projects, request.custom_paths, request.hidden_paths,
            )
        except ValueError as exc:
            raise runtime_http_error("workflow_request_failed", 422, exc) from exc
        except OSError as exc:
            raise runtime_http_error("workflow_request_failed", 500, exc, message=f"无法写入项目配置: {exc}") from exc
        await events.broadcast("projects", selection.PROJECT_SNAPSHOT_SELECTION.project_snapshot_payload(
            use_cache=True, refresh_async=False,
        ))
        return result

    return router


def build_project_index_router() -> APIRouter:
    router = APIRouter()

    @router.post("/api/app/project-index/scan")
    def app_project_index_scan(request: ProjectIndexScanRequest) -> dict[str, Any]:
        return projects.scan_project_index_sync(request.model_dump(by_alias=True))

    return router


def require_desktop_project_session(request: Request, auth: DashboardAuth) -> None:
    supplied = extract_bearer_token(request)
    if not auth.session_token or not hmac.compare_digest(supplied, auth.session_token):
        raise HTTPException(status_code=401, detail="A VRCForge app session is required.")
    if auth.request_transport_component(request) != "ipc":
        raise HTTPException(status_code=403, detail="Open the VRCForge desktop app to manage Unity projects.")


def build_projects_router(
    auth: DashboardAuth, events: DashboardEventBus, logs: DashboardLogs,
    locate_managers: Callable[[], list[dict[str, Any]]],
) -> APIRouter:
    router = APIRouter()

    @router.get("/api/projects")
    def read_projects() -> dict[str, Any]:
        return selection.PROJECT_SNAPSHOT_SELECTION.project_snapshot_payload(use_cache=True, refresh_async=False)

    @router.post("/api/projects/refresh")
    async def refresh_projects() -> dict[str, Any]:
        payload = await asyncio.to_thread(selection.PROJECT_SNAPSHOT_SELECTION.refresh_project_snapshot_cache_sync)
        await events.broadcast("projects", payload)
        await logs.emit_log_async("info", "project", "Project list refreshed.", {"count": len(payload["projects"])})
        return payload

    @router.get("/api/projects/create-options", include_in_schema=False)
    def desktop_create_project_options(request: Request) -> dict[str, Any]:
        require_desktop_project_session(request, auth)
        return projects.desktop_create_project_options()

    @router.post("/api/projects/create", include_in_schema=False)
    async def desktop_create_unity_project(request: Request, body: DesktopCreateProjectRequest) -> dict[str, Any]:
        require_desktop_project_session(request, auth)
        try:
            def progress(state: dict) -> None:
                events.broadcast_from_sync("packageProgress", {**state, "scope": "create", "requestId": body.requestId})

            return await projects.desktop_create_unity_project(
                body.name, body.parentPath, body.templatePath, locate_managers, logs,
                progress=progress if body.requestId else None,
            )
        except projects.DesktopProjectRequestError as exc:
            cause = exc.cause
            if isinstance(cause, ProjectPathExistsError):
                raise runtime_http_error("project_path_exists", 409, cause, message="The project destination is already in use.") from cause
            raise runtime_http_error("workflow_request_failed", 409, cause, message=_redact_dashboard_text(str(cause))) from cause

    @router.post("/api/projects/register-managers", include_in_schema=False)
    async def desktop_register_project_managers(request: Request, body: DesktopRegisterProjectManagersRequest) -> dict[str, Any]:
        require_desktop_project_session(request, auth)
        try:
            return await projects.desktop_register_project_managers(body.projectPath, locate_managers)
        except projects.DesktopProjectRequestError as exc:
            cause = exc.cause
            raise runtime_http_error("workflow_request_failed", 409, cause, message=_redact_dashboard_text(str(cause))) from cause

    return router


def build_project_recycle_router(
    auth: DashboardAuth, events: DashboardEventBus, logs: DashboardLogs,
    recycle: Callable[..., Awaitable[dict[str, Any]]],
    read_recoveries: Callable[[], dict[str, Any]],
) -> APIRouter:
    router = APIRouter()

    @router.post("/api/projects/recycle", include_in_schema=False)
    async def recycle_unity_project(request: Request, body: ProjectRecycleRequest) -> dict[str, Any]:
        supplied = extract_bearer_token(request)
        if not auth.session_token or not hmac.compare_digest(supplied, auth.session_token):
            raise HTTPException(status_code=401, detail="Project deletion requires a VRCForge app session.")
        if auth.request_transport_component(request) != "ipc":
            raise HTTPException(status_code=403, detail="Delete projects manually in the VRCForge desktop app.")
        try:
            result = await recycle(body.path, unregister_only=body.unregisterOnly)
        except (ValueError, OSError, ProjectCatalogRegistrationError, processes.UnityProcessDiscoveryUnavailable) as exc:
            raise runtime_http_error("workflow_request_failed", 409, exc, message=_redact_dashboard_text(str(exc))) from exc
        await logs.emit_log_async(
            "warn" if result.get("cleanupWarning") else "info", "project",
            result.get("cleanupWarning") or "Unity project removed.",
            {"projectPath": result["path"], "deletionMode": result["deletionMode"]},
        )
        await events.broadcast("agentRecoveries", read_recoveries())
        return result

    return router


def build_project_state_router(
    snapshot: Callable[[], dict[str, Any]], events: DashboardEventBus, logs: DashboardLogs,
) -> APIRouter:
    router = APIRouter()

    @router.post("/api/state")
    async def update_state(request: DashboardStateRequest) -> dict[str, Any]:
        try:
            await selection.update_selection(
                request.project_path, request.settings_path, request.unity_host, request.unity_port, request.unity_instance,
            )
        except ValueError as exc:
            raise runtime_http_error("config_request_failed", 400, exc) from exc
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"Unable to persist the selected Unity project: {exc}") from exc
        payload = snapshot()
        await events.broadcast("state", payload)
        await logs.emit_log_async("info", "dashboard", "Dashboard state updated.", {
            "projectPath": payload["selectedProjectPath"], "unityInstance": payload["unityInstance"],
        })
        return payload

    return router


def build_unity_connection_router(
    load_settings: Callable[[ConnectionRequest], Settings],
    status_service: UnityStatusService,
    snapshot: Callable[[], dict[str, Any]],
    events: DashboardEventBus,
    logs: DashboardLogs,
) -> APIRouter:
    router = APIRouter()

    @router.post("/api/projects/install")
    async def install_project(request: ProjectInstallRequest) -> dict[str, Any]:
        project_path = projects.resolve_target_project(request.project_path)
        await logs.emit_log_async("info", "project", "Installing VRCForge into Unity project.", {"projectPath": project_path})
        try:
            install_result = await core_install.install_project_core(project_path, launch_unity=request.launch_unity)
        except Exception as exc:  # noqa: BLE001
            await logs.emit_log_async("error", "project", "Project installation failed.", {"projectPath": project_path, "error": str(exc)})
            raise runtime_http_error("workflow_request_failed", 500, exc) from exc

        payload = {
            "ok": True,
            "projectPath": project_path,
            "output": install_result["summary"],
            "details": install_result,
        }
        await events.broadcast("projects", selection.PROJECT_SNAPSHOT_SELECTION.project_snapshot_payload(use_cache=True, refresh_async=False))
        await logs.emit_log_async("success", "project", "VRCForge installed into Unity project.", {"projectPath": project_path})
        return payload

    @router.post("/api/projects/open")
    async def open_project(request: ProjectActionRequest) -> dict[str, Any]:
        project_path = projects.resolve_target_project(request.project_path)
        try:
            result = await asyncio.to_thread(processes.open_unity_project_sync, {"projectPath": project_path}, select_in_app=True)
        except AgentGatewayError as exc:
            raise runtime_http_error("workflow_request_failed", exc.status_code, exc, message=_redact_dashboard_text(str(exc))) from exc
        await events.broadcast("state", snapshot())
        await logs.emit_log_async("info", "project", "Opened Unity project.", result)
        return result

    @router.post("/api/unity/status")
    async def read_unity_status(request: ConnectionRequest) -> dict[str, Any]:
        return await connection.unity_status(load_settings(request), status_service)

    @router.post("/api/unity/instances")
    async def read_unity_instances(request: ConnectionRequest) -> dict[str, Any]:
        return await connection.unity_instances(load_settings(request), status_service)

    @router.post("/api/unity/tools")
    async def read_unity_tools(request: ConnectionRequest) -> dict[str, Any]:
        return await connection.unity_tools(load_settings(request), status_service)

    return router
