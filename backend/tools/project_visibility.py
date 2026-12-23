"""Project the registered operations against one bound Core inventory."""
from unity_mcp_tool_contract import AVATAR_TOOL_NAMES, EXPECTED_TOOL_NAMES, WORLD_TOOL_NAMES
from external_mcp_tool_blocks import EXTERNAL_MCP_READ_TOOL_BLOCKS, EXTERNAL_MCP_WRITE_TOOL_BLOCKS
from optimization_service import STABLE_OPTIMIZATION_APPLY_REQUEST_GATEWAY_NAMES


# Integration and optimizer registrations own whole Avatar workflows. The older
# "avatar" block also owns generic scene commands, so it cannot gate a whole block.
_AVATAR_WORKFLOWS = frozenset(STABLE_OPTIMIZATION_APPLY_REQUEST_GATEWAY_NAMES).union(*(
    names for catalog in (EXTERNAL_MCP_READ_TOOL_BLOCKS, EXTERNAL_MCP_WRITE_TOOL_BLOCKS)
    for block, names in catalog.items()
    if block in {"optimization", "encryption", "behavior/interaction_generated_systems"}
    or block.startswith("integrations/")
))
_MIXED_HIERARCHY = EXTERNAL_MCP_READ_TOOL_BLOCKS["avatar"] | EXTERNAL_MCP_WRITE_TOOL_BLOCKS["avatar"]
_COMMANDS = {
    "capture_screenshot": "capture_scene_view", "capture_multi_screenshot": "capture_scene_view",
    "scan_parameters": "scan_avatar_parameters",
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
        if not avatar and (name in _AVATAR_WORKFLOWS or
                           {"avatar", "avatars", "outfit", "wardrobe"}.intersection(action.split("_"))):
            return False
        if command in EXPECTED_TOOL_NAMES or command in commands:
            return command in commands
        return avatar or name not in _MIXED_HIERARCHY

    return visible
