"""Project-scoped Unity command membership and registration evidence."""

from __future__ import annotations

from logging import Logger
from typing import Any

from backend.unity.udon_contract import CORE as UDON_COMMANDS

BLENDSHAPE_FACT_TOOL_NAMES = frozenset({"vrc_inspect_blendshape_impact", "vrc_scan_blendshape_drivers"})

AVATAR_TOOL_NAMES = frozenset({
    "vrc_add_modular_avatar_component",
    "vrc_add_outfit_part",
    "vrc_add_wardrobe_outfit",
    "vrc_apply_clothing_fx",
    "vrc_apply_parameter_optimization",
    "vrc_avatar_upload_readiness",
    "vrc_build_and_upload_avatar",
    "vrc_build_parameter_bit_packed_clone",
    "vrc_build_test_avatar",
    "vrc_configure_aao_merge_physbone",
    "vrc_convert_unity_constraint",
    "vrc_ensure_expression_menu_control",
    "vrc_ensure_expression_parameter",
    "vrc_export_vrm",
    "vrc_inspect_modular_avatar_component",
    "vrc_manage_expression_menu",
    "vrc_manage_expression_parameters",
    "vrc_manage_wardrobe",
    "vrc_read_avatar_descriptor",
    "vrc_read_vrchat_sdk_builder_alerts",
    "vrc_rollback_avatar_parameters",
    "vrc_scan_avatar_controls",
    "vrc_scan_avatar_parameters",
    "vrc_scan_avatar_performance",
    "vrc_scan_thry_avatar_performance",
    "vrc_scan_wardrobe",
    "vrc_setup_outfit",
    "vrc_write_avatar_descriptor",
})
SCENE_AUTHORING_COMMANDS = frozenset({
    "vrc_cancel_lightmap_bake",
    "vrc_create_animator_controller",
    "vrc_create_material",
    "vrc_execute_transaction",
    "vrc_get_lightmap_bake_settings",
    "vrc_get_lightmap_bake_status",
    "vrc_get_render_settings",
    "vrc_scan_mesh_triangles",
    "vrc_set_lightmap_bake_settings",
    "vrc_set_render_settings",
    "vrc_set_static_editor_flags",
    "vrc_start_lightmap_bake",
})
CORE_TOOL_NAMES = BLENDSHAPE_FACT_TOOL_NAMES | SCENE_AUTHORING_COMMANDS | frozenset({
    "vrc_add_component",
    "vrc_apply_blendshapes",
    "vrc_apply_diagnostic_fix",
    "vrc_apply_material_tuning",
    "vrc_atomic_reference_rename",
    "vrc_capture_scene_view", "vrc_capture_views", "vrc_solve_mesh_fit", "vrc_inspect_ndmf_dry_run",
    "vrc_create_component_feature",
    "vrc_create_gameobject",
    "vrc_create_safe_backup",
    "vrc_delete_gameobject",
    "vrc_duplicate_project_asset",
    "vrc_duplicate_scene_asset",
    "vrc_duplicate_scene_object",
    "vrc_ensure_animator_state",
    "vrc_execute_unity_editor_menu",
    "vrc_export_blendshapes",
    "vrc_find_assets",
    "vrc_flatten_material_variant",
    "vrc_gesture_manager_enter_play_mode",
    "vrc_gesture_manager_set_parameter",
    "vrc_get_asset_info",
    "vrc_get_compile_errors",
    "vrc_get_execution_targets",
    "vrc_get_gameobject",
    "vrc_manage_fx_animator",
    "vrc_physics_query",
    "vrc_get_ndmf_errors",
    "vrc_get_property",
    "vrc_get_runtime_observation",
    "vrc_get_scene_view_display",
    "vrc_import_unitypackage",
    "vrc_inspect_editor_capabilities",
    "vrc_inspect_editor_ui",
    "vrc_inspect_material_properties",
    "vrc_inspect_skinned_mesh_bone_usage",
    "vrc_inspect_skinned_mesh_deformation",
    "vrc_instantiate_prefab",
    "vrc_invoke_user_tool",
    "vrc_list_user_tools",
    "vrc_move_asset",
    "vrc_poll_job",
    "vrc_prepare_checkpoint",
    "vrc_refresh_asset_database",
    "vrc_reload_after_checkpoint_restore",
    "vrc_relocate_generated_assets",
    "vrc_remap_skinned_mesh_bone",
    "vrc_remove_component",
    "vrc_rename_gameobject",
    "vrc_reparent_gameobject",
    "vrc_restore_safe_backup",
    "vrc_restore_scene_view_shaded",
    "vrc_revert_removed_component",
    "vrc_save_asset",
    "vrc_save_current_scene",
    "vrc_save_new_scene",
    "vrc_save_scene_object_as_prefab",
    "vrc_scan_animation_bindings",
    "vrc_scan_avatar_items",
    "vrc_scan_avatar_materials",
    "vrc_scan_avatar_reference_diagnostics",
    "vrc_scan_fx_animator",
    "vrc_scan_inbound_reference_closure",
    "vrc_scene_save",
    "vrc_scene_transition",
    "vrc_select_scene_object",
    "vrc_set_constraint_sources",
    "vrc_set_gameobject_active",
    "vrc_set_gameobject_layer",
    "vrc_set_material_shader",
    "vrc_set_material_texture",
    "vrc_set_model_import_settings",
    "vrc_set_play_mode",
    "vrc_set_property",
    "vrc_set_renderer_material_slot",
    "vrc_set_texture_import_settings",
    "vrc_start_runtime_observation",
    "vrc_texture_patch",
    "vrc_toggle_scene_object",
    "vrc_unpack_prefab",
    "vrc_user_adjustment_handoff",
    "vrc_write_animation_curve",
})
WORLD_TOOL_NAMES = frozenset(UDON_COMMANDS.values()) | frozenset({
    "vrc_build_test_world",
    "vrc_get_clientsim_state",
    "vrc_get_world_runtime_state", "vrc_inspect_world_lighting", "vrc_observe_world_batch", "vrc_get_world_observation",
    "vrc_world_build_readiness",
})
EXPECTED_TOOL_NAMES = CORE_TOOL_NAMES | AVATAR_TOOL_NAMES | WORLD_TOOL_NAMES


def required_tool_names(enabled_modules) -> frozenset[str]:
    required = CORE_TOOL_NAMES
    if "avatar" in enabled_modules:
        required |= AVATAR_TOOL_NAMES
    if "world" in enabled_modules:
        required |= WORLD_TOOL_NAMES
    return required


SCAN_SCOPE_TOOL_NAMES = frozenset({"vrc_capture_scan_scope", "vrc_validate_scan_scope"})


def required_for_project(required: tuple[str, ...], modules: list[str] | tuple[str, ...]) -> set[str]:
    return set(required) | (required_tool_names(modules) - CORE_TOOL_NAMES)


def apply_core_inventory(status: dict[str, Any], core_info: dict[str, Any], required: tuple[str, ...]) -> None:
    tools = status["tools"]
    modules = core_info.get("enabledModules")
    if isinstance(modules, list):
        status["enabledModules"] = modules
        status["registrationIssues"] = core_info.get("registrationIssues", [])
        status["unityVersion"] = core_info.get("unityVersion", "")
        names = sorted(set(core_info.get("toolNames") or ()) - SCAN_SCOPE_TOOL_NAMES)
        missing = sorted(required_for_project(required, modules) - set(names))
        tools.update(inspectionMode="core_info", inspectionSkipped=False, toolNames=names,
                     vrcForgeToolNames=names, totalTools=len(names), vrcForgeToolsCount=len(names),
                     missingRequiredVrcForgeTools=missing, ok=not missing)
        status.update(missingRequiredVrcForgeTools=missing, vrcForgeToolsRegistered=not missing)
        if missing:
            tools["error"] = "Missing required VRCForge Unity tools: " + ", ".join(missing)
            status.update(executionReady=False, blockerCode="unity_core_missing_tools", error=tools["error"])


def report_catalogue_differences(
    public: set[str], modules: list[str] | tuple[str, ...], exposure_layer: str,
    planning_names: frozenset[str], logger: Logger,
) -> None:
    expected = required_tool_names(modules)
    expected_scope = expected & planning_names if exposure_layer == "planning" else expected
    missing = sorted(expected_scope - public)
    extra = sorted(public - expected)
    if missing or extra:
        logger.warning(
            "Unity MCP Core %s tool catalogue differs from packaged contract "
            "(missing=%s, extra=%s); keeping Core connection active.",
            exposure_layer,
            missing,
            extra,
        )


def valid_inventory(info: dict[str, Any]) -> bool:
    modules, names = info.get("enabledModules"), info.get("toolNames")
    return (
        isinstance(modules, list) and "core" in modules and isinstance(names, list)
        and all(isinstance(name, str) for name in modules + names)
    )


def classify_tool(tool: dict[str, Any], read_only_names: frozenset[str]) -> dict[str, Any]:
    item = dict(tool)
    annotations = dict(tool["annotations"]) if isinstance(tool.get("annotations"), dict) else {}
    metadata = dict(tool["_meta"]) if isinstance(tool.get("_meta"), dict) else {}
    is_read_only = tool["name"] in read_only_names
    if not is_read_only:
        # Undeclared/extra Core tools stay write-classified and go through approval.
        annotations["readOnlyHint"] = None
        annotations["destructiveHint"] = True
        metadata["permission"] = "RequiresApproval"
    elif "permission" not in metadata:
        metadata["permission"] = "ReadOnly"
    item["annotations"] = annotations
    item["_meta"] = metadata
    return item
