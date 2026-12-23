"""Project the registered operations against one bound Core inventory."""
from unity_mcp_tool_contract import EXPECTED_TOOL_NAMES
from external_mcp_tool_blocks import EXTERNAL_MCP_READ_TOOL_BLOCKS, EXTERNAL_MCP_WRITE_TOOL_BLOCKS


# Host workflows that have no single identically named Core command.
_AVATAR_WORKFLOWS = frozenset().union(*(
    names for catalog in (EXTERNAL_MCP_READ_TOOL_BLOCKS, EXTERNAL_MCP_WRITE_TOOL_BLOCKS)
    for block, names in catalog.items()
    if block in {"avatar", "optimization", "encryption"} or block.startswith("integrations/")
))
_COMMANDS = {
    "scan_parameters": "scan_avatar_parameters",
    "scan_materials": "scan_avatar_materials", "scene_object_duplicate": "duplicate_scene_object",
    "scene_object_prefab": "save_scene_object_as_prefab", "constraint_sources": "set_constraint_sources",
    "unity_constraint_conversion": "convert_unity_constraint", "list_execution_targets": "get_execution_targets",
    "blendshape_apply": "apply_blendshapes",
}


def project_visibility(status):
    modules = status.get("enabledModules")
    if not status.get("connected") or not isinstance(modules, list):
        return lambda name: True
    commands = set(status["tools"]["vrcForgeToolNames"])

    def visible(name):
        action = name.removeprefix("vrcforge_").removeprefix("preview_")
        command = "vrc_" + _COMMANDS.get(action, action)
        if command in EXPECTED_TOOL_NAMES or command in commands:
            return command in commands
        if name in _AVATAR_WORKFLOWS or action.startswith(("avatar_", "world_", "udon_")):
            return ("world" if action.startswith(("world_", "udon_")) else "avatar") in modules
        if "outfit" in action or "wardrobe" in action or action == "list_avatars":
            return "avatar" in modules
        return True

    return visible
