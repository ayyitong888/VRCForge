from __future__ import annotations

import io
import json
from contextlib import contextmanager
from contextvars import ContextVar

import pytest
from starlette.testclient import TestClient

from agent_mcp_2026 import Mcp2026Router, PROTOCOL_VERSION
from external_mcp_http import CLIENT_CONTEXT_META_KEY, create_asgi_app


def request(method, *, client_context=None):
    meta = {
        "io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    if client_context is not None:
        meta[CLIENT_CONTEXT_META_KEY] = client_context
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": {"_meta": meta}}


def headers(method, token="good"):
    return {
        "Accept": "application/json, text/event-stream", "Content-Type": "application/json",
        "MCP-Protocol-Version": PROTOCOL_VERSION, "Mcp-Method": method, "Authorization": f"Bearer {token}",
    }


@pytest.mark.parametrize("authenticated", [True, False])
def test_stateless_application_context_is_bound_to_the_bearer(authenticated):
    current = ContextVar("test_mcp_context", default="outside")
    seen = []

    @contextmanager
    def bind(context):
        token = current.set(context)
        try:
            yield
        finally:
            current.reset(token)

    def catalogue(_):
        seen.append(current.get())
        return []

    def make_app():
        router = Mcp2026Router(catalogue, lambda *_: {})
        return create_asgi_app(
            router, bearer_validator=(lambda token: token in {"good", "rotated"}) if authenticated else None,
            request_context=bind,
        )

    # A second HTTP binding can serve the same request without an in-memory transport registration.
    with TestClient(make_app()) as first, TestClient(make_app()) as second:
        for app, context, token in (
            (first, "a" * 43, "good"), (second, "b" * 43, "good"), (second, "a" * 43, "good"),
            (first, "a" * 43, "rotated"), (first, None, "good"), (second, None, "good"),
        ):
            response = app.post("/", json=request("tools/list", client_context=context), headers=headers("tools/list", token))
            assert response.status_code == 200
            assert "Mcp-Session-Id" not in response.headers
    assert current.get() == "outside"
    if authenticated:
        assert seen[0] == seen[2] and seen[4] == seen[5]
        assert len(set(seen)) == 4
    else:
        assert len(set(seen)) == len(seen)


def test_actual_bridge_http_requests_use_a_process_local_application_context(monkeypatch):
    from tools import vrcforge_agent_mcp_stdio as module

    outgoing = []

    def urlopen(req, **kwargs):
        outgoing.append(req)
        return io.BytesIO(json.dumps({"result": {"tools": []}}).encode())

    monkeypatch.setattr(module.urllib.request, "urlopen", urlopen)
    bridge_options = {"base_url": "http://127.0.0.1:8757", "config_path": None,
                      "timeout_seconds": 1, "start_runtime": False}
    first = module.VRCForgeBridge(**bridge_options)
    second = module.VRCForgeBridge(**bridge_options)
    first._mcp_request("tools/list", {}, token="first-fixture")
    first._mcp_request("resources/list", {}, token="first-fixture")
    second._mcp_request("tools/list", {}, token="first-fixture")
    assert all(req.get_header("Mcp-session-id") is None for req in outgoing)
    bodies = [json.loads(req.data) for req in outgoing]
    scopes = [body["params"]["_meta"][CLIENT_CONTEXT_META_KEY] for body in bodies]
    assert [body["method"] for body in bodies] == ["tools/list", "resources/list", "tools/list"]
    assert scopes[0] == scopes[1] and scopes[2] != scopes[0]
    assert all(scope != "first-fixture" for scope in scopes)


@pytest.mark.parametrize("rpc_code", [-32000, -32601, None])
def test_bridge_does_not_rediscover_or_replay_a_failed_request(monkeypatch, rpc_code):
    from agent_mcp_2026 import _error
    from tools import vrcforge_agent_mcp_stdio as module

    bridge = module.VRCForgeBridge(
        base_url="http://127.0.0.1:8757", config_path=None, timeout_seconds=1, start_runtime=False,
    )
    calls = []

    def send(*args, **kwargs):
        payload = kwargs["payload"]
        calls.append((payload["method"], payload["params"]["_meta"][CLIENT_CONTEXT_META_KEY]))
        if payload["method"] == "tools/call":
            body = _error(None, rpc_code, "Tool request unavailable") if rpc_code is not None else {"error": "Unavailable"}
            raise module.ExternalHttpBridgeError(status_code=404, path="/mcp", body=json.dumps(body))
        return {"result": {"tools": []}}

    monkeypatch.setattr(bridge, "request_json", send)
    bridge._mcp_request("tools/list", {}, token="fixture")
    with pytest.raises(module.ExternalHttpBridgeError):
        bridge._mcp_request("tools/call", {"name": "write_fixture", "arguments": {}}, token="fixture")
    bridge._mcp_request("tools/list", {}, token="fixture")
    assert [method for method, _ in calls] == ["tools/list", "tools/call", "tools/list"]
    assert len({scope for _, scope in calls}) == 1
