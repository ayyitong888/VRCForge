"""Gateway argument rejection through both public routers and nested write facts."""
from copy import deepcopy

import pytest

from agent_mcp_standard import McpStandardRouter, LATEST_PROTOCOL_VERSION
from agent_mcp_2026 import Mcp2026Router, PROTOCOL_VERSION
from operation_context import ensure_operation_result


@pytest.fixture
def registered_rejection(monkeypatch, tmp_path):
    from backend.external.config import AgentGatewayConfig
    from backend.host import composition as server

    gateway = server.AGENT_GATEWAY
    config = AgentGatewayConfig(enabled=True)
    monkeypatch.setattr(gateway.external_config, "ensure_config", lambda: config)
    name = "vrcforge_manage_fx_animator"
    descriptor = gateway.external_catalog.shared_agent_tool_descriptor(name, write=True)
    assert descriptor["_meta"]["permission"].lower() == "write"
    assert gateway._write_handlers[name].requires_approved_execution_context
    monkeypatch.setattr(type(gateway.approval_transactions), "prepare_external_mcp_write",
                        lambda *_args: pytest.fail("Argument rejection reached preparation"))
    arguments = {"projectPath": str(tmp_path), "action": 5}
    return gateway, descriptor, name, arguments


@pytest.mark.parametrize("modern", [False, True])
def test_actual_registered_argument_rejection_has_consistent_no_write_envelope(registered_rejection, modern):
    gateway, descriptor, name, arguments = registered_rejection
    call = lambda n, a: gateway.external_tools.call_external_mcp_tool(n, a)
    params = {"name": name, "arguments": arguments}
    if modern:
        router = Mcp2026Router(lambda _params: [descriptor], call)
        params["_meta"] = {"io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
                           "io.modelcontextprotocol/clientCapabilities": {}}
        response, status = router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
        assert status == 200
    else:
        router = McpStandardRouter(lambda: [descriptor], call)
        initialized = router.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": LATEST_PROTOCOL_VERSION, "capabilities": {},
            "clientInfo": {"name": "identity-regression", "version": "1"}}})
        assert "result" in initialized
        response = router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
    assert "result" in response, response
    result = response["result"]["structuredContent"]
    details = result["errorDetails"]
    assert details["errorCode"] == "external_tool_arguments_invalid"
    assert any(issue["path"] == "action" and issue["code"] == "wrong_type" for issue in result["issues"])
    assert result["outcome"]["status"] == result["status"] == "not_executed"
    assert details["toolRoutingStarted"] is False
    assert details["committed"] is False
    assert details["persistenceState"] == "not_started"
    assert details["recovery"]["required"] is False
    assert result["mutationStarted"] is False
    assert result["mutationApplied"] is False


@pytest.mark.parametrize("outer", [{"mutationStarted": True}, {"mutationApplied": True}, {"toolRoutingStarted": True},
                                    {"commitState": "unknown"}, {"committed": True}])
def test_nested_rejection_does_not_override_conflicting_outer_write_facts(registered_rejection, outer):
    gateway, _, name, arguments = registered_rejection
    rejection = gateway.external_tools.call_external_mcp_tool(name, arguments)
    result = {"ok": False, "errorDetails": deepcopy(rejection["errorDetails"])}
    result.update(outer)
    actual = ensure_operation_result(result, write=True)
    assert actual["status"] == ("partial" if outer.get("mutationApplied") or outer.get("committed") or outer.get("mutationStarted") else "unknown")
    if "mutationStarted" in outer:
        assert actual["mutationStarted"] is True
    else:
        assert actual["mutationStarted"] is None


def test_missing_write_facts_stay_unknown():
    actual = ensure_operation_result({"ok": False, "status": "failed"}, write=True)
    assert actual["mutationStarted"] is None
    assert actual["status"] == "unknown"
