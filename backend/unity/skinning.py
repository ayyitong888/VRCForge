"""Unity skinned mesh inspection and exact bone remapping."""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

from backend.common import values as backend_values
from backend.common.values import ensure_dict_payload
from backend.tasks.todo_regional_geometry import covered_limb_fit_readback, regional_measurement_count
from backend.unity.scene import build_gameobject_target
from backend.workspace.connection import build_agent_connection_request
from vrchat_blendshape_agent import Settings, invoke_unity_mcp


load_dashboard_settings: Callable[[Any], Settings]


def inspect_skinned_mesh_bone_usage_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    go_path = build_gameobject_target(params)
    if not go_path:
        return {"ok": False, "error": "gameObjectPath is required."}
    try:
        component_index = int(params.get("component_index", params.get("componentIndex", 0)) or 0)
        minimum_weight = float(params.get("minimum_weight", params.get("minimumWeight", 0.000001)))
    except (TypeError, ValueError):
        return {"ok": False, "error": "componentIndex must be an integer and minimumWeight must be numeric."}
    if component_index < 0:
        return {"ok": False, "error": "componentIndex must be zero or greater."}
    if not math.isfinite(minimum_weight) or minimum_weight < 0.0 or minimum_weight > 1.0:
        return {"ok": False, "error": "minimumWeight must be between 0 and 1."}
    request = {
        "gameObjectPath": go_path,
        "componentIndex": component_index,
        "minimumWeight": minimum_weight,
    }
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(
                settings,
                "vrc_inspect_skinned_mesh_bone_usage",
                request,
                preserve_tool_error=True,
            )
        ),
        "inspect skinned mesh bone usage",
    )
    payload.setdefault("ok", True)
    return payload


def inspect_skinned_mesh_deformation_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    project_path = str(params.get("projectPath") or params.get("project_path") or "").strip()
    go_path = build_gameobject_target(params)
    if not project_path or not go_path:
        return {
            "ok": False,
            "errorCode": "skinned_mesh_deformation_arguments_missing",
            "error": "projectPath and gameObjectPath are required.",
            "failureLayer": "external_tool_arguments",
            "failurePhase": "argument_validation",
            "causeChain": [],
            "mutationStarted": False,
            "committed": False,
            "commitState": "not_started",
            "commitStateKnown": True,
            "toolRoutingStarted": False,
        }
    try:
        component_index = int(params.get("componentIndex", params.get("component_index", 0)))
    except (TypeError, ValueError):
        return {
            "ok": False,
            "errorCode": "skinned_mesh_deformation_component_index_invalid",
            "error": "componentIndex must be an integer.",
            "failureLayer": "external_tool_arguments",
            "failurePhase": "argument_validation",
            "causeChain": [],
            "mutationStarted": False,
            "committed": False,
            "commitState": "not_started",
            "commitStateKnown": True,
            "toolRoutingStarted": False,
        }
    if component_index < 0:
        return {
            "ok": False,
            "errorCode": "skinned_mesh_deformation_component_index_invalid",
            "error": "componentIndex must be zero or greater.",
            "failureLayer": "external_tool_arguments",
            "failurePhase": "argument_validation",
            "causeChain": [],
            "mutationStarted": False,
            "committed": False,
            "commitState": "not_started",
            "commitStateKnown": True,
            "toolRoutingStarted": False,
        }
    request = {"gameObjectPath": go_path, "componentIndex": component_index}
    for key in ("boneRegion", "referenceGameObjectPath", "clothingRendererPaths", "footwearRendererPaths", "referencePlane",
                "chestBlendshapeNames", "exclusiveChestBlendshapeNames", "blendshapeNames", "exclusiveBlendshapeNames",
                "measureChestShape", "orderedLayerRendererPaths", "compareEachLayerToInner", "includeSuspectBlendshapes"):
        if params.get(key) is not None:
            request[key] = params[key]
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(
                settings,
                "vrc_inspect_skinned_mesh_deformation",
                request,
                preserve_tool_error=True,
            )
        ),
        "inspect skinned mesh deformation",
    )
    payload.setdefault("ok", payload.get("success") is not False)
    if fit := covered_limb_fit_readback(payload):
        payload["coveredLimbFit"] = fit
    if payload.get("boneRegion") == params.get("boneRegion") and (count := regional_measurement_count(payload)):
        payload["regionMeasurementSummary"] = f"{payload['boneRegion']} 实测 {count} 个点"
    return payload


def _canonical_remap_failure(
    *,
    error_code: str,
    error: str,
    failure_layer: str,
    failure_phase: str,
    cause_chain: list[Any] | None = None,
) -> dict[str, Any]:
    """Return the stable failure envelope used by both routing layers."""
    return {
        "ok": False,
        "errorCode": error_code,
        "error": error,
        "failureLayer": failure_layer,
        "failurePhase": failure_phase,
        "causeChain": list(cause_chain or []),
        "mutationStarted": False,
        "committed": False,
        "commitState": "not_started",
        "commitStateKnown": True,
        "toolRoutingStarted": False,
    }


def remap_skinned_mesh_bone_sync(params: dict[str, Any]) -> dict[str, Any]:
    """Forward an exact slot or chain remap to the same Unity atomic Core tool."""
    params = params or {}
    required = (
        "projectPath", "gameObjectPath", "componentIndex", "boneIndex",
        "expectedCurrentBonePath", "targetBonePath", "expectedMeshName", "preview",
    )
    slot_keys = ("boneIndex", "expectedCurrentBonePath", "targetBonePath")
    if "items" in params:
        required = tuple(key for key in required if key not in slot_keys)
        items = params["items"]
        if (any(key in params for key in slot_keys) or not isinstance(items, list) or not items
                or any(not isinstance(item, dict) or set(item) != set(slot_keys)
                       or type(item["boneIndex"]) is not int or item["boneIndex"] < 0
                       or any(not isinstance(item[k], str) or not item[k].strip() for k in slot_keys[1:])
                       for item in items)
                or len({item["boneIndex"] for item in items}) != len(items)):
            return _canonical_remap_failure(
                error_code="remap_skinned_mesh_bone_items_invalid",
                error="Use either a single slot or items with distinct bone indices and exact paths.",
                failure_layer="external_tool_arguments", failure_phase="argument_validation",
            )
    missing = [key for key in required if key not in params]
    if missing:
        return _canonical_remap_failure(
            error_code="remap_skinned_mesh_bone_arguments_missing",
            error="Missing required fields: " + ", ".join(missing),
            failure_layer="external_tool_arguments",
            failure_phase="argument_validation",
        )
    if any(
        isinstance(params[key], bool) or not isinstance(params[key], int)
        for key in ("componentIndex", "boneIndex") if key in params
    ):
        return _canonical_remap_failure(
            error_code="remap_skinned_mesh_bone_index_invalid",
            error="componentIndex and boneIndex must be integers.",
            failure_layer="external_tool_arguments",
            failure_phase="argument_validation",
        )
    component_index = params["componentIndex"]
    bone_index = params.get("boneIndex", 0)
    if component_index < 0 or bone_index < 0:
        return _canonical_remap_failure(
            error_code="remap_skinned_mesh_bone_index_invalid",
            error="componentIndex and boneIndex must be zero or greater.",
            failure_layer="external_tool_arguments",
            failure_phase="argument_validation",
        )
    request = {
        "gameObjectPath": str(params["gameObjectPath"]),
        "componentIndex": component_index,
        **({"items": params["items"]} if "items" in params else {key: params[key] for key in slot_keys}),
        "expectedMeshName": str(params["expectedMeshName"]).strip(),
        "preview": bool(params["preview"]),
    }
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(settings, "vrc_remap_skinned_mesh_bone", request, preserve_tool_error=True)
        ),
        "remap skinned mesh bone",
    )
    payload.setdefault("ok", payload.get("success") is not False)
    if payload.get("ok") is False:
        # Preserve every Core-provided value while filling only absent fields.
        payload.setdefault("errorCode", "vrc_remap_skinned_mesh_bone_failed")
        payload.setdefault("error", "Unity remap skinned mesh bone failed.")
        payload.setdefault("failureLayer", "unity_core")
        payload.setdefault("failurePhase", "tool_execution")
        payload.setdefault("causeChain", [])
        payload.setdefault("mutationStarted", False)
        payload.setdefault("committed", False)
        payload.setdefault("commitState", "unknown")
        payload.setdefault("commitStateKnown", payload.get("commitState") != "unknown")
        payload.setdefault("toolRoutingStarted", True)
    return payload
