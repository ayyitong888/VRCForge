"""Run legacy wire frames through the installed bridge-to-Gateway path."""
from io import StringIO
import asyncio
import json
from threading import Event

import httpx
from starlette.testclient import TestClient

from agent_gateway import AgentGateway, create_agent_mcp_app
from agent_mcp_2026 import PROTOCOL_VERSION
from agent_mcp_standard import LATEST_PROTOCOL_VERSION, run_standard_stdio_loop
from tests.external_mcp_approval_support import review_external_proposal
from tools import vrcforge_agent_mcp_stdio as stdio


def test_standard_stdio_preflight_catalogue_and_approval_use_stateless_http(tmp_path, monkeypatch):
    config_path = tmp_path / "gateway.json"
    gateway = AgentGateway(config_path, tmp_path / "audit")
    config = gateway.ensure_config()
    config.enabled = True
    gateway.save_config(config)
    name = "vrcforge_test_roundtrip_write"
    leaf = "avatar_structure/hierarchy_components"
    executed = []

    def handler(arguments):
        executed.append(arguments["value"])
        return {"ok": True, "status": "done", "committed": True, "mutationApplied": True}

    gateway.approval_transactions.register_write_handler(
        name, "Run the roundtrip fixture write", "high", handler, pre_write_checkpoint_required=False,
    )
    gateway.register_external_mcp_unity_tool(name, "avatar")
    read_name = "vrcforge_test_roundtrip_read"
    gateway.register_tool(read_name, "Read the roundtrip fixture.", "fixture", lambda _: {"ok": True}, write=False)
    gateway.register_external_mcp_unity_tool(read_name, "avatar")
    bridge = stdio.VRCForgeBridge(
        base_url="http://127.0.0.1:8757", config_path=config_path, timeout_seconds=1, start_runtime=False,
    )
    monkeypatch.delenv("VRCFORGE_AGENT_TOKEN", raising=False)
    upstream = []
    with TestClient(create_agent_mcp_app(gateway)) as http:
        def send(method, path, *, payload, extra_headers, token, **kwargs):
            response = http.request(method, path, json=payload, headers={
                **extra_headers, "Authorization": f"Bearer {token}",
            })
            upstream.append((payload["method"], response.headers.get("Mcp-Session-Id")))
            if response.is_error:
                raise stdio.ExternalHttpBridgeError(status_code=response.status_code, path=path, body=response.text)
            if "response_headers" in kwargs and "Mcp-Session-Id" in response.headers:
                kwargs["response_headers"]["Mcp-Session-Id"] = response.headers["Mcp-Session-Id"]
            return response.json()

        monkeypatch.setattr(bridge, "request_json", send)
        routers = []
        monkeypatch.setattr(stdio, "run_standard_stdio_loop", routers.append)
        stdio.run_stdio_server(bridge, exposure_layer="execution", protocol_profile="mcp-1x")
        request_id = 0

        def request(method, **params):
            nonlocal request_id
            request_id += 1
            message = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
            output = StringIO()
            run_standard_stdio_loop(routers[0], input_stream=StringIO(json.dumps(message) + "\n"), output_stream=output)
            response = json.loads(output.getvalue().splitlines()[0])
            assert response["id"] == request_id and "error" not in response, response
            return response["result"]

        def call(tool, **arguments):
            return request("tools/call", name=tool, arguments=arguments)["structuredContent"]

        request("initialize", protocolVersion=LATEST_PROTOCOL_VERSION,
                capabilities={}, clientInfo={"name": "fixture", "version": "1"})
        preflight = call("vrcforge_bridge_preflight")
        assert preflight["readReady"] is True and preflight["writeReady"] is True
        tools = request("tools/list")["tools"]
        assert "vrcforge_load_tool_block" in {tool["name"] for tool in tools}
        activation = call("vrcforge_load_tool_block", block=leaf, toolNames=[name])

        def write(**arguments):
            return call("vrcforge_invoke_loaded_write_tool",
                        activationHandle=activation["activationHandle"], toolName=name, arguments=arguments)

        proposal = write(value="prepared input")
        confirmation = proposal["confirmation"]
        pending = write(confirmation=confirmation)
        assert pending["mutationStarted"] is False and executed == []
        review_external_proposal(gateway, proposal)
        approved = write(confirmation=confirmation)
        assert approved["status"] == "done" and approved["operationId"] == confirmation["operationId"]
        replay = write(confirmation=confirmation)
        assert replay["mutationStarted"] is False and executed == ["prepared input"]

    assert upstream[0] == ("tools/list", None)
    assert all(method != "server/discover" and session is None for method, session in upstream)


def test_started_approved_write_keeps_receipt_after_http_disconnect(tmp_path, monkeypatch):
    gateway = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit")
    config = gateway.ensure_config()
    config.enabled = True
    gateway.save_config(config)
    entered, release, captured = Event(), Event(), Event()
    name = "vrcforge_test_disconnect_write"

    def handler(_arguments):
        entered.set()
        assert release.wait(8)
        return {"ok": True, "status": "done", "committed": True, "mutationApplied": True}

    gateway.approval_transactions.register_write_handler(
        name, "Run the disconnect fixture write", "high", handler, pre_write_checkpoint_required=False,
    )
    gateway.register_external_mcp_unity_tool(name, "avatar")
    capture = gateway._capture_tool_receipt_resources

    def observe_capture(tool, arguments, result, *, source_mode):
        capture(tool, arguments, result, source_mode=source_mode)
        if "confirmation" in arguments and result.get("status") == "done":
            captured.set()

    monkeypatch.setattr(gateway, "_capture_tool_receipt_resources", observe_capture)
    app = create_agent_mcp_app(gateway)

    def headers(method, target):
        return {
            "Accept": "application/json, text/event-stream", "Content-Type": "application/json",
            "MCP-Protocol-Version": PROTOCOL_VERSION, "Mcp-Method": method, "Mcp-Name": target,
            "Authorization": f"Bearer {config.token}",
        }

    def request(request_id, method, **params):
        return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": {
            "_meta": {"io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
                      "io.modelcontextprotocol/clientCapabilities": {}},
            **params,
        }}

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            tool_headers = headers("tools/call", name)
            proposal = await client.post("/mcp", headers=tool_headers, json=request(1, "tools/call", name=name))
            confirmation = review_external_proposal(gateway, proposal.json()["result"]["structuredContent"])
            body = json.dumps(request(2, "tools/call", name=name, arguments={"confirmation": confirmation})).encode()
            messages = [{"type": "http.request", "body": body, "more_body": False}]
            sent = []

            async def receive():
                if messages:
                    return messages.pop()
                assert await asyncio.to_thread(entered.wait, 5)
                return {"type": "http.disconnect"}

            async def send(message):
                sent.append(message)

            scope = {
                "type": "http", "http_version": "1.1", "method": "POST", "scheme": "http",
                "path": "/mcp", "raw_path": b"/mcp", "query_string": b"",
                "headers": [(key.lower().encode(), value.encode()) for key, value in {
                    "Host": "127.0.0.1", **tool_headers,
                }.items()],
                "server": ("127.0.0.1", 80), "client": ("127.0.0.1", 12345),
            }
            try:
                await asyncio.wait_for(app(scope, receive, send), 6)
                assert sent == []
                assert not captured.is_set()
            finally:
                release.set()
            assert await asyncio.to_thread(captured.wait, 5)
            uri = f"vrcforge://operation/{confirmation['operationId']}/receipt"
            response = await client.post("/mcp", headers=headers("resources/read", uri),
                                         json=request(3, "resources/read", uri=uri))
            history = response.json()["result"]["structuredContent"]
            assert history["data"]["result"]["status"] == "done"
            assert history["data"]["result"]["committed"] is True

    asyncio.run(exercise())
