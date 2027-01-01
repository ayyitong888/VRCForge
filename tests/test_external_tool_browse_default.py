"""External STDIO block browsing is state-free unless loading is explicit."""

from copy import deepcopy
import importlib
import json

import pytest

from agent_mcp_2026 import PROTOCOL_VERSION
from agent_mcp_standard import LATEST_PROTOCOL_VERSION

LEAF = "avatar_structure/mesh_shape_data"
NAMES = ["vrcforge_scan_blendshapes", "vrcforge_apply_blendshapes"]


def make_requester(monkeypatch, transport, extra_leaf_tools=0, *, layer="execution", extra_tools=()):
    module = importlib.import_module("tools.vrcforge_agent_mcp_stdio")
    full_description = "FULL-DESCRIPTION-BEGIN " + ("complete descriptor text " * 80) + " FULL-DESCRIPTION-END"
    tools = [
        {"name": NAMES[0], "description": full_description, "inputSchema": {"type": "object", "properties": {}},
         "_meta": {"toolBlock": LEAF, "permission": "Read"}},
        {"name": NAMES[1], "description": "write tool description", "inputSchema": {"type": "object"},
         "write": True, "_meta": {"toolBlock": LEAF, "permission": "Write"}},
    ]
    tools.extend(extra_tools)
    tools.extend(
        {"name": f"vrcforge_fixture_leaf_tool_{index}", "description": f"fixture {index}",
         "inputSchema": {"type": "object"}, "_meta": {"toolBlock": LEAF, "permission": "Read"}}
        for index in range(extra_leaf_tools)
    )

    class Bridge:
        calls = []

        def preflight(self):
            return {"runtimeOnline": True}

        def manifest(self, exposure_layer="planning", tool_blocks=None, tool_names=None):
            available = [item for item in tools if exposure_layer == "execution" or not item.get("write")]
            return {"tools": deepcopy(available)}

        def call_tool(self, name, arguments, **_kwargs):
            self.calls.append((name, arguments))
            return {"ok": True}

    captured = {}
    monkeypatch.setattr(module, "run_stdio_loop", lambda router: captured.setdefault("router", router))
    monkeypatch.setattr(module, "run_standard_stdio_loop", lambda router: captured.setdefault("router", router))
    bridge = Bridge()
    bridge.calls = []
    module.run_stdio_server(bridge, protocol_profile="vrcforge-2026" if transport == "2026" else "mcp-1x", exposure_layer=layer)
    router = captured["router"]
    if transport == "standard":
        router.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": LATEST_PROTOCOL_VERSION, "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}})

    def request(method="tools/list", name=None, arguments=None, *, selection=None):
        meta = {"io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
                "io.modelcontextprotocol/clientCapabilities": {}} if transport == "2026" else {}
        if selection is not None:
            meta.update({"io.vrcforge/toolNames": selection, "io.vrcforge/resultMode": "full"})
        params = {"_meta": meta}
        if name is not None:
            params.update(name=name, arguments=arguments or {})
        raw = router.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        return raw[0] if isinstance(raw, tuple) else raw

    return request, bridge, router, full_description


@pytest.mark.parametrize("transport", ["2026", "standard"])
def test_omitted_and_empty_names_browse_without_mutating_catalogue(monkeypatch, transport):
    request, bridge, router, full_description = make_requester(monkeypatch, transport)

    seed = request()["result"]["tools"]
    load_descriptor = next(item for item in seed if item["name"] == "vrcforge_load_tool_block")
    assert load_descriptor["inputSchema"]["properties"]["allTools"]["default"] is False
    assert "ALL tools in this leaf" in load_descriptor["inputSchema"]["properties"]["allTools"]["description"]
    assert '"allTools":true' in load_descriptor["description"]

    for args in ({"block": LEAF}, {"block": LEAF, "toolNames": []}):
        result = request("tools/call", name="vrcforge_load_tool_block", arguments=args)["result"]["structuredContent"]
        assert result["status"] == "ok"
        assert result["changed"] is False
        assert result["toolListChanged"] is False
        assert result["catalogGeneration"] == 0
        assert "activationHandle" not in result
        assert request()["result"]["tools"] == seed
        assert bridge.calls == []
        assert router.drain_notifications() == []

    for args in ({"block": "behavior"}, {"block": "behavior", "toolNames": []}, {"block": LEAF, "toolNames": []}):
        result = request("tools/call", name="vrcforge_load_tool_block", arguments=args)["result"]["structuredContent"]
        assert result["status"] == "ok"
        assert result["catalogGeneration"] == 0
        assert result["loadedBlocks"] == ["core"]
        assert request()["result"]["tools"] == seed

    selected = request("tools/call", name="vrcforge_load_tool_block", arguments={"block": LEAF, "toolNames": [NAMES[0]]})["result"]["structuredContent"]
    assert selected["status"] == "ok"
    assert selected["catalogGeneration"] == 1
    assert [item["name"] for item in selected["selectedTools"]] == [NAMES[0]]
    assert selected["selectedTools"][0]["description"] == full_description
    assert router.drain_notifications() == ([{"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}] if transport == "standard" else [])

    # Browsing a loaded leaf does not widen its displayed tools or invalidate its handle.
    handle = selected["activationHandle"]
    before_names = {item["name"] for item in request()["result"]["tools"]}
    browse = request("tools/call", name="vrcforge_load_tool_block", arguments={"block": LEAF})["result"]["structuredContent"]
    assert browse["status"] == "ok"
    assert browse["catalogGeneration"] == 1
    assert {item["name"] for item in request()["result"]["tools"]} == before_names
    assert "activationHandle" not in browse
    assert router.drain_notifications() == []
    request("tools/call", name="vrcforge_invoke_loaded_read_tool", arguments={
        "activationHandle": handle, "toolName": NAMES[0], "arguments": {}})
    assert bridge.calls == [(NAMES[0], {})]

    all_tools = request("tools/call", name="vrcforge_load_tool_block", arguments={"block": LEAF, "allTools": True})["result"]["structuredContent"]
    assert all_tools["status"] == "ok"
    assert all_tools["catalogGeneration"] == 2
    assert {item["name"] for item in request()["result"]["tools"]} >= before_names
    assert all_tools["activationHandle"]

    for arguments, code in (
        ({}, "external_tool_arguments_invalid"),
        ({"toolNames": []}, "external_tool_arguments_invalid"),
        ({"allTools": True}, "external_tool_arguments_invalid"),
        ({"block": LEAF, "allTools": True, "toolNames": [NAMES[0]]}, "external_tool_selection_invalid"),
        ({"block": "behavior", "allTools": True}, "external_tool_leaf_required"),
        ({"block": LEAF, "allTools": None}, "external_tool_arguments_invalid"),
        ({"block": LEAF, "allTools": "true"}, "external_tool_arguments_invalid"),
        ({"block": LEAF, "allTools": "*"}, "external_tool_arguments_invalid"),
        ({"block": LEAF, "toolNames": None}, "external_tool_arguments_invalid"),
        ({"block": LEAF, "toolNames": "*"}, "external_tool_arguments_invalid"),
        ({"block": LEAF, "toolNames": ["*"]}, "external_tool_selection_invalid"),
        ({"block": LEAF, "allTools": True, "toolNames": None}, "external_tool_arguments_invalid"),
        ({"block": LEAF, "allTools": True, "toolNames": ""}, "external_tool_arguments_invalid"),
    ):
        before_rejection = request()["result"]["tools"]
        rejected = request("tools/call", name="vrcforge_load_tool_block", arguments=arguments)["result"]["structuredContent"]
        assert rejected["status"] == "failed"
        assert rejected["errorCode"] == code
        assert request()["result"]["tools"] == before_rejection


@pytest.mark.parametrize("transport", ["2026", "standard"])
def test_all_tools_bypasses_exact_name_selection_limit_for_large_leaf(monkeypatch, transport):
    request, _bridge, _router, _description = make_requester(monkeypatch, transport, extra_leaf_tools=36)
    response = request("tools/call", name="vrcforge_load_tool_block", arguments={
        "block": LEAF, "toolNames": [], "allTools": True})["result"]["structuredContent"]
    assert response["status"] == "ok"
    assert len(response["selectedTools"]) == 38
    assert response["catalogGeneration"] == 1


@pytest.mark.parametrize("transport", ["2026", "standard"])
@pytest.mark.parametrize("layer", ["planning", "execution"])
def test_exact_names_across_leaves_preserve_order_and_leaf_authority(monkeypatch, transport, layer):
    from tools.vrcforge_agent_mcp_stdio import ExternalHttpBridgeError

    other = "vrcforge_scan_materials"
    materials = "appearance/materials_shaders"
    extra = {"name": other, "inputSchema": {"type": "object", "properties": {"target": {"type": "string"}}},
             "_meta": {"toolBlock": materials, "permission": "Read"}}
    request, bridge, router, description = make_requester(monkeypatch, transport, layer=layer, extra_tools=[extra])

    def call(name="vrcforge_load_tool_block", **args):
        return request("tools/call", name=name, arguments=args)["result"]

    # An exact gateway lookup fails as a whole on a miss. Only the current layer can resolve the rest.
    manifest = bridge.manifest
    missing = "vrcforge_scan_materials_typo"

    def lookup(exposure, blocks, names):
        assert exposure == layer
        if names and missing in names:
            raise ExternalHttpBridgeError(status_code=400, path="/mcp", body=json.dumps({
                "jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "Requested names are not visible."}}))
        return manifest(exposure, blocks, names)

    monkeypatch.setattr(bridge, "manifest", lookup)
    bad = call(toolNames=[missing])["structuredContent"]
    assert bad["errorCode"] == "external_tool_selection_invalid"
    assert bad["unavailableTools"] == [missing] and bad["loadedBlocks"] == ["core"]
    result = call(toolNames=[NAMES[1], missing, other, NAMES[0]])
    assert result["isError"] is False
    receipt = result["structuredContent"]
    expected = [NAMES[1], other, NAMES[0]] if layer == "execution" else [other, NAMES[0]]
    assert receipt["unavailableTools"] == ([missing] if layer == "execution" else [NAMES[1], missing])
    assert [item["name"] for item in receipt["selectedTools"]] == expected
    assert receipt["selectedTools"][-1]["description"] == description
    assert receipt["selectedTools"][-2]["inputSchema"] == extra["inputSchema"]
    calls = receipt["invocationTemplates"]
    assert [item["arguments"]["toolName"] for item in calls] == expected
    assert json.loads(result["content"][0]["text"])["invocationTemplates"] == calls
    assert receipt["catalogGeneration"] == 1
    assert len(router.drain_notifications()) == (1 if transport == "standard" else 0)
    mesh_handle = calls[-1]["arguments"]["activationHandle"]
    assert calls[-2]["arguments"]["activationHandle"] != mesh_handle
    if layer == "execution":
        assert calls[0]["name"] == "vrcforge_invoke_loaded_write_tool"
        assert calls[0]["arguments"]["activationHandle"] == mesh_handle
        assert "confirmation" in receipt["selectedTools"][0]["inputSchema"]["properties"]
    assert bridge.calls == []
    wrong = {**calls[-2]["arguments"], "activationHandle": mesh_handle}
    assert call(calls[-2]["name"], **wrong)["structuredContent"]["errorCode"] == "external_tool_not_activated"
    assert call("vrcforge_unload_tool_block", block=LEAF)["isError"] is False
    assert call(calls[-1]["name"], **calls[-1]["arguments"])["isError"] is True
    assert call(calls[-2]["name"], **calls[-2]["arguments"])["isError"] is False
    assert bridge.calls == [(other, {})]


@pytest.mark.parametrize("transport", ["2026", "standard"])
def test_client_can_resolve_current_definitions_by_reference_and_recover_full_load(monkeypatch, transport):
    other = {"name": "vrcforge_scan_materials", "description": "Scan materials.",
             "inputSchema": {"type": "object"}, "_meta": {"toolBlock": "appearance/materials_shaders", "permission": "Read"}}
    request, bridge, router, description = make_requester(monkeypatch, transport, extra_tools=[other])
    names = [NAMES[1], other["name"], NAMES[0]]

    def load(**options):
        result = request("tools/call", "vrcforge_load_tool_block", {"toolNames": names, **options})["result"]
        return result["structuredContent"], result["content"][0]["text"]

    full, _ = load()
    router.drain_notifications()
    short, text = load(referencesOnly=True)
    assert short["toolReferences"] == names
    assert "selectedTools" not in short and description not in text
    assert short["invocationTemplates"] == full["invocationTemplates"]
    assert not short["changed"] and not router.drain_notifications()
    other["inputSchema"]["properties"] = {"newParameter": {"type": "string"}}
    live = request(selection=short["toolReferences"])["result"]["tools"]
    current = {tool["name"]: tool["inputSchema"] for tool in live}
    assert current[other["name"]] == other["inputSchema"]
    assert "confirmation" in current[NAMES[1]]["properties"]
    restored, _ = load()
    assert [tool["inputSchema"] for tool in restored["selectedTools"]] == [current[n] for n in names]
    assert not bridge.calls
