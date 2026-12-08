from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
import time

import httpx
import pytest

from execution_target import project_root_key

from backend.tools.contracts import AgentGatewayError
from agent_mcp_2026 import PROTOCOL_VERSION, Mcp2026Router, create_asgi_app, run_stdio_loop
from backend.host.gateway import AgentGateway
from external_mcp_approval import create_agent_mcp_app
from dashboard_foundation import read_vrcforge_version


def _meta(**extra):
    return {
        "io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
        "io.modelcontextprotocol/clientCapabilities": {},
        **extra,
    }


def _request(method, params=None, request_id=1):
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": {"_meta": _meta(), **(params or {})}}


def test_external_confirmation_notifies_app_until_user_decision(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)
    tool = "vrcforge_badge_confirmation_probe"
    executed = []
    gateway.approval_transactions.register_write_handler(
        tool, "Propose a disposable write.", "medium", lambda arguments: executed.append(arguments) or {"ok": True},
    )
    gateway.external_catalog.register_external_mcp_unity_tool(tool, "avatar")
    notices = []
    app = create_agent_mcp_app(gateway, on_pending_approval=lambda _result: notices.append(len(gateway.list_external_mcp_pending_confirmations())))

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            async def call(arguments):
                response = await client.post(
                    "/mcp", json=_request("tools/call", {"name": tool, "arguments": arguments}),
                    headers={
                        "Authorization": f"Bearer {config.token}", "Mcp-Protocol-Version": PROTOCOL_VERSION,
                        "Mcp-Method": "tools/call", "Mcp-Name": tool,
                        "Accept": "application/json, text/event-stream",
                    },
                )
                assert response.status_code == 200, response.text
                return response.json()["result"]["structuredContent"]

            proposal = await call({"value": 1})
            assert proposal["status"] == "awaiting_approval"
            confirmation = proposal["confirmation"]
            assert confirmation["decisionSurface"] == "vrcforge_app"
            forged = await call({"value": 1, "confirmation": {**confirmation, "decision": "approve"}})
            assert forged["status"] == "awaiting_approval"
            assert forged["confirmation"] == confirmation
            assert [row["id"] for row in gateway.list_external_mcp_pending_confirmations()] == [confirmation["operationId"]]
            assert gateway.approval_transactions.list_approvals() == []
            gateway.decide_external_mcp_confirmation(confirmation["operationId"], "reject")
            rejected = await call({"value": 1, "confirmation": confirmation})
            assert rejected["status"] == "denied"
            assert rejected["reason"] == "user_rejected"
            assert gateway.list_external_mcp_pending_confirmations() == []
            assert executed == []

            proposal = await call({"value": 2})
            confirmation = proposal["confirmation"]
            gateway.decide_external_mcp_confirmation(confirmation["operationId"], "approve")
            assert gateway.list_external_mcp_pending_confirmations() == []
            assert executed == []
            result, repeated = await asyncio.gather(*[call({"value": 2, "confirmation": confirmation}) for _ in range(2)])
            assert sorted([result["status"], repeated["status"]]) == ["denied", "pending"]

            proposal = await call({"value": 3})
            waiting = proposal["confirmation"]
            assert [row["id"] for row in gateway.list_external_mcp_pending_confirmations()] == [waiting["operationId"]]
            assert (await call({"value": 3, "confirmation": waiting}))["status"] == "awaiting_approval"
            gateway.decide_external_mcp_confirmation(waiting["operationId"], "reject")
            assert (await call({"value": 3, "confirmation": waiting}))["status"] == "denied"
            assert gateway.list_external_mcp_pending_confirmations() == []

    asyncio.run(exercise())
    assert notices == [1, 0, 1, 0, 1, 0]
    assert executed == [{"value": 2}]


@pytest.fixture
def router():
    return Mcp2026Router(
        lambda _params: [
            {"name": "echo", "effect": "read", "description": "Echo", "inputSchema": {"type": "object"}},
            {"name": "generic", "effect": "read"},
        ],
        lambda name, arguments: {"ok": True, "echo": f"{name}:{arguments.get('value', '')}"},
        server_name="VRCForge",
        server_version="1.4.0",
    )


@pytest.mark.parametrize(
    "method,params",
    [
        ("server/discover", {}),
        ("tools/list", {}),
        ("prompts/list", {}),
        ("resources/list", {}),
        ("resources/templates/list", {}),
        ("resources/read", {"uri": "test://resource"}),
    ],
)
def test_cacheable_results_declare_private_immediately_stale_policy(method, params):
    # MCP 2026-07-28 CacheableResult, also enforced by strict external hosts.
    routed = Mcp2026Router(
        lambda _params: [], lambda _name, _arguments: {"ok": True},
        resource_list=lambda _params: {"resources": [], "nextCursor": "page-2"},
        resource_templates=lambda _params: {"resourceTemplates": []},
        resource_read=lambda uri: {"contents": [{"uri": uri, "text": "content"}]},
        prompt_list=lambda _params: {"prompts": []},
    )
    response, status = routed.handle(_request(method, params))
    assert status == 200
    result = response["result"]
    assert result["resultType"] == "complete"
    assert type(result.get("ttlMs")) is int
    assert result["ttlMs"] == 0
    assert result.get("cacheScope") == "private"
    if method == "resources/list":
        assert result["nextCursor"] == "page-2"


def test_non_cacheable_results_do_not_advertise_caching(router):
    response, status = router.handle(_request("tools/call", {"name": "echo", "arguments": {}}))
    assert status == 200
    assert "ttlMs" not in response["result"]
    assert "cacheScope" not in response["result"]


def test_discover_list_and_call_are_strict_2026(router):
    discover, status = router.handle(_request("server/discover"))
    assert status == 200
    assert discover["result"]["supportedVersions"] == [PROTOCOL_VERSION]
    assert discover["result"]["capabilities"] == {"tools": {}}
    assert discover["result"]["resultType"] == "complete"
    assert discover["result"]["_meta"]["io.modelcontextprotocol/serverInfo"] == {"name": "VRCForge", "version": "1.4.0"}

    listed, status = router.handle(_request("tools/list"))
    assert status == 200
    assert listed["result"]["tools"][1]["inputSchema"] == {"type": "object", "additionalProperties": True}
    assert "When to use:" in listed["result"]["tools"][0]["description"]
    assert "When NOT to use:" in listed["result"]["tools"][0]["description"]
    assert "Negative example:" in listed["result"]["tools"][0]["description"]

    called, status = router.handle(_request("tools/call", {"name": "echo", "arguments": {"value": "ok"}}))
    assert status == 200
    structured = called["result"]["structuredContent"]
    assert structured["status"] == "ok"
    assert structured["echo"] == "echo:ok"
    assert "ok" not in structured
    assert structured["outcome"]["status"] == "ok"
    assert json.loads(called["result"]["content"][0]["text"]) == called["result"]["structuredContent"]
    assert called["result"]["isError"] is False


def test_default_router_server_info_uses_app_version() -> None:
    router = Mcp2026Router(lambda _params: [], lambda _name, _arguments: {"ok": True})

    response, status = router.handle(_request("server/discover"))

    assert status == 200
    assert response["result"]["_meta"]["io.modelcontextprotocol/serverInfo"]["version"] == read_vrcforge_version()


def test_nested_mcp_catalogue_preserves_write_permission_annotation() -> None:
    routed = Mcp2026Router(
        lambda _params: [
            {
                "name": "write_from_upstream_mcp",
                "description": "Write one approved object.",
                "inputSchema": {"type": "object"},
                "_meta": {"permission": "Write", "toolBlock": "avatar"},
            }
        ],
        lambda _name, _arguments: {"ok": True},
    )

    listed, status = routed.handle(_request("tools/list"))

    assert status == 200
    tool = listed["result"]["tools"][0]
    assert tool["annotations"]["readOnlyHint"] is False
    assert tool["_meta"]["permission"] == "Write"


def test_call_uses_execution_catalogue_when_client_does_not_repeat_layer() -> None:
    observed_layers = []

    def list_tools(params):
        layer = params.get("exposureLayer", "planning")
        observed_layers.append(layer)
        if layer == "execution":
            return [{"name": "write_request"}]
        return [{"name": "read_status"}]

    routed = Mcp2026Router(
        list_tools,
        lambda name, arguments: {"ok": True, "name": name, "arguments": arguments},
    )
    listed, listed_status = routed.handle(_request("tools/list"))
    called, called_status = routed.handle(
        _request("tools/call", {"name": "write_request", "arguments": {"value": 1}})
    )

    assert listed_status == 200
    assert [tool["name"] for tool in listed["result"]["tools"]] == ["read_status"]
    assert called_status == 200
    assert called["result"]["structuredContent"]["name"] == "write_request"
    assert observed_layers == ["planning", "execution"]


def test_2026_stdio_notifies_client_when_tool_blocks_change() -> None:
    revision = {"value": 0}

    def call_tool(name, _arguments):
        assert name == "load_block"
        revision["value"] += 1
        return {"ok": True, "toolListChanged": True}

    routed = Mcp2026Router(
        lambda _params: [{"name": "load_block", "effect": "session"}],
        call_tool,
        tool_list_revision=lambda: revision["value"],
        surface="stdio",
    )
    source = io.StringIO(
        "\n".join(
            [
                json.dumps(_request("server/discover", request_id=1)),
                json.dumps(_request("tools/call", {"name": "load_block", "arguments": {}}, request_id=2)),
                "",
            ]
        )
    )
    sink = io.StringIO()

    assert run_stdio_loop(routed, input_stream=source, output_stream=sink) == 0
    output = [json.loads(line) for line in sink.getvalue().splitlines()]
    assert output[0]["result"]["capabilities"] == {"tools": {"listChanged": True}}
    assert output[1]["result"]["structuredContent"]["toolListChanged"] is True
    assert output[1]["result"]["structuredContent"]["operationId"].startswith("mcpread_")
    assert output[1]["result"]["structuredContent"]["status"] == "ok"
    assert "operationStatus" not in output[1]["result"]["structuredContent"]
    assert output[1]["result"]["structuredContent"]["resources"]["status"] == "unavailable"
    assert output[1]["result"]["structuredContent"]["promptSkillProvenance"]["status"] == "unavailable"
    assert output[2] == {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}


@pytest.mark.parametrize(
    "message, code",
    [
        ({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, -32602),
        (_request("tools/list", {"_meta": {"io.modelcontextprotocol/protocolVersion": "2025-11-25", "io.modelcontextprotocol/clientCapabilities": {}}}), -32022),
        (_request("tools/list", {"_meta": _meta(**{"io.modelcontextprotocol/clientInfo": {"name": "", "version": "1"}})}), -32602),
        (_request("tools/list", {"_meta": {"io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION}}), -32602),
        (_request("initialize"), -32601),
        (_request("unknown"), -32601),
        (_request("tools/call", {"name": "", "arguments": []}), -32602),
        (_request("tools/call", {"name": "hidden", "arguments": {}}), -32602),
        (_request("tools/list", {"exposureLayer": "legacy"}), -32602),
        (_request("tools/list", {"exposureLayer": 1}), -32602),
    ],
)
def test_router_rejects_legacy_and_bad_shapes(router, message, code):
    response, status = router.handle(message)
    assert response["error"]["code"] == code
    assert response["error"]["data"]["schema"] == "vrcforge.external_tool_error.v1"
    assert response["error"]["data"]["protocolNamespace"] == (
        "io.modelcontextprotocol/protocolVersion"
    )
    assert response["error"]["data"]["protocolVersion"] == "2026-07-28"
    assert response["error"]["data"]["mutationStarted"] is False
    assert status == (404 if code == -32601 else 400)


def test_http_transport_enforces_headers_origin_bearer_and_body(router):
    async def exercise():
        app = create_asgi_app(router, bearer_validator=lambda token: token == "good", max_body_bytes=400)
        transport = httpx.ASGITransport(app=app)
        headers = {
            "accept": "application/json, text/event-stream",
            "mcp-protocol-version": PROTOCOL_VERSION,
            "mcp-method": "tools/call",
            "mcp-name": "echo",
            "authorization": "Bearer good",
            "origin": "http://127.0.0.1:1234",
            "content-type": "application/json",
        }
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post("/", json=_request("tools/call", {"name": "echo", "arguments": {}}), headers=headers)
            assert response.status_code == 200
            assert response.json()["result"]["resultType"] == "complete"

            for bad_headers, expected_status, expected_code in (
                ({**headers, "origin": "https://evil.example"}, 403, -32600),
                ({**headers, "authorization": "Bearer bad"}, 401, -32000),
                ({**headers, "mcp-name": "other"}, 400, -32020),
                ({**headers, "accept": "application/json"}, 400, -32020),
            ):
                rejected = await client.post("/", json=_request("tools/call", {"name": "echo", "arguments": {}}), headers=bad_headers)
                assert rejected.status_code == expected_status
                assert rejected.json()["error"]["code"] == expected_code
            unknown_headers = {key: value for key, value in headers.items() if key != "mcp-name"}
            unknown = await client.post("/", json=_request("other"), headers={**unknown_headers, "mcp-method": "other"})
            assert unknown.status_code == 404
            assert unknown.json()["error"]["code"] == -32601
            assert (await client.get("/")).status_code == 405
            assert (await client.get("/")).headers["allow"] == "POST"
            rejected_delete = await client.delete("/")
            assert rejected_delete.status_code == 405 and rejected_delete.headers["allow"] == "POST"
            batch = await client.post("/", content=b"[]", headers={**headers, "mcp-method": "tools/list"})
            assert batch.status_code == 400
            assert batch.json()["error"]["code"] == -32600
            too_large = await client.post("/", content=b"{" + b"x" * 1000, headers={**headers, "mcp-method": "tools/list"})
            assert too_large.status_code == 400
            non_finite = await client.post(
                "/",
                content=json.dumps(_request("tools/call", {"name": "echo", "arguments": {"value": float("nan")}})).encode(),
                headers=headers,
            )
            assert non_finite.status_code == 400
            assert non_finite.json()["error"]["code"] == -32700

            duplicate_cases = (
                ([*headers.items(), ("authorization", "Bearer good")], 401),
                ([*headers.items(), ("mcp-protocol-version", PROTOCOL_VERSION)], 400),
                ([*headers.items(), ("mcp-method", "tools/call")], 400),
                ([*headers.items(), ("mcp-name", "echo")], 400),
                ([*headers.items(), ("origin", "http://localhost")], 400),
                ([*headers.items(), ("host", "test"), ("host", "evil.example")], 400),
            )
            for duplicate_headers, expected_status in duplicate_cases:
                duplicate = await client.post(
                    "/",
                    content=json.dumps(_request("tools/call", {"name": "echo", "arguments": {}})).encode(),
                    headers=duplicate_headers,
                )
                assert duplicate.status_code == expected_status

            extra_name = await client.post(
                "/",
                json=_request("tools/list"),
                headers={**headers, "mcp-method": "tools/list"},
            )
            assert extra_name.status_code == 200
            assert extra_name.json()["result"]["resultType"] == "complete"

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("request_id", "expected_id"),
    [("request-17", "request-17"), (0, 0), (True, None), (1.5, None), (None, None)],
)
def test_http_method_mismatch_echoes_only_a_valid_request_id(router, request_id, expected_id):
    async def exercise():
        app = create_asgi_app(router, bearer_validator=lambda token: token == "good")
        transport = httpx.ASGITransport(app=app)
        headers = {
            "accept": "application/json, text/event-stream",
            "mcp-protocol-version": PROTOCOL_VERSION,
            "mcp-method": "tools/list",
            "authorization": "Bearer good",
            "origin": "http://127.0.0.1:1234",
            "content-type": "application/json",
        }
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post("/", json=_request("server/discover", request_id=request_id), headers=headers)
            assert response.status_code == 400
            assert response.json()["error"]["code"] == -32020
            assert response.json()["id"] == expected_id

    asyncio.run(exercise())


def test_stateless_http_ignores_legacy_session_header(router):
    from starlette.testclient import TestClient

    with TestClient(create_asgi_app(router)) as client:
        legacy = {"Mcp-Session-Id": "from-an-older-server"}
        discovery = client.post("/", json=_request("server/discover"), headers=_connection_headers("server/discover", **legacy))
        assert discovery.status_code == 200
        assert "Mcp-Session-Id" not in discovery.headers
        response = client.post("/", json=_request("tools/list"), headers=_connection_headers("tools/list", **legacy))
        assert response.status_code == 200
        assert response.json()["result"]["ttlMs"] == 0
        assert client.delete("/", headers=legacy).status_code == 405


def test_http_disconnect_cancels_async_callback_without_sending_response():
    async def exercise():
        entered = asyncio.Event()
        stopped = asyncio.Event()
        outgoing = []

        async def tool(_name, _arguments):
            entered.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        router = Mcp2026Router(lambda _: [{"name": "wait"}], tool)
        app = create_asgi_app(router, bearer_validator=lambda token: token == "good")
        body = json.dumps(_request("tools/call", {"name": "wait", "arguments": {}})).encode()
        incoming = iter([{"type": "http.request", "body": body}])

        async def receive():
            message = next(incoming, None)
            if message is not None:
                return message
            await entered.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            outgoing.append(message)

        headers = _connection_headers("tools/call", host="127.0.0.1", **{"mcp-name": "wait"})
        scope = {
            "type": "http", "method": "POST", "path": "/", "scheme": "http",
            "headers": [(key.encode(), value.encode()) for key, value in headers.items()],
        }
        await asyncio.wait_for(app(scope, receive, send), timeout=2)
        assert stopped.is_set()
        assert outgoing == []
        assert app.state.mcp_connection_status()["activeRequestCount"] == 0

    asyncio.run(exercise())


def test_mrtr_tool_continuation_uses_fresh_http_request():
    from starlette.testclient import TestClient

    calls = []

    def tool(name, arguments, params):
        calls.append((name, arguments))
        if "requestState" in params:
            assert params["requestState"] == "fixture-state"
            assert params["inputResponses"] == {"ask": {"action": "accept", "content": {"answer": True}}}
            return {"ok": True, "answer": True}
        return {
            "resultType": "input_required",
            "requestState": "fixture-state",
            "inputRequests": {
                "ask": {"method": "elicitation/create", "params": {
                    "mode": "form", "message": "Select an answer",
                    "requestedSchema": {"type": "object", "properties": {"answer": {"type": "boolean"}}},
                }},
            },
        }

    router = Mcp2026Router(lambda _: [{"name": "hello"}], lambda *_: pytest.fail("regular callback used"), tool_call_mrtr=tool)
    app = create_asgi_app(router)
    headers = _connection_headers("tools/call", **{"mcp-name": "hello"})
    params = {"name": "hello", "arguments": {"fixture": True}}
    first_message = _request("tools/call", params, request_id=1)
    first_message["params"]["_meta"]["io.modelcontextprotocol/clientCapabilities"] = {"elicitation": {"form": {}}}
    with TestClient(app) as client:
        first = client.post("/", json=first_message, headers=headers).json()["result"]
        assert first["resultType"] == "input_required"
        assert first["inputRequests"]["ask"]["method"] == "elicitation/create"
        assert "structuredContent" not in first
        continuation = _request("tools/call", {**params,
            "requestState": first["requestState"],
            "inputResponses": {"ask": {"action": "accept", "content": {"answer": True}}},
        }, request_id=2)
        malformed = {**continuation, "params": {**continuation["params"], "inputResponses": []}}
        assert client.post("/", json=malformed, headers=headers).json()["error"]["code"] == -32602
        second = client.post("/", json=continuation, headers=headers).json()
        assert second["id"] == 2
        assert second["result"]["resultType"] == "complete"
        assert second["result"]["structuredContent"]["answer"] is True
    assert calls == [("hello", {"fixture": True})] * 2


def test_http_concurrent_calls_offload_catalogue_without_bypassing_exposure():
    def slow_catalogue(_params):
        time.sleep(0.20)
        return [{"name": "echo", "inputSchema": {"type": "object"}}]

    async def call_tool(name, arguments):
        return {"ok": True, "name": name, "value": arguments.get("value")}

    router = Mcp2026Router(
        slow_catalogue,
        call_tool,
        tool_call_catalogue=slow_catalogue,
        server_name="VRCForge",
        server_version="1.8.0",
    )

    async def exercise():
        app = create_asgi_app(router, bearer_validator=lambda token: token == "good")
        transport = httpx.ASGITransport(app=app)
        base_headers = {
            "accept": "application/json, text/event-stream",
            "mcp-protocol-version": PROTOCOL_VERSION,
            "mcp-method": "tools/call",
            "mcp-name": "echo",
            "authorization": "Bearer good",
            "origin": "http://127.0.0.1:1234",
            "content-type": "application/json",
        }
        loop_progress = asyncio.Event()
        probe_delay = None
        launch_at = None

        async def probe_loop():
            nonlocal probe_delay
            await asyncio.sleep(0.03)
            probe_delay = time.perf_counter() - launch_at
            loop_progress.set()

        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            first = client.post(
                "/",
                json=_request("tools/call", {"name": "echo", "arguments": {"value": 1}}, request_id=1),
                headers=base_headers,
            )
            second = client.post(
                "/",
                json=_request("tools/call", {"name": "echo", "arguments": {"value": 2}}, request_id=2),
                headers=base_headers,
            )
            launch_at = time.perf_counter()
            responses = await asyncio.gather(first, second, probe_loop())
            assert loop_progress.is_set()
            assert probe_delay is not None and probe_delay < 0.15
            assert [response.status_code for response in responses[:2]] == [200, 200]
            assert [response.json()["result"]["structuredContent"]["value"] for response in responses[:2]] == [1, 2]

            hidden_headers = {**base_headers, "mcp-name": "hidden"}
            hidden = await client.post(
                "/",
                json=_request("tools/call", {"name": "hidden", "arguments": {}}, request_id=3),
                headers=hidden_headers,
            )
            assert hidden.status_code == 400
            assert hidden.json()["error"]["code"] == -32602

    asyncio.run(exercise())


def test_stdio_is_newline_json_without_length_prefix(router):
    source = io.StringIO(json.dumps(_request("tools/list")) + "\n" + "not-json\n")
    sink = io.StringIO()
    assert run_stdio_loop(router, input_stream=source, output_stream=sink) == 0
    output = [json.loads(line) for line in sink.getvalue().splitlines()]
    assert output[0]["result"]["resultType"] == "complete"
    assert output[0]["result"]["ttlMs"] == 0
    assert output[0]["result"]["cacheScope"] == "private"
    assert output[1]["error"]["code"] == -32700
    assert "Content-Length" not in sink.getvalue()


def test_stdio_rejects_oversized_frame_then_continues(router):
    valid = json.dumps(_request("tools/list"))
    source = io.StringIO("{" + "x" * 600 + "\n" + valid + "\n")
    sink = io.StringIO()
    assert run_stdio_loop(router, input_stream=source, output_stream=sink, max_line_bytes=512) == 0
    output = [json.loads(line) for line in sink.getvalue().splitlines()]
    assert output[0]["error"]["code"] == -32700
    assert output[1]["result"]["resultType"] == "complete"


@pytest.mark.parametrize("bad_value", [object(), float("nan")])
def test_tool_result_must_be_strict_json(bad_value):
    invalid_router = Mcp2026Router(
        lambda _params: [{"name": "bad"}],
        lambda _name, _arguments: {"value": bad_value},
    )
    response, status = invalid_router.handle(_request("tools/call", {"name": "bad", "arguments": {}}))
    assert status == 500
    assert response["error"]["code"] == -32603
    assert response["error"]["message"] == "Internal MCP server error"


def test_gateway_pre_routing_error_preserves_context():
    def reject(_name, _arguments):
        raise AgentGatewayError(
            "Gateway refused this Tool call: fixture unavailable",
            status_code=409,
            cause_code="fixture_tool_unavailable",
            failure_layer="gateway_validation",
            failure_phase="tool_visibility_validation",
            operation_kind="tool",
            tool_routing_started=False,
            mutation_started=False,
            committed=False,
            details={"reason": "fixture_unavailable", "jsonRpcErrorCode": -32602},
        )

    router = Mcp2026Router(
        lambda _params: [{"name": "vrcforge_get_asset_info"}],
        reject,
    )
    response, status = router.handle(
        _request(
            "tools/call",
            {
                "name": "vrcforge_get_asset_info",
                "arguments": {},
            },
        )
    )

    assert status == 409
    assert response["error"]["code"] == -32602
    data = response["error"]["data"]
    assert data["errorCode"] == "fixture_tool_unavailable"
    assert data["failurePhase"] == "tool_visibility_validation"
    assert data["toolRoutingStarted"] is False
    assert data["mutationStarted"] is False
    assert data["committed"] is False
    assert data["details"]["reason"] == "fixture_unavailable"
    assert data["status"] == "failed"
    assert "commitState" not in data and "commitStateKnown" not in data
    assert data["recovery"]["required"] is False
    assert "http_500" not in json.dumps(data)


def test_gateway_cause_without_receipt_facts_does_not_claim_no_dispatch():
    def fail(*_args):
        raise AgentGatewayError(
            "Gateway refused the call without a receipt.",
            status_code=409, cause_code="fixture_tool_unavailable",
        )

    router = Mcp2026Router(lambda _params: [{"name": "fixture", "write": True}], fail)
    response, status = router.handle(_request("tools/call", {"name": "fixture", "arguments": {}}))
    error = response["error"]
    assert status == 500 and error["code"] == -32603
    assert error["data"]["errorCode"] == "fixture_tool_unavailable"
    assert error["data"]["toolRoutingStarted"] is None
    assert error["data"]["mutationStarted"] is None and error["data"]["committed"] is None


@pytest.mark.parametrize("http_status", [401, 403, 404, 409])
def test_explicit_gateway_refusals_preserve_original_http_status(http_status):
    def reject(*_args):
        raise AgentGatewayError(
            "Gateway refused the request before tool dispatch.",
            status_code=http_status, cause_code="fixture_gateway_rejected",
            failure_phase="fixture_gateway_admission", operation_kind="tool",
            tool_routing_started=False, mutation_started=False, committed=False,
            details={"mode": "fixture"},
        )

    router = Mcp2026Router(lambda _params: [{"name": "fixture", "write": True}], reject)
    response, status = router.handle(_request("tools/call", {"name": "fixture", "arguments": {}}))
    assert status == http_status
    error = response["error"]
    assert error["code"] == -32000
    data = error["data"]
    assert data["errorCode"] == "fixture_gateway_rejected"
    assert data["failurePhase"] == "fixture_gateway_admission"
    assert data["toolRoutingStarted"] is False and data["mutationStarted"] is False and data["committed"] is False
    assert data["details"]["mode"] == "fixture"


@pytest.mark.parametrize("scope_count", [0, 1, 2])
def test_actual_missing_project_guard_returns_http409_without_recovery(tmp_path, scope_count):
    from fastapi.testclient import TestClient

    gateway = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)
    for index in range(scope_count):
        gateway.workspace_guard.register_runtime_project_scope(str(tmp_path / f"project-{index}"))
    calls = []
    name = "vrcforge_avatar_encryption_scan"
    gateway.register_tool(name, "Read encryption candidates.", "read/debug", lambda args: calls.append(args), write=False)
    router = Mcp2026Router(
        lambda _params: [{"name": name}],
        lambda tool, arguments: gateway.external_tools.call_external_mcp_tool(tool, arguments),
    )
    with TestClient(create_asgi_app(router)) as client:
        response = client.post(
            "/",
            headers={"Accept": "application/json, text/event-stream", "Mcp-Method": "tools/call", "Mcp-Name": name, "MCP-Protocol-Version": PROTOCOL_VERSION},
            json=_request("tools/call", {"name": name, "arguments": {}}),
        )
    assert response.status_code == 409, response.text
    data = response.json()["error"]["data"]
    assert calls == []
    assert data["errorCode"] == (
        "external_mcp_project_scope_ambiguous" if scope_count > 1 else "external_mcp_project_path_required"
    )
    assert data["failurePhase"] == "external_mcp_project_scope_validation"
    assert data["operationKind"] == "read"
    assert data["tool"] == name
    assert data["toolRoutingStarted"] is False
    assert data["mutationStarted"] is False
    assert data["committed"] is False
    assert data["status"] == "failed"
    assert "commitState" not in data
    assert data["recovery"]["required"] is False
    assert data["checkpointRecoveryRequired"] is False
    assert "arguments.projectPath" in data["nextAction"]


def test_actual_list_avatars_ambiguity_returns_known_projects_and_selection_action(tmp_path):
    from fastapi.testclient import TestClient

    gateway = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)
    projects = [tmp_path / "project-a", tmp_path / "project-b"]
    for project in projects:
        gateway.workspace_guard.register_runtime_project_scope(str(project))
    calls = []
    name = "vrcforge_list_avatars"
    gateway.register_tool(name, "List avatars from the selected Unity project.", "read/debug", lambda args: calls.append(args), write=False)
    router = Mcp2026Router(
        lambda _params: [{"name": name}],
        lambda tool, arguments: gateway.external_tools.call_external_mcp_tool(tool, arguments),
    )

    with TestClient(create_asgi_app(router)) as client:
        response = client.post(
            "/",
            headers={"Accept": "application/json, text/event-stream", "Mcp-Method": "tools/call", "Mcp-Name": name, "MCP-Protocol-Version": PROTOCOL_VERSION},
            json=_request("tools/call", {"name": name, "arguments": {}}),
        )

    assert response.status_code == 409, response.text
    data = response.json()["error"]["data"]
    assert calls == []
    assert data["errorCode"] == "external_mcp_project_scope_ambiguous"
    assert data["details"]["knownProjectPaths"] == [project_root_key(project) for project in projects]
    assert "choose the exact intended projectpath" in data["details"]["nextAction"].casefold()
    assert "ask the user for the exact root" in data["details"]["nextAction"]


def test_actual_project_catalog_status_without_path_runs_with_multiple_scopes(tmp_path):
    from fastapi.testclient import TestClient

    gateway = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)
    gateway.workspace_guard.register_runtime_project_scope(str(tmp_path / "project-a"))
    gateway.workspace_guard.register_runtime_project_scope(str(tmp_path / "project-b"))
    calls = []
    name = "vrcforge_project_catalog_registration_status"
    gateway.register_tool(
        name, "Read global project catalogue availability.", "read/debug",
        lambda args: calls.append(args) or {"ok": True, "scope": "catalogue_availability", "projectPath": "", "catalogs": []},
        write=False,
    )
    router = Mcp2026Router(
        lambda _params: [{"name": name}],
        lambda tool, arguments: gateway.external_tools.call_external_mcp_tool(tool, arguments),
    )

    with TestClient(create_asgi_app(router)) as client:
        response = client.post(
            "/",
            headers={"Accept": "application/json, text/event-stream", "Mcp-Method": "tools/call", "Mcp-Name": name, "MCP-Protocol-Version": PROTOCOL_VERSION},
            json=_request("tools/call", {"name": name, "arguments": {}}),
        )

    assert response.status_code == 200, response.text
    assert calls == [{}]


@pytest.mark.parametrize("started", [None, True])
def test_project_scope_error_without_explicit_no_route_proof_stays_unknown(started):
    def fail(_tool, _arguments):
        raise AgentGatewayError(
            "Project scope rejection without pre-routing proof",
            status_code=409,
            cause_code="external_mcp_project_scope_ambiguous",
            failure_phase="external_mcp_project_scope_validation",
            tool_routing_started=started,
            mutation_started=started,
        )
    router = Mcp2026Router(lambda _params: [{"name": "read"}], fail)
    response, status = router.handle(_request("tools/call", {"name": "read", "arguments": {}}))
    assert status == 500
    assert response["error"]["data"]["status"] in {"failed", "unknown"}
    assert "commitState" not in response["error"]["data"]


def test_actual_820_preparation_rejection_repairs_outer_no_write_state():
    fixture = Path(__file__).parent / "fixtures" / "actual820_preparation_rejection.json"
    recorded = json.loads(fixture.read_text(encoding="utf-8"))
    callback_result = recorded

    router = Mcp2026Router(
        lambda _params: [{"name": "vrcforge_start_runtime_observation", "inputSchema": {"type": "object"}, "_meta": {"permission": "Write"}}],
        lambda _name, _arguments: callback_result,
    )
    response, status = router.handle(
        _request(
            "tools/call",
            {
                "name": "vrcforge_start_runtime_observation",
                "arguments": {"width": 576},
            },
        )
    )

    assert status == 200
    structured = response["result"]["structuredContent"]
    assert structured["errorDetails"]["errorCode"] == "external_write_preparation_rejected"
    assert structured["errorDetails"]["failurePhase"] == "before_write_handler"
    assert structured["mutationStarted"] is False
    assert structured["committed"] is False
    assert structured["status"] == "not_executed"
    assert structured["persistenceState"] == "not_applicable"
    assert structured["outcome"]["mutationStarted"] is False
    assert structured["outcome"]["status"] == "not_executed"
    assert "commitState" not in structured and "commitState" not in structured["outcome"]


def test_routed_unknown_callback_result_keeps_unknown_outer_state():
    callback_result = {
        "ok": False,
        "status": "failed",
        "tool": "vrcforge_start_runtime_observation",
        "error": "The routed operation timed out.",
        "operationStatus": "failed",
        "toolRoutingStarted": True,
        "mutationStarted": None,
        "committed": None,
        "commitState": "unknown",
        "persistenceState": "unknown",
        "outcome": {
            "schema": "vrcforge.tool_result.v1",
            "success": False,
            "status": "failed",
            "summary": "The routed operation timed out.",
            "errorCode": "external_timeout",
            "failureLayer": "unity_core",
            "failurePhase": "after_route",
            "toolRoutingStarted": True,
            "mutationStarted": None,
            "committed": None,
            "commitState": "unknown",
            "commitStateKnown": False,
        },
    }
    router = Mcp2026Router(
        lambda _params: [{"name": "vrcforge_start_runtime_observation", "inputSchema": {"type": "object"}, "_meta": {"permission": "Write"}}],
        lambda _name, _arguments: callback_result,
    )
    response, status = router.handle(
        _request("tools/call", {"name": "vrcforge_start_runtime_observation", "arguments": {}})
    )

    assert status == 200
    structured = response["result"]["structuredContent"]
    assert structured["toolRoutingStarted"] is True
    assert structured["mutationStarted"] is None
    assert structured["status"] == "unknown"
    assert "commitState" not in structured
    assert structured["persistenceState"] == "unknown"


def test_routed_gateway_error_keeps_unknown_commit_state():
    def routed_failure(_name, _arguments):
        raise AgentGatewayError(
            "Gateway failure reported after routing",
            status_code=500,
            cause_code="routed_fixture_failure",
            failure_layer="unity_core",
            failure_phase="after_route",
            tool_routing_started=True,
            mutation_started=True,
            committed=None,
            commit_state="unknown",
        )

    router = Mcp2026Router(
        lambda _params: [{"name": "vrcforge_read_avatar"}],
        routed_failure,
    )
    response, status = router.handle(
        _request("tools/call", {"name": "vrcforge_read_avatar", "arguments": {}})
    )

    assert status == 500
    data = response["error"]["data"]
    assert data["errorCode"] == "routed_fixture_failure"
    assert data["toolRoutingStarted"] is True
    assert data["committed"] is None
    assert data["status"] == "failed"
    assert "commitState" not in data and "commitStateKnown" not in data


def test_receipt_lookup_by_operation_id_is_bound_to_current_session(tmp_path):
    from backend.host.gateway import AgentGateway
    from backend.external.resource_contract import McpWriteReceiptUnavailable

    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    uri = "vrcforge://operation/mcp-approved-operation/receipt"
    result = {"ok": True, "status": "executed", "operationId": "mcp-approved-operation"}
    with gateway.resources.resource_context("external:writer"):
        gateway.resources.publish_mcp_tool_result_resource(
            "vrcforge_duplicate_project_asset", {}, result, source_mode="test",
        )
        receipt = gateway.resources.read_mcp_resource(uri)["structuredContent"]
        assert receipt["data"]["operationId"] == result["operationId"]
        assert receipt["uri"] == result["operationResource"]
    with gateway.resources.resource_context("external:other"):
        with pytest.raises(McpWriteReceiptUnavailable, match="read the target's current state"):
            gateway.resources.read_mcp_resource(uri)


@pytest.mark.parametrize("protocol_profile,expected_code", [("vrcforge-2026", -32602), ("mcp-1x", -32002)])
def test_lost_write_recovery_after_stdio_bridge_restart_reads_live_target(
    tmp_path, monkeypatch, protocol_profile, expected_code,
):
    import io
    import sys
    from http.client import RemoteDisconnected

    from starlette.testclient import TestClient
    from tools.vrcforge_agent_mcp_stdio import ExternalHttpBridgeError, VRCForgeBridge, run_stdio_server

    gateway = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit")
    config_path = tmp_path / "bridge.json"
    config_path.write_text('{"token":"fixture-token"}', encoding="utf-8")
    uri = "vrcforge://operation/confirmed-temp-copy/receipt"
    asset = tmp_path / "temporary-copy.mat"
    calls = []
    write_name = "vrcforge_duplicate_project_asset"
    read_name = "vrcforge_get_asset_info"
    tools = [{"name": name, "inputSchema": {"type": "object"}} for name in (write_name, read_name)]

    def call(name, arguments):
        calls.append(name)
        if name == read_name:
            return {"ok": True, "exists": asset.is_file()}
        assert name == write_name and not asset.exists()
        asset.write_text("test copy", encoding="utf-8")
        result = {"ok": True, "status": "executed", "operationId": arguments["confirmation"]["operationId"]}
        gateway.resources.publish_mcp_tool_result_resource(name, arguments, result, source_mode="test")
        return result

    router = Mcp2026Router(lambda _: tools, call, resource_read=gateway.resources.read_mcp_resource)
    app = create_asgi_app(router, bearer_validator=lambda token: token == "fixture-token",
                          route_path="/mcp", request_context=gateway.resources.resource_context)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        def new_bridge():
            bridge = VRCForgeBridge(base_url="http://127.0.0.1", config_path=config_path,
                                    timeout_seconds=1, start_runtime=False)

            def send(_method, path, *, payload, extra_headers, **_kwargs):
                response = client.post(path, json=payload, headers={"Authorization": "Bearer fixture-token", **extra_headers})
                if response.status_code >= 400:
                    raise ExternalHttpBridgeError(status_code=response.status_code, path=path, body=response.text)
                if payload["method"] == "tools/call" and payload["params"]["name"] == write_name:
                    raise RemoteDisconnected("reply lost after dispatch")
                return response.json()

            monkeypatch.setattr(bridge, "request_json", send)
            return bridge

        original = new_bridge()
        failure = original.call_tool(write_name, {"confirmation": {"operationId": "confirmed-temp-copy"}})
        assert failure["recoveryAction"] == "query_receipt"
        assert original.read_resource(uri)["contents"]

        restarted = new_bridge()
        request = _request("resources/read", {"uri": uri})
        if protocol_profile == "mcp-1x":
            request["params"].pop("_meta")
            initialize = {"jsonrpc": "2.0", "id": 0, "method": "initialize",
                          "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                                     "clientInfo": {"name": "fixture", "version": "1"}}}
            requests = [initialize, request]
        else:
            requests = [request]
        sink = io.StringIO()
        monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(map(json.dumps, requests)) + "\n"))
        monkeypatch.setattr(sys, "stdout", sink)
        run_stdio_server(restarted, protocol_profile=protocol_profile)
        error = [json.loads(line) for line in sink.getvalue().splitlines()][-1]["error"]
        assert error["code"] == expected_code
        assert error["data"]["recoveryAction"] == "read_live_target"
        assert "read the target's current state" in error["data"]["nextAction"]
        assert "recoveryResourceRequest" not in error["data"]
        assert restarted.call_tool(read_name, {})["exists"] is True

    assert calls == [write_name, read_name]


def test_execution_target_session_mismatch_returns_same_project_recovery_call() -> None:
    calls = []

    def fail(tool, arguments):
        calls.append((tool, arguments))
        raise AgentGatewayError(
            "ExecutionTarget reference belongs to another session.",
            status_code=409,
            cause_code="execution_target_session_mismatch",
            failure_layer="execution_target",
            failure_phase="before_unity_core_call",
            operation_kind="write",
            tool=tool,
            tool_routing_started=False,
            mutation_started=False,
            committed=False,
            commit_state="not_started",
        )

    router = Mcp2026Router(
        lambda _params: [{"name": "vrcforge_set_property", "_meta": {"permission": "Write"}}],
        fail,
    )
    response, status = router.handle(_request("tools/call", {
        "name": "vrcforge_set_property",
        "arguments": {
            "projectPath": "D:/Unity/Avatar",
            "executionTarget": {"schema": "vrcforge.execution_target_ref.v1", "ref": "vrcforge-target-stale"},
        },
    }))

    assert status == 409
    assert response["error"]["code"] == -32602
    data = response["error"]["data"]
    assert data["errorCode"] == "execution_target_session_mismatch"
    assert data["recoverable"] is True
    assert data["toolRoutingStarted"] is False
    assert data["mutationStarted"] is False
    assert data["committed"] is False
    assert data["recoveryToolCall"] == {
        "name": "vrcforge_list_execution_targets",
        "arguments": {"projectPath": "D:/Unity/Avatar", "scope": "component"},
    }
    assert "recoveryBindingTool" not in data
    assert calls


@pytest.mark.parametrize("include_project_path", [True, False])
def test_execution_target_session_mismatch_http_replay_returns_recoverable_409(
    tmp_path, include_project_path: bool,
) -> None:
    from fastapi.testclient import TestClient

    project = tmp_path.resolve()
    gateway = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit")
    name = "vrcforge_set_property"

    def call(tool, arguments):
        assert tool == name
        raise AgentGatewayError(
            "ExecutionTarget reference belongs to another session.",
            status_code=409,
            cause_code="execution_target_session_mismatch",
            failure_layer="execution_target",
            failure_phase="before_unity_core_call",
            operation_kind="write",
            tool=tool,
            tool_routing_started=False,
            mutation_started=False,
            committed=False,
            commit_state="not_started",
        )

    router = Mcp2026Router(
        lambda _params: [{"name": name, "_meta": {"permission": "Write"}}],
        call,
    )
    app = create_asgi_app(
        router,
        bearer_validator=lambda token: token == "fixture-token",
        route_path="/mcp",
        request_context=gateway.resources.resource_context,
    )
    with TestClient(app) as client:
        response = client.post(
            "/mcp",
            headers={"Authorization": "Bearer fixture-token", "Accept": "application/json, text/event-stream",
                     "Mcp-Method": "tools/call", "Mcp-Name": name,
                     "MCP-Protocol-Version": PROTOCOL_VERSION},
            json=_request("tools/call", {"name": name, "arguments": {
                **({"projectPath": str(project)} if include_project_path else {}),
            }}),
        )

    assert response.status_code == 409, response.text
    data = response.json()["error"]["data"]
    assert data["errorCode"] == "execution_target_session_mismatch"
    if include_project_path:
        assert data["recoveryToolCall"] == {
            "name": "vrcforge_list_execution_targets",
            "arguments": {"projectPath": str(project), "scope": "component"},
        }
    else:
        assert "recoveryToolCall" not in data
        assert data["recoveryTool"] == "vrcforge_list_execution_targets"
        assert data["requiredInput"] == "arguments.projectPath"
        assert "Provide arguments.projectPath" in data["nextAction"]
    assert data["toolRoutingStarted"] is False
    assert data["mutationStarted"] is False
    assert data["committed"] is False


def test_tool_result_cycle_is_shaped_and_stdio_survives():
    cyclic: dict[str, object] = {}
    cyclic["self"] = cyclic
    invalid_router = Mcp2026Router(
        lambda _params: [{"name": "bad"}, {"name": "good"}],
        lambda name, _arguments: cyclic if name == "bad" else {"ok": True},
    )
    source = io.StringIO(
        json.dumps(_request("tools/call", {"name": "bad", "arguments": {}}))
        + "\n"
        + json.dumps(_request("tools/call", {"name": "good", "arguments": {}}))
        + "\n"
    )
    sink = io.StringIO()
    assert run_stdio_loop(invalid_router, input_stream=source, output_stream=sink) == 0
    output = [json.loads(line) for line in sink.getvalue().splitlines()]
    assert output[0]["error"]["code"] == -32603
    assert output[1]["result"]["isError"] is False
    assert output[1]["result"]["structuredContent"]["status"] == "pending"
    assert output[1]["result"]["structuredContent"]["readbackTarget"] == "good"
    assert "ok" not in output[1]["result"]["structuredContent"]
    assert output[1]["result"]["structuredContent"]["outcome"]["status"] == "pending"


def test_async_callbacks_work(router):
    async def tool_list(_params):
        return [{"name": "async", "inputSchema": {"type": "object"}}]

    async def tool_call(name, args):
        return {"content": [{"type": "text", "text": name}]}

    async_router = Mcp2026Router(tool_list, tool_call)
    result, status = asyncio.run(async_router.handle_async(_request("tools/list")))
    assert status == 200
    assert result["result"]["tools"][0]["name"] == "async"


def _connection_headers(method, **extra):
    return {
        "accept": "application/json, text/event-stream",
        "mcp-protocol-version": PROTOCOL_VERSION,
        "mcp-method": method,
        "authorization": "Bearer good",
        "content-type": "application/json",
        **extra,
    }


def test_missing_http_receipt_still_guides_live_readback_without_replaying_write():
    from starlette.testclient import TestClient
    from backend.external.resource_contract import McpWriteReceiptUnavailable

    calls = []
    uri = "vrcforge://operation/confirmed-temp-copy/receipt"

    def read_resource(target):
        calls.append(target)
        if target == uri:
            raise McpWriteReceiptUnavailable()
        return {"contents": [{"uri": target, "text": "{}"}]}

    router = Mcp2026Router(lambda _: [], lambda *_: pytest.fail("tool dispatched"), resource_read=read_resource)
    app = create_asgi_app(router, bearer_validator=lambda token: token == "good")
    with TestClient(app) as client:
        headers = _connection_headers("resources/read", **{"Mcp-Name": uri, "Mcp-Session-Id": "old"})
        response = client.post("/", json=_request("resources/read", {"uri": uri}), headers=headers)
        assert response.status_code == 400
        error = response.json()["error"]
        assert error["code"] == -32602
        assert error["data"]["recoveryAction"] == "read_live_target"
        assert error["data"]["safeToRetry"] is False
        assert "Do not resend" in error["data"]["nextAction"]
        assert "recoveryResourceRequest" not in error["data"]
        assert client.post("/", json=_request("resources/read", {"uri": uri}),
                           headers={**headers, "authorization": "Bearer rejected"}).status_code == 401
    assert calls == [uri]


def test_http_completed_requests_do_not_claim_a_live_connection(router):
    from starlette.testclient import TestClient

    events = []
    app = create_asgi_app(router, bearer_validator=lambda token: token == "good",
                          on_connection_changed=lambda: events.append(app.state.mcp_connection_status()))
    offline = {"connected": False, "sessionCount": 0, "activeRequestCount": 0,
               "bridgeConnectionCount": 0, "lastConnectedAt": None}
    assert app.state.mcp_connection_status() == offline
    with TestClient(app) as client:
        assert client.get("/").status_code == 405
        assert client.post("/", content=b"invalid", headers=_connection_headers("server/discover")).status_code == 400
        assert client.post("/", json=_request("server/discover"),
                           headers=_connection_headers("server/discover", authorization="Bearer bad")).status_code == 401
        for method in ("server/discover", "tools/list"):
            response = client.post("/", json=_request(method), headers=_connection_headers(method))
            assert response.status_code == 200
            assert "Mcp-Session-Id" not in response.headers
            assert app.state.mcp_connection_status() == offline
    assert events == []


def test_http_active_requests_are_counted_without_session():
    async def exercise():
        entered, release = asyncio.Event(), asyncio.Event()

        async def call_tool(_name, _arguments):
            entered.set()
            await release.wait()
            return {"ok": True}

        router = Mcp2026Router(lambda _: [{"name": "wait"}], call_tool)
        app = create_asgi_app(router, bearer_validator=lambda token: token == "good")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            pending = asyncio.create_task(client.post("/", json=_request("tools/call", {"name": "wait"}),
                                                       headers=_connection_headers("tools/call", **{"mcp-name": "wait"})))
            try:
                await asyncio.wait_for(entered.wait(), timeout=5)
                status = app.state.mcp_connection_status()
                assert status["connected"] is True
                assert status["sessionCount"] == 0 and status["activeRequestCount"] == 1
                assert isinstance(status["lastConnectedAt"], int)
            finally:
                release.set()
            assert (await pending).status_code == 200
        assert app.state.mcp_connection_status()["connected"] is False

    asyncio.run(exercise())


def test_presence_notification_failure_does_not_fail_websocket(router, caplog):
    from starlette.testclient import TestClient

    def broken_notification():
        raise RuntimeError("fixture connection notification failure")

    app = create_asgi_app(router, bearer_validator=lambda token: token == "good",
                          on_connection_changed=broken_notification)
    with TestClient(app) as client:
        with client.websocket_connect("/connection", headers={"Authorization": "Bearer good"}) as ws:
            assert ws.receive_json() == {"connected": True}
            assert app.state.mcp_connection_status()["connected"] is True
    assert "MCP connection notification failed" in caplog.text


def test_bridge_websocket_tracks_real_lifetime_without_http_session(router):
    from starlette.testclient import TestClient

    events = []
    app = create_asgi_app(router, bearer_validator=lambda token: token == "good", route_path="/mcp",
                          on_connection_changed=lambda: events.append(app.state.mcp_connection_status()))
    with TestClient(app) as client:
        with client.websocket_connect("/mcp/connection", headers={"Authorization": "Bearer good"}) as ws:
            assert ws.receive_json() == {"connected": True}
            status = app.state.mcp_connection_status()
            assert status["connected"] is True
            assert status["bridgeConnectionCount"] == 1
            assert status["sessionCount"] == 0
            assert status["activeRequestCount"] == 0
            assert isinstance(status["lastConnectedAt"], int)
            assert len(events) == 1
    assert app.state.mcp_connection_status()["connected"] is False
    assert app.state.mcp_connection_status()["bridgeConnectionCount"] == 0
    assert app.state.mcp_connection_status()["lastConnectedAt"] is None
    assert len(events) == 2


@pytest.mark.parametrize("headers", [
    {}, {"Authorization": "Bearer bad"},
    {"Authorization": "Bearer good", "Host": "remote.example"},
    {"Authorization": "Bearer good", "Origin": "https://remote.example"},
])
def test_bridge_websocket_rejects_unauthenticated_or_nonloopback(router, headers):
    from starlette.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    events = []
    app = create_asgi_app(router, bearer_validator=lambda token: token == "good",
                          on_connection_changed=lambda: events.append(True))
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/connection", headers=headers):
                pytest.fail("Unauthorized connection was accepted")
    assert events == []
    assert app.state.mcp_connection_status()["connected"] is False


def test_bridge_websocket_has_no_tool_message_protocol(router):
    from starlette.testclient import TestClient

    app = create_asgi_app(router, bearer_validator=lambda token: token == "good")
    with TestClient(app) as client:
        with client.websocket_connect("/connection", headers={"Authorization": "Bearer good"}) as ws:
            assert ws.receive_json() == {"connected": True}
            ws.send_json(_request("tools/list"))
            assert ws.receive() == {"type": "websocket.close", "code": 1008, "reason": ""}
    assert app.state.mcp_connection_status()["bridgeConnectionCount"] == 0
