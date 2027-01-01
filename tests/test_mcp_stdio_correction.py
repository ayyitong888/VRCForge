import unity_tool_schema_projection
import json

import pytest

from test_external_mcp_tool_selection import LEAF, NAMES, stdio_requester


@pytest.mark.parametrize("transport", ["2026", "standard"])
def test_stdio_search_errors_guide_the_next_valid_call(monkeypatch, transport):
    request, bridge = stdio_requester(monkeypatch, transport, "execution", [])
    reply = request("tools/call", name="vrcforge_list_tool_blocks", arguments={"query": ""})
    result = reply["result"]
    assert result["isError"] is True
    receipt = result["structuredContent"]
    assert receipt["recoveryAction"] == "fix_and_retry"
    assert receipt["mutationStarted"] is False
    assert receipt["issues"][0]["path"] == "query"
    assert json.loads(result["content"][0]["text"])["recoveryToolCall"] == receipt["recoveryToolCall"]
    call = receipt["recoveryToolCall"]
    assert request("tools/call", **call)["result"]["isError"] is False
    assert bridge.calls == []


@pytest.mark.parametrize("transport", ["2026", "standard"])
def test_stdio_browse_call_loads_full_selected_description(monkeypatch, transport):
    long_description = "Use a live object reference from the current scene. " * 4 + "Trailing scope rule."
    fixture = {"name": NAMES[0], "description": "Read fixture", "_meta": {"toolBlock": LEAF, "permission": "read"},
               "inputSchema": {"type": "object", "properties": {"selector": {"type": "string", "description": long_description}}}}
    request, bridge = stdio_requester(monkeypatch, transport, "execution", [fixture])
    result = request("tools/call", name="vrcforge_load_tool_block", arguments={"block": LEAF, "toolNames": []})["result"]
    assert result["structuredContent"]["changed"] is False
    call = json.loads(result["content"][0]["text"])["nextCall"]
    assert call["arguments"]["toolNames"] == [NAMES[0]]
    loaded = request("tools/call", **call)["result"]["structuredContent"]
    assert loaded["selectedTools"][0]["inputSchema"]["properties"]["selector"]["description"] == long_description
    assert bridge.calls == []
    invocation = loaded["invocationTemplates"][0]
    invocation["arguments"]["arguments"] = {"selector": "fixture"}
    assert request("tools/call", **invocation)["result"]["isError"] is False
    assert bridge.calls == [(NAMES[0], {"selector": "fixture"})]


@pytest.mark.parametrize("transport", ["2026", "standard"])
def test_stdio_named_load_rejects_edge_whitespace_at_the_exact_field(monkeypatch, transport):
    fixture = {"name": NAMES[0], "description": "Read fixture", "inputSchema": {"type": "object"},
               "_meta": {"toolBlock": LEAF, "permission": "read"}}
    request, bridge = stdio_requester(monkeypatch, transport, "execution", [fixture])
    result = request("tools/call", name="vrcforge_load_tool_block",
                     arguments={"block": LEAF, "toolNames": [NAMES[0] + "\n"]})["result"]
    assert result["isError"] is True
    receipt = result["structuredContent"]
    assert receipt["recoveryAction"] == "fix_and_retry"
    assert receipt["issues"][0]["path"] == "toolNames[0]"

    missing = request("tools/call", name="vrcforge_load_tool_block",
                      arguments={"block": LEAF, "toolNames": [NAMES[1]]})["result"]
    assert missing["isError"] is True
    assert missing["structuredContent"]["recoveryAction"] == "rediscover_target"
    assert bridge.calls == []


def test_schema_errors_include_exact_enum_suggested_field_and_type_example():
    from backend.tools.schemas import validate_planner_tool_arguments

    schema = {"type": "object", "additionalProperties": False, "properties": {
        "mode": {"enum": ["linear", "constant"]}, "speed": {"type": "number", "minimum": 1},
    }}
    result = validate_planner_tool_arguments(schema, {"mode": "wrong", "speeed": 2, "speed": "1"})
    issues = {issue["path"]: issue for issue in result["issues"]}
    assert issues["mode"]["allowedValues"] == ["linear", "constant"]
    assert issues["speeed"]["suggestedFields"] == ["speed"]
    assert issues["speed"]["example"] == 1


def test_chinese_queries_use_root_browse_fallback():
    from types import SimpleNamespace
    from tool_discovery_search import search_tool_leaves

    records = [SimpleNamespace(name="inspect_material", runtime_name="inspect_material", block="appearance/materials_shaders",
                               description="Inspect a material.", input_schema={}, write=False)]
    result = search_tool_leaves("检查材质", records, {})
    assert result["status"] == "empty"
    assert result["matches"] == []
    assert result["fallbackCall"] == {"tools": []}


@pytest.mark.parametrize("transport", ["2026", "standard"])
def test_stdio_incomplete_keywords_rank_more_hits_before_load(monkeypatch, transport):
    fixture = [{"name": name, "description": name, "inputSchema": {"type": "object"},
                "_meta": {"toolBlock": LEAF, "permission": "read"}} for name in NAMES]
    request, bridge = stdio_requester(monkeypatch, transport, "execution", fixture)

    result = request("tools/call", name="vrcforge_list_tool_blocks", arguments={"query": "ani bind"})["result"]

    assert result["isError"] is False
    match = result["structuredContent"]["matches"][0]
    assert match["toolNames"] == NAMES
    assert match["loadCall"]["arguments"]["toolNames"] == NAMES
    assert bridge.calls == []


def test_modern_stdio_loading_keeps_the_default_catalogue_stable(monkeypatch):
    fixture = {"name": NAMES[0], "description": "Read fixture", "inputSchema": {"type": "object"},
               "_meta": {"toolBlock": LEAF, "permission": "read"}}
    request, _ = stdio_requester(monkeypatch, "2026", "execution", [fixture])
    before = request()["result"]["tools"]
    loaded = request("tools/call", name="vrcforge_load_tool_block", arguments={"block": LEAF, "toolNames": [NAMES[0]]})
    assert loaded["result"]["structuredContent"]["selectedTools"][0]["name"] == NAMES[0]
    assert loaded["result"]["structuredContent"]["toolListChanged"] is False
    assert request()["result"]["tools"] == before
    assert request("tools/call", name="vrcforge_unload_tool_block", arguments={"block": LEAF})["result"]["isError"] is False
    assert request()["result"]["tools"] == before


def test_modern_rpc_distinguishes_missing_metadata_from_unsupported_version():
    from agent_mcp_2026 import Mcp2026Router
    from test_agent_mcp_2026 import _request

    router = Mcp2026Router(lambda _: [], lambda *_: {})
    for metadata in ({}, {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}):
        response, status = router.handle(_request("tools/list", {"_meta": metadata}))
        assert status == 400 and response["error"]["code"] == -32602
    response, status = router.handle(_request("tools/list", {"_meta": {
        "io.modelcontextprotocol/protocolVersion": "2099-01-01", "io.modelcontextprotocol/clientCapabilities": {},
    }}))
    assert status == 400 and response["error"]["data"]["supported"] == ["2026-07-28"]
    assert response["error"]["code"] == -32022


def test_invalid_activation_returns_a_search_call_without_dispatch(monkeypatch):
    request, bridge = stdio_requester(monkeypatch, "2026", "execution", [])
    response = request("tools/call", name="vrcforge_invoke_loaded_read_tool", arguments={
        "activationHandle": "expired", "toolName": NAMES[0], "arguments": {},
    })["result"]
    assert response["isError"] is True
    receipt = response["structuredContent"]
    assert receipt["recoveryAction"] == "rediscover_target"
    assert request("tools/call", **receipt["recoveryToolCall"])["result"]["isError"] is False
    assert bridge.calls == []


@pytest.mark.parametrize("profile", ["standard", "modern", "negotiated-standard", "negotiated-modern"])
def test_stdio_cancels_the_matching_inflight_http_request_and_preserves_input_order(profile):
    import io
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from agent_mcp_2026 import Mcp2026Router, run_stdio_loop
    from agent_mcp_standard import (
        LATEST_PROTOCOL_VERSION, McpStandardRouter, run_negotiated_stdio_loop, run_standard_stdio_loop,
    )
    from test_agent_mcp_2026 import _request
    from tools.vrcforge_agent_mcp_stdio import VRCForgeBridge

    started = threading.Event()
    disconnected = threading.Event()
    calls = []

    class WaitingPeer(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.connection.settimeout(3)
            started.set()
            try:
                if not self.connection.recv(1):
                    disconnected.set()
            except ConnectionResetError:
                disconnected.set()
            except TimeoutError:
                pass

    def dispatch(_name, args):
        calls.append(args["item"])
        if args["item"] == "waiting":
            bridge.request_json("POST", "/mcp", token="fixture", payload=args)
        return {"ok": True}

    modern = profile.endswith("modern")
    def request(rid, item):
        params = {"name": "probe", "arguments": {"item": item}}
        if modern:
            return _request("tools/call", params, request_id=rid)
        return {"jsonrpc": "2.0", "method": "tools/call", "id": rid, "params": params}

    def cancel(rid):
        return {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": rid}}

    frames = [] if modern else [
        {"jsonrpc": "2.0", "method": "initialize", "id": 0, "params": {"protocolVersion": LATEST_PROTOCOL_VERSION,
         "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
    ]
    frames.extend([request(7, "waiting"), request(8, "queued"), cancel(8), cancel(7), request(9, "next")])

    class Input(io.StringIO):
        def readline(self, *args):
            line = super().readline(*args)
            if "notifications/cancelled" in line:
                assert started.wait(5)
            return line

    out = io.StringIO()
    streams = {"input_stream": Input("".join(json.dumps(m) + "\n" for m in frames)), "output_stream": out}
    definition = [{"name": "probe", "description": "Read probe", "inputSchema": {"type": "object"}, "effect": "read"}]
    new = Mcp2026Router(lambda _: definition, dispatch, surface="stdio")
    standard = McpStandardRouter(lambda: definition, dispatch)
    with HTTPServer(("127.0.0.1", 0), WaitingPeer) as server:
        bridge = VRCForgeBridge(base_url=f"http://127.0.0.1:{server.server_port}", config_path=None,
                                timeout_seconds=6, start_runtime=False)
        server.timeout = 5
        worker = threading.Thread(target=server.handle_request)
        worker.start()
        try:
            if profile.startswith("negotiated"):
                run_negotiated_stdio_loop(new, standard, **streams, diagnostic_stream=io.StringIO())
            elif modern:
                run_stdio_loop(new, **streams)
            else:
                run_standard_stdio_loop(standard, **streams)
        finally:
            worker.join(6)
    assert disconnected.is_set()
    assert calls == ["waiting", "next"]
    assert [json.loads(line)["id"] for line in out.getvalue().splitlines()] == ([9] if modern else [0, 9])


def test_modern_stdio_ignores_unmatched_cancel_and_processes_next_frame():
    import io
    from agent_mcp_2026 import Mcp2026Router, run_stdio_loop
    from test_agent_mcp_2026 import _request

    router = Mcp2026Router(lambda _: [], lambda *_: {})
    cancellation = {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 42}}
    source = io.StringIO("\n".join(map(json.dumps, [cancellation, _request("tools/list", request_id=43)])) + "\n")
    sink = io.StringIO()
    run_stdio_loop(router, input_stream=source, output_stream=sink)
    assert [json.loads(line)["id"] for line in sink.getvalue().splitlines()] == [43]


@pytest.mark.parametrize("method,field", [("resources/read", "uri"), ("prompts/get", "name")])
def test_http_name_header_roundtrips_from_bridge(monkeypatch, tmp_path, method, field):
    from starlette.testclient import TestClient
    from agent_mcp_2026 import Mcp2026Router, create_asgi_app
    from tools.vrcforge_agent_mcp_stdio import VRCForgeBridge

    value = "vrcforge://材质" if field == "uri" else "材质"
    seen = []
    router = Mcp2026Router(lambda _: [], lambda *_: {},
                           resource_read=lambda uri: seen.append(uri) or {"contents": [{"uri": uri, "text": "ok"}]},
                           prompt_get=lambda name, _: seen.append(name) or {"messages": []})
    bridge = VRCForgeBridge(base_url="http://127.0.0.1:8757", config_path=None, timeout_seconds=1, start_runtime=False)
    with TestClient(create_asgi_app(router, route_path="/mcp"), base_url="http://127.0.0.1") as client:
        def send(_, path, *, payload, extra_headers, **kwargs):
            if payload["method"] == method:
                assert extra_headers["Mcp-Name"].startswith("=?base64?")
            response = client.post(path, json=payload, headers=extra_headers)
            response.raise_for_status()
            return response.json()
        monkeypatch.setattr(bridge, "request_json", send)
        bridge._mcp_request(method, {field: value}, token="fixture")
    assert seen == [value]

@pytest.mark.parametrize(
    ("invalid", "field", "hint", "expected"),
    [
        ({"scope": "everything"}, "scope", "allowedValues", ["face", "face_static", "face_unknown", "all"]),
        ({"scpoe": "all"}, "scpoe", "suggestedFields", ["scope"]),
        ({"blendshapeNames": "Ears_on"}, "blendshapeNames", "expected", "array"),
    ],
)
def test_external_blendshape_argument_error_precedes_unity_dispatch(tmp_path, monkeypatch, invalid, field, hint, expected):
    from backend.host.gateway import AgentGateway

    gateway = AgentGateway(tmp_path / "config" / "agent_gateway.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)
    calls = []

    def read(tool, arguments, *, agent_name):
        calls.append(arguments)
        return {"ok": True}

    monkeypatch.setattr(gateway.external_tools, "call_read_tool", read)
    name = "vrcforge_scan_blendshapes"
    gateway.register_tool(name, "Scan blendshapes", "avatar", lambda _: {}, write=False)
    valid = {"projectPath": str(tmp_path), "scope": "all", "blendshapeNames": ["Ears_on"]}
    result = gateway.external_tools.call_external_mcp_tool(name, {**valid, **invalid})
    assert result["status"] == "failed"
    assert result["recoveryAction"] == "fix_and_retry"
    assert result["mutationStarted"] is False
    assert result["toolRoutingStarted"] is False
    issue = next(item for item in result["issues"] if item["path"] == field)
    assert issue[hint] == expected
    if field == "blendshapeNames":
        assert issue["example"] == ["Ears_on"]
    assert calls == []
    assert gateway.external_tools.call_external_mcp_tool(name, valid)["ok"] is True
    assert calls == [valid]


def test_external_project_guard_and_argument_correction_share_schema(tmp_path, monkeypatch):
    from backend.host import gateway as gateway_host
    from backend.application import external_agent

    gateway = gateway_host.AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)
    name = "vrcforge_scan_blendshapes"
    gateway.register_tool(name, "Scan blendshapes", "avatar", lambda _: {}, write=False)
    project_schema = unity_tool_schema_projection.canonical_unity_read_tool_input_schema(name)
    projected = []

    def project(tool):
        projected.append(tool)
        return project_schema

    monkeypatch.setattr(external_agent, "canonical_unity_read_tool_input_schema", project)
    response = gateway.external_tools.call_external_mcp_tool(name, {"project_path": str(tmp_path), "scope": "wrong"})
    assert response["recoveryAction"] == "fix_and_retry"
    assert response["issues"][0]["path"] == "scope"
    assert projected == [name]


def test_external_write_branch_error_returns_tool_result_before_target_binding(tmp_path, monkeypatch):
    from backend.host.gateway import AgentGateway
    from external_mcp_approval import create_agent_mcp_app
    from starlette.testclient import TestClient

    gateway = AgentGateway(tmp_path / "config" / "agent_gateway.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)
    name = "vrcforge_duplicate_project_asset"
    gateway.approval_transactions.register_write_handler(name, "Copy asset", "medium", lambda _: {})
    with TestClient(create_agent_mcp_app(gateway), base_url="http://127.0.0.1") as client:
        headers = {"Authorization": f"Bearer {config.token}", "Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/call", "Mcp-Name": name}
        response = client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                          "io.modelcontextprotocol/clientCapabilities": {}},
                "name": name, "arguments": {"projectPath": str(tmp_path), "copies": [],
                                            "sourceAssetPath": "Assets/Example.mat"},
            },
        })
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["isError"] is True
    receipt = result["structuredContent"]
    assert receipt["recoveryAction"] == "fix_and_retry"
    assert receipt["toolRoutingStarted"] is False and receipt["mutationStarted"] is False
    assert any("never both" in issue["expected"] for issue in receipt["issues"])
    assert json.loads(result["content"][0]["text"])["issues"] == receipt["issues"]
    valid = gateway.external_tools.call_external_mcp_tool(name, {
        "projectPath": str(tmp_path),
        "sourceAssetPath": "Assets/Example.mat",
        "destinationAssetPath": "Assets/VRCForgeGenerated/Example.mat",
        "preview": True,
    })
    assert valid["status"] == "awaiting_approval"


@pytest.mark.parametrize("transport", ["2026", "standard"])
def test_stdio_independent_searches_preserve_scope_and_follow_one_page(monkeypatch, transport):
    names = [f"vrcforge_scan_track_{i}" for i in range(11)]
    fixture = [{"name": name, "description": "Inspect mixer channel.", "inputSchema": {"type": "object"},
                "_meta": {"toolBlock": LEAF, "permission": "read"}} for name in names]
    fixture.append({"name": "vrcforge_write_track", "description": "Modify mixer channel.",
                    "_meta": {"toolBlock": LEAF, "permission": "write"}, "inputSchema": {"type": "object"}})
    request, bridge = stdio_requester(monkeypatch, transport, "planning", fixture)
    tool = "vrcforge_list_tool_blocks"
    args = {"queries": ["mixer channel 未知", "zzzzunmatched", names[0]], "block": LEAF}
    result = request("tools/call", name=tool, arguments=args)["result"]
    assert result["isError"] is False
    content = result["structuredContent"]
    assert content["fallbackCall"] == {"name": tool, "arguments": {"block": LEAF}}
    page, empty, exact = content["results"]
    assert page["matchedTerms"] == ["mixer", "channel"] and page["unmatchedTerms"] == ["未知"]
    assert empty["matchedTerms"] == [] and empty["unmatchedTerms"] == ["zzzzunmatched"]
    assert exact["unmatchedTerms"] == []
    text_page = json.loads(result["content"][0]["text"])["results"][0]
    assert text_page["matchedTerms"] == page["matchedTerms"]
    assert text_page["unmatchedTerms"] == page["unmatchedTerms"]
    assert text_page["matches"][0]["matchedTermsByTool"] == {
        name: ["mixer", "channel"] for name in page["matches"][0]["toolNames"]
    }
    assert [row["query"] for row in content["results"]] == args["queries"]
    assert empty["status"] == "empty" and not empty["hasMore"]
    assert exact["matches"][0]["loadCall"]["arguments"] == {"block": LEAF, "toolNames": [names[0]]}
    assert page["nextCall"] == {"name": tool, "arguments": {"block": LEAF, "query": args["queries"][0], "cursor": 8}}
    tail = request("tools/call", **page["nextCall"])["result"]["structuredContent"]
    assert not tail["hasMore"]
    assert sorted(n for item in (page, tail) for m in item["matches"] for n in m["toolNames"]) == sorted(names)
    for invalid in ({"queries": []}, {"queries": ["  "]}, {"query": "track"}, {"cursor": 8}):
        rejected = request("tools/call", name=tool, arguments={**args, **invalid})["result"]
        assert rejected["isError"] and not rejected["structuredContent"]["mutationStarted"]
    assert bridge.calls == []
