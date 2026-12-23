"""Unity scene objects, component operations and asset inspection."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from backend.common import values as backend_values
from backend.common.values import ensure_dict, ensure_dict_payload
from backend.unity.editor import build_component_target
from backend.workspace.connection import build_agent_connection_request
from external_tool_result_contract import build_external_tool_error
from unity_execution_plans_scene import build_reparent_arguments, build_scene_object_selector
from vrchat_blendshape_agent import Settings, invoke_unity_mcp


if TYPE_CHECKING:
    from mcp_resource_registry import McpResourceRegistry

load_dashboard_settings: Callable[[Any], Settings]
emit_log: Callable[[str, str, str, dict[str, Any]], None]


def build_gameobject_target(params: dict[str, Any]) -> str:
    return str(
        params.get("game_object_path")
        or params.get("gameObjectPath")
        or params.get("object_path")
        or params.get("objectPath")
        or ""
    )



def get_gameobject_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    request = build_scene_object_selector(params)
    if not (request["gameObjectPath"] or request.get("globalObjectId")):
        return {"ok": False, "error": "gameObjectPath or globalObjectId is required."}
    settings = load_dashboard_settings(build_agent_connection_request(params))
    result = invoke_unity_mcp(
        settings,
        "vrc_get_gameobject",
        request,
        preserve_tool_error=True,
    )
    envelope = result.payload if isinstance(result.payload, dict) else {}
    structured = envelope.get("structuredContent")
    structured = structured if isinstance(structured, dict) else {}
    if result.exit_code != 0 or envelope.get("isError") is True or structured.get("success") is False:
        data = structured.get("data")
        data = dict(data) if isinstance(data, dict) else {}
        return {
            **data,
            "ok": False,
            "code": str(structured.get("code") or "unity_core_tool_rejected"),
            "error": str(
                structured.get("error")
                or structured.get("message")
                or "Unity rejected the GameObject read."
            ),
        }
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(result),
        "get gameobject",
    )
    payload.setdefault("ok", True)
    return payload


def external_handler_argument_rejection(
    *,
    tool: str,
    operation_kind: str,
    error_code: str,
    error: str,
) -> dict[str, Any]:
    """Return one canonical, pre-routing rejection for external tool handlers."""

    return {
        "ok": False,
        **build_external_tool_error(
            tool=tool,
            operation_kind=operation_kind,
            error_code=error_code,
            error=error,
            failure_layer="external_tool_arguments",
            failure_phase="argument_validation",
            tool_routing_started=False,
            mutation_started=False,
            committed=False,
            commit_state="not_started",
            retryable=False,
            checkpoint_recovery_required=False,
            temporary_cleanup_required=False,
        ),
    }


def add_component_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    go_path, comp_type = build_component_target(params)
    selector = build_scene_object_selector(params)
    if not (go_path or selector.get("globalObjectId")):
        return {"ok": False, "error": "gameObjectPath or globalObjectId is required."}
    if not comp_type:
        return {"ok": False, "error": "componentType is required."}
    preview = bool(params.get("preview", False))
    request = {**selector, "componentType": comp_type, "preview": preview}
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(invoke_unity_mcp(settings, "vrc_add_component", request, preserve_tool_error=True)),
        "add component",
    )
    payload.setdefault("ok", True)
    if not preview and payload.get("ok") is not False:
        emit_log("info", "component", "Component added.", {"gameObjectPath": go_path, "componentType": comp_type})
    return payload


def remove_component_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    go_path, comp_type = build_component_target(params)
    selector = build_scene_object_selector(params)
    if not (go_path or selector.get("globalObjectId")):
        return {"ok": False, "error": "gameObjectPath or globalObjectId is required."}
    if not comp_type:
        return {"ok": False, "error": "componentType is required."}
    preview = bool(params.get("preview", False))
    request = {
        **selector,
        "componentType": comp_type,
        "componentIndex": int(params.get("component_index", params.get("componentIndex", 0)) or 0),
        "preview": preview,
    }
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(invoke_unity_mcp(settings, "vrc_remove_component", request, preserve_tool_error=True)),
        "remove component",
    )
    payload.setdefault("ok", True)
    if not preview and payload.get("ok") is not False:
        emit_log("info", "component", "Component removed.", {"gameObjectPath": go_path, "componentType": comp_type})
    return payload


def set_component_property_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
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
    prop_key, prop = ("propertyPath", direct) if direct else ("serializedPropertyPath", serialized)
    if "value" not in params:
        return {"ok": False, "error": "value is required."}
    preview = bool(params.get("preview", False))
    request = {
        "gameObjectPath": go_path,
        "componentType": comp_type,
        "componentIndex": int(params.get("component_index", params.get("componentIndex", 0)) or 0),
        "preview": preview,
        "value": params.get("value"),
    }
    if scene_path:
        request["scenePath"] = scene_path
    if global_id:
        request["globalObjectId"] = global_id
    request[prop_key] = prop
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(invoke_unity_mcp(settings, "vrc_set_property", request, preserve_tool_error=True)),
        "set property",
    )
    payload.setdefault("ok", True)
    if (
        not preview
        and payload.get("ok") is not False
        and (
            payload.get("persistedReadback") is True
            or (payload.get("inMemoryReadback") is True and payload.get("readbackVerified") is True)
        )
    ):
        payload["verified"] = True
        payload["readback"] = {
            "gameObjectPath": payload.get("gameObjectPath") or go_path,
            "componentType": payload.get("componentType") or comp_type,
            "componentIndex": payload.get("componentIndex", request["componentIndex"]),
            "propertyPath": payload.get("propertyPath") or prop,
            "value": payload.get("after", payload.get("newValue")),
            "scenePath": payload.get("scenePath"),
            "affected": payload.get("affected"),
        }
        if serialized:
            payload["readback"]["serializedPropertyPath"] = payload.get("serializedPropertyPath") or serialized
    if not preview and payload.get("ok") is not False:
        log_fields = {"gameObjectPath": go_path, "componentType": comp_type, "propertyPath": prop}
        if serialized:
            log_fields["serializedPropertyPath"] = serialized
        emit_log("info", "component", "Component property set.", log_fields)
    return payload


def set_gameobject_layer_sync(params: dict[str, Any]) -> dict[str, Any]:
    request = {**build_scene_object_selector(params), "layer": params["layer"], "preview": bool(params.get("preview", False))}
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(invoke_unity_mcp(settings, "vrc_set_gameobject_layer", request, preserve_tool_error=True)),
        "set gameobject layer",
    )
    payload.setdefault("ok", True)
    return payload


def create_gameobject_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    name = str(params.get("name") or "").strip()
    parent_path = str(params.get("parent_path") or params.get("parentPath") or "")
    preview = bool(params.get("preview", False))
    request = {"name": name, "parentPath": parent_path, "preview": preview}
    if "primitiveType" in params:
        request["primitiveType"] = params["primitiveType"]
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(invoke_unity_mcp(settings, "vrc_create_gameobject", request, preserve_tool_error=True)),
        "create gameobject",
    )
    payload.setdefault("ok", True)
    if not preview and payload.get("ok") is not False:
        emit_log("info", "gameobject", "GameObject created.", {"name": name or "GameObject", "parentPath": parent_path})
    return payload


def rename_gameobject_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    selector = build_scene_object_selector(params)
    go_path = selector["gameObjectPath"]
    if not (go_path or selector.get("globalObjectId")):
        return {"ok": False, "error": "gameObjectPath or globalObjectId is required."}
    new_name = str(params.get("new_name") or params.get("newName") or "").strip()
    if not new_name:
        return {"ok": False, "error": "newName is required."}
    preview = bool(params.get("preview", False))
    request = {**selector, "newName": new_name, "preview": preview}
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(invoke_unity_mcp(settings, "vrc_rename_gameobject", request, preserve_tool_error=True)),
        "rename gameobject",
    )
    payload.setdefault("ok", True)
    if not preview and payload.get("ok") is not False:
        emit_log("info", "gameobject", "GameObject renamed.", {"gameObjectPath": go_path, "newName": new_name})
    return payload


def reparent_gameobject_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    preview = bool(params.get("preview", False))
    try:
        request = build_reparent_arguments(params, preview=preview)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if not (request["gameObjectPath"] or request.get("globalObjectId")):
        return {"ok": False, "error": "gameObjectPath or globalObjectId is required."}
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(invoke_unity_mcp(settings, "vrc_reparent_gameobject", request, preserve_tool_error=True)),
        "reparent gameobject",
    )
    payload.setdefault("ok", True)
    if not preview and payload.get("ok") is not False:
        emit_log("info", "gameobject", "GameObject reparented.", {"gameObjectPath": payload.get("gameObjectPath"), "newParentPath": payload.get("newParentPath")})
    return payload


def delete_gameobject_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    go_path = build_gameobject_target(params)
    global_object_id = str(params.get("global_object_id") or params.get("globalObjectId") or "").strip()
    if not go_path and not global_object_id:
        return external_handler_argument_rejection(
            tool="vrcforge_delete_gameobject",
            operation_kind="write",
            error_code="gameobject_identity_required",
            error="gameObjectPath or globalObjectId is required.",
        )
    preview = bool(params.get("preview", False))
    request = {**build_scene_object_selector(params), "globalObjectId": global_object_id, "preview": preview}
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(invoke_unity_mcp(settings, "vrc_delete_gameobject", request, preserve_tool_error=True)),
        "delete gameobject",
    )
    payload.setdefault("ok", True)
    if not preview and payload.get("ok") is not False:
        emit_log("info", "gameobject", "GameObject deleted.", {"gameObjectPath": go_path, "globalObjectId": global_object_id})
    return payload


def set_gameobject_active_sync(params: dict[str, Any]) -> dict[str, Any]:
    from backend.unity.visibility_batch import build_set_gameobject_active_core_request

    params = params or {}
    selector = build_scene_object_selector(params)
    go_path = selector["gameObjectPath"]
    preview = bool(params.get("preview", False))
    try:
        request = build_set_gameobject_active_core_request(params, selector, preview=preview)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(invoke_unity_mcp(settings, "vrc_set_gameobject_active", request, preserve_tool_error=True)),
        "set gameobject active",
    )
    payload.setdefault("ok", True)
    if not preview and payload.get("ok") is not False:
        log_details = (
            {"itemCount": len(request["items"]), "batch": True}
            if "items" in request
            else {"gameObjectPath": go_path, "active": request["active"]}
        )
        emit_log("info", "gameobject", "GameObject active state set.", log_details)
    return payload


def build_asset_path_target(params: dict[str, Any]) -> str:
    return str(
        params.get("asset_path")
        or params.get("assetPath")
        or ""
    ).strip()


def find_assets_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    request = {
        "query": str(params.get("query") or "").strip(),
        "typeName": str(params.get("type_name") or params.get("typeName") or "").strip(),
        "folder": str(params.get("folder") or "").strip(),
        "limit": int(params.get("limit", 50) or 50),
    }
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(invoke_unity_mcp(settings, "vrc_find_assets", request)),
        "find assets",
    )
    payload.setdefault("ok", True)
    return payload


def _inspect_open_unity_asset_in_memory(project_path: str, asset_path: str) -> dict[str, Any] | None:
    """Read live in-memory scene/prefab state from Unity Core when open in the Editor."""
    normalized = str(asset_path or "").replace("\\", "/").lstrip("/")
    if not normalized.casefold().endswith((".unity", ".prefab")):
        return None
    try:
        req: dict[str, Any] = {"assetPath": normalized, "includeLiveInspection": True}
        if str(project_path or "").strip():
            req["projectPath"] = str(project_path).strip()
        settings = load_dashboard_settings(build_agent_connection_request(req))
        payload = ensure_dict_payload(
            backend_values.extract_tool_result_payload(
                invoke_unity_mcp(settings, "vrc_get_asset_info", req)
            ),
            "live asset inspection",
        )
    except Exception:
        return None
    if payload.get("isOpenInEditor") is True and isinstance(payload.get("liveInspection"), Mapping):
        return dict(payload)
    return None


LIVE_INSPECTION_NOTE = "内存摘要只覆盖根对象名称、对象与组件数量及已检查的问题，不含全部子层级和属性。"
LIVE_INSPECTION_NEXT = "用 vrcforge_get_gameobject 从根对象逐层读取子对象和组件，再用 vrcforge_get_property 读取对应组件属性。"
SAVED_ASSET_TEXT_NOTE = "磁盘文件是上次保存时的版本，不含内存里尚未保存的改动。"


def _build_live_memory_text_payload(
    params: dict[str, Any],
    payload: Mapping[str, Any],
    live_inspection: Mapping[str, Any],
) -> dict[str, Any]:
    from asset_text_resources import _literal_text_search

    snapshot_text = json.dumps(dict(live_inspection), ensure_ascii=False, indent=2)
    encoded = snapshot_text.encode("utf-8")
    source_sha = hashlib.sha256(encoded).hexdigest()
    lines = snapshot_text.splitlines(keepends=True)
    result: dict[str, Any] = {
        "schema": "vrcforge.unity_live_memory_text.v1",
        "source": "unity_live_memory",
        "assetPath": str(payload.get("assetPath") or params.get("assetPath") or ""),
        "assetGuid": str(payload.get("guid") or params.get("guid") or ""),
        "isOpenInEditor": True,
        "isOpenDirtyInEditor": bool(payload.get("isOpenDirtyInEditor", live_inspection.get("sceneDirty", False))),
        "encoding": "utf-8",
        "totalBytes": len(encoded),
        "totalLines": len(lines),
        "status": "truncated",
        "truncated": True,
        "complete": False,
        "sourceComplete": False,
        "next": {"action": "follow_instruction", "instruction": LIVE_INSPECTION_NEXT},
        "text": snapshot_text,
        "liveInspection": dict(live_inspection),
        "note": LIVE_INSPECTION_NOTE,
    }
    if "textSearch" in params:
        result["textSearch"] = _literal_text_search(snapshot_text, encoded, params, source_sha)
        result["textSearch"].update(searchComplete=False, scope="live_inspection_summary")
    return result


def get_asset_info_sync(
    params: dict[str, Any], *, registry: McpResourceRegistry | None,
) -> dict[str, Any]:
    params = params or {}
    asset_path = build_asset_path_target(params)
    guid = str(params.get("guid") or "").strip()
    if not asset_path and not guid:
        return {"ok": False, "error": "assetPath or guid is required."}
    request: dict[str, Any] = {"assetPath": asset_path, "guid": guid}
    for key in ("includeObjects", "objectOffset", "objectLimit", "materialSlotOffset", "includeRendererMaterials", "rendererOffset", "rendererLimit", "localFileId", "importedTextSearch", "includeLiveInspection"):
        if key in params:
            request[key] = params[key]
    if asset_path.casefold().endswith((".unity", ".prefab")):
        request["includeLiveInspection"] = True
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(invoke_unity_mcp(settings, "vrc_get_asset_info", request)),
        "get asset info",
    )
    payload.setdefault("ok", True)
    # Preserve the Core's exact failed/not-found evidence. Derived reads such
    # as includeText require a successful Core identity (GUID) and must never
    # replace that primary failure with their own validation error.
    result_summary = payload.get("resultSummary")
    result_summary_status = (
        result_summary.get("status")
        if isinstance(result_summary, Mapping)
        else result_summary
    )
    if (
        payload.get("ok") is False
        or str(payload.get("status") or "").casefold() in {"failed", "error"}
        or str(result_summary_status or "").casefold() in {"failed", "error"}
    ):
        return payload
    if isinstance(payload.get("nextRequest"), dict):
        if params.get("projectPath"):
            payload["nextRequest"]["arguments"]["projectPath"] = params["projectPath"]
    resolved_asset_path = str(payload.get("assetPath") or asset_path or "")
    if payload.get("isFolder") is True and type(payload.get("nextChildOffset")) is int:
        payload["nextRequest"] = {"tool": "vrcforge_get_asset_info", "arguments": {
            **({"projectPath": params["projectPath"]} if params.get("projectPath") else {}),
            "assetPath": resolved_asset_path, "objectOffset": payload["nextChildOffset"],
            "objectLimit": params.get("objectLimit", 64),
        }}
    if payload.get("isOpenInEditor") is True and resolved_asset_path.casefold().endswith((".unity", ".prefab")):
        if not isinstance(payload.get("liveInspection"), Mapping):
            refreshed = _inspect_open_unity_asset_in_memory(str(params.get("projectPath") or ""), resolved_asset_path)
            if isinstance(refreshed, Mapping) and isinstance(refreshed.get("liveInspection"), Mapping):
                payload["liveInspection"] = refreshed["liveInspection"]
                payload["isOpenDirtyInEditor"] = bool(refreshed.get("isOpenDirtyInEditor", payload.get("isOpenDirtyInEditor", False)))
        payload.setdefault("source", "unity_live_memory")
        payload.update(status="truncated", truncated=True, note=LIVE_INSPECTION_NOTE,
                       next={"action": "follow_instruction", "instruction": LIVE_INSPECTION_NEXT})
    if params.get("includeText") is True or params.get("textSearch") is not None:
        if payload.get("isOpenInEditor") is True and isinstance(payload.get("liveInspection"), Mapping):
            payload["text"] = _build_live_memory_text_payload(params, payload, payload["liveInspection"])
        else:
            from asset_text_resources import publish_asset_text
            payload["text"] = publish_asset_text(registry, params, payload)
            if resolved_asset_path.casefold().endswith((".unity", ".prefab")):
                payload["text"]["note"] = SAVED_ASSET_TEXT_NOTE
    elif params.get("includeMetaText") is True:
        from asset_text_resources import publish_asset_meta
        payload["metaText"] = publish_asset_meta(registry, params, payload)
    if params.get("includePreview") is True:
        from texture_preview_resources import publish_texture_preview
        payload["preview"] = publish_texture_preview(registry, params, payload)
    text = ensure_dict(payload.get("text"))
    meta = text.get("meta") or ensure_dict(payload.get("metaText")).get("meta")
    for page in (text, ensure_dict(meta)):
        if page.get("truncated"):
            payload.update(truncated=True, status="truncated")
        if page.get("nextRequest"):
            payload["hasMore"] = True
            payload.setdefault("nextRequest", page["nextRequest"])
    preview = ensure_dict(payload.get("preview"))
    if "downscaled" in preview:
        payload["downscaled"] = preview["downscaled"]
        if preview["downscaled"]:
            payload.update(truncated=True, status="truncated")
            payload.setdefault("hasMore", False)
    return payload
