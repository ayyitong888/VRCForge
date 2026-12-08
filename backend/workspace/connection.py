"""Workspace connection settings, agent requests and Unity status projections."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from backend.common.values import resolve_local_path
from backend.workspace import selection
from dashboard_api_models import ConnectionRequest, DashboardRequest, ShaderMaterialPlanRequest
from dashboard_foundation import runtime_settings_path
from runtime_settings_safety import load_runtime_settings_safely
from vrchat_blendshape_agent import Settings, load_settings

if TYPE_CHECKING:
    from unity_status_service import UnityStatusService


def bind_dashboard_settings(
    read_api_config: Callable[[], dict[str, Any]],
) -> Callable[[DashboardRequest | ConnectionRequest], Settings]:
    def load(request: DashboardRequest | ConnectionRequest) -> Settings:
        return load_dashboard_settings(request, api_config=read_api_config())

    return load


def load_dashboard_settings(
    request: DashboardRequest | ConnectionRequest, *, api_config: dict[str, Any],
) -> Settings:
    settings_path = resolve_local_path(request.settings_path)
    settings = load_runtime_settings_safely(
        settings_path,
        getattr(request, "model", None),
        llm_override=api_config,
        loader=load_settings,
    )

    state = selection.DASHBOARD_STATE
    settings.unity_mcp_host = request.unity_host or state.unity_host or settings.unity_mcp_host
    settings.unity_mcp_port = int(request.unity_port if request.unity_port is not None else state.unity_port or settings.unity_mcp_port)

    if request.unity_instance is not None:
        settings.unity_mcp_instance = request.unity_instance.strip()
    elif state.unity_instance:
        settings.unity_mcp_instance = state.unity_instance

    settings.unity_project_path = str(
        getattr(request, "project_path", None)
        or state.selected_project_path
        or settings.unity_project_path
        or ""
    ).strip()

    return settings


def build_agent_connection_request(params: dict[str, Any]) -> ConnectionRequest:
    data = dict(params or {})
    if not any(str(data.get(key) or "").strip() for key in ("projectPath", "project_path")):
        project_root = str(data.get("projectRoot") or data.get("project_root") or "").strip()
        if project_root:
            data["projectPath"] = project_root
        else:
            selected_project = str(
                getattr(selection.DASHBOARD_STATE, "selected_project_path", "") or ""
            ).strip()
            if selected_project:
                data["projectPath"] = selected_project
    return ConnectionRequest(**data)


def build_agent_dashboard_request(params: dict[str, Any]) -> DashboardRequest:
    data = dict(params)
    snake_avatar = data.pop("avatar_path", None)
    camel_avatar = data.pop("avatarPath", None)
    if (
        snake_avatar is not None
        and camel_avatar is not None
        and str(snake_avatar).strip() != str(camel_avatar).strip()
    ):
        raise RuntimeError("Conflicting avatar_path and avatarPath values.")
    if not str(data.get("avatar") or "").strip():
        data["avatar"] = str(camel_avatar or snake_avatar or "").strip() or None
    data.setdefault("settings_path", runtime_settings_path())
    data.setdefault("source_mode", "unity_live_export")
    data.setdefault("mock_execute", False)
    data.setdefault("save_artifacts", True)
    return DashboardRequest(**data)


def build_agent_shader_request(params: dict[str, Any]) -> ShaderMaterialPlanRequest:
    data = dict(params)
    data.setdefault("settings_path", runtime_settings_path())
    data.setdefault("source_mode", "unity_live_export")
    data.setdefault("mock_execute", False)
    return ShaderMaterialPlanRequest(**data)


async def unity_status(settings: Settings, status_service: UnityStatusService) -> dict[str, Any]:
    return await asyncio.to_thread(status_service.build_unity_status_snapshot, settings)


async def unity_instances(settings: Settings, status_service: UnityStatusService) -> dict[str, Any]:
    status = await unity_status(settings, status_service)
    return {
        "ok": bool(status.get("connected")),
        "protocolVersion": "2026-07-28",
        "transport": "vrcforge-mcp-core",
        "instances": status.get("instances") or [],
        "activeInstance": status.get("activeInstance"),
        "error": str(status.get("error") or ""),
    }


async def unity_tools(settings: Settings, status_service: UnityStatusService) -> dict[str, Any]:
    status = await unity_status(settings, status_service)
    tools = status.get("tools") if isinstance(status.get("tools"), dict) else {}
    return {
        **tools,
        "protocolVersion": "2026-07-28",
        "transport": "vrcforge-mcp-core",
        "projectPath": status.get("projectPath") or "",
    }
