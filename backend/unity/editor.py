"""Unity Editor read helpers used by the transport and tool adapters."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from backend.common import values as backend_values
from backend.common.values import ensure_dict_payload
from backend.workspace.connection import build_agent_connection_request
from tool_failure_guidance import instruction
from vrchat_blendshape_agent import Settings, invoke_unity_mcp


# The host binds this to the active provider/workspace settings closure.
load_dashboard_settings: Callable[[Any], Settings]


def build_component_target(params: dict[str, Any]) -> tuple[str, str]:
    return (
        str(
            params.get("game_object_path")
            or params.get("gameObjectPath")
            or params.get("object_path")
            or params.get("objectPath")
            or ""
        ),
        str(params.get("component_type") or params.get("componentType") or "").strip(),
    )


def inspect_material_properties_sync(params: dict[str, Any]) -> dict[str, Any]:
    request = {key: params[key] for key in ("materialAssetPath", "search", "offset", "limit") if key in params}
    settings = load_dashboard_settings(build_agent_connection_request(params))
    return ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(settings, "vrc_inspect_material_properties", request)
        ),
        "inspect material properties",
    )


def _invalid_property_read(reason: str, correction: str) -> dict[str, Any]:
    return {
        "ok": False, "code": "component_property_arguments_invalid", "error": reason,
        "what": "The component property read was rejected before contacting Unity.",
        "why": reason, "next": instruction(correction),
    }


def read_component_property_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    if "scan" in params:
        if set(params) - {"scan", "projectPath", "project_path"}:
            return _invalid_property_read("scan cannot be combined with other property selectors.",
                                          "Use only projectPath and scan for fields in the active scene.")
        settings = load_dashboard_settings(build_agent_connection_request(params))
        return ensure_dict_payload(backend_values.extract_tool_result_payload(
            invoke_unity_mcp(settings, "vrc_get_property", {"scan": params["scan"]})), "serialized fields")
    if "queries" in params:
        if "serialized_property_path" in params or "serializedPropertyPath" in params:
            return _invalid_property_read(
                "serializedPropertyPath cannot be combined with batch queries.",
                "Use a single component read for serializedPropertyPath or supply only direct names in queries.",
            )
        from component_property_batch import prepare_component_property_batch

        request = prepare_component_property_batch(params)
        settings = load_dashboard_settings(build_agent_connection_request(params))
        return ensure_dict_payload(
            backend_values.extract_tool_result_payload(
                invoke_unity_mcp(settings, "vrc_get_property", request)
            ),
            "get component property batch",
        )
    go_path, comp_type = build_component_target(params)
    scene_path = str(params.get("scene_path") or params.get("scenePath") or "").strip()
    global_id = str(params.get("global_object_id") or params.get("globalObjectId") or "").strip()
    if not go_path and not global_id:
        return _invalid_property_read("gameObjectPath or globalObjectId is required.",
                                      "Supply the exact hierarchy path or globalObjectId of the target object.")
    if not comp_type:
        return _invalid_property_read("componentType is required.", "Supply the target component's type.")
    direct = str(params.get("property_path") or params.get("propertyPath") or "").strip()
    serialized = str(params.get("serialized_property_path") or params.get("serializedPropertyPath") or "").strip()
    if bool(direct) == bool(serialized):
        return _invalid_property_read(
            "Provide exactly one of propertyPath and serializedPropertyPath.",
            "Use propertyPath for a direct member or serializedPropertyPath for a serialized field.",
        )
    try:
        max_items = int(params.get("max_items", params.get("maxItems", 50)))
    except (TypeError, ValueError):
        return _invalid_property_read("maxItems must be an integer between 1 and 2000.",
                                      "Omit maxItems or supply an integer from 1 to 2000.")
    if max_items < 1 or max_items > 2000:
        return _invalid_property_read("maxItems must be between 1 and 2000.",
                                      "Omit maxItems or supply an integer from 1 to 2000.")
    request = {
        "gameObjectPath": go_path,
        "componentType": comp_type,
        "componentIndex": int(params.get("component_index", params.get("componentIndex", 0)) or 0),
        "maxItems": max_items,
    }
    if scene_path:
        request["scenePath"] = scene_path
    if global_id:
        request["globalObjectId"] = global_id
    request["propertyPath" if direct else "serializedPropertyPath"] = direct or serialized
    if params.get("includeCheckpointScope") is True:
        request["includeCheckpointScope"] = True
        if params.get("includeSceneDigest") is False:
            request["includeSceneDigest"] = False
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(settings, "vrc_get_property", request, preserve_tool_error=True)
        ),
        "get property",
    )
    payload.setdefault("ok", payload.get("success") is not False)
    return payload


def inspect_editor_capabilities_sync(params: dict[str, Any]) -> dict[str, Any]:
    request = {key: params[key] for key in ("kind", "search", "offset", "limit") if key in params}
    settings = load_dashboard_settings(build_agent_connection_request(params))
    return ensure_dict_payload(backend_values.extract_tool_result_payload(invoke_unity_mcp(
        settings, "vrc_inspect_editor_capabilities", request)), "inspect editor capabilities")


def inspect_editor_ui_sync(params: dict[str, Any]) -> dict[str, Any]:
    from unity_editor_extension_tools import editor_ui_inspect_request, enrich_editor_ui_with_window_handles

    request = editor_ui_inspect_request(params)
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(backend_values.extract_tool_result_payload(invoke_unity_mcp(
        settings, "vrc_inspect_editor_ui", request)), "inspect editor ui")
    if payload.get("ok") is False:
        return payload
    return enrich_editor_ui_with_window_handles(payload, settings.unity_project_path)


def diagnostic_fix_sync(params: dict[str, Any], *, preview: bool = False) -> dict[str, Any]:
    from unity_editor_extension_tools import diagnostic_fix_request
    request = diagnostic_fix_request(params, preview=preview)
    settings = load_dashboard_settings(build_agent_connection_request(params))
    return ensure_dict_payload(backend_values.extract_tool_result_payload(invoke_unity_mcp(
        settings, "vrc_apply_diagnostic_fix", request, preserve_tool_error=True)), "native diagnostic fix")


def execute_unity_editor_menu_sync(params: dict[str, Any]) -> dict[str, Any]:
    from unity_editor_extension_tools import editor_menu_request
    request = editor_menu_request(params)
    settings = load_dashboard_settings(build_agent_connection_request(params))
    return ensure_dict_payload(backend_values.extract_tool_result_payload(invoke_unity_mcp(
        settings, "vrc_execute_unity_editor_menu", request, preserve_tool_error=True)), "execute editor menu")


def physics_query_sync(params: dict[str, Any]) -> dict[str, Any]:
    settings = load_dashboard_settings(build_agent_connection_request(params))
    request = {key: params[key] for key in (
        "scenePath", "queryType", "origin", "direction", "distance", "center", "halfExtents",
        "rotation", "layerMask", "triggerPolicy", "maxItems",
    ) if key in params}
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(invoke_unity_mcp(settings, "vrc_physics_query", request)),
        "scene physics query",
    )
    payload.setdefault("ok", True)
    return payload


def list_execution_targets_sync(params: dict[str, Any]) -> dict[str, Any]:
    raw = dict(params or {})
    project_path = str(raw.get("projectPath") or "").strip()
    if not project_path:
        raise RuntimeError("projectPath is required to enumerate ExecutionTargets.")
    scope = str(raw.get("scope") or "avatar").strip().casefold()
    if scope not in {"project", "scene", "avatar", "object", "component"}:
        raise RuntimeError("scope must be project, scene, avatar, object, or component.")
    request = {
        key: raw[key]
        for key in (
            "scope",
            "avatarGlobalObjectId",
            "objectGlobalObjectId",
            "componentGlobalObjectId",
            "scenePath", "parentGlobalObjectId", "name", "sceneSearch",
            "componentType",
        )
        if key in raw and raw[key] not in (None, "")
    }
    request.setdefault("scope", "avatar")
    if "offset" in raw:
        offset = raw["offset"]
        if type(offset) is not int or offset < 0:
            raise RuntimeError("offset must be an integer greater than or equal to 0.")
        request["offset"] = offset
    if "maxItems" in raw:
        max_items = raw["maxItems"]
        if type(max_items) is not int or not 1 <= max_items <= 128:
            raise RuntimeError("maxItems must be an integer between 1 and 128.")
        request["maxItems"] = max_items
    settings = load_dashboard_settings(build_agent_connection_request(raw))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(invoke_unity_mcp(settings, "vrc_get_execution_targets", request)),
        "ExecutionTarget discovery",
    )
    targets = payload.get("targets")
    if targets is None and payload.get("schema") == "vrcforge.execution_target.v1" and payload.get("namespace"):
        targets = [payload]
    if not isinstance(targets, list) or not all(isinstance(item, dict) for item in targets):
        raise RuntimeError("Unity Core returned an invalid ExecutionTarget candidate list.")
    return {
        **payload,
        "ok": payload.get("ok", True) is not False,
        "candidateCount": len(targets),
        "targets": targets,
        "projectPath": project_path,
    }
