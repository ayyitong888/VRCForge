"""Unity backup, restore and inspection operations."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from backend.common import values as backend_values
from backend.common.values import ensure_dict_payload
from backend.diagnostics.logs import DashboardLogs
from backend.unity import (
    import_jobs as unity_import_jobs,
    inspection as unity_inspection,
    outfits as unity_outfits,
)
from backend.workspace.connection import build_agent_connection_request
from dashboard_api_models import ConnectionRequest
from vrchat_blendshape_agent import Settings, invoke_unity_mcp
from wardrobe_outfit_workflow_service import (
    validate_add_modular_avatar_component_request as validate_owned_add_modular_avatar_component_request,
)


DASHBOARD_LOGS: DashboardLogs
load_dashboard_settings: Callable[[ConnectionRequest], Settings]


def create_safe_backup_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    request = build_safe_backup_core_request(params)
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(invoke_unity_mcp(settings, "vrc_create_safe_backup", request)),
        "safe backup",
    )
    unity_import_jobs._project_safe_backup_verification(payload)
    payload.setdefault("ok", True)
    DASHBOARD_LOGS.emit_log("info", "backup", "Safe backup snapshot created.", {"backupPath": payload.get("backup_path")})
    return payload


def build_safe_backup_core_request(params: dict[str, Any] | None) -> dict[str, Any]:
    """Canonical approved Core payload; backups stay in the project-owned default root."""
    request_params = dict(params or {})
    requested_root = str(
        request_params.get("backup_root") or request_params.get("backupRoot") or ""
    ).strip()
    if requested_root:
        raise ValueError("Custom backupRoot is not supported by the approved safe backup lane.")
    raw_asset_paths = request_params.get("asset_paths") or request_params.get("assetPaths") or []
    if not isinstance(raw_asset_paths, list):
        raise ValueError("assetPaths must be an array.")
    return {
        "avatarPath": str(request_params.get("avatar_path") or request_params.get("avatarPath") or "").strip(),
        "assetPaths": [str(item) for item in raw_asset_paths if str(item).strip()],
        "includeOpenScenes": bool(
            request_params.get("include_open_scenes", request_params.get("includeOpenScenes", True))
        ),
        "refreshAssets": False,
    }


def build_safe_backup_execution_plan(params: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    return [("vrc_create_safe_backup", build_safe_backup_core_request(params))]


def build_safe_backup_restore_request(params: dict[str, Any], confirm: bool) -> dict[str, Any]:
    asset_paths = params.get("asset_paths") or params.get("assetPaths") or []
    request: dict[str, Any] = {
        "backupPath": str(params.get("backup_path") or params.get("backupPath") or "").strip(),
        "backupId": str(params.get("backup_id") or params.get("backupId") or "").strip(),
        "assetPaths": list(asset_paths),
        "preview": not confirm,
        "allowProjectMismatch": bool(params.get("allow_project_mismatch") or params.get("allowProjectMismatch") or False),
        "allowOverwriteChanged": bool(params.get("allow_overwrite_changed") or params.get("allowOverwriteChanged") or False),
        "refreshAssets": confirm,
    }
    backup_root = str(params.get("backup_root") or params.get("backupRoot") or "").strip()
    if backup_root:
        request["backupRoot"] = backup_root
    return request


def preview_safe_backup_restore_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(
                settings,
                "vrc_restore_safe_backup",
                build_safe_backup_restore_request(params, False),
                execution_context={"lane": "app_preview"},
            )
        ),
        "safe backup restore preview",
    )
    payload.setdefault("ok", True)
    return payload


def restore_safe_backup_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(settings, "vrc_restore_safe_backup", build_safe_backup_restore_request(params, True))
        ),
        "safe backup restore",
    )
    unity_import_jobs._project_safe_backup_restore_verification(payload)
    payload.setdefault("ok", True)
    DASHBOARD_LOGS.emit_log("info", "backup", "Safe backup restore executed.", {"backupId": params.get("backupId") or params.get("backup_id")})
    return payload


def toggle_scene_object_sync(params: dict[str, Any]) -> dict[str, Any]:
    from backend.unity.visibility_batch import build_toggle_scene_object_core_request

    params = params or {}
    if params.get("items") is not None:
        try:
            request = build_toggle_scene_object_core_request(params)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        settings = load_dashboard_settings(build_agent_connection_request(params))
        payload = unity_outfits.toggle_scene_objects_batch_direct(
            settings,
            request["items"],
            save_assets=request["saveAssets"],
            edit_mode_preview=request["editModePreview"],
        )
        DASHBOARD_LOGS.emit_log(
            "info",
            "wardrobe",
            "Scene objects batch-toggled.",
            {"itemCount": len(request["items"]), "saveAssets": request["saveAssets"], "editModePreview": request["editModePreview"]},
        )
        return {
            **ensure_dict_payload(payload, "scene object toggle"),
            "ok": True,
            "batch": True,
            "saveAssets": request["saveAssets"],
            "editModePreview": request["editModePreview"],
            "result": payload,
        }
    object_path = str(params.get("object_path") or params.get("objectPath") or "")
    if not object_path:
        return {"ok": False, "error": "objectPath is required."}
    if "active" not in params:
        return {"ok": False, "error": "active (true/false) is required."}
    save_assets = params.get("save_assets", params.get("saveAssets", False))
    if type(save_assets) is not bool:
        return {"ok": False, "error": "saveAssets (true/false) must be an explicit boolean."}
    active = bool(params.get("active"))
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = unity_outfits.toggle_scene_object_direct(settings, object_path, active, save_assets)
    DASHBOARD_LOGS.emit_log("info", "wardrobe", "Scene object toggled.", {"objectPath": object_path, "active": active, "saveAssets": save_assets})
    return {**ensure_dict_payload(payload, "scene object toggle"), "ok": True, "objectPath": object_path, "active": active, "saveAssets": save_assets, "result": payload}


def build_inspect_modular_avatar_component_request(params: dict[str, Any]) -> dict[str, Any]:
    request: dict[str, Any] = {
        "gameObjectPath": str(
            params.get("game_object_path")
            or params.get("gameObjectPath")
            or params.get("target_path")
            or params.get("targetPath")
            or ""
        ),
        "componentType": str(params.get("component_type") or params.get("componentType") or "").strip(),
    }
    avatar_path = str(params.get("avatar_path") or params.get("avatarPath") or "")
    if avatar_path:
        request["avatarPath"] = avatar_path
    return request


def inspect_modular_avatar_component_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    request = build_inspect_modular_avatar_component_request(params)
    invalid = validate_owned_add_modular_avatar_component_request(request)
    if invalid is not None:
        return invalid
    settings = load_dashboard_settings(build_agent_connection_request(params))
    result = invoke_unity_mcp(
        settings,
        "vrc_inspect_modular_avatar_component",
        request,
        preserve_tool_error=True,
    )
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(result),
        "inspect modular avatar component",
    )
    if result.exit_code != 0 or payload.get("success") is False:
        return {
            **payload,
            "ok": False,
            "failureLayer": "unity_core",
            "code": str(payload.get("code") or "unity_core_tool_rejected"),
            "error": str(
                payload.get("error")
                or payload.get("message")
                or "Unity MCP Core rejected the tool execution."
            ),
        }
    payload.setdefault("ok", True)
    return payload


def scan_avatar_performance_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    return unity_inspection.run_unity_artifact_scan_sync(
        params,
        "vrc_scan_avatar_performance",
        "avatar_performance",
        {"isMobile": bool(params.get("is_mobile") or params.get("isMobile") or False)},
        "avatar performance scan",
    )
