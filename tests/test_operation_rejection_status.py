"""Regression for explicit pre-routing failures observed through public MCP."""
import pytest

from agent_mcp_2026 import Mcp2026Router, PROTOCOL_VERSION
from external_tool_result_contract import DELETED_STATUS_FIELDS
from operation_context import ensure_operation_result
from tools.vrcforge_agent_mcp_stdio import external_rejection


def rejection(status="tool_leaf_required"):
    return external_rejection(
        status=status,
        error="The selected tool or block is not allowed.",
        error_code=("external_tool_leaf_required" if status == "tool_leaf_required"
                    else "prompt_skill_provenance_mismatch"),
        failure_layer="external_tool_discovery",
        failure_phase="before_route",
        operation_kind="discovery",
    )


@pytest.mark.parametrize("status", ["tool_leaf_required", "gateway_http_rejection"])
def test_explicit_unrouted_rejection_has_failed_operation_status(status):
    router = Mcp2026Router(
        lambda _params: [{"name": "inspect", "inputSchema": {"type": "object"}}],
        lambda _name, _arguments: rejection(status),
    )
    response, http_status = router.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "inspect", "arguments": {}, "_meta": {
                "io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
                "io.modelcontextprotocol/clientCapabilities": {},
            },
        },
    })
    assert http_status == 200
    assert response["result"]["isError"] is True
    result = response["result"]["structuredContent"]
    assert result["status"] == "not_executed"
    assert result["outcome"]["status"] == "not_executed"
    assert result["mutationStarted"] is False
    assert not (set(result) & DELETED_STATUS_FIELDS)


def test_routed_failure_with_uncertain_commit_stays_unknown():
    result = rejection("gateway_http_rejection")
    for target in (result, result["errorDetails"]):
        target.update(toolRoutingStarted=True, mutationStarted=None,
                      committed=None, commitState="unknown")
    actual = ensure_operation_result(result, write=True)
    assert actual["status"] == "unknown"
    assert actual["mutationStarted"] is None
    assert not (set(actual) & DELETED_STATUS_FIELDS)


def test_incomplete_failure_evidence_does_not_invent_known_status():
    before_route = ensure_operation_result({"ok": False, "status": "gateway_http_rejection"}, write=True)
    assert before_route["status"] == "not_executed" and before_route["mutationStarted"] is False
    actual = ensure_operation_result({"ok": False, "error": "Transport ended after submission",
                                      "toolRoutingStarted": True, "executionInterrupted": True}, write=True)
    assert actual["status"] == "unknown" and actual["mutationStarted"] is None
    assert not (set(actual) & DELETED_STATUS_FIELDS)


def test_outer_routed_write_is_not_overridden_by_nested_rejection():
    result = rejection()
    result.update(toolRoutingStarted=True, mutationStarted=True,
                  committed=None, commitState="unknown")
    actual = ensure_operation_result(result, write=True)
    assert actual["status"] == "partial"
    assert actual["mutationStarted"] is True
    assert not (set(actual) & DELETED_STATUS_FIELDS)
