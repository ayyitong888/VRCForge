"""Exercise registered reader schemas and production forwarding with fake I/O."""

import pytest
from backend.unity import editor as unity_editor
from jsonschema import Draft202012Validator

from backend.common import values as backend_values
from backend.external.catalog import CONTEXT_PROPERTY
from backend.host import composition as server
from dashboard_api_models import ShaderMaterialScanRequest


def _public_schema(name):
    tools = {tool["name"]: tool for tool in server.AGENT_GATEWAY.build_external_mcp_tools(
        "execution", tool_blocks=["*"])}
    schema = tools[name]["inputSchema"]
    internal = server.AGENT_GATEWAY.external_catalog.shared_agent_tool_descriptor(name, write=False)["inputSchema"]
    assert set(schema.get("required", [])) == {field for field in internal.get("required", []) if field != "projectPath"}
    for field, definition in internal["properties"].items():
        if field == "projectPath":
            assert schema["properties"][field]["type"] == "string"
            assert "absolute project root" in schema["properties"][field]["description"]
        else:
            assert schema["properties"][field] == definition
    assert schema["properties"]["contextId"] == CONTEXT_PROPERTY
    assert schema["properties"].keys() == internal["properties"].keys() | {"contextId"}
    assert {k: v for k, v in schema.items() if k not in {"required", "properties"}} == {
        k: v for k, v in internal.items() if k not in {"required", "properties"}
    }
    return schema


@pytest.mark.parametrize("field,value", [("outputPath", "Assets/Requested.json"), ("refreshAssets", True)])
def test_material_reader_does_not_advertise_ignored_write_options(field, value):
    schema = _public_schema("vrcforge_scan_materials")
    assert field not in schema["properties"]
    assert list(Draft202012Validator(schema).iter_errors({"projectPath": "D:/Fixture", field: value}))
    # Neither option exists on the actual reader request model. Do not forward
    # them to Core just to match the old inaccurate public declaration.
    assert field not in {item.alias or name for name, item in ShaderMaterialScanRequest.model_fields.items()}


def test_material_render_mode_survives_compact_mcp_read(monkeypatch):
    from test_external_mcp_result_projection import protocol, URI

    facts = {"renderMode": "Cutout", "properties": [{"name": f"_Property{i}"} for i in range(500)]}
    monkeypatch.setattr(unity_editor, "load_dashboard_settings", lambda _: object())
    monkeypatch.setattr(backend_values, "extract_tool_result_payload", lambda result: result)
    monkeypatch.setattr(unity_editor, "invoke_unity_mcp", lambda *_: facts)
    handler = server.AGENT_GATEWAY._tools["vrcforge_inspect_material_properties"].handler
    result = handler({"materialAssetPath": "Assets/Fixture.mat"})
    assert result == facts
    for transport in ("2026", "standard"):
        request, _ = protocol(transport, {"ok": True, "operationResource": URI, "result": result})
        assert request()["result"]["structuredContent"]["result"]["renderMode"] == "Cutout"


@pytest.mark.parametrize("override,effective", [(-1, 2450), (2470, 2470)])
def test_material_inspection_preserves_queue_facts_through_shared_handler_and_mcp(monkeypatch, override, effective):
    from external_mcp_result_projection import project_result
    from test_external_mcp_result_projection import protocol, URI

    facts = {
        "schema": "vrcforge.material_property_inspection.v1",
        "shaderName": "Fixture",
        "shader": {"name": "Fixture", "assetPath": "Assets/Fixture.shader", "defaultRenderQueue": 2450},
        "renderQueue": {"materialOverride": override, "effective": effective},
        "properties": [{"name": f"_Property{i}", "type": "Float", "value": i} for i in range(400)],
    }
    calls = []
    monkeypatch.setattr(unity_editor, "load_dashboard_settings", lambda _request: object())
    monkeypatch.setattr(backend_values, "extract_tool_result_payload", lambda result: result)
    def invoke(_settings, tool, arguments):
        calls.append((tool, arguments))
        return facts
    monkeypatch.setattr(unity_editor, "invoke_unity_mcp", invoke)
    result = unity_editor.inspect_material_properties_sync({"materialAssetPath": "Assets/Fixture.mat", "search": "Stencil"})
    assert result == facts
    assert calls == [("vrc_inspect_material_properties", {"materialAssetPath": "Assets/Fixture.mat", "search": "Stencil"})]
    internal = server.AGENT_GATEWAY.external_catalog.shared_agent_tool_descriptor("vrcforge_inspect_material_properties", write=False)
    assert "shader.defaultRenderQueue" in internal["description"]
    assert "renderQueue.materialOverride (-1 follows" in internal["description"]
    _public_schema("vrcforge_inspect_material_properties")
    receipt = {"ok": True, "operationResource": URI, "result": result}
    for transport in ("2026", "standard"):
        request, protocol_calls = protocol(transport, receipt)
        projected = request()["result"]["structuredContent"]["result"]
        assert projected["shader"] == facts["shader"]
        assert projected["renderQueue"] == facts["renderQueue"]
        assert len(protocol_calls) == 1
    assert project_result(receipt, mode="full", resource_readable=True)["result"] == facts
