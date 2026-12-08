from __future__ import annotations

import pytest

from backend.tools.contracts import AgentGatewayError
from agent_mcp_2026 import Mcp2026Router, PROTOCOL_VERSION
from agent_mcp_standard import McpStandardRouter


def _request(name: str) -> dict:
    return {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
                "io.modelcontextprotocol/clientCapabilities": {},
                "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
            },
            "name": name, "arguments": {},
        },
    }


def test_catalogue_failure_is_before_routing_and_mutation():
    called = []
    router = Mcp2026Router(
        lambda _params: [{"name": "fixture"}],
        lambda name, _arguments: called.append(name),
        tool_call_catalogue=lambda _params: (_ for _ in ()).throw(ConnectionError("backend unavailable")),
    )
    response, status = router.handle(_request("fixture"))
    data = response["error"]["data"]
    assert status == 500
    assert response["error"]["code"] == -32603
    assert data["failurePhase"] == "tool_catalogue_lookup"
    assert data["toolRoutingStarted"] is False
    assert data["mutationStarted"] is False
    assert data["committed"] is False
    assert data["mutationStarted"] is False and data["committed"] is False
    assert called == []


def test_handler_failure_remains_unknown_after_dispatch():
    router = Mcp2026Router(
        lambda _params: [{"name": "fixture"}],
        lambda _name, _arguments: (_ for _ in ()).throw(RuntimeError("handler failed")),
        tool_call_catalogue=lambda _params: [{"name": "fixture"}],
    )
    response, _status = router.handle(_request("fixture"))
    data = response["error"]["data"]
    assert data["failurePhase"] == "protocol_router_internal"
    assert data["toolRoutingStarted"] is None
    assert data["mutationStarted"] is None
    assert data["committed"] is None


@pytest.fixture(params=["mcp-1x", "vrcforge-2026"])
def call_router(request):
    def invoke(catalogue, action, *, method="tools/call", **callbacks):
        message = _request("fixture")
        message["method"] = method
        if request.param == "vrcforge-2026":
            router = Mcp2026Router(lambda _params: catalogue(), action, **callbacks)
            return router.handle(message)[0]
        router = McpStandardRouter(catalogue, action, **callbacks)
        router.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": "fixture", "version": "1"},
        }})
        return router.handle(message)
    return invoke


def test_tools_list_failure_reports_exact_cause_and_no_dispatch(call_router):
    def unavailable():
        raise AgentGatewayError(
            "Backend authentication rejected the catalogue lookup.", status_code=401,
            cause_code="backend_authentication_failed", failure_phase="catalogue_authentication",
            details={"httpStatus": 401},
        )

    response = call_router(unavailable, lambda *_args: pytest.fail("unexpected dispatch"), method="tools/list")
    data = response["error"]["data"]
    assert data["errorCode"] == "backend_authentication_failed"
    assert data["error"] == "Backend authentication rejected the catalogue lookup."
    assert data["details"]["httpStatus"] == 401
    assert data["toolRoutingStarted"] is False and data["mutationStarted"] is False and data["committed"] is False


def test_read_handler_exception_cannot_claim_uncertain_mutation(call_router):
    def fail(_name, _arguments):
        raise OSError("read callback failed")

    response = call_router(lambda: [{"name": "fixture", "effect": "read"}], fail)
    data = response["error"]["data"]
    assert data["error"] == "read callback failed"
    assert data["mutationStarted"] is False and data["committed"] is False


def test_handler_exception_preserves_reported_mutation_facts(call_router):
    def fail(_name, _arguments):
        raise AgentGatewayError(
            "Target session mismatch after a committed edit.", status_code=500,
            cause_code="execution_target_session_mismatch", failure_phase="after_commit",
            operation_kind="write", tool_routing_started=True, mutation_started=True,
            committed=True, commit_state="complete",
        )

    response = call_router(lambda: [{"name": "fixture", "write": True}], fail)
    error = response["error"]
    assert error["code"] == -32603
    data = error["data"]
    assert data["failurePhase"] == "after_commit"
    assert data["errorCode"] == "execution_target_session_mismatch"
    assert data["toolRoutingStarted"] is True and data["mutationStarted"] is True and data["committed"] is True


def test_response_encoding_error_preserves_reported_commit(call_router):
    result = {
        "status": "done", "ok": True, "toolRoutingStarted": True, "mutationStarted": True,
        "committed": True, "mutationApplied": True, "operationId": "fixture-commit",
        "result": {"invalidField": object()},
    }
    response = call_router(lambda: [{"name": "fixture", "write": True}], lambda *_args: result)
    error = response["error"]
    assert error["code"] == -32603
    data = error["data"]
    assert data["failurePhase"] == "tool_result_encoding"
    assert "JSON serializable" in data["error"]
    assert data["toolRoutingStarted"] is True and data["mutationStarted"] is True and data["committed"] is True
    assert data["details"]["operationId"] == "fixture-commit"
    assert data["details"]["reportedToolStatus"] == "done"


@pytest.mark.parametrize("failed_sample", ["before", "after"])
def test_revision_failure_cannot_hide_tool_receipt(call_router, failed_sample):
    dispatched = []

    def resource_revision():
        if bool(dispatched) == (failed_sample == "after"):
            raise OSError("resource revision lookup failed")
        return len(dispatched)

    def execute(name, _arguments):
        dispatched.append(name)
        return {"ok": True, "status": "done", "committed": True, "mutationStarted": True,
                "mutationApplied": True, "readback": {"object": "fixture"}}

    response = call_router(lambda: [{"name": "fixture", "write": True}], execute,
                           resource_list_revision=resource_revision)
    receipt = response["result"]["structuredContent"]
    assert dispatched == ["fixture"]
    assert receipt["status"] == "done" and receipt["committed"] is True
    assert response["result"]["_meta"]["io.vrcforge/listRevisionErrors"] == [
        {"list": "resources", "sample": failed_sample, "error": "resource revision lookup failed"}
    ]
