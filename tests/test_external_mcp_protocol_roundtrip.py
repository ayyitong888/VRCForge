"""Run legacy wire frames through the installed bridge-to-Gateway path."""
from io import StringIO
import asyncio
import json
from threading import Event

import httpx
from starlette.testclient import TestClient

from backend.host.gateway import AgentGateway
from external_mcp_approval import create_agent_mcp_app
from agent_mcp_2026 import PROTOCOL_VERSION
from agent_mcp_standard import LATEST_PROTOCOL_VERSION, run_standard_stdio_loop
from tests.external_mcp_approval_support import review_external_proposal
from tools import vrcforge_agent_mcp_stdio as stdio


def test_standard_stdio_preflight_catalogue_and_approval_use_stateless_http(tmp_path, monkeypatch):
    config_path = tmp_path / "gateway.json"
    gateway = AgentGateway(config_path, tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)
    name = "vrcforge_test_roundtrip_write"
    leaf = "avatar_structure/hierarchy_components"
    executed = []

    def handler(arguments):
        executed.append(arguments["value"])
        return {"ok": True, "status": "done", "committed": True, "mutationApplied": True}

    gateway.approval_transactions.register_write_handler(
        name, "Run the roundtrip fixture write", "high", handler, pre_write_checkpoint_required=False,
    )
    gateway.external_catalog.register_external_mcp_unity_tool(name, "avatar")
    read_name = "vrcforge_test_roundtrip_read"
    reads = []

    def read_fixture(arguments):
        reads.append(arguments)
        return {"ok": True}

    gateway.register_tool(read_name, "Read the roundtrip fixture.", "fixture", read_fixture, write=False)
    gateway.external_catalog.register_external_mcp_unity_tool(read_name, "avatar")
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

        def request(method, *, expect_error=False, **params):
            nonlocal request_id
            request_id += 1
            message = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
            output = StringIO()
            run_standard_stdio_loop(routers[0], input_stream=StringIO(json.dumps(message) + "\n"), output_stream=output)
            response = json.loads(output.getvalue().splitlines()[0])
            assert response["id"] == request_id and ("error" in response) == expect_error, response
            return response["error" if expect_error else "result"]

        def call(tool, **arguments):
            return request("tools/call", name=tool, arguments=arguments)["structuredContent"]

        request("initialize", protocolVersion=LATEST_PROTOCOL_VERSION,
                capabilities={}, clientInfo={"name": "fixture", "version": "1"})
        preflight = call("vrcforge_bridge_preflight")
        assert preflight["readReady"] is True and preflight["writeReady"] is True
        tools = request("tools/list")["tools"]
        assert "vrcforge_load_tool_block" in {tool["name"] for tool in tools}
        project = tmp_path / "Project"
        (project / "Assets").mkdir(parents=True)
        steps = [{"tool": read_name, "arguments": {}}, {"tool": read_name, "arguments": {}}]
        def expect_unloaded():
            direct = request("tools/call", name=read_name, arguments={}, expect_error=True)
            grouped = request("tools/call", name="vrcforge_call_batch", arguments={
                "projectPath": str(project), "steps": steps}, expect_error=True)
            assert grouped["code"] == direct["code"] == -32602
            assert read_name in json.dumps(grouped["data"])

        expect_unloaded()
        assert not reads
        read = call("vrcforge_load_tool_block", block=leaf, toolNames=[read_name])
        result = call("vrcforge_invoke_loaded_read_tool", activationHandle=read["activationHandle"],
                      toolName=read_name, arguments={})
        assert len(reads) == 1 and result["canonicalToolName"] == "vrcforge.test.roundtrip.read"
        assert "vrcforge_call_batch" in {tool["name"] for tool in tools}
        receipt = call("vrcforge_call_batch", projectPath=str(project), steps=steps)
        assert receipt["status"] == "done", receipt
        assert [row["stepId"] for row in receipt["observations"]] == ["1", "2"]
        again = call("vrcforge_call_batch", batchId=receipt["batchId"])
        assert again["batch"] == receipt["batch"] and len(reads) == 3
        call("vrcforge_unload_tool_block", block=leaf)
        expect_unloaded()
        assert len(reads) == 3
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
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)
    entered, release, captured, cancelled = Event(), Event(), Event(), Event()
    project = str(tmp_path / 'project')
    handler_calls = []
    name = "vrcforge_test_disconnect_write"

    def handler(arguments):
        handler_calls.append(arguments["slot"])
        entered.set()
        assert release.wait(8)
        return {"ok": True, "status": "done", "committed": True, "mutationApplied": True}

    gateway.approval_transactions.register_write_handler(
        name, "Run the disconnect fixture write", "high", handler, pre_write_checkpoint_required=False,
    )
    gateway.external_catalog.register_external_mcp_unity_tool(name, "avatar")
    capture = gateway.resources.publish_mcp_tool_result_resource

    def observe_capture(tool, arguments, result, *, source_mode):
        receipt = capture(tool, arguments, result, source_mode=source_mode)
        if "confirmation" in arguments and result.get("status") == "done":
            captured.set()
        if "confirmation" in arguments and result.get("status") == "not_executed":
            cancelled.set()
        return receipt

    monkeypatch.setattr(gateway.resources, "publish_mcp_tool_result_resource", observe_capture)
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
            confirmations = []
            for index, slot in enumerate(("active", "queued"), 1):
                proposal = await client.post("/mcp", headers=tool_headers, json=request(
                    index, "tools/call", name=name, arguments={"projectPath": project, "slot": slot},
                ))
                confirmations.append(review_external_proposal(gateway, proposal.json()["result"]["structuredContent"]))

            async def disconnect_when(confirmation, ready):
                body = json.dumps(request(3, "tools/call", name=name,
                                          arguments={"projectPath": project, "confirmation": confirmation})).encode()
                messages = [{"type": "http.request", "body": body, "more_body": False}]
                sent = []

                async def receive():
                    if messages:
                        return messages.pop()
                    await ready()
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
                await asyncio.wait_for(app(scope, receive, send), 6)
                assert sent == []

            async def wait_until_active():
                assert await asyncio.to_thread(entered.wait, 5)

            async def wait_until_queued():
                def queued():
                    return any(row["id"] == confirmations[1]["operationId"]
                               for row in gateway.approval_transactions.queued_external_approvals())

                while not queued():
                    await asyncio.sleep(.01)

            try:
                await disconnect_when(confirmations[0], wait_until_active)
                assert not captured.is_set()
                await disconnect_when(confirmations[1], wait_until_queued)
                assert await asyncio.to_thread(cancelled.wait, 2)
                assert handler_calls == ["active"]
            finally:
                release.set()
            assert await asyncio.to_thread(captured.wait, 5)
            confirmation = confirmations[0]
            uri = f"vrcforge://operation/{confirmation['operationId']}/receipt"
            response = await client.post("/mcp", headers=headers("resources/read", uri),
                                         json=request(3, "resources/read", uri=uri))
            history = response.json()["result"]["structuredContent"]
            assert history["data"]["result"]["status"] == "done"
            assert history["data"]["result"]["committed"] is True
            uri = f"vrcforge://operation/{confirmations[1]['operationId']}/receipt"
            response = await client.post("/mcp", headers=headers("resources/read", uri),
                                         json=request(4, "resources/read", uri=uri))
            stopped = response.json()["result"]["structuredContent"]["data"]["result"]
            assert stopped["status"] == "not_executed" and stopped["reason"] == "request_stream_closed"
            assert stopped["mutationStarted"] is False and stopped["committed"] is False
            assert handler_calls == ["active"]

    asyncio.run(exercise())
