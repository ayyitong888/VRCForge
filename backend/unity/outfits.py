"""Clothing controls, FX previews and outfit archive inspection."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import outfit_package_inspector as outfit_package_inspector_domain
import vrcforge_runtime_paths as runtime_paths
from backend.common import values as backend_values
from backend.common.values import ensure_dict_payload, ensure_list_payload
from backend.tools.catalog import build_tool_payload_preview
from backend.tools.contracts import AgentGatewayError
from backend.unity import results as unity_results
from dashboard_api_models import ClothingToggleRequest
from vrchat_blendshape_agent import Settings, UnityMcpError, invoke_unity_mcp


load_dashboard_settings: Callable[[Any], Settings]
emit_log: Callable[[str, str, str, dict[str, Any]], None]
to_http_exception: Callable[[Exception], Exception]

_OUTFIT_ARCHIVE_STREAMS = outfit_package_inspector_domain.ArchiveInspectionStreams()


def toggle_clothing_sync(request: ClothingToggleRequest) -> dict[str, Any]:
    try:
        settings = load_dashboard_settings(request)
        result = toggle_scene_object_direct(settings, request.object_path, request.active)
        payload = ensure_dict_payload(result, "clothing toggle")
        emit_log(
            "success",
            "fx",
            "Clothing object toggled.",
            {"objectPath": request.object_path, "active": request.active},
        )
        return {"ok": True, "result": payload}
    except (RuntimeError, UnityMcpError) as exc:
        emit_log("error", "fx", "Failed to toggle clothing object.", {"error": str(exc)})
        raise to_http_exception(exc) from exc


def scan_avatar_controls_direct(settings: Settings, avatar_path: str | None) -> dict[str, Any]:
    output_path = unity_results.build_dashboard_artifact_path("avatar_controls", avatar_path, "json")
    output_path.unlink(missing_ok=True)
    result = invoke_unity_mcp(
        settings,
        "vrc_scan_avatar_controls",
        {
            "avatarPath": avatar_path or "",
            "outputPath": "",
        },
    )
    if output_path.exists():
        payload = json.loads(output_path.read_text(encoding="utf-8-sig"))
        payload.setdefault("jsonPath", str(output_path))
        return ensure_dict_payload(payload, "avatar menu/parameter scan")

    payload = backend_values.extract_tool_result_payload(result)
    payload = ensure_dict_payload(payload, "avatar menu/parameter scan")
    unity_results.write_dashboard_json_artifact(output_path, payload)
    return payload


def toggle_scene_object_direct(settings: Settings, object_path: str, active: bool, save_assets: bool = False) -> Any:
    return backend_values.extract_tool_result_payload(
        invoke_unity_mcp(
            settings,
            "vrc_toggle_scene_object",
            {
                "objectPath": object_path,
                "active": active,
                "saveAssets": save_assets,
            },
        )
    )


def toggle_scene_objects_batch_direct(
    settings: Settings,
    items: list[dict[str, Any]],
    *,
    save_assets: bool = False,
    edit_mode_preview: bool = True,
) -> Any:
    return backend_values.extract_tool_result_payload(
        invoke_unity_mcp(
            settings,
            "vrc_toggle_scene_object",
            {
                "items": items,
                "saveAssets": save_assets,
                "editModePreview": edit_mode_preview,
            },
        )
    )


def scan_avatar_parameters_direct(
    settings: Settings,
    avatar_path: str | None,
    *,
    reconcile_suggestions: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    output_path = unity_results.build_dashboard_artifact_path("avatar_parameters", avatar_path, "json")
    output_path.unlink(missing_ok=True)
    result = invoke_unity_mcp(
        settings,
        "vrc_scan_avatar_parameters",
        {
            "avatarPath": avatar_path or "",
            "outputPath": "",
        },
    )
    if output_path.exists():
        payload = json.loads(output_path.read_text(encoding="utf-8-sig"))
        payload.setdefault("jsonPath", str(output_path))
        payload = ensure_dict_payload(payload, "parameter scan")
        if payload.get("suggestions"):
            controls_payload = scan_avatar_controls_direct(settings, avatar_path)
            reconcile_suggestions(payload, controls_payload)
            unity_results.write_dashboard_json_artifact(output_path, payload)
        return payload

    payload = backend_values.extract_tool_result_payload(result)
    payload = ensure_dict_payload(payload, "parameter scan")
    if payload.get("suggestions"):
        controls_payload = scan_avatar_controls_direct(settings, avatar_path)
        reconcile_suggestions(payload, controls_payload)
    unity_results.write_dashboard_json_artifact(output_path, payload)
    return payload


def build_clothing_fx_blueprint_from_controls(settings: Settings, avatar_path: str | None) -> dict[str, Any]:
    payload = scan_avatar_controls_direct(settings, avatar_path)
    controls = ensure_list_payload(payload.get("items") or [], "avatar menu/parameter scan")

    items: list[dict[str, Any]] = []
    for control in controls:
        if not isinstance(control, dict):
            continue
        display_name = str(control.get("displayName") or control.get("name") or control.get("parameterName") or "").strip()
        if not display_name:
            continue
        parameter_name = str(control.get("parameterName") or f"Cloth_{sanitize_fx_identifier(display_name)}").strip()
        object_path = str(control.get("objectPath") or "").strip()
        items.append(
            {
                "displayName": display_name,
                "parameterName": parameter_name,
                "animationClipName": f"FX_{sanitize_fx_identifier(display_name)}_Toggle",
                "sampleObjectPath": object_path,
                "source": control.get("source") or "",
                "bindingCount": 1 if object_path else 0,
                "note": "" if object_path else "Loaded from menu/parameter; no scene object binding was detected.",
            }
        )

    return {
        "items": items,
        "itemCount": len(items),
        "note": "Blueprint is built from avatar menu/parameter data. Items without scene object paths are existing controls and may not need new FX assets.",
    }


def sanitize_fx_identifier(value: str) -> str:
    cleaned = "".join(ch for ch in value if ch.isalnum())
    return cleaned or "Clothing"


def apply_clothing_fx_direct(settings: Settings, avatar_path: str | None, items: list[dict[str, Any]]) -> dict[str, Any]:
    payload = backend_values.extract_tool_result_payload(
        invoke_unity_mcp(
            settings,
            "vrc_apply_clothing_fx",
            {
                "avatarPath": avatar_path or "",
                "items": items,
            },
        )
    )
    return ensure_dict_payload(payload, "clothing fx apply")


def rollback_parameters_direct(
    settings: Settings,
    avatar_path: str | None,
    snapshot_payload: dict[str, Any],
) -> dict[str, Any]:
    payload = backend_values.extract_tool_result_payload(
        invoke_unity_mcp(
            settings,
            "vrc_rollback_avatar_parameters",
            {
                "avatarPath": avatar_path or "",
                "parameterNames": snapshot_payload.get("parameterNames") or snapshot_payload.get("parameters") or [],
            },
        )
    )
    return ensure_dict_payload(payload, "parameter rollback")


def build_clothes_fx_apply_preview(avatar_path: str | None, items: list[dict[str, Any]]) -> str:
    normalized_items = [
        {
            "displayName": item.get("displayName") or item.get("name") or "",
            "parameterName": item.get("parameterName") or f"Cloth_{(item.get('displayName') or item.get('name') or '').replace(' ', '')}",
            "sampleObjectPath": item.get("sampleObjectPath") or item.get("objectPath") or "",
            "animationClipName": item.get("animationClipName") or f"FX_{(item.get('displayName') or item.get('name') or '').replace(' ', '')}_Toggle",
        }
        for item in items
    ]
    return build_tool_payload_preview(
        "vrc_apply_clothing_fx",
        {"avatarPath": avatar_path or "", "items": normalized_items},
    )


def _prepared_add_outfit_core_payload(
    settings: Settings,
    tool_name: str,
    arguments: dict[str, Any],
    scope: str,
) -> dict[str, Any]:
    """Normalize a Core receipt for the prepared workflow boundary."""
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(invoke_unity_mcp(settings, tool_name, arguments)),
        scope,
    )
    # Core receipts carry domain fields and structured success, while the
    # gateway's direct handlers expose the historical ``ok`` alias.
    payload.setdefault("ok", payload.get("success") is not False)
    return payload


def _outfit_archive_index(session_context: Callable[[], str]) -> outfit_package_inspector_domain.ArchiveInspectionIndex:
    from sub_agent_delegate import outfit_inventory_parent

    try:
        owner = session_context()
    except AgentGatewayError:
        owner = "authenticated-dashboard"
    return outfit_package_inspector_domain.ArchiveInspectionIndex(
        runtime_paths.USER_DATA_DIR / "archive-inspections.sqlite3", owner, streams=_OUTFIT_ARCHIVE_STREAMS,
        planner_owner=outfit_inventory_parent(owner),
    )
