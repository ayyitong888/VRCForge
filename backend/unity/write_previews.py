"""Prepare and dispatch the named Unity write tools through their approved execution path."""
from __future__ import annotations

from typing import Any
from backend.tools.contracts import AgentGatewayError
from backend.unity import approved_writes as unity_approved_writes
from constraint_source_write import build_wrapper_arguments as build_constraint_source_wrapper_arguments
from component_feature_write import build_wrapper_arguments as build_component_feature_wrapper_arguments
from unity_asset_move import AssetMoveError, build_wrapper_arguments as build_asset_move_wrapper_arguments
from material_shader_assignment import build_wrapper_arguments as build_material_shader_wrapper_arguments
from material_texture_assignment import build_wrapper_arguments as build_material_texture_wrapper_arguments
from material_variant_flatten import build_wrapper_arguments as build_material_variant_flatten_wrapper_arguments
from renderer_material_slot_assignment import build_wrapper_arguments as build_renderer_material_slot_wrapper_arguments
from atomic_reference_rename import build_wrapper_arguments as build_atomic_reference_rename_wrapper_arguments
from parameter_bit_packing import build_wrapper_arguments as build_parameter_bit_packing_wrapper_arguments
from scene_object_copy import (
    PREFAB_TOOL_NAME as SAVE_SCENE_OBJECT_AS_PREFAB_TOOL,
    build_wrapper_arguments as build_scene_object_copy_wrapper_arguments,
)
from texture_import_settings import build_wrapper_arguments as build_texture_import_settings_wrapper_arguments
from model_import_settings import build_wrapper_arguments as build_model_import_settings_wrapper_arguments
from project_asset_copy import (
    TOOL_NAME as PROJECT_ASSET_COPY_TOOL,
    build_wrapper_arguments as build_project_asset_copy_wrapper_arguments,
)
from scene_asset_duplicate import (
    TOOL_NAME as SCENE_ASSET_DUPLICATE_TOOL,
    build_wrapper_arguments as build_scene_asset_duplicate_wrapper_arguments,
)


def preview_material_shader_assignment_sync(params: dict[str, Any]) -> dict[str, Any]:
    _arguments, preview = unity_approved_writes.prepare_unity_mcp_write_request(
        build_material_shader_wrapper_arguments(params or {}),
        None,
    )
    return {"ok": True, "preview": preview}


def prepare_material_shader_assignment_request(
    params: dict[str, Any],
    caller_preview: Any,
) -> tuple[dict[str, Any], Any]:
    """Bind one direct material-shader atom to its authoritative Core preview."""

    return unity_approved_writes.prepare_unity_mcp_write_request(
        build_material_shader_wrapper_arguments(params or {}),
        caller_preview,
    )


def preview_material_variant_flatten_sync(params: dict[str, Any]) -> dict[str, Any]:
    _arguments, preview = unity_approved_writes.prepare_unity_mcp_write_request(build_material_variant_flatten_wrapper_arguments(params or {}), None)
    return {"ok": True, "preview": preview}


def prepare_material_variant_flatten_request(params: dict[str, Any], caller_preview: Any) -> tuple[dict[str, Any], Any]:
    return unity_approved_writes.prepare_unity_mcp_write_request(build_material_variant_flatten_wrapper_arguments(params or {}), caller_preview)


def preview_material_texture_assignment_sync(params: dict[str, Any]) -> dict[str, Any]:
    _arguments, preview = unity_approved_writes.prepare_unity_mcp_write_request(
        build_material_texture_wrapper_arguments(params or {}),
        None,
    )
    return {"ok": True, "preview": preview}


def prepare_material_texture_assignment_request(
    params: dict[str, Any],
    caller_preview: Any,
) -> tuple[dict[str, Any], Any]:
    return unity_approved_writes.prepare_unity_mcp_write_request(
        build_material_texture_wrapper_arguments(params or {}),
        caller_preview,
    )


def preview_renderer_material_slot_sync(params: dict[str, Any]) -> dict[str, Any]:
    _arguments, preview = unity_approved_writes.prepare_unity_mcp_write_request(
        build_renderer_material_slot_wrapper_arguments(params or {}),
        None,
    )
    return {"ok": True, "preview": preview}


def prepare_renderer_material_slot_request(
    params: dict[str, Any],
    caller_preview: Any,
) -> tuple[dict[str, Any], Any]:
    request = dict(params or {})
    return unity_approved_writes.prepare_unity_mcp_write_request(
        build_renderer_material_slot_wrapper_arguments(request),
        caller_preview,
    )


def preview_scene_object_copy_sync(params: dict[str, Any], tool_name: str) -> dict[str, Any]:
    try:
        _arguments, preview = unity_approved_writes.prepare_unity_mcp_write_request(
            build_scene_object_copy_wrapper_arguments(params or {}, tool_name),
            None,
        )
        return {"ok": True, "preview": preview}
    except AgentGatewayError as exc:
        details = dict(getattr(exc, "details", {}) or {})
        if details:
            return {"ok": False, **details}
        raise


def preview_project_asset_copy_sync(params: dict[str, Any]) -> dict[str, Any]:
    try:
        _arguments, preview = unity_approved_writes.prepare_unity_mcp_write_request(
            build_project_asset_copy_wrapper_arguments(params or {}),
            None,
        )
        return {"ok": True, "preview": preview}
    except AgentGatewayError as exc:
        details = dict(getattr(exc, "details", {}) or {})
        if details:
            return {"ok": False, **details}
        raise


def preview_scene_asset_duplicate_sync(params: dict[str, Any]) -> dict[str, Any]:
    try:
        _arguments, preview = unity_approved_writes.prepare_unity_mcp_write_request(
            build_scene_asset_duplicate_wrapper_arguments(params or {}),
            None,
        )
        return {"ok": True, "preview": preview}
    except AgentGatewayError as exc:
        details = dict(getattr(exc, "details", {}) or {})
        if details:
            return {"ok": False, **details}
        raise


def duplicate_project_asset_sync(params: dict[str, Any]) -> dict[str, Any]:
    """Execute the bound create-new project-asset copy Core tool."""

    request = dict(params or {})
    tool_name = str(request.get("toolName") or request.get("tool_name") or "").strip()
    if tool_name != PROJECT_ASSET_COPY_TOOL:
        return {
            "ok": False,
            "schema": "vrcforge.project_asset_copy.v1",
            "failureLayer": "gateway_validation",
            "errorCode": "invalid_tool_name",
            "error": "Project asset copy requires the vrc_duplicate_project_asset binding.",
            "mutationStarted": False,
            "committed": False,
            "commitState": "not_started",
            "requestMayHaveCommitted": False,
            "checkpointRecoveryRequired": False,
        }
    return unity_approved_writes.unity_mcp_write_sync(request)


def duplicate_scene_asset_sync(params: dict[str, Any]) -> dict[str, Any]:
    """Execute the bound create-new scene duplicate/open Core tool."""

    request = dict(params or {})
    tool_name = str(request.get("toolName") or request.get("tool_name") or "").strip()
    if tool_name != SCENE_ASSET_DUPLICATE_TOOL:
        return {
            "ok": False,
            "schema": "vrcforge.scene_asset_duplicate.v1",
            "failureLayer": "gateway_validation",
            "errorCode": "invalid_tool_name",
            "error": "Scene duplicate requires the vrc_duplicate_scene_asset binding.",
            "mutationStarted": False,
            "committed": False,
            "commitState": "not_started",
            "requestMayHaveCommitted": False,
            "checkpointRestoreRequired": False,
        }
    return unity_approved_writes.unity_mcp_write_sync(request)


def preview_texture_import_settings_sync(params: dict[str, Any]) -> dict[str, Any]:
    _arguments, preview = unity_approved_writes.prepare_unity_mcp_write_request(
        build_texture_import_settings_wrapper_arguments(params or {}),
        None,
    )
    return {"ok": True, "preview": preview}


def prepare_texture_import_settings_request(
    params: dict[str, Any],
    caller_preview: Any,
) -> tuple[dict[str, Any], Any]:
    """Bind one external atomic texture-import write to the Core preview receipt."""

    return unity_approved_writes.prepare_unity_mcp_write_request(
        build_texture_import_settings_wrapper_arguments(params or {}),
        caller_preview,
    )


def preview_model_import_settings_sync(params: dict[str, Any]) -> dict[str, Any]:
    _arguments, preview = unity_approved_writes.prepare_unity_mcp_write_request(
        build_model_import_settings_wrapper_arguments(params or {}),
        None,
    )
    return {"ok": True, "preview": preview}


def prepare_model_import_settings_request(
    params: dict[str, Any],
    caller_preview: Any,
) -> tuple[dict[str, Any], Any]:
    """Bind one model importer setting to its authoritative Core preview."""

    return unity_approved_writes.prepare_unity_mcp_write_request(
        build_model_import_settings_wrapper_arguments(params or {}),
        caller_preview,
    )


def preview_constraint_sources_sync(params: dict[str, Any]) -> dict[str, Any]:
    _arguments, preview = unity_approved_writes.prepare_unity_mcp_write_request(
        build_constraint_source_wrapper_arguments(params or {}),
        None,
    )
    return {"ok": True, "preview": preview}


def prepare_constraint_sources_request(
    params: dict[str, Any],
    caller_preview: Any,
) -> tuple[dict[str, Any], Any]:
    """Bind one direct constraint-source atom to its authoritative Core preview."""

    return unity_approved_writes.prepare_unity_mcp_write_request(
        build_constraint_source_wrapper_arguments(params or {}),
        caller_preview,
    )


def prepare_scene_object_prefab_request(
    params: dict[str, Any],
    caller_preview: Any,
) -> tuple[dict[str, Any], Any]:
    """Bind one create-new scene-object prefab atom to its authoritative preview."""

    return unity_approved_writes.prepare_unity_mcp_write_request(
        build_scene_object_copy_wrapper_arguments(
            params or {},
            SAVE_SCENE_OBJECT_AS_PREFAB_TOOL,
        ),
        caller_preview,
    )


def preview_component_feature_sync(params: dict[str, Any]) -> dict[str, Any]:
    _arguments, preview = unity_approved_writes.prepare_unity_mcp_write_request(
        build_component_feature_wrapper_arguments(params or {}),
        None,
    )
    return {"ok": True, "preview": preview}


def prepare_component_feature_request(
    params: dict[str, Any],
    caller_preview: Any,
) -> tuple[dict[str, Any], Any]:
    """Bind one external VRCFury feature write to the Core preview receipt."""

    return unity_approved_writes.prepare_unity_mcp_write_request(
        build_component_feature_wrapper_arguments(params or {}),
        caller_preview,
    )


def preview_parameter_bit_packing_sync(params: dict[str, Any]) -> dict[str, Any]:
    _arguments, preview = unity_approved_writes.prepare_unity_mcp_write_request(
        build_parameter_bit_packing_wrapper_arguments(params or {}),
        None,
    )
    return {"ok": True, "preview": preview}


def prepare_parameter_bit_packed_clone_request(
    params: dict[str, Any],
    caller_preview: Any,
) -> tuple[dict[str, Any], Any]:
    """Bind one source-preserving packed-clone atom to its authoritative preview."""

    return unity_approved_writes.prepare_unity_mcp_write_request(
        build_parameter_bit_packing_wrapper_arguments(params or {}),
        caller_preview,
    )


def preview_atomic_reference_rename_sync(params: dict[str, Any]) -> dict[str, Any]:
    _arguments, preview = unity_approved_writes.prepare_unity_mcp_write_request(
        build_atomic_reference_rename_wrapper_arguments(params or {}),
        None,
    )
    return {"ok": True, "preview": preview}


def prepare_atomic_reference_rename_request(
    params: dict[str, Any],
    caller_preview: Any,
) -> tuple[dict[str, Any], Any]:
    """Bind one complete reference-migration atom to its authoritative preview."""

    return unity_approved_writes.prepare_unity_mcp_write_request(
        build_atomic_reference_rename_wrapper_arguments(params or {}),
        caller_preview,
    )


def prepare_move_asset_request(params: dict[str, Any], caller_preview: Any) -> tuple[dict[str, Any], Any]:
    try:
        wrapper = build_asset_move_wrapper_arguments(params or {})
    except AssetMoveError as exc:
        raise AgentGatewayError(str(exc), status_code=400) from exc
    return unity_approved_writes.prepare_unity_mcp_write_request(wrapper, caller_preview)


def preview_move_asset_sync(params: dict[str, Any]) -> dict[str, Any]:
    _, preview = prepare_move_asset_request(params, None)
    return {"ok": True, **preview}
