"""The same failures must reach the model, MCP text and structured receipts."""
import json
import sys

import pytest

from agent_task_loop import _bounded_outcome
from agent_tool_result_contract import normalize_agent_tool_result
from external_tool_result_contract import build_external_tool_error
from runtime_planner_service import _planner_operation_facts
from tool_failure_guidance import validate_failure_guidance
from test_external_mcp_tool_selection import NAMES, stdio_requester


def assert_guidance(receipt):
    assert isinstance(receipt["what"], str) and receipt["what"].strip()
    assert isinstance(receipt["why"], str) and receipt["why"].strip()
    route = receipt["next"]
    if route["action"] == "call_tool":
        assert route["tool"].strip() and isinstance(route["arguments"], dict)
    else:
        assert route["action"] == "follow_instruction" and route["instruction"].strip()
    return route


@pytest.mark.parametrize("missing", ["what", "why", "next", "all"])
def test_source_and_packaged_enforcement(monkeypatch, missing):
    reason = "XYZ import readback failed"
    fields = {"what": "Readback failed.", "why": reason, "next": {"action": "call_tool", "tool": "inspect", "arguments": {}}}
    fields = {} if missing == "all" else {k: v for k, v in fields.items() if k != missing}
    with pytest.raises(ValueError, match="Incomplete tool failure guidance"):
        validate_failure_guidance(fields, error=reason, surface="internal")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    for surface in ("internal", "stdio", "http"):
        result = validate_failure_guidance(fields, error=reason, surface=surface)
        route = assert_guidance(result)
        if missing in {"next", "all"}:
            if surface == "http":
                assert route["method"] == "tools/list" and route["query"] == reason
            else:
                assert route["tool"] == ("load_internal_tool_block" if surface == "internal" else "vrcforge_list_tool_blocks")
                assert route["arguments"]["query"] == reason


@pytest.mark.parametrize("invalid", [None, "", {}, {"action": "call_tool", "tool": "inspect"},
                                      {"action": "follow_instruction", "instruction": "  "}])
def test_internal_and_external_egress_reject_an_empty_or_uncallable_next(invalid):
    raw = {"ok": False, "error": "Readback failed", "what": "Readback failed", "why": "Detached", "next": invalid}
    with pytest.raises(ValueError, match="next"):
        normalize_agent_tool_result(raw, fallback_summary="Readback", write=False)
    with pytest.raises(ValueError, match="next"):
        build_external_tool_error(raw_result=raw)


def test_raw_rejections_are_adapted_and_missing_public_contracts_fail():
    from agent_tool_result_contract import TOOL_RESULT_SCHEMA
    from external_tool_result_contract import EXTERNAL_TOOL_ERROR_SCHEMA
    raw = {"ok": False, "status": "failed", "error": "Readback unavailable."}
    internal = normalize_agent_tool_result({"ok": True, "result": raw}, fallback_summary="Readback", write=False)
    external = build_external_tool_error(raw_result=raw)
    for receipt in (internal, external):
        assert_guidance(receipt)
        assert receipt["why"] == raw["error"]
    with pytest.raises(ValueError, match="what, why, next"):
        normalize_agent_tool_result({**raw, "schema": TOOL_RESULT_SCHEMA}, fallback_summary="Readback", write=False)
    with pytest.raises(ValueError, match="what, why, next"):
        build_external_tool_error(raw_result={**raw, "schema": EXTERNAL_TOOL_ERROR_SCHEMA})


def test_later_handler_no_write_facts_supersede_wrapped_unknown_commit_guidance():
    exc = RuntimeError("Precondition was not satisfied.")
    exc.external_error = build_external_tool_error(error=str(exc), error_code="rejected", operation_kind="write")
    result = build_external_tool_error(operation_kind="write", exception=exc, raw_result={
        "ok": False, "mutationStarted": False, "committed": False, "commitState": "not_started", "error": str(exc),
    })
    assert result["why"] == str(exc) and result["commitState"] == "not_started"
    assert "precondition" in assert_guidance(result)["instruction"]


@pytest.mark.parametrize("raw,write", [
    ({"isError": True, "content": [{"type": "text", "text": "Remote read failed"}]}, False),
    ({"status": "expired", "jobId": "job-1"}, False),
    ({"ok": True, "readbackState": "failed"}, True),
    ({"ok": True, "persistenceState": "failed"}, True),
    ({"toolExecutionStatus": "failed", "errorCode": "missing_reference"}, False),
    ({"ok": True, "consoleVerification": {"status": "failed", "code": "compile_error"}}, False),
    ({"ok": False, "status": "blocked", "error": "Approval needed"}, True),
    ({"ok": True, "readbackVerified": False}, False),
    ({"status": "running", "mutationStarted": True, "commitState": "unknown"}, True),
    ({"status": "interrupted", "jobId": "job-2", "safeToRetry": False}, True),
    ({"status": "cancelled", "jobId": "job-3"}, False),
    ({"status": "partial", "commitState": "partial"}, True),
    ({"status": "rolled_back", "commitState": "rolled_back"}, True),
])
def test_failed_observations_reach_model_and_task_history(raw, write):
    from operation_context import public_tool_receipt
    internal = normalize_agent_tool_result(raw, fallback_summary="Fixture", write=write)
    for view in (internal, _bounded_outcome(internal), _planner_operation_facts(internal),
                 public_tool_receipt(raw, write=write, tool="fixture")):
        assert_guidance(view)


@pytest.mark.parametrize("transport", ["standard", "2026"])
def test_stdio_errors_deliver_an_executable_next(transport, monkeypatch):
    request, bridge = stdio_requester(monkeypatch, transport, "execution", [])
    for name, args in [
        ("vrcforge_list_tool_blocks", {"query": ""}),
        ("vrcforge_invoke_loaded_read_tool", {"activationHandle": "expired", "toolName": NAMES[0], "arguments": {}}),
    ]:
        result = request("tools/call", name=name, arguments=args)["result"]
        assert result["isError"] is True
        receipt = result["structuredContent"]
        route = assert_guidance(receipt)
        assert route == assert_guidance(receipt["outcome"]) == assert_guidance(json.loads(result["content"][0]["text"]))
        assert request("tools/call", name=route["tool"], arguments=route["arguments"])["result"]["isError"] is False
    assert bridge.calls == []


@pytest.mark.parametrize("surface", ["internal", "stdio", "http"])
def test_generic_failed_read_returns_an_invocable_catalogue_search(surface):
    from tool_failure_guidance import search_error

    raw = {"ok": False, "status": "failed", "error": "Unity scene reference could not be resolved."}
    for receipt in (
        normalize_agent_tool_result(raw, fallback_summary="Read scene.", write=False, surface=surface),
        build_external_tool_error(raw_result=raw, tool="read_scene", operation_kind="read",
                                  tool_routing_started=True, mutation_started=False, committed=False, surface=surface),
    ):
        assert receipt["why"] == raw["error"]
        assert receipt["next"] == search_error(raw["error"], surface)


def test_specific_failed_read_route_wins_over_catalogue_fallback():
    raw = {"ok": False, "error": "Unity scene reference could not be resolved.",
           "nextAction": {"tool": "read_scene", "arguments": {"path": "Assets/Scene.unity"}}}
    for receipt in (
        normalize_agent_tool_result(raw, fallback_summary="Read scene.", write=False),
        build_external_tool_error(raw_result=raw, tool="read_scene", operation_kind="read",
                                  tool_routing_started=True),
    ):
        assert receipt["next"] == {"action": "call_tool", **raw["nextAction"]}
