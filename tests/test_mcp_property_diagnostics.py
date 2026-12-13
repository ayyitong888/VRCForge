"""Exercise the mounted HTTP path with synthetic next.5 failure shapes."""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_mcp_2026 import Mcp2026Router, PROTOCOL_VERSION, create_asgi_app
from backend.common.values import McpResult
from backend.tools.contracts import AgentGatewayError
from backend.transport.mcp import AgentMcpMount
from backend.transport.middleware import install_request_middleware
from backend.unity import editor


TOOL = "vrcforge_get_property"
PRIVATE = "private-fixture-secret"
PARAMS = {"gameObjectPath": "Avatar", "componentType": "Transform", "propertyPath": "m_LocalPosition"}


@pytest.mark.parametrize("case,status,reason", [
    ("header", 400, "Mcp-Method"),
    ("body", 400, "Invalid JSON"),
    ("protocol", 400, "-32602"),
    ("scope", 409, "external_mcp_project_scope_validation"),
    ("catalogue", 500, "tool_catalogue_lookup"),
    ("invalid_catalogue", 500, "tool_catalogue_lookup"),
    ("handler", 500, "protocol_router_internal"),
    ("property", 200, "component_property_read_failed"),
    ("batch", 200, "component_property_batch_incomplete"),
    ("success", 200, ""),
])
def test_mounted_mcp_records_failure_without_request_or_result_data(case, status, reason, monkeypatch):
    def catalogue(_params):
        if case == "catalogue":
            raise RuntimeError(PRIVATE)
        if case == "invalid_catalogue":
            return None
        return [{"name": TOOL, "effect": "read", "inputSchema": {"type": "object"}}]

    def read(_name, args):
        if case == "scope":
            raise AgentGatewayError(
                PRIVATE, 409, cause_code="multiple_projects_connected",
                failure_phase="external_mcp_project_scope_validation",
                tool_routing_started=False, mutation_started=False, committed=False,
            )
        if case == "handler":
            raise RuntimeError(PRIVATE)
        if case in {"property", "batch"}:
            return editor.read_component_property_sync(args)
        return {"ok": True, "propertyValue": PRIVATE}

    def core(_settings, _name, request, **_kwargs):
        route = {"action": "call_tool", "tool": "vrcforge_get_gameobject", "arguments": {"gameObjectPath": "Avatar"}}
        if case == "batch":
            assert len(request["queries"]) == 1
            failure = {"code": "property_read_failed", "why": "Getter failed.", "next": route}
            return McpResult(1, "", "", {"isError": True, "structuredContent": {
                "success": False, "code": "component_property_batch_incomplete",
                "error": "1 succeeded, 1 failed.", "why": failure["why"], "next": route,
                "data": {"ok": False, "successCount": 1, "failureCount": 1,
                         "results": [{"properties": [{"ok": True, "value": 7}, {"ok": False, "error": failure}]}]},
            }})
        assert request["propertyPath"] == "m_LocalPosition"
        return McpResult(1, "", "", {"isError": True, "structuredContent": {
            "success": False, "code": "component_property_read_failed",
            "error": "No field named m_LocalPosition on Transform.", "next": route,
            "data": {"failurePhase": "property_read", "next": route},
        }})

    monkeypatch.setattr(editor, "load_dashboard_settings", lambda _: None, raising=False)
    monkeypatch.setattr(editor, "invoke_unity_mcp", core)
    events = []
    app = FastAPI()
    install_request_middleware(
        app, auth=SimpleNamespace(request_transport_component=lambda _: "http"),
        record_interaction=lambda event, **_: events.append(event),
        authenticate_agent_request=lambda *a, **kw: None, startup_pending=lambda: False, startup_error=None,
    )
    mount = AgentMcpMount()
    mount.publish(create_asgi_app(Mcp2026Router(catalogue, read), route_path="/mcp"))
    app.mount("/", mount)
    name = PRIVATE if case == "protocol" else TOOL
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
               "Mcp-Protocol-Version": PROTOCOL_VERSION, "Mcp-Name": name, "Authorization": "Bearer " + PRIVATE}
    if case != "header":
        headers["Mcp-Method"] = "tools/call"
    body = {"jsonrpc": "2.0", "id": PRIVATE, "method": "tools/call", "params": {
        "_meta": {"io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
                  "io.modelcontextprotocol/clientCapabilities": {}},
        "name": name, "arguments": {**PARAMS, "projectPath": "C:/Users/" + PRIVATE},
    }}
    if case == "batch":
        from tests.test_component_property_batch import request
        monkeypatch.setattr("component_property_batch.validate_execution_target", lambda target, **_: target)
        body["params"]["arguments"] = request(count=1)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        response = client.post("/mcp?token=" + PRIVATE, headers=headers,
                               **({"content": b"{"} if case == "body" else {"json": body}))
    assert response.status_code == status
    if status >= 400:
        data = response.json()["error"]["data"]
        assert data["what"] and data["why"] and data["next"]
    elif case in {"property", "batch"}:
        result = response.json()["result"]
        assert result["isError"]
        receipt = result["structuredContent"]
        assert receipt["what"] == reason
        assert receipt["next"]["tool"] == "vrcforge_get_gameobject"
        if case == "property":
            assert "m_LocalPosition" in receipt["why"]
        else:
            assert receipt["why"] == "Getter failed."
            assert receipt["results"][0]["properties"][0]["value"] == 7
    else:
        assert not response.json()["result"]["isError"]
    [event] = events
    assert event["status"] == status
    if reason:
        assert reason in event["error"]
    else:
        assert event["error"] == ""
    assert PRIVATE not in str(event)


@pytest.mark.parametrize("arguments", [
    {}, {"gameObjectPath": "Avatar"}, {**PARAMS, "serializedPropertyPath": "m_LocalPosition"},
    {**PARAMS, "maxItems": "abc"}, {**PARAMS, "maxItems": 0},
    {"queries": [], "serializedPropertyPath": "m_LocalPosition"},
])
def test_invalid_property_input_has_an_actionable_producer_receipt(arguments):
    result = editor.read_component_property_sync(arguments)
    assert result["ok"] is False
    assert result["what"] and result["why"] == result["error"]
    assert result["next"]["action"] == "follow_instruction"
