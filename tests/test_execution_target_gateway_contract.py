import external_mcp_tool_blocks
import unity_tool_schema_projection
import unity_write_input_schemas
from backend.unity import editor as unity_editor
from types import SimpleNamespace

from backend.host import composition
import pytest


def test_discovery_tool_is_shared_core_read_and_bind_refresh_removed() -> None:
    assert "vrcforge_list_execution_targets" in external_mcp_tool_blocks.EXTERNAL_MCP_READ_TOOL_BLOCKS["core"]
    assert "vrcforge_list_execution_targets" in composition.AGENT_GATEWAY._tools
    assert "vrcforge_bind_execution_target" not in composition.AGENT_GATEWAY._tools
    assert "vrcforge_refresh_execution_target" not in composition.AGENT_GATEWAY._tools
    assert not hasattr(composition.AGENT_GATEWAY, "bind_execution_target")
    assert not hasattr(composition.AGENT_GATEWAY, "refresh_execution_target")
    assert not hasattr(composition.AGENT_GATEWAY, "resolve_execution_target_reference")

    get_property = unity_tool_schema_projection.canonical_unity_read_tool_input_schema("vrcforge_get_property")
    assert "executionTarget" not in get_property.get("required", [])
    assert "globalObjectId" in get_property["properties"]
    assert "scenePath" in get_property["properties"]
    assert "executionTarget" not in unity_tool_schema_projection.canonical_unity_read_tool_input_schema(
        "vrcforge_list_execution_targets"
    )["properties"]

    for name, schema in unity_write_input_schemas.EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS.items():
        if "projectPath" not in schema.get("properties", {}):
            continue
        projected = unity_tool_schema_projection.canonical_unity_write_tool_input_schema(name)
        assert "executionTarget" not in projected.get("required", [])


def test_shared_descriptor_does_not_inject_removed_execution_target_for_material_scan() -> None:
    for name in ("vrcforge_scan_materials", "vrcforge_scan_animation_bindings"):
        descriptor = composition.AGENT_GATEWAY.external_catalog.shared_agent_tool_descriptor(
            name, write=False
        )
        schema = descriptor["inputSchema"]
        assert schema["additionalProperties"] is False
        assert "executionTarget" not in schema.get("required", [])


def test_list_execution_targets_accepts_one_core_issued_target(monkeypatch) -> None:
    target = {
        "schema": "vrcforge.execution_target.v1",
        "scope": "project",
        "namespace": "vrcforge://projects/abc",
        "project": {"root": "D:/Unity/Avatar", "projectId": "abc"},
        "editor": {"unityPid": 123, "processStartTime": "1.0", "coreInstanceId": "core"},
    }
    monkeypatch.setattr(unity_editor, "load_dashboard_settings", lambda _request: object())
    monkeypatch.setattr(
        unity_editor,
        "invoke_unity_mcp",
        lambda _settings, tool, arguments: SimpleNamespace(
            payload={"structuredContent": {"success": True, "data": target}}
        ),
    )
    result = unity_editor.list_execution_targets_sync(
        {"projectPath": "D:/Unity/Avatar", "scope": "project"}
    )
    assert result["candidateCount"] == 1
    assert result["targets"] == [target]


def test_public_discovery_forwards_component_page_without_scene_content_digest(monkeypatch) -> None:
    observed = {}
    target = {"schema": "vrcforge.execution_target.v1", "scope": "component", "namespace": "vrcforge://projects/abc/components/id"}
    monkeypatch.setattr(unity_editor, "load_dashboard_settings", lambda _request: object())

    def invoke(_settings, tool, arguments):
        observed.update({"tool": tool, "arguments": arguments})
        return SimpleNamespace(payload={"structuredContent": {"success": True, "data": {"targets": [target], "complete": True}}})

    monkeypatch.setattr(unity_editor, "invoke_unity_mcp", invoke)
    discover = composition.AGENT_GATEWAY._tools["vrcforge_list_execution_targets"].handler
    result = discover(
        {
            "projectPath": "D:/Unity/Avatar",
            "scope": "component",
            "avatarGlobalObjectId": "avatar-id",
            "componentType": "UnityEngine.SkinnedMeshRenderer",
            "offset": 64,
            "maxItems": 32,
        }
    )
    assert observed == {
        "tool": "vrc_get_execution_targets",
        "arguments": {
            "scope": "component",
            "avatarGlobalObjectId": "avatar-id",
            "componentType": "UnityEngine.SkinnedMeshRenderer",
            "offset": 64,
            "maxItems": 32,
        },
    }
    assert result["candidateCount"] == 1


@pytest.mark.parametrize("field,value", [("offset", -1), ("maxItems", 0), ("maxItems", 129)])
def test_list_execution_targets_rejects_invalid_component_page(field, value) -> None:
    with pytest.raises(RuntimeError, match=field):
        unity_editor.list_execution_targets_sync({"projectPath": "D:/Unity/Avatar", "scope": "component", field: value})
