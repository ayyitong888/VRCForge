"""Unity Editor read helpers used by the transport and tool adapters."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from backend.common import values as backend_values
from backend.common.values import ensure_dict_payload
from backend.workspace.connection import build_agent_connection_request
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


def read_component_property_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    if "queries" in params:
        if "serialized_property_path" in params or "serializedPropertyPath" in params:
            return {"ok": False, "error": "serializedPropertyPath cannot be combined with batch queries."}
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
        return {"ok": False, "error": "gameObjectPath or globalObjectId is required."}
    if not comp_type:
        return {"ok": False, "error": "componentType is required."}
    direct = str(params.get("property_path") or params.get("propertyPath") or "").strip()
    serialized = str(params.get("serialized_property_path") or params.get("serializedPropertyPath") or "").strip()
    if bool(direct) == bool(serialized):
        return {"ok": False, "error": "Provide exactly one of propertyPath and serializedPropertyPath."}
    try:
        max_items = int(params.get("max_items", params.get("maxItems", 50)))
    except (TypeError, ValueError):
        return {"ok": False, "error": "maxItems must be an integer between 1 and 2000."}
    if max_items < 1 or max_items > 2000:
        return {"ok": False, "error": "maxItems must be between 1 and 2000."}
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
