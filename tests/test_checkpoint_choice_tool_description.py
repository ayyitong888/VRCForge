from tool_usage_contract import tool_usage_description


def test_write_tool_describes_explicit_checkpoint_opt_out_only() -> None:
    description = tool_usage_description(
        "vrcforge_example_write",
        "Edit the selected Unity object.",
        write=True,
    )
    assert "only when the user explicitly said not to use checkpoints" in description
    assert "never decide this yourself" in description
    assert "exact user instruction" in description
    assert "Omit checkpointChoice to keep the current session setting" in description
    assert "For a checkpointed write, skipping loses the retained restore point" in description
    assert "new sessions default to enabled" in description
    assert "mode:'require'" in description
    assert "atomic write behavior is unchanged" in description
    assert tool_usage_description("vrcforge_example_write", description, write=True) == description


def test_read_tool_description_does_not_advertise_checkpoint_choice() -> None:
    description = tool_usage_description(
        "vrcforge_example_read",
        "Inspect the selected Unity object.",
        write=False,
    )
    assert "checkpointChoice" not in description


def test_layer_move_and_bone_descriptions_use_approval_without_a_quote() -> None:
    from backend.host.composition import AGENT_GATEWAY

    tools = {item["name"]: item for item in AGENT_GATEWAY.build_external_mcp_tools("execution", tool_blocks=["*"])}
    for name in ("vrcforge_set_gameobject_layer", "vrcforge_move_asset", "vrcforge_remap_skinned_mesh_bone"):
        description = tools[name]["description"]
        assert "through approval" in description and "quote" not in description.lower()


def test_native_fix_rechecks_in_existing_scope_and_reserves_quotes_for_opt_out() -> None:
    from backend.host.composition import AGENT_GATEWAY
    from unity_editor_extension_tools import diagnostic_fix_request

    name = "vrcforge_apply_diagnostic_fix"
    handler = AGENT_GATEWAY._write_handlers[name]
    description = tool_usage_description(name, handler.description, write=True)
    instructions, checkpoint_choice = description.split(" Checkpoint choice:", 1)
    assert "within the authorized repair task" in instructions
    assert "fresh NDMF build as required by the repair" in instructions
    assert "follow the matching checkpoint recovery" in instructions
    assert all(section in instructions for section in ("When to use:", "When NOT to use:", "Negative example:"))
    assert "quote" not in instructions and "separately authorized" not in instructions
    assert "exact user instruction" in checkpoint_choice
    assert "only when the user explicitly said not to use checkpoints" in checkpoint_choice
    request = diagnostic_fix_request({
        "source": "sdk",
        "index": 2,
        "message": "Exact alert text from SDK.",
        "projectPath": "C:/fixture/project",
        "avatarPath": "Avatar",
    })
    assert request["message"] == "Exact alert text from SDK."
