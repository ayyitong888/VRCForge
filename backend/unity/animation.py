"""Avatar animation, expression and descriptor primitives."""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

from backend.common import values as backend_values
from backend.common.values import ensure_dict, ensure_dict_payload
from backend.tools.contracts import AgentGatewayError
from backend.unity import outfits, parameters
from backend.workspace.connection import build_agent_connection_request
from unity_execution_plans_scene import (
    build_ensure_animator_state_request,
    build_ensure_expression_menu_control_request,
    build_ensure_expression_parameter_request,
)
from vrchat_blendshape_agent import Settings, invoke_unity_mcp


load_dashboard_settings: Callable[[Any], Settings]


def ensure_expression_parameter_sync(params: dict[str, Any], preview: bool = False) -> dict[str, Any]:
    params = params or {}
    request = build_ensure_expression_parameter_request(params, preview)
    if not request["parameterName"]:
        return {"ok": False, "error": "parameterName is required."}
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(
                settings,
                "vrc_ensure_expression_parameter",
                request,
                execution_context={"lane": "app_preview"} if preview else None,
            )
        ),
        "ensure expression parameter",
    )
    payload.setdefault("ok", True)
    return payload


def ensure_expression_menu_control_sync(params: dict[str, Any], preview: bool = False) -> dict[str, Any]:
    params = params or {}
    request = build_ensure_expression_menu_control_request(params, preview)
    if not request["controlName"]:
        return {"ok": False, "error": "controlName is required."}
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(
                settings,
                "vrc_ensure_expression_menu_control",
                request,
                execution_context={"lane": "app_preview"} if preview else None,
            )
        ),
        "ensure expression menu control",
    )
    payload.setdefault("ok", True)
    return payload


def ensure_animator_state_sync(params: dict[str, Any], preview: bool = False) -> dict[str, Any]:
    params = params or {}
    request = build_ensure_animator_state_request(params, preview)
    if not request["layerName"]:
        return {"ok": False, "error": "layerName is required."}
    if not request["stateName"]:
        return {"ok": False, "error": "stateName is required."}
    if not request["parameterName"] and not request.get("controllerPath"):
        return {"ok": False, "error": "parameterName is required."}
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(
                settings,
                "vrc_ensure_animator_state",
                request,
                execution_context={"lane": "app_preview"} if preview else None,
            )
        ),
        "ensure animator state",
    )
    payload.setdefault("ok", True)
    return payload


def prepare_ensure_primitive_request(arguments: dict[str, Any], caller_preview: Any, *,
                                     build_request: Callable[[dict[str, Any], bool], dict[str, Any]],
                                     preview_core: Callable[..., dict[str, Any]], expected_action: str):
    """Seal the Core-owned asset plan into a standalone ensure approval."""
    prepared = copy.deepcopy(arguments or {})
    caller_scope = prepared.pop("expectedCheckpointAssetPaths", None)
    request = build_request(prepared, True)
    preview = ensure_dict(preview_core({**prepared, **request}, preview=True))
    plan = ensure_dict(preview.get("plan"))
    paths = plan.get("checkpointAssetPaths")
    if (preview.get("ok") is not True or preview.get("preview") is not True
            or plan.get("action") != expected_action or not isinstance(paths, list) or not paths
            or any(not isinstance(path, str) for path in paths)):
        raise AgentGatewayError("The Core did not return an exact preview asset footprint for approval.", status_code=409)
    if caller_scope is not None and caller_scope != paths:
        raise AgentGatewayError("The expected checkpoint assets differ from the authoritative Core plan.", status_code=409)
    prepared["expectedCheckpointAssetPaths"] = list(paths)
    return prepared, caller_preview


def _expression_menu_plan_paths(plan: dict[str, Any]) -> list[str]:
    paths = plan.get("plannedAssetPaths")
    if (not isinstance(paths, list) or not paths
            or any(not isinstance(path, str) or not path.startswith("Assets/") for path in paths)):
        raise ValueError("The expression-menu plan omitted its exact planned asset paths.")
    return sorted(set(paths))


def prepare_expression_menu_request(arguments: dict[str, Any], caller_preview: Any):
    """Bind menu execution to the exact Core root, owner and create outputs."""
    prepared = copy.deepcopy(arguments or {})
    caller_scope = prepared.pop("expectedPlanAssetPaths", None)
    preview = ensure_dict(manage_expression_menu_sync(prepared, preview=True))
    plan = ensure_dict(preview.get("plan"))
    if preview.get("ok") is not True or preview.get("preview") is not True:
        raise AgentGatewayError("The Core did not return an expression-menu plan for approval.", status_code=409)
    try:
        paths = _expression_menu_plan_paths(plan)
    except ValueError as exc:
        raise AgentGatewayError(str(exc), status_code=409) from exc
    if not paths or caller_scope is not None and caller_scope != paths:
        raise AgentGatewayError("The expected menu assets differ from the authoritative Core plan.", status_code=409)
    prepared["expectedPlanAssetPaths"] = paths
    return prepared, caller_preview


def _copy_if_present(source: dict[str, Any], target: dict[str, Any], *keys: str, out: str | None = None) -> None:
    for key in keys:
        if key in source:
            target[out or key] = source[key]
            return


def _avatar_primitive_request(params: dict[str, Any], preview: bool | None = None) -> dict[str, Any]:
    params = params or {}
    request: dict[str, Any] = {}
    for key in (
        "animatorRootPath", "assetOnly",
        "action",
        "edits",
        "avatarPath",
        "clipPath",
        "bindingPath",
        "objectPath",
        "componentType",
        "propertyName",
        "sourceBindingPath",
        "sourceComponentType",
        "sourcePropertyName",
        "deleteSource",
        "overwriteExisting",
        "constantFloat",
        "keys",
        "curves", "clips",
        "parameterName",
        "newName",
        "orderNames",
        "valueType",
        "defaultValue",
        "saved",
        "networkSynced",
        "menuPath",
        "controlName",
        "controlIndex",
        "controlType",
        "controlFloat",
        "value",
        "iconAssetPath",
        "subMenuAssetPath",
        "createSubMenu",
        "subParameters",
        "assetDir",
        "controllerPath",
        "fxControllerPath",
        "layerName",
        "stateName",
        "destinationStateName",
        "sourceStateName",
        "transitionIndex",
        "hasExitTime",
        "exitTime",
        "duration",
        "canTransitionToSelf",
        "interruptionSource",
        "orderedInterruption",
        "conditions",
        "parameterType",
        "conditionMode",
        "threshold",
        "writeDefaults",
        "motionClipPath",
        "speed",
        "expectedSpeed",
        "expectedPlanAssetPaths",
        "timeParameterActive",
        "timeParameter",
        "viewPosition",
        "lipSync",
        "visemeSkinnedMeshPath",
        "visemeBlendShapes",
        "expressionParametersPath",
        "expressionsMenuPath",
        "baseAnimationLayers",
        "specialAnimationLayers",
        "eyeLookSettingsSourceAvatarPath",
        "sourceDescriptorAvatarPath",
        "eyeLookEnabled",
    ):
        _copy_if_present(params, request, key)
    aliases = {
        "avatarPath": ("avatar_path",),
        "clipPath": ("clip_path",),
        "bindingPath": ("binding_path",),
        "componentType": ("component_type",),
        "propertyName": ("property_name",),
        "sourceBindingPath": ("source_binding_path",),
        "sourceComponentType": ("source_component_type",),
        "sourcePropertyName": ("source_property_name",),
        "deleteSource": ("delete_source",),
        "overwriteExisting": ("overwrite_existing",),
        "constantFloat": ("constant_float",),
        "parameterName": ("parameter_name",),
        "newName": ("new_name",),
        "orderNames": ("order_names",),
        "valueType": ("value_type",),
        "defaultValue": ("default_value",),
        "networkSynced": ("network_synced",),
        "menuPath": ("menu_path",),
        "controlName": ("control_name",),
        "controlIndex": ("control_index",),
        "controlType": ("control_type",),
        "controlFloat": ("control_float", "control_value"),
        "iconAssetPath": ("icon_asset_path",),
        "subMenuAssetPath": ("sub_menu_asset_path",),
        "createSubMenu": ("create_sub_menu",),
        "subParameters": ("sub_parameters",),
        "assetDir": ("asset_dir",),
        "controllerPath": ("controller_path",),
        "fxControllerPath": ("fx_controller_path",),
        "layerName": ("layer_name",),
        "stateName": ("state_name",),
        "destinationStateName": ("destination_state_name",),
        "sourceStateName": ("source_state_name",),
        "transitionIndex": ("transition_index",),
        "hasExitTime": ("has_exit_time",),
        "exitTime": ("exit_time",),
        "canTransitionToSelf": ("can_transition_to_self",),
        "parameterType": ("parameter_type",),
        "conditionMode": ("condition_mode",),
        "writeDefaults": ("write_defaults",),
        "motionClipPath": ("motion_clip_path",),
        "timeParameterActive": ("time_parameter_active",),
        "timeParameter": ("time_parameter",),
        "viewPosition": ("view_position",),
        "visemeSkinnedMeshPath": ("viseme_skinned_mesh_path",),
        "visemeBlendShapes": ("viseme_blend_shapes",),
        "expressionParametersPath": ("expression_parameters_path",),
        "expressionsMenuPath": ("expressions_menu_path",),
        "baseAnimationLayers": ("base_animation_layers",),
        "specialAnimationLayers": ("special_animation_layers",),
        "eyeLookSettingsSourceAvatarPath": ("eye_look_settings_source_avatar_path",),
        "sourceDescriptorAvatarPath": ("source_descriptor_avatar_path",),
        "eyeLookEnabled": ("eye_look_enabled",),
    }
    for canonical, alias_keys in aliases.items():
        if canonical not in request:
            _copy_if_present(params, request, *alias_keys, out=canonical)
    if preview is not None:
        request["preview"] = preview
    elif "preview" in params:
        request["preview"] = bool(params.get("preview"))
    return request


def scan_avatar_reference_diagnostics_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    request = {
        "gameObjectPath": params.get("gameObjectPath") or params.get("game_object_path") or "",
        "avatarPath": params.get("avatarPath") or params.get("avatar_path") or "",
        "scenePath": params.get("scenePath") or params.get("scene_path") or "",
    }
    request = {key: value for key, value in request.items() if value}
    settings = load_dashboard_settings(build_agent_connection_request(params))
    return ensure_dict_payload(
        backend_values.extract_tool_result_payload(invoke_unity_mcp(
            settings, "vrc_scan_avatar_reference_diagnostics",
            request,
        )),
        "scan scene references",
    )


def read_avatar_descriptor_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    request = _avatar_primitive_request(params)
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(invoke_unity_mcp(settings, "vrc_read_avatar_descriptor", request)),
        "read avatar descriptor",
    )
    payload.setdefault("ok", True)
    return payload


def write_avatar_descriptor_sync(params: dict[str, Any], preview: bool = False) -> dict[str, Any]:
    params = params or {}
    request = _avatar_primitive_request(params, preview=preview)
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(
                settings,
                "vrc_write_avatar_descriptor",
                request,
                execution_context={"lane": "app_preview"} if preview else None,
            )
        ),
        "write avatar descriptor",
    )
    payload.setdefault("ok", True)
    return payload


def curve_edit_target(arguments: dict[str, Any]) -> tuple:
    """Identify the existing numeric bindings being adjusted, independent of sampled values."""
    from animation_curve_input import expand_animation_curve_sets
    if arguments.get("action", "set_curve") != "set_curve":
        return ()
    params = expand_animation_curve_sets(arguments)
    bindings = []
    for clip in params.get("clips", [params]):
        for row in clip.get("curves", [clip]):
            if not clip.get("clipPath") or not row.get("propertyName"):
                return ()
            if "constantFloat" not in row and not all(
                isinstance(key.get("value"), (float, int)) for key in row.get("keys") or [{}]
            ):
                return ()
            bindings.append((clip["clipPath"], row.get("bindingPath", row.get("objectPath", "")),
                             row.get("componentType", "GameObject"), row["propertyName"],
                             row.get("overwriteExisting", False)))
    return (params.get("animatorRootPath"), params.get("assetOnly", False), tuple(sorted(bindings))) if bindings else ()


def prepare_animation_curve_request(arguments: dict[str, Any], _caller_preview: Any):
    from animation_curve_input import approved_clip_files

    prepared = copy.deepcopy(arguments or {})
    prepared.pop("previewClips", None)
    preview = ensure_dict(write_animation_curve_sync(prepared, preview=True))
    if preview.get("ok") is not True or preview.get("preview") is not True:
        raise AgentGatewayError("The Core did not return saved clip evidence for approval.", status_code=409)
    try:
        prepared["previewClips"] = approved_clip_files(prepared, preview.get("clipFiles"))
    except ValueError as exc:
        raise AgentGatewayError(str(exc), status_code=409) from exc
    return prepared, preview


def write_animation_curve_sync(params: dict[str, Any], preview: bool = False) -> dict[str, Any]:
    from animation_curve_input import expand_animation_curve_sets

    params = expand_animation_curve_sets(params or {})
    request = _avatar_primitive_request(params, preview=preview)
    if not preview and "previewClips" in params:
        request["previewClips"] = params["previewClips"]
    if "clips" not in request and not request.get("clipPath"):
        return {"ok": False, "error": "clipPath is required."}
    if "clips" not in request and "curves" not in request and not request.get("propertyName"):
        return {"ok": False, "error": "propertyName is required."}
    if "clips" not in request and "curves" not in request and request.get("action") in {"retarget_curve", "retarget", "move_binding", "copy_curve"} and not request.get("sourcePropertyName"):
        return {"ok": False, "error": "sourcePropertyName is required for retarget_curve."}
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(
                settings,
                "vrc_write_animation_curve",
                request,
                execution_context={"lane": "app_preview"} if preview else None,
            )
        ),
        "write animation curve",
    )
    payload.setdefault("ok", True)
    return payload


def manage_expression_parameters_sync(params: dict[str, Any], preview: bool = False) -> dict[str, Any]:
    params = params or {}
    request = _avatar_primitive_request(params, preview=preview)
    if not request.get("action"):
        return {"ok": False, "error": "action is required."}
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(
                settings,
                "vrc_manage_expression_parameters",
                request,
                execution_context={"lane": "app_preview"} if preview else None,
            )
        ),
        "manage expression parameters",
    )
    payload.setdefault("ok", True)
    return payload


def manage_expression_menu_sync(params: dict[str, Any], preview: bool = False) -> dict[str, Any]:
    params = params or {}
    request = _avatar_primitive_request(params, preview=preview)
    if not request.get("action"):
        return {"ok": False, "error": "action is required."}
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(
                settings,
                "vrc_manage_expression_menu",
                request,
                execution_context={"lane": "app_preview"} if preview else None,
            )
        ),
        "manage expression menu",
    )
    payload.setdefault("ok", True)
    return payload


def manage_fx_animator_sync(params: dict[str, Any], preview: bool = False) -> dict[str, Any]:
    params = params or {}
    request = _avatar_primitive_request(params, preview=preview)
    if "edits" not in request and not request.get("action"):
        return {"ok": False, "error": "action is required."}
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(
            invoke_unity_mcp(
                settings,
                "vrc_manage_fx_animator",
                request,
                execution_context={"lane": "app_preview"} if preview else None,
            )
        ),
        "manage FX animator",
    )
    payload.setdefault("ok", True)
    if not preview:
        from agent_write_verification_summary import bounded_write_verification_summary
        summary = bounded_write_verification_summary(payload, request)
        if summary is not None:
            payload["writeVerification"] = summary
    return payload


def scan_avatar_parameters_gateway_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    settings = load_dashboard_settings(build_agent_connection_request(params))
    avatar_path = str(params.get("avatar_path") or params.get("avatarPath") or "").strip()
    payload = outfits.scan_avatar_parameters_direct(settings, avatar_path)
    payload.setdefault("ok", True)
    return payload
