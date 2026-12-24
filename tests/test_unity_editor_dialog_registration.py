def test_native_dialog_tools_are_exposed_without_a_core_binding():
    from backend.host import composition as host
    from unity_tool_schema_projection import canonical_unity_write_tool_input_schema

    read_name = "vrcforge_inspect_unity_editor_dialogs"
    write_name = "vrcforge_handle_unity_editor_dialog"
    gateway = host.AGENT_GATEWAY
    planning = host.create_runtime_planner_catalog().read("planning")
    execution = host.create_runtime_planner_catalog().read("execution")
    assert read_name in {tool.runtime_name for tool in planning.visible_tools}
    assert write_name not in {tool.runtime_name for tool in planning.visible_tools}
    tools = {tool.runtime_name: tool for tool in execution.visible_tools}
    assert tools[read_name].input_schema["required"] == ["projectPath"]
    schema = canonical_unity_write_tool_input_schema(write_name)
    assert "executionTarget" not in schema.get("required", [])
    assert schema["allOf"][0]["else"]["required"] == ["buttonHandle", "buttonText"]
    assert "sourceApprovalId" not in schema["allOf"][0]["else"]["required"]
    assert schema["properties"]["sourceApprovalId"]["type"] == "string"
    assert "Optional" in schema["properties"]["sourceApprovalId"]["description"]
    assert tools[write_name].input_schema["required"] == schema["required"]
    for name, field in schema["properties"].items():
        assert tools[write_name].input_schema["properties"][name] == field
    external = {tool["name"]: tool for tool in gateway.build_external_mcp_tools("execution", tool_blocks=["project"])}
    assert read_name in external and write_name in external
    assert external[write_name]["inputSchema"]["required"] == [
        field for field in schema["required"] if field != "projectPath"
    ]
    for name, field in schema["properties"].items():
        external_field = external[write_name]["inputSchema"]["properties"][name]
        if name == "projectPath":
            assert external_field["type"] == field["type"] == "string"
            assert external_field["minLength"] == 1
            assert "Supply the absolute project root when multiple Unity projects are connected." in external_field["description"]
            assert "With one connected project, this field may be omitted." in external_field["description"]
        else:
            assert external_field == field
    assert external[write_name]["_meta"]["inputEnvelopeExtension"]["requiredAtRuntime"] is False
    removed_reload_name = "vrcforge_confirm_unity_reload_dialog"
    assert removed_reload_name not in gateway._write_handlers
    assert removed_reload_name not in tools
    assert removed_reload_name not in external
    assert removed_reload_name not in {
        tool.runtime_name for tool in planning.visible_tools
    }


def test_dialog_policy_inherits_the_original_operation_checkpoint():
    from backend.host import composition as host

    handler = host.AGENT_GATEWAY._write_handlers["vrcforge_handle_unity_editor_dialog"]
    assert "unsaved in-memory scene or Editor changes" in handler.description
    assert "cannot be restored" in handler.description
    policy = host.AGENT_GATEWAY.approval_transactions._write_handler_rollback_policy(handler)
    assert handler.pre_write_checkpoint_required is False
    assert handler.requires_approved_execution_context is False
    assert policy["kind"] == "native_dialog_optional_operation_continuation"
    assert policy["checkpointScope"] == []
    assert policy["restoreTool"] == ""
    assert policy["approvalRequired"] is True
    assert "existing lock and checkpoint" in policy["note"]
    assert "without one, the UI click itself has no checkpoint or rollback" in policy["note"]
    assert "Reload may discard unsaved in-memory scene or Editor changes" in policy["note"]
    assert "does not verify asset success" in policy["note"]


def test_registered_dialog_inspector_runs_from_product_agent(monkeypatch, tmp_path):
    import json
    from backend.host import composition as host
    import unity_editor_dialog_tools as dialogs

    project = tmp_path / "UnityProject"
    descriptor = project / "Library/VRCForge/mcp-core.json"
    descriptor.parent.mkdir(parents=True)
    descriptor.write_text(json.dumps({"processId": 4242}), encoding="utf-8")
    monkeypatch.setattr(dialogs.native, "resolve_unity_project_process_id", lambda _project: 4242)
    monkeypatch.setattr(dialogs.native, "_enumerate_process_windows", lambda pid: [])
    result = host.AGENT_GATEWAY.runtime_skills.execute(
        "vrcforge_inspect_unity_editor_dialogs", {"projectPath": str(project)}, "dialog-inspector-regression"
    )
    assert result["status"] == "executed", result
    assert result["outcome"]["status"] == "ok"
    assert result["result"]["available"] is True
    assert result["result"]["dialogs"] == []
