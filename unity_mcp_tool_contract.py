"""The fixed public VRCForge Unity MCP tool-name contract."""

from __future__ import annotations

from typing import Any

CORE_IDENTITY = "vrcforge.unity-core"
HANDSHAKE_PROTOCOL = "vrcforge.core-handshake.v1"
PRODUCT_VERSION = "1.12.0-next.8"
TOOL_CONTRACT_VERSION = "206"
PREVIOUS_CORE_TOOL_CONTRACT_VERSION = "194"
CORE_UPDATE_REQUIRED_MESSAGE = "这是破坏性升级。请同步更新 Unity 插件，导入与当前 App 配套的 VRCForge.unitypackage。"
CORE_UPDATE_REQUIRED_CAUSE = "unity_core_upgrade_required"
CORE_CONTRACT_UNKNOWN_CAUSE = "unity_core_contract_unknown"
CORE_CONTRACT_UNKNOWN_MESSAGE = "无法确认 Unity Core 的工具合同版本，请检查或升级 Core。"

BLENDSHAPE_FACT_TOOL_NAMES = frozenset({"vrc_inspect_blendshape_impact", "vrc_scan_blendshape_drivers"})

WORLD_RUNTIME_TOOL_NAMES = frozenset({
    "vrc_get_clientsim_state", "vrc_get_world_runtime_state", "vrc_world_build_readiness", "vrc_build_test_world",
})
EXPECTED_TOOL_NAMES = WORLD_RUNTIME_TOOL_NAMES | BLENDSHAPE_FACT_TOOL_NAMES | frozenset(
    {
        "vrc_inspect_editor_capabilities", "vrc_inspect_editor_ui", "vrc_inspect_material_properties", "vrc_execute_unity_editor_menu", "vrc_apply_diagnostic_fix",
        "vrc_start_runtime_observation", "vrc_get_runtime_observation",
        "vrc_add_component", "vrc_add_modular_avatar_component", "vrc_add_outfit_part", "vrc_add_wardrobe_outfit",
        "vrc_apply_blendshapes", "vrc_apply_clothing_fx", "vrc_apply_material_tuning", "vrc_apply_parameter_optimization",
        "vrc_atomic_reference_rename", "vrc_avatar_upload_readiness", "vrc_build_and_upload_avatar", "vrc_build_parameter_bit_packed_clone", "vrc_build_test_avatar", "vrc_capture_scene_view",
        "vrc_configure_aao_merge_physbone", "vrc_convert_unity_constraint", "vrc_create_component_feature", "vrc_create_gameobject", "vrc_create_safe_backup", "vrc_delete_gameobject",
        "vrc_duplicate_scene_object", "vrc_duplicate_project_asset", "vrc_relocate_generated_assets", "vrc_move_asset", "vrc_duplicate_scene_asset", "vrc_ensure_animator_state", "vrc_ensure_expression_menu_control",
        "vrc_ensure_expression_parameter", "vrc_export_blendshapes", "vrc_export_vrm", "vrc_find_assets",
        "vrc_get_asset_info", "vrc_get_compile_errors", "vrc_get_ndmf_errors", "vrc_get_execution_targets", "vrc_get_gameobject", "vrc_get_scene_view_display", "vrc_restore_scene_view_shaded", "vrc_get_property", "vrc_gesture_manager_enter_play_mode", "vrc_gesture_manager_set_parameter", "vrc_import_unitypackage",
        "vrc_inspect_modular_avatar_component", "vrc_inspect_skinned_mesh_bone_usage", "vrc_inspect_skinned_mesh_deformation", "vrc_remap_skinned_mesh_bone", "vrc_instantiate_prefab",
        "vrc_manage_expression_menu", "vrc_manage_expression_parameters", "vrc_manage_fx_animator", "vrc_manage_wardrobe",
        "vrc_poll_job", "vrc_prepare_checkpoint", "vrc_read_avatar_descriptor", "vrc_read_vrchat_sdk_builder_alerts", "vrc_refresh_asset_database",
        "vrc_reload_after_checkpoint_restore", "vrc_remove_component",
        "vrc_rename_gameobject", "vrc_reparent_gameobject", "vrc_restore_safe_backup", "vrc_revert_removed_component", "vrc_rollback_avatar_parameters",
        "vrc_save_asset", "vrc_save_scene_object_as_prefab", "vrc_save_current_scene", "vrc_save_new_scene", "vrc_scene_save", "vrc_scene_transition", "vrc_select_scene_object", "vrc_scan_animation_bindings", "vrc_scan_avatar_controls", "vrc_scan_avatar_reference_diagnostics", "vrc_scan_avatar_items",
        "vrc_scan_avatar_materials", "vrc_scan_avatar_parameters", "vrc_scan_avatar_performance", "vrc_scan_fx_animator",
        "vrc_scan_inbound_reference_closure", "vrc_scan_thry_avatar_performance", "vrc_scan_wardrobe", "vrc_set_constraint_sources", "vrc_set_gameobject_active",
        "vrc_set_material_shader", "vrc_set_material_texture", "vrc_set_renderer_material_slot", "vrc_flatten_material_variant", "vrc_set_play_mode", "vrc_set_property", "vrc_set_texture_import_settings", "vrc_set_model_import_settings", "vrc_setup_outfit", "vrc_texture_patch",
        "vrc_toggle_scene_object", "vrc_unpack_prefab", "vrc_user_adjustment_handoff", "vrc_write_animation_curve", "vrc_write_avatar_descriptor",
        "vrc_list_user_tools", "vrc_invoke_user_tool",
    }
)
SCAN_SCOPE_TOOL_NAMES = frozenset({"vrc_capture_scan_scope", "vrc_validate_scan_scope"})
EXPECTED_TOOL_COUNT = len(EXPECTED_TOOL_NAMES)

# Contract revisions describe the required tool surface; protocol-range
# negotiation decides whether the App and Core can communicate. Revision 195
# adds read-only avatar reference diagnostics to revision 194. Revision 196
# exposes MA field shapes and complete curve property readback. Revision 197
# adds asset moves and active Scene View display controls. Revision 198 adds
# read-only Unity Editor UI Toolkit inspection. Revision 199 requires both
# BlendShape impact and driver reads. Revision 200 carries UnityPackage preview metadata.
# Revision 203 adds event-based Build & Test completion, invocation Console receipts and pose evidence.
# Revision 204 binds scene duplication to the source GUID without preview digests.
# Revision 206 adds atomic weighted bone chains to the existing remap tool.
# Revision 205 adds batch visibility toggles, temporary capture hideRendererPaths,
# and Spine + auxiliary child bone coverage in skinned mesh region inspection.
# Older revisions remain identifiable for upgrades.
PREVIOUS_CORE_UPGRADE_MISSING_TOOLS = BLENDSHAPE_FACT_TOOL_NAMES | frozenset(
    {"vrc_scan_avatar_reference_diagnostics", "vrc_move_asset", "vrc_get_scene_view_display", "vrc_restore_scene_view_shaded", "vrc_inspect_editor_ui"}
)
PREVIOUS_CORE_TOOL_NAMES = EXPECTED_TOOL_NAMES - PREVIOUS_CORE_UPGRADE_MISSING_TOOLS
PREVIOUS_CORE_TOOL_COUNT = len(PREVIOUS_CORE_TOOL_NAMES)


def parse_core_tool_contract(value: Any) -> int | None:
    revision = str(value) if type(value) in (int, str) else ""
    try:
        return int(revision) if revision.isascii() and revision.isdecimal() else None
    except ValueError:
        return None


def is_outdated_core_tool_contract(value: Any) -> bool:
    revision = parse_core_tool_contract(value)
    return revision is not None and revision < int(TOOL_CONTRACT_VERSION)


def core_tool_contract_blocker(value: Any) -> tuple[str, str] | None:
    revision = parse_core_tool_contract(value)
    if revision is None:
        return CORE_CONTRACT_UNKNOWN_CAUSE, CORE_CONTRACT_UNKNOWN_MESSAGE
    if revision < int(TOOL_CONTRACT_VERSION):
        return CORE_UPDATE_REQUIRED_CAUSE, CORE_UPDATE_REQUIRED_MESSAGE
    return None

# These tools are direct reads with no effect controls to inspect.
READ_ONLY_TOOL_NAMES = (WORLD_RUNTIME_TOOL_NAMES - {"vrc_build_test_world"}) | BLENDSHAPE_FACT_TOOL_NAMES | frozenset(
    {
        "vrc_inspect_editor_capabilities", "vrc_inspect_editor_ui", "vrc_inspect_material_properties",
        "vrc_get_runtime_observation",
        "vrc_find_assets",
        "vrc_get_asset_info",
        "vrc_get_compile_errors",
        "vrc_get_execution_targets",
        "vrc_get_ndmf_errors",
        "vrc_get_gameobject",
        "vrc_get_scene_view_display",
        "vrc_get_property",
        "vrc_inspect_skinned_mesh_bone_usage",
        "vrc_inspect_skinned_mesh_deformation",
        "vrc_inspect_modular_avatar_component",
        "vrc_poll_job",
        "vrc_read_avatar_descriptor",
        "vrc_read_vrchat_sdk_builder_alerts",
        "vrc_avatar_upload_readiness",
        "vrc_scan_avatar_reference_diagnostics",
        "vrc_scan_inbound_reference_closure",
        "vrc_list_user_tools",
    }
)

# Mixed tools can run in planning when their effect controls select a read.
# Core independently enforces the same controls from tool registration.
_REPORT_ONLY_TOOLS = frozenset({
    "vrc_scan_avatar_controls", "vrc_scan_avatar_parameters", "vrc_scan_avatar_performance",
    "vrc_scan_thry_avatar_performance", "vrc_scan_wardrobe",
})
_REPORT_WITHOUT_REFRESH_TOOLS = frozenset({
    "vrc_scan_avatar_items", "vrc_scan_avatar_materials", "vrc_scan_fx_animator",
})
PLANNING_TOOL_NAMES = READ_ONLY_TOOL_NAMES | _REPORT_ONLY_TOOLS | _REPORT_WITHOUT_REFRESH_TOOLS | {
    "vrc_capture_scene_view", "vrc_export_blendshapes", "vrc_scan_animation_bindings",
}


def is_direct_read_call(tool_name: str, arguments: dict[str, Any]) -> bool:
    """Identify Core calls that cannot produce files, refresh assets or capture a screenshot."""
    if tool_name in READ_ONLY_TOOL_NAMES:
        return True
    if not isinstance(arguments, dict):
        return False
    if tool_name == "vrc_capture_scene_view":
        return arguments.get("statusOnly") is True and _has_canonical_control(arguments, "statusOnly")
    if arguments.get("outputPath") != "" or not _has_canonical_control(arguments, "outputPath"):
        return False
    if tool_name in _REPORT_ONLY_TOOLS:
        return True
    if arguments.get("refreshAssets") is not False or not _has_canonical_control(arguments, "refreshAssets"):
        return False
    if tool_name in _REPORT_WITHOUT_REFRESH_TOOLS:
        return True
    if tool_name == "vrc_export_blendshapes":
        return arguments.get("returnPayloadOnly") is True and _has_canonical_control(arguments, "returnPayloadOnly")
    if tool_name != "vrc_scan_animation_bindings":
        return False
    return _valid_animation_read_selection(arguments)


def _has_canonical_control(arguments: dict[str, Any], name: str) -> bool:
    return all(key == name or not isinstance(key, str) or key.casefold() != name.casefold() for key in arguments)


def _valid_animation_read_selection(arguments: dict[str, Any]) -> bool:
    selection_fields = {"bindingView", "bindingSelectors", "bindingOffset", "bindingLimit", "clipOffset",
                        "keyOffset", "maxTotalKeys"}
    if not selection_fields.intersection(arguments):
        return True
    if arguments.get("bindingView", "details") not in ("summary", "index", "details"):
        return False
    selectors = arguments.get("bindingSelectors", [])
    if not isinstance(selectors, list) or len(selectors) > 32:
        return False
    for row in selectors:
        if (not isinstance(row, dict) or not {"path", "propertyName"}.intersection(row)
                or not set(row) <= {"path", "propertyName", "componentType"}):
            return False
        if any(not isinstance(value, str) or len(value.encode("utf-16-le", "surrogatepass")) // 2 > 1024
               or (key != "path" and not value) for key, value in row.items()):
            return False
    bounds = {
        "bindingOffset": (0, 2**31 - 1), "bindingLimit": (1, 256), "clipOffset": (0, 2**31 - 1),
        "keyOffset": (0, 2**31 - 1), "maxTotalKeys": (1, 4096), "maxKeysPerBinding": (1, 2000),
        "maxClips": (1, 2000),
    }
    return all(
        type(arguments[key]) is int and lower <= arguments[key] <= upper
        for key, (lower, upper) in bounds.items() if key in arguments
    )

if not READ_ONLY_TOOL_NAMES < EXPECTED_TOOL_NAMES:  # pragma: no cover - source-contract invariant.
    raise RuntimeError("VRCForge Unity MCP read-only contract is invalid.")
if not READ_ONLY_TOOL_NAMES < PLANNING_TOOL_NAMES < EXPECTED_TOOL_NAMES:  # pragma: no cover
    raise RuntimeError("VRCForge Unity MCP planning exposure contract is invalid.")
