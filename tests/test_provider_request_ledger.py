import json
from types import SimpleNamespace

import pytest

from provider_request_metrics import (
    RequestMetrics,
    classify_request_phases,
)
from provider_request_ledger import ProviderRequestLedger, ledger_scope
from responses_native_protocol import stream_response


def test_worker_setup_is_measured_once_and_excludes_sdk_latency(tmp_path, monkeypatch):
    ledger = ProviderRequestLedger(tmp_path / "requests.jsonl")
    clock = [1.0]
    monkeypatch.setattr("time.perf_counter", lambda: clock[0])
    with ledger_scope(ledger):
        clock[0] += 0.125
        first = RequestMetrics(lambda _: None, {})
        clock[0] += 5.0
        first.finish(None, success=True)
        second = RequestMetrics(lambda _: None, {})
        second.finish(None, success=True)
    rows = ledger.read_rows()
    assert rows[0]["preRequestMs"] == {"worker.setup": 125.0}
    assert "preRequestMs" not in rows[1]


def test_session_cache_stats_survive_reopen_and_keep_real_misses(tmp_path):
    ledger = ProviderRequestLedger(tmp_path / "requests.jsonl")
    identity = dict(sessionId="chat", turnId="resume", provider="fixture", model="model")

    def record(ordinal, tokens, cached, **changes):
        row = {**identity, "requestPhase": "terminal", "runtimePhase": "native",
               "eventId": str(ordinal), "rowId": str(ordinal), "requestOrdinal": ordinal,
               "usage": {"input_tokens": tokens, "cached_tokens": cached}, **changes}
        assert ledger.append(row)
        assert not ledger.append(row)

    record(1, 100, 0, turnId="old")
    record(2, 500, 400, turnId="old")
    record(3, 200, 10, runtimePhase="compaction")
    record(4, 100, 0)
    record(5, 200, 0)
    record(6, 500, 500, sessionId="elsewhere")
    ledger = ProviderRequestLedger(ledger.path)
    record(7, 300, 200)
    record(8, 300, None)
    stats = ledger.cache_stats(identity)
    assert stats["steady"] == stats["recent"] == dict(
        requestCount=4, coveredRequestCount=3, inputTokens=1000, cacheReadTokens=600)
    assert [row["ordinal"] for row in stats["requests"]] == [4, 5, 7, 8]
    assert stats["requests"][-1]["cacheReadTokens"] is None
    for number in range(9, 19):
        record(number, 300, 150)
    assert ledger.cache_stats(identity)["recent"] == dict(
        requestCount=10, coveredRequestCount=10, inputTokens=3000, cacheReadTokens=1500)
    record(19, 100, 50, model="other")
    assert ledger.cache_stats({**identity, "model": "other"})["steady"]["requestCount"] == 0


def _response_client(response, calls=None):
    calls = calls if calls is not None else []

    def create(**payload):
        calls.append(payload)
        return iter([{"type": "response.completed", "response": response}])

    return SimpleNamespace(
        responses=SimpleNamespace(create=create),
        close=lambda: None,
    )


def test_cache_usage_weights_token_pairs_and_separates_request_roles(tmp_path):
    ledger = ProviderRequestLedger(tmp_path / "provider-requests.jsonl")

    def record(session, phase, input_tokens, cached_tokens):
        usage = {"input_tokens": input_tokens, "input_tokens_details": {"cached_tokens": cached_tokens},
                 "output_tokens": 900, "reasoning_tokens": 1000, "total_tokens": 4000}
        with ledger_scope(ledger, {"sessionId": session, "runtimePhase": phase}):
            metrics = RequestMetrics(lambda _event: None, {"model": "fixture", "input": []})
            metrics.finish(usage, success=True)

    record("parent", "native", 20, 0)
    record("parent", "native", 100, 10)
    record("child-a", "native", 50, 0)
    record("parent", "native", 300, 240)
    record("child-a", "native", 120, 60)
    record("parent", "compaction", 40, 0)
    record("parent", "native", 80, 20)
    record("child-b", "planner", 150, 20)
    record("unrelated", "native", 1000, 1000)

    report = ledger.read_cache_usage(parent_session_id="parent", child_session_ids={"child-a", "child-b"})
    assert report["parentSteady"] == {
        "requestCount": 2, "coveredRequestCount": 2,
        "inputTokens": 400, "cacheReadTokens": 250, "hitRate": 250 / 400,
    }
    assert report["childColdStart"]["hitRate"] == 20 / 200
    assert report["childWithinRun"]["hitRate"] == 60 / 120
    assert report["parentWindowStart"]["hitRate"] == 20 / 100
    assert report["compaction"]["hitRate"] == 0
    assert report["all"]["hitRate"] == 350 / 860

    record("parent", "native", 30, None)
    partial = ledger.read_cache_usage(parent_session_id="parent", child_session_ids={"child-a", "child-b"})
    assert partial["parentSteady"]["requestCount"] == 3
    assert partial["parentSteady"]["coveredRequestCount"] == 2
    assert partial["parentSteady"]["hitRate"] is None
    assert partial["all"]["hitRate"] is None


def test_cache_usage_reads_compaction_boundaries_in_legacy_rows(tmp_path):
    ledger = ProviderRequestLedger(tmp_path / "provider-requests.jsonl")
    native = {"model": "fixture", "input": []}
    compact = {"model": "fixture", "input": [{"role": "user", "content": (
        "Create a continuity-preserving context summary from the REDACTED entries below."
        "\nREDACTED_ENTRIES=[]"
    )}]}
    for payload, context in ((native, {"nativeComposition": {"requestOverhead": {"bytes": 1}}}),
                             (compact, {"phase": "恢复"}),
                             (native, {"nativeComposition": {"requestOverhead": {"bytes": 1}}})):
        with ledger_scope(ledger, {"sessionId": "parent", **context}):
            metrics = RequestMetrics(lambda _event: None, payload)
            metrics.finish({"input_tokens": 100, "input_tokens_details": {"cached_tokens": 0}}, success=True)

    report = ledger.read_cache_usage(parent_session_id="parent")
    assert report["compaction"]["requestCount"] == 1
    assert report["parentWindowStart"]["requestCount"] == 2
    assert report["parentSteady"]["requestCount"] == 0


def test_single_physical_request_persists_authoritative_id_and_task_binding(tmp_path):
    path = tmp_path / "audit" / "provider-requests.jsonl"
    ledger = ProviderRequestLedger(path)
    callbacks = []
    response = {
        "id": "resp_123",
        "status": "completed",
        "output": [{"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "unity_preview_manage_fx_animator"}],
        "usage": {
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "output_tokens_details": {"reasoning_tokens": 0},
            "input_tokens_details": {"cached_tokens": 0},
        },
    }
    with ledger_scope(ledger, {
        "sessionId": "session-1", "turnId": "turn-1", "clientTurnId": "task-1",
        "requestOrdinal": 1, "phase": "预览",
        "approvalTaskContext": {
            "firstApprovalRequestOrdinal": 1,
            "firstApprovalRequestIds": ["local-before-http", "resp_123"],
        },
    }, 1):
        stream_response(
            _response_client(response),
            {"model": "fixture", "input": [], "tools": []},
            None, None, callbacks.append,
            error_factory=lambda message, _response: RuntimeError(message),
            request_observer=callbacks.append,
        )
    rows = ledger.read_rows()
    assert len(rows) == 1
    row = rows[0]
    assert row["requestId"] == "resp_123"
    assert row["localDispatchId"] != row["requestId"]
    assert row["sessionId"] == "session-1"
    assert row["turnId"] == "turn-1"
    assert row["clientTurnId"] == "task-1"
    assert row["requestOrdinal"] == 1
    assert row["firstApprovalRequestOrdinal"] == 1
    assert row["firstApprovalRequestIds"] == ["local-before-http", "resp_123"]
    assert row["primaryPhase"] == "预览"
    assert row["toolCalls"] == [{"id": "call_1", "name": "unity_preview_manage_fx_animator"}]
    assert row["tokenUsage"] == {
        "inputTokens": 0, "outputTokens": 0, "totalTokens": 0,
        "reasoningTokens": 0, "cacheReadTokens": 0, "cacheWriteTokens": None,
    }
    assert len([item for item in callbacks if item["requestPhase"] == "terminal"]) == 1


def test_multitool_phase_array_uses_name_conventions_without_prompt_guessing():
    phases, primary = classify_request_phases(
        [
            {"id": "1", "name": "load_internal_tool_block"},
            {"id": "2", "name": "vrcforge_manage_fx_animator"},
            {"id": "3", "name": "vrcforge_restore_checkpoint"},
        ],
        {"sessionId": "s", "turnId": "t", "clientTurnId": "task"},
    )
    assert phases == ["找工具", "审批", "恢复"]
    assert primary == "找工具"


def test_phase_classifier_uses_the_fixed_name_table_despite_conflicting_metadata():
    phases, primary = classify_request_phases([
        {"id": "write", "name": "vrcforge_manage_fx_animator", "permission": "Write"},
        {"id": "scan", "name": "vrcforge_scan_fx_animator", "effect": "read"},
        {"id": "restore", "name": "vrcforge_restore_checkpoint", "actionKind": "restore"},
    ])
    assert phases == ["审批", "预览", "恢复"]
    assert primary == "审批"

    phases, primary = classify_request_phases([
        {"id": "preview-restore", "name": "vrcforge_preview_interrupted_apply_recovery", "action": "preview"},
    ])
    assert phases == ["预览"]
    assert primary == "预览"


def test_runtime_action_extracts_only_tool_name_and_phase_from_arguments(tmp_path):
    ledger = ProviderRequestLedger(tmp_path / "provider.jsonl")
    callbacks = []
    response = {
        "id": "resp_action",
        "status": "completed",
        "output": [{
            "type": "function_call", "id": "fc", "call_id": "call",
            "name": "vrcforge_runtime_action",
            "arguments": '{"action":"write","write_tool":"vrcforge_manage_fx_animator","write_params":{"secret":"do-not-log"}}',
        }],
    }
    with ledger_scope(ledger):
        stream_response(
            _response_client(response), {"model": "fixture", "input": []}, None, None, None,
            error_factory=lambda message, _response: RuntimeError(message),
            request_observer=callbacks.append,
        )
    row = ledger.read_rows()[0]
    assert row["toolCalls"] == [{"id": "call", "name": "vrcforge_manage_fx_animator", "action": "write"}]
    assert row["primaryPhase"] == "审批"
    assert "do-not-log" not in json.dumps(row)


def test_failed_physical_request_is_durable_with_unknown_usage_and_intended_phase(tmp_path):
    ledger = ProviderRequestLedger(tmp_path / "provider.jsonl")
    callbacks = []
    calls = []

    def create(**payload):
        calls.append(payload)
        raise OSError("network fixture")

    client = _response_client({}, calls)
    client.responses.create = create
    with pytest.raises(OSError):
        with ledger_scope(ledger, {"sessionId": "s", "turnId": "t", "clientTurnId": "task", "phase": "审批"}):
            stream_response(
                client, {"model": "fixture", "input": []}, None, None, callbacks.append,
                error_factory=lambda message, _response: RuntimeError(message),
                request_observer=callbacks.append,
            )
    row = ledger.read_rows()[0]
    assert row["status"] == "failed"
    assert row["primaryPhase"] == "unknown"
    assert row["phaseUnknown"] is True
    assert row["usagePresent"] is False
    assert all(value is None for value in row["tokenUsage"].values())
    assert len(calls) == 1


def test_ledger_duplicate_event_id_is_idempotent(tmp_path):
    ledger = ProviderRequestLedger(tmp_path / "provider.jsonl")
    row = {"rowId": "prq_1", "eventId": "prq_1:start", "status": "started"}
    assert ledger.append(row) is True
    assert ledger.append(row) is False
    assert ledger.append({"rowId": "prq_1", "eventId": "prq_1:terminal", "status": "failed"}) is True
    assert ledger.append({"rowId": "prq_1", "eventId": "prq_1:terminal", "status": "failed"}) is False
    assert ledger.read_rows() == [{"rowId": "prq_1", "eventId": "prq_1:terminal", "status": "failed", "schema": "vrcforge.provider_request.v1", "createdAt": ledger.read_rows()[0]["createdAt"]}]
    assert len(path_lines := (tmp_path / "provider.jsonl").read_text(encoding="utf-8").splitlines()) == 2
    assert all("prompt" not in line.lower() for line in path_lines)


def test_request_metrics_keeps_reasoning_and_cache_unknown_separate_from_zero(tmp_path):
    ledger = ProviderRequestLedger(tmp_path / "provider.jsonl")
    with ledger_scope(ledger, {"taskId": "task", "phase": "找工具"}):
        metrics = RequestMetrics(lambda _event: None, {"model": "fixture", "input": []})
        metrics.finish(
            {"input_tokens": 7, "output_tokens": 0, "total_tokens": 7,
             "input_tokens_details": {"cached_tokens": 0}},
            success=True,
            tool_calls=[{"id": "call", "name": "load_internal_tool_block"}],
        )
    row = ledger.read_rows()[0]
    assert row["tokenUsage"]["inputTokens"] == 7
    assert row["tokenUsage"]["outputTokens"] == 0
    assert row["tokenUsage"]["cacheReadTokens"] == 0
    assert row["tokenUsage"]["reasoningTokens"] is None
    assert row["tokenUsage"]["cacheWriteTokens"] is None
    assert "task" in json.dumps(row, ensure_ascii=False)

    ledger2 = ProviderRequestLedger(tmp_path / "provider-with-cache-write.jsonl")
    with ledger_scope(ledger2):
        metrics2 = RequestMetrics(lambda _event: None, {"model": "fixture", "input": []})
        metrics2.finish({"prompt_tokens_details": {"cache_write_tokens": 0}}, success=True)
    assert ledger2.read_rows()[0]["tokenUsage"]["cacheWriteTokens"] == 0


def test_native_composition_context_is_content_free(tmp_path):
    ledger = ProviderRequestLedger(tmp_path / "provider.jsonl")
    with ledger_scope(ledger, {
        "nativeComposition": {
            "messages": {"chars": 12, "sha256": "a" * 64, "secret": "raw-prompt"},
            "prompt": "must-not-persist",
        }
    }):
        metrics = RequestMetrics(lambda _event: None, {"model": "fixture", "input": []})
        metrics.finish({}, success=False, error="network")
    encoded = json.dumps(ledger.read_rows(), ensure_ascii=False)
    assert "raw-prompt" not in encoded
    assert "must-not-persist" not in encoded
    assert "a" * 64 in encoded


def test_recovered_stream_items_are_also_the_authoritative_ledger_output(tmp_path):
    ledger = ProviderRequestLedger(tmp_path / "provider.jsonl")
    item = {"type": "function_call", "id": "fc_stream", "call_id": "call_stream",
            "name": "load_internal_tool_block", "arguments": '{"tools":[],"secret":"do-not-log"}'}
    terminal = {"id": "resp_stream", "status": "completed", "output": [],
                "usage": {"input_tokens": 12, "output_tokens": 3, "total_tokens": 15}}
    events = [{"type": "response.output_item.done", "output_index": 0, "item": item},
              {"type": "response.completed", "response": terminal}]
    client = SimpleNamespace(responses=SimpleNamespace(create=lambda **_: iter(events)), close=lambda: None)
    with ledger_scope(ledger, {"toolMetadata": {
        "load_internal_tool_block": {"permission": "ReadOnly", "effect": "read"},
    }}):
        result = stream_response(client, {"model": "fixture", "input": []}, None, None, None,
                                 error_factory=lambda message, _: RuntimeError(message),
                                 request_observer=lambda _: None)
    assert result["output"] == [item]
    row = ledger.read_rows()[0]
    assert row["requestId"] == "resp_stream"
    assert row["toolCalls"] == [{"id": "call_stream", "name": "load_internal_tool_block",
                                  "permission": "ReadOnly", "effect": "read"}]
    assert row["phases"] == ["找工具"]
    assert row["phaseUnknown"] is False
    assert "do-not-log" not in json.dumps(row)


def test_fixed_phases_cover_the_benchmark_tools():
    phases, primary = classify_request_phases([
        {"id": "discover", "name": "load_internal_tool_block", "effect": "read"},
        {"id": "preview", "name": "unity_scan_fx_animator", "effect": "read"},
        {"id": "restore", "name": "vrcforge_restore_checkpoint", "permission": "Write", "effect": "write"},
        {"id": "write", "name": "unity_manage_fx_animator", "permission": "Write", "effect": "write"},
    ])
    assert phases == ["找工具", "预览", "恢复", "审批"]
    assert primary == "找工具"
