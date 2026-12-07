"""Prepare and execute approved Unity optimizer component changes."""
from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

from backend.common import redaction, values as backend_values
from backend.common.values import ensure_dict, ensure_dict_payload
from backend.unity import editor as unity_editor, scene as unity_scene
from backend.workspace import selection as workspace_selection
from backend.workspace.connection import build_agent_connection_request
from optimization_apply_preview import (
    confirmed_ttt_material_paths,
    meshia_relative_vertex_count,
    normalize_optimizer_profile_id,
)
from package_install_workflow_service import resolve_project_path
from prepared_shader_tuning_writes import canonical_sha256 as shader_evidence_sha256
from prepared_unity_execution import (
    PREPARED_UNITY_EXECUTION_ARGUMENT_KEY,
    build_prepared_execution_plan,
    install_prepared_calls,
    prepared_evidence,
)
from vrchat_blendshape_agent import Settings, invoke_unity_mcp

load_dashboard_settings: Callable[[Any], Settings]
emit_log: Callable[[str, str, str, dict[str, Any]], None]


def _lac_component_properties(profile: str) -> dict[str, Any]:
    profile_id = normalize_optimizer_profile_id(profile)
    if profile_id in {"pc_conservative", "high_quality"}:
        return {
            "Preset": "HighQuality",
            "Strategy": "Combined",
            "FastWeight": 0.1,
            "HighAccuracyWeight": 0.5,
            "PerceptualWeight": 0.4,
            "HighComplexityThreshold": 0.3,
            "LowComplexityThreshold": 0.1,
            "MinDivisor": 1,
            "MaxDivisor": 2,
            "MaxResolution": 2048,
            "MinResolution": 256,
            "ForcePowerOfTwo": True,
            "MinSourceSize": 1024,
            "SkipIfSmallerThan": 512,
            "TargetPlatform": "Auto",
            "UseHighQualityFormatForHighComplexity": True,
            "ProcessMainTextures": True,
            "ProcessNormalMaps": True,
            "ProcessEmissionMaps": True,
            "ProcessOtherTextures": True,
            "SkipUnknownUncompressedTextures": True,
        }
    return {
        "Preset": "Balanced",
        "Strategy": "Combined",
        "FastWeight": 0.3,
        "HighAccuracyWeight": 0.5,
        "PerceptualWeight": 0.2,
        "HighComplexityThreshold": 0.7,
        "LowComplexityThreshold": 0.2,
        "MinDivisor": 1,
        "MaxDivisor": 8,
        "MaxResolution": 2048,
        "MinResolution": 64,
        "ForcePowerOfTwo": True,
        "MinSourceSize": 256,
        "SkipIfSmallerThan": 128,
        "TargetPlatform": "Auto",
        "UseHighQualityFormatForHighComplexity": True,
        "ProcessMainTextures": True,
        "ProcessNormalMaps": True,
        "ProcessEmissionMaps": True,
        "ProcessOtherTextures": True,
        "SkipUnknownUncompressedTextures": True,
    }


def _optimizer_component_properties(optimizer_id: str, profile: str, options: dict[str, Any] | None = None) -> dict[str, Any]:
    options = ensure_dict(options or {})
    if optimizer_id == "lac":
        return _lac_component_properties(profile)
    if optimizer_id == "ma2bt_pro":
        return {
            "compactMode": True,
            "convertMultiState": True,
            "mergeIdenticalBlendTreesAndAnimations": True,
            "scanAllLayers": False,
            "maResponsivePrefixes": ["MA Responsive: ", "RC MA Responsive: "],
        }
    if optimizer_id == "textrans_tool":
        material_paths = confirmed_ttt_material_paths({}, options)
        properties: dict[str, Any] = {}
        if material_paths:
            properties["AtlasTargetMaterials"] = material_paths
        reference = str(options.get("allMaterialMergeReference") or options.get("mergeReference") or "").strip()
        if reference:
            properties["AllMaterialMergeReference"] = reference.replace("\\", "/")
        return properties
    if optimizer_id == "meshia":
        ratio, _ratio_error = meshia_relative_vertex_count(
            normalize_optimizer_profile_id(profile),
            options,
        )
        return {
            "target": {
                "Kind": "RelativeVertexCount",
                "Value": ratio,
            }
        }
    return {}


def _optimizer_component_snapshot(
    project_path: str,
    target_path: str,
    component_type: str,
) -> tuple[bool, int, dict[str, Any], list[dict[str, Any]]]:
    """Read the exact component layout used to bind an optimizer approval."""
    payload = unity_scene.get_gameobject_sync({"projectPath": project_path, "gameObjectPath": target_path})
    if not payload.get("ok"):
        raise RuntimeError(payload.get("error") or "Optimizer target inspection failed.")
    raw_components = payload.get("components")
    if not isinstance(raw_components, list) or not all(
        isinstance(item, dict) or (isinstance(item, str) and bool(item.strip()))
        for item in raw_components
    ):
        raise RuntimeError("Optimizer target component inventory is invalid.")
    copied_components = [
        copy.deepcopy(item) if isinstance(item, dict) else {"type": item.strip()}
        for item in raw_components
    ]
    component_short = component_type.rsplit(".", 1)[-1]
    for index, component in enumerate(copied_components):
        values = {
            str(component.get("type") or ""),
            str(component.get("fullName") or ""),
            str(component.get("componentType") or ""),
            str(component.get("name") or ""),
        }
        if component_type in values or component_short in values or any(
            value.endswith(f".{component_short}") for value in values
        ):
            return True, index, component, copied_components
    return False, len(copied_components), {}, copied_components


def _optimizer_component_calls(
    *,
    target_path: str,
    component_type: str,
    component_index: int,
    add_component: bool,
    properties: dict[str, Any],
) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []
    if add_component:
        calls.append(("vrc_add_component", {
            "gameObjectPath": target_path,
            "componentType": component_type,
            "preview": False,
        }))
    for property_path, value in properties.items():
        calls.append(("vrc_set_property", {
            "gameObjectPath": target_path,
            "componentType": component_type,
            "componentIndex": component_index,
            "propertyPath": property_path,
            "preview": False,
            "value": value,
        }))
    if not calls:
        raise RuntimeError("Optimizer configuration has no bounded Unity writes.")
    return calls


def prepare_configure_optimizer_component_request(
    arguments: dict[str, Any], preview: Any,
) -> tuple[dict[str, Any], Any]:
    """Freeze component identity, add/reuse decision, and every Core write before approval."""
    if PREPARED_UNITY_EXECUTION_ARGUMENT_KEY in arguments:
        raise RuntimeError("Caller may not provide the reserved prepared Unity execution key.")
    params = dict(arguments or {})
    optimizer_id = str(params.get("optimizerId") or params.get("optimizer_id") or "").strip()
    mode = str(params.get("mode") or "").strip()
    avatar_path = str(params.get("avatarPath") or params.get("avatar_path") or "").strip()
    target_path = str(params.get("targetPath") or params.get("target_path") or "").strip() or avatar_path
    component_type = str(params.get("componentType") or params.get("component_type") or "").strip()
    if not optimizer_id or not mode or not avatar_path or not target_path or not component_type:
        raise RuntimeError("optimizerId, mode, avatarPath, targetPath, and componentType are required.")
    project_path = resolve_project_path(
        params,
        workspace_selection.DASHBOARD_STATE.selected_project_path if workspace_selection.DASHBOARD_STATE else "",
    )
    profile = normalize_optimizer_profile_id(
        params.get("profile") or "pc_conservative"
    )
    options = ensure_dict(params.get("options") or {})
    present, component_index, component, components = _optimizer_component_snapshot(
        project_path, target_path, component_type,
    )
    properties = _optimizer_component_properties(optimizer_id, profile, options)
    if not properties and present:
        raise RuntimeError("Optimizer configuration has no validated component properties.")
    prepared = {
        "optimizerId": optimizer_id,
        "mode": mode,
        "avatarPath": avatar_path,
        "targetPath": target_path,
        "componentType": component_type,
        "projectPath": project_path,
        "profile": profile,
        "options": options,
    }
    calls = _optimizer_component_calls(
        target_path=target_path,
        component_type=component_type,
        component_index=component_index,
        add_component=not present,
        properties=properties,
    )
    evidence = {
        "targetPath": target_path,
        "componentType": component_type,
        "componentPresent": present,
        "componentIndex": component_index,
        "component": component,
        "components": components,
        "properties": properties,
    }
    return install_prepared_calls(prepared, calls, evidence), preview


def configure_optimizer_component_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    evidence = prepared_evidence(params)
    if not isinstance(evidence, dict):
        raise RuntimeError("Prepared optimizer evidence is invalid.")
    target_path = str(evidence.get("targetPath") or "")
    component_type = str(evidence.get("componentType") or "")
    present = evidence.get("componentPresent")
    component_index = evidence.get("componentIndex")
    if not target_path or not component_type or not isinstance(present, bool) or isinstance(component_index, bool) or not isinstance(component_index, int):
        raise RuntimeError("Prepared optimizer evidence is incomplete.")
    project_path = resolve_project_path(
        params,
        workspace_selection.DASHBOARD_STATE.selected_project_path if workspace_selection.DASHBOARD_STATE else "",
    )
    current_present, current_index, current_component, current_components = _optimizer_component_snapshot(
        project_path, target_path, component_type,
    )
    if current_present != present or current_components != evidence.get("components"):
        raise RuntimeError("Optimizer component layout drifted after approval.")
    if present and (current_index != component_index or current_component != evidence.get("component")):
        raise RuntimeError("Optimizer component identity drifted after approval.")
    if not present and component_index != len(current_components):
        raise RuntimeError("Optimizer component insertion index drifted after approval.")
    expected_calls = _optimizer_component_calls(
        target_path=target_path,
        component_type=component_type,
        component_index=component_index,
        add_component=not present,
        properties=ensure_dict(evidence.get("properties") or {}),
    )
    calls = build_prepared_execution_plan(params)
    if calls != expected_calls:
        raise RuntimeError("Prepared optimizer Core calls drifted.")
    steps: list[dict[str, Any]] = []
    written_values: dict[str, Any] = {}
    settings = load_dashboard_settings(build_agent_connection_request(params))
    for index, (tool_name, tool_arguments) in enumerate(calls):
        result = ensure_dict_payload(
            backend_values.extract_tool_result_payload(invoke_unity_mcp(settings, tool_name, tool_arguments)),
            "optimizer component write",
        )
        if result.get("ok") is False:
            raise RuntimeError(result.get("error") or f"Optimizer Core write failed: {tool_name}")
        if tool_name == "vrc_set_property":
            property_path = str(tool_arguments.get("propertyPath") or "")
            if "newValue" not in result:
                raise RuntimeError(f"Optimizer Core write omitted readback value: {property_path}")
            written_values[property_path] = copy.deepcopy(result["newValue"])
        steps.append({"id": f"core_{index}", "tool": tool_name, "status": "done", "result": redaction.redact_sensitive(result)})
        if tool_name == "vrc_add_component":
            added_present, added_index, _added_component, _added_components = _optimizer_component_snapshot(
                project_path, target_path, component_type,
            )
            if not added_present or added_index != component_index:
                raise RuntimeError("Optimizer component add result did not match the approved insertion index.")
    readback: list[dict[str, Any]] = []
    for property_path, expected_value in ensure_dict(evidence.get("properties") or {}).items():
        read = unity_editor.read_component_property_sync({
            "projectPath": project_path,
            "gameObjectPath": target_path,
            "componentType": component_type,
            "componentIndex": component_index,
            "propertyPath": property_path,
        })
        if not read.get("ok"):
            raise RuntimeError(read.get("error") or f"Optimizer property readback failed: {property_path}")
        if "propertyValue" not in read:
            raise RuntimeError(f"Optimizer property readback omitted value: {property_path}")
        if property_path not in written_values or shader_evidence_sha256(read["propertyValue"]) != shader_evidence_sha256(written_values[property_path]):
            raise RuntimeError(f"Optimizer property readback drifted after write: {property_path}")
        simple_expected = isinstance(expected_value, (str, bool, int, float))
        if isinstance(expected_value, list) and isinstance(read["propertyValue"], list):
            simple_expected = all(isinstance(item, (str, bool, int, float, type(None))) for item in expected_value + read["propertyValue"])
        if simple_expected and shader_evidence_sha256(read["propertyValue"]) != shader_evidence_sha256(expected_value):
            raise RuntimeError(f"Optimizer property readback did not match the approved value: {property_path}")
        readback.append({"propertyPath": property_path, "expected": expected_value, "result": read})
    emit_log("info", "optimization", "Optimizer component configured.", {"optimizerId": params.get("optimizerId"), "mode": params.get("mode")})
    return {
        "ok": True,
        "schema": "vrcforge.optimization.configure_component.v1",
        "optimizerId": params.get("optimizerId"),
        "mode": params.get("mode"),
        "profile": params.get("profile"),
        "avatarPath": params.get("avatarPath"),
        "targetPath": target_path,
        "componentType": component_type,
        "componentIndex": component_index,
        "steps": steps,
        "readback": readback,
        "validationRequired": False,
        "readbackVerified": True,
        "rollbackProofRequired": True,
    }
