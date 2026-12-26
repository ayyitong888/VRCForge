from backend.agent import responses as planner_responses
from backend.tools import scoped_catalog
import pytest

from backend.host import composition as host
from backend.tools.contracts import RUNTIME_BLOCKED_SKILLS
from backend.tools.schemas import validate_planner_tool_arguments
from tests.test_runtime_planner_service import native_call


@pytest.mark.parametrize("layer", ["planning", "execution"])
def test_runtime_catalog_and_directory_exclude_non_callable_control_endpoints(layer):
    blocked = RUNTIME_BLOCKED_SKILLS - {"vrcforge_execute_shell"}
    catalog = host.create_runtime_planner_catalog().read(layer, project_context_active=True)
    assert not blocked.intersection(tool.runtime_name for tool in catalog.visible_tools)
    assert not blocked.intersection(tool.runtime_name for tool in catalog.routable_tools)
    leaves = scoped_catalog.internal_tool_block_leaves(host.AGENT_GATEWAY.turns.runtime_planner.catalog_view.read(layer, project_context_active=True))
    assert "unity_agent_message" not in {row["name"] for row in leaves}
    payload, rejection = planner_responses.native_action_payload(
        native_call("unity_agent_message"), list(catalog.visible_tools), catalog=catalog,
    )
    assert payload is None and rejection["issues"][0]["code"] == "tool_not_visible"
    # The original App/API entry still exists; only inner-loop discovery changes.
    assert "vrcforge_agent_message" in host.AGENT_GATEWAY._tools


def test_runtime_catalog_exposes_one_shell_route():
    catalog = host.create_runtime_planner_catalog().read("execution", project_context_active=True)
    assert {tool.name for tool in catalog.routable_tools if tool.runtime_name == "vrcforge_execute_shell"} == {"shell"}


def test_managed_write_schema_rejects_preview_without_changing_external_contract():
    catalog = host.create_runtime_planner_catalog().read("execution", project_context_active=True)
    tool = next(item for item in catalog.visible_tools if item.name == "unity_create_gameobject")
    assert tool.input_schema["properties"]["preview"]["const"] is False
    target = {"schema": "vrcforge.execution_target.v1", "namespace": "vrcforge://fixture", "scope": "scene", "project": {}, "editor": {}}
    invalid = validate_planner_tool_arguments(tool.input_schema, {"name": "PreviewOnly", "preview": True, "executionTarget": target})
    assert invalid and any(issue["code"] == "const" for issue in invalid["issues"])
    for arguments in ({"name": "Apply"}, {"name": "Apply", "preview": False}):
        arguments["executionTarget"] = target
        assert validate_planner_tool_arguments(tool.input_schema, arguments)["ok"] is True
    # The external MCP path has its own exact preview plan and remains usable.
    descriptor = host.AGENT_GATEWAY.external_catalog.shared_agent_tool_descriptor(
        "vrcforge_create_gameobject", write=True, exposure_layer="execution",
        block=host.AGENT_GATEWAY.external_catalog.external_mcp_tool_block_for_name("vrcforge_create_gameobject", write=True),
    )
    assert "const" not in descriptor["inputSchema"]["properties"]["preview"]

def test_registered_projection_reused_until_definition_changes(monkeypatch):
    from dataclasses import replace
    from unity_tool_schema_projection import UNITY_READ_TOOL_INPUT_SCHEMAS

    catalog = host.create_runtime_planner_catalog()
    definitions = catalog.definitions
    name = "vrcforge_list_avatars"
    calls = []
    original = definitions.shared_agent_tool_descriptor

    def counted(key, **kwargs):
        if key == name:
            calls.append(key)
        return original(key, **kwargs)

    monkeypatch.setattr(definitions, "shared_agent_tool_descriptor", counted)
    def read():
        return next(t for t in catalog.read_tools("execution").routable_tools if t.runtime_name == name)

    first = read()
    assert first == read()
    assert calls == [name]
    field = UNITY_READ_TOOL_INPUT_SCHEMAS[name]["properties"]["projectPath"]
    monkeypatch.setitem(field, "description", "Changed schema")
    assert read().input_schema["properties"]["projectPath"]["description"] == "Changed schema"
    tool = definitions.tool_by_name(name)
    monkeypatch.setattr(tool, "description", "Changed description")
    assert "Changed description" in read().description
    monkeypatch.setitem(definitions._tools, name, replace(tool, description="Replacement"))
    assert "Replacement" in read().description


def test_warm_catalog_keeps_dynamic_roles_visibility_permissions_and_schema_ownership(monkeypatch):
    from dataclasses import replace
    from unity_tool_schema_projection import EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS

    catalog = host.create_runtime_planner_catalog()
    definitions = catalog.definitions
    read_name, write_name = "vrcforge_list_avatars", "vrcforge_rename_gameobject"

    def read(layer="execution", active=True):
        snapshot = catalog.read_tools(layer, project_context_active=active)
        assert snapshot == host.create_runtime_planner_catalog().read_tools(layer, project_context_active=active)
        return {t.runtime_name: t for t in snapshot.visible_tools}

    initial = read()
    initial[read_name].input_schema["properties"].clear()
    initial[write_name].input_schema["properties"].clear()
    assert read()[write_name].input_schema["properties"]
    source = EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS[write_name]["properties"]
    monkeypatch.setitem(source, "extra", {"type": "string"})
    assert "extra" in read()[write_name].input_schema["properties"]
    assert write_name not in read("planning")
    assert read_name not in read(active=False)
    roles = definitions.roles
    monkeypatch.setattr(definitions, "roles", [replace(roles[0], id="changed_role")])
    delegate = read()["vrcforge_delegate_subagent"]
    assert delegate.input_schema["properties"]["role"]["enum"] == ["changed_role"]
    monkeypatch.setattr(definitions, "unity_status", lambda: {
        "connected": True, "enabledModules": ["core"], "tools": {"vrcForgeToolNames": []},
    })
    assert read_name not in read()
    monkeypatch.setattr(definitions, "unity_status", dict)
    assert read_name in read()
    scoped = scoped_catalog.ScopedCatalog(catalog, "worker", frozenset({read_name, write_name}))
    assert [t.runtime_name for t in scoped.read("execution", tools_only=True).visible_tools] == [read_name]
