"""The same failures must reach the model, MCP text and structured receipts."""
import json
import sys

import pytest

import warnings

from agent_task_loop import _bounded_outcome
from agent_tool_result_contract import normalize_agent_tool_result
from external_tool_result_contract import (
    DELETED_STATUS_FIELDS,
    WRITE_STATUS_SET,
    build_external_tool_error,
)
from operation_context import public_tool_receipt
from backend.context.observations import _planner_operation_facts
from tool_failure_guidance import IncompleteToolReceiptWarning, validate_failure_guidance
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
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", IncompleteToolReceiptWarning)
        degraded = validate_failure_guidance(fields, error=reason, surface="internal")
    assert any(issubclass(item.category, IncompleteToolReceiptWarning) for item in caught)
    assert "status" not in degraded
    assert_guidance(degraded)

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    for surface in ("internal", "stdio", "http"):
        with warnings.catch_warnings(record=True) as frozen_caught:
            warnings.simplefilter("always", IncompleteToolReceiptWarning)
            result = validate_failure_guidance(fields, error=reason, surface=surface)
        assert any(issubclass(item.category, IncompleteToolReceiptWarning) for item in frozen_caught)
        assert "status" not in result
        route = assert_guidance(result)
        if missing in {"next", "all"}:
            if surface == "http":
                assert route["method"] == "tools/list" and route["query"] == reason
            else:
                assert route["tool"] == ("load_internal_tool_block" if surface == "internal" else "vrcforge_list_tool_blocks")
                assert route["arguments"]["query"] == reason


@pytest.mark.parametrize("invalid", [None, "", {}, {"action": "call_tool", "tool": "inspect"},
                                      {"action": "follow_instruction", "instruction": "  "}])
def test_internal_and_external_egress_degrade_without_raising_on_uncallable_next(invalid):
    raw = {"ok": False, "error": "Readback failed", "what": "Readback failed", "why": "Detached", "next": invalid}
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", IncompleteToolReceiptWarning)
        internal = normalize_agent_tool_result(raw, fallback_summary="Readback", write=False)
        external = build_external_tool_error(raw_result=raw)
    assert len([item for item in caught if issubclass(item.category, IncompleteToolReceiptWarning)]) >= 2
    assert internal["status"] == "failed"
    assert external["status"] == "failed"
    assert_guidance(internal)
    assert_guidance(external)


def test_raw_rejections_are_adapted_and_incomplete_stamped_receipts_warn_and_degrade():
    from agent_tool_result_contract import TOOL_RESULT_SCHEMA
    from external_tool_result_contract import EXTERNAL_TOOL_ERROR_SCHEMA
    raw = {"ok": False, "status": "failed", "error": "Readback unavailable."}
    internal = normalize_agent_tool_result({"ok": True, "result": raw}, fallback_summary="Readback", write=False)
    external = build_external_tool_error(raw_result=raw)
    for receipt in (internal, external):
        assert_guidance(receipt)
        assert receipt["why"] == raw["error"]
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", IncompleteToolReceiptWarning)
        degraded_internal = normalize_agent_tool_result({**raw, "schema": TOOL_RESULT_SCHEMA}, fallback_summary="Readback", write=False)
        degraded_external = build_external_tool_error(raw_result={**raw, "schema": EXTERNAL_TOOL_ERROR_SCHEMA})
    assert len([item for item in caught if issubclass(item.category, IncompleteToolReceiptWarning)]) >= 2
    assert degraded_internal["status"] == "failed"
    assert degraded_external["status"] == "failed"
    assert_guidance(degraded_internal)
    assert_guidance(degraded_external)


def test_later_handler_no_write_facts_supersede_wrapped_unknown_commit_guidance():
    exc = RuntimeError("Precondition was not satisfied.")
    exc.external_error = build_external_tool_error(error=str(exc), error_code="rejected", operation_kind="write")
    result = build_external_tool_error(operation_kind="write", exception=exc, raw_result={
        "ok": False, "mutationStarted": False, "committed": False, "commitState": "not_started", "error": str(exc),
    })
    assert result["why"] == str(exc) and result["status"] == "not_executed"
    assert not (set(result) & DELETED_STATUS_FIELDS)
    assert "precondition" in assert_guidance(result)["instruction"]


@pytest.mark.parametrize("raw,write", [
    ({"isError": True, "content": [{"type": "text", "text": "Remote read failed"}]}, False),
    ({"status": "expired", "jobId": "job-1"}, False),
    ({"ok": True, "readbackState": "failed"}, True),
    ({"ok": True, "persistenceState": "failed"}, True),
    ({"toolExecutionStatus": "failed", "errorCode": "missing_reference"}, False),
    ({"ok": False, "status": "blocked", "error": "Approval needed"}, True),
    ({"ok": True, "readbackVerified": False}, False),
    ({"status": "running", "mutationStarted": True, "commitState": "unknown"}, True),
    ({"status": "interrupted", "jobId": "job-2", "safeToRetry": False}, True),
    ({"status": "cancelled", "jobId": "job-3"}, False),
    ({"status": "partial", "commitState": "partial"}, True),
    ({"status": "rolled_back", "commitState": "rolled_back"}, True),
])
def test_failed_observations_reach_model_and_task_history(raw, write):
    internal = normalize_agent_tool_result(raw, fallback_summary="Fixture", write=write)
    for view in (internal, _bounded_outcome(internal), _planner_operation_facts(internal),
                 public_tool_receipt(raw, write=write, tool="fixture")):
        assert_guidance(view)
        assert not (set(view) & DELETED_STATUS_FIELDS)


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
def test_failed_read_without_cause_does_not_search_its_own_status(surface):
    receipt = normalize_agent_tool_result({"ok": False}, write=False, tool_name="inspect_item", surface=surface)
    assert receipt["status"] == "failed"
    assert "inspect_item" in receipt["what"]
    assert receipt["why"] == "The tool did not report a cause."
    assert receipt["next"]["action"] == "follow_instruction"
    assert "query" not in receipt["next"]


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
        assert receipt["why"] == raw["error"]
        assert receipt["next"] == {"action": "call_tool", **raw["nextAction"]}


def test_every_registered_write_tool_exit_path_maps_to_valid_status_without_warning():
    from backend.host import composition

    handlers = dict(composition.AGENT_GATEWAY.approval_transactions._ports.state.write_handlers)
    assert handlers, "Expected registered write handlers in AGENT_GATEWAY"

    exit_samples = (
        ("done", {"ok": True, "committed": True, "readbackVerified": True, "changed": True}),
        ("done", {"ok": True, "committed": False, "mutationStarted": False, "changed": False, "readback": {"value": False}}),
        ("pending", {"ok": True, "committed": False, "mutationStarted": False, "changed": False}),
        ("done", {"ok": True, "persistent": False}),
        ("partial", {"ok": True, "partial": True, "committed": False, "error": "Partial batch write"}),
        ("partial", {"ok": True, "readbackVerified": False}),
        ("pending", {"ok": True, "committed": True, "readbackState": "pending", "jobId": "job-1"}),
        ("pending", {"ok": True, "assetPath": "Assets/Avatar.prefab"}),
        ("unknown", {"ok": True, "committed": None, "error": "Timeout after dispatch"}),
        ("not_executed", {"ok": False, "error": "Missing target"}),
        ("not_executed", {"ok": False, "mutationStarted": False, "committed": False, "commitState": "not_started", "reason": "precheck_skipped", "error": "Precheck rejected"}),
        ("denied", {"ok": False, "mutationStarted": False, "committed": False, "errorCode": "permission_denied", "reason": "scope_denied", "error": "Permission denied"}),
        ("awaiting_approval", {"ok": True, "status": "pending", "approval": {"id": "app-1"}, "reason": "user_confirmation_required"}),
        ("rolled_back", {"ok": False, "commitState": "rolled_back", "restored": True, "committed": False, "checkpointRecoveryRequired": False, "error": "Validation failed and rolled back"}),
        ("rollback_failed", {"ok": False, "status": "rollback_failed", "affectedFiles": ["Assets/A.mat"], "error": "Rollback incomplete"}),
    )

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("error", IncompleteToolReceiptWarning)
        for tool_name, handler in handlers.items():
            for expected_status, sample in exit_samples:
                receipt = public_tool_receipt(sample, write=True, tool=tool_name)
                assert receipt["status"] == expected_status, (tool_name, expected_status, receipt)
                assert receipt["status"] in WRITE_STATUS_SET
                assert not (set(receipt) & DELETED_STATUS_FIELDS), (tool_name, set(receipt) & DELETED_STATUS_FIELDS)
                wrapped = composition.AGENT_GATEWAY._external_mcp_write_result(tool_name, receipt)
                assert wrapped["status"] == expected_status, (tool_name, expected_status, wrapped)
                assert wrapped["status"] in WRITE_STATUS_SET
                assert not (set(wrapped) & DELETED_STATUS_FIELDS), (tool_name, set(wrapped) & DELETED_STATUS_FIELDS)
                assert not (set(wrapped["outcome"]) & DELETED_STATUS_FIELDS)
                if expected_status == "rollback_failed":
                    keys = list(wrapped.keys())
                    assert keys[0] == "status"
                    assert "affectedFiles" in wrapped and keys[1] == "affectedFiles"
    assert not caught

@pytest.mark.parametrize("batched", [False, True])
def test_gateway_search_guidance_follows_each_client_without_rewriting_original_data(batched):
    from copy import deepcopy

    raw = {"ok": False, "status": "partial", "error": "Sampling interrupted.", "jobId": "a" * 32,
           "mutationStarted": True, "committed": False, "commitState": "partial"}
    outcome = normalize_agent_tool_result(raw, write=False, tool_name="read_frames")
    failure = build_external_tool_error(error=raw["error"], operation_kind="read", tool="read_frames",
                                        raw_result=raw, tool_routing_started=True, surface="internal")
    row = {"tool": "read_frames", "status": outcome["status"], "outcome": outcome,
           "gatewayContext": {"requestId": "sample"}, "next": outcome["next"], "errorDetails": failure,
           "result": {**raw, "next": outcome["next"]}}
    original = ({"tool": "vrcforge_call_batch", "gatewayContext": {"requestId": "batch"}, "batch": {"count": 1},
                 "outcome": {"schema": outcome["schema"], "status": "partial"}, "observations": [row]}
                if batched else row)
    before = deepcopy(original)
    wrapped = original
    for surface in ("http", "stdio"):
        wrapped = public_tool_receipt(wrapped, write=batched, tool=original["tool"], surface=surface)
        item = wrapped["observations"][0] if batched else wrapped
        assert item["status"] == row["status"] and item["result"] == row["result"]
        for view in (item, item["outcome"], item["errorDetails"]):
            route = view["next"]
            if surface == "http":
                assert route["method"] == "tools/list" and route["query"] == raw["error"]
            else:
                assert route["tool"] == "vrcforge_list_tool_blocks" and route["arguments"] == {"query": raw["error"]}
    assert original == before
