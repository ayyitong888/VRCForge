"""Project the registered operations against one bound Core inventory."""
from unity_mcp_tool_contract import AVATAR_TOOL_NAMES, EXPECTED_TOOL_NAMES, WORLD_TOOL_NAMES
from optimization_service import STABLE_OPTIMIZATION_APPLY_REQUEST_GATEWAY_NAMES


# Gateway-only workflows and SDK-specific uses of otherwise shared Core commands.
# The action also covers its preview. New actions are shared unless listed here.
_AVATAR_ACTIONS = frozenset({
    "add_outfit",
    "apply_tuning_preset",
    "atomic_reference_rename",
    "avatar_encryption_addon_apply",
    "avatar_encryption_addon_remove",
    "avatar_encryption_addon_status",
    "avatar_encryption_liltoon_apply_request",
    "avatar_encryption_plan",
    "avatar_encryption_poiyomi_apply_request",
    "avatar_encryption_preview",
    "avatar_encryption_remove_request",
    "avatar_encryption_research_report",
    "avatar_encryption_scan",
    "component_feature",
    "create_component_feature",
    "create_wardrobe",
    "gesture_manager_enter_play_mode",
    "gesture_manager_set_parameter",
    "gesture_manager_status",
    "get_avatar_upload_status",
    "get_runtime_observation",
    "get_setup_outfit_status",
    "list_avatars",
    "optimization_aao_hidden_body_cut_plan",
    "optimization_aao_trace_plan",
    "optimization_baseline_scan",
    "optimization_dependency_doctor",
    "optimization_lac_profile_plan",
    "optimization_ma2bt_convertibility_plan",
    "optimization_ma2bt_skipped_reasons",
    "optimization_ma_responsive_layer_audit",
    "optimization_meshia_simplify_plan",
    "optimization_parameter_animator_usage",
    "optimization_parameter_behavior_regression",
    "optimization_parameter_budget_audit",
    "optimization_parameter_compressibility_plan",
    "optimization_parameter_inventory",
    "optimization_parameter_menu_map",
    "optimization_parameter_path_to_skill",
    "optimization_parameter_vrcfury_compressor_plan",
    "optimization_performance_tools_report",
    "optimization_physbone_audit",
    "optimization_physbone_reduce_plan",
    "optimization_plan",
    "optimization_profile_diff",
    "optimization_rollback_verify",
    "optimization_shader_adapter_registry",
    "optimization_target_profile",
    "optimization_ttt_atlas_plan",
    "optimization_upload_gate_audit",
    "optimization_upload_gate_fix_plan",
    "optimization_validation_delta",
    "optimization_visual_regression_plan",
    "optimization_vrcfury_compatibility_report",
    "parameter_bit_packing",
    "plan_face_tuning",
    "reapply_tuning_history",
    "rollback_parameters",
    "run_face_tuning",
    "scan_avatar_items",
    "scan_modular_avatar",
    "scan_vrcfury",
    "start_runtime_observation",
}) | frozenset(name.removeprefix("vrcforge_") for name in STABLE_OPTIMIZATION_APPLY_REQUEST_GATEWAY_NAMES)

_COMMANDS = {
    "capture_screenshot": "capture_scene_view", "capture_multi_screenshot": "capture_scene_view",
    "scan_parameters": "scan_avatar_parameters",
    "optimization_mesh_triangle_audit": "scan_mesh_triangles",
    "scan_materials": "scan_avatar_materials", "scene_object_duplicate": "duplicate_scene_object",
    "scene_object_prefab": "save_scene_object_as_prefab", "constraint_sources": "set_constraint_sources",
    "unity_constraint_conversion": "convert_unity_constraint", "list_execution_targets": "get_execution_targets",
    "scan_blendshapes": "export_blendshapes",
    "undo_blendshapes": "apply_blendshapes",
    "blendshape_apply": "apply_blendshapes",
}


def project_visibility(status):
    modules = status.get("enabledModules")
    if not status.get("connected") or not isinstance(modules, list):
        return lambda name: True
    commands = set(status["tools"]["vrcForgeToolNames"])

    avatar = "avatar" in modules
    world = "world" in modules

    def visible(name):
        action = name.removeprefix("vrcforge_").removeprefix("preview_")
        # Project-level readiness and job status are shared by both SDKs.
        if action in {"build_test_readiness", "get_build_test_status"}:
            return avatar or world
        if action == "read_vrchat_sdk_builder_alerts":
            return ((world and "vrc_world_build_readiness" in commands)
                    or (avatar and "vrc_read_vrchat_sdk_builder_alerts" in commands))
        command = "vrc_" + _COMMANDS.get(action, action)
        # A single interaction block contains both UdonSharp and Avatar integrations.
        if command in WORLD_TOOL_NAMES:
            return world and command in commands
        if command in AVATAR_TOOL_NAMES:
            return avatar and command in commands
        if not avatar and action in _AVATAR_ACTIONS:
            return False
        return command not in EXPECTED_TOOL_NAMES or command in commands

    return visible
