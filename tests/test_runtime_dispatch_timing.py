"""Existing ledger events carry timing; the live/model timeline stays unchanged."""
import json
import threading

import pytest

from agent_runtime_turn_identity import continuation_client_turn_id
from backend.context import budget as context_budget
from backend.context.knowledge import knowledge_step_evidence
from tests.test_native_runtime_gateway import call, finish, run, setup_gateway
from tool_failure_guidance import search_error


def test_concrete_correction_does_not_trigger_or_hide_a_knowledge_lookup():
    def failed(reason, next_action):
        return {"actionId": "action", "tool": "read", "outcome": {
            "status": "failed", "why": reason, "mutationStarted": False, "next": next_action,
        }}

    correction = failed("Wrong block", {"action": "call_tool", "tool": "load_internal_tool_block",
                                       "arguments": {"block": "project/files", "tools": ["read"]}})
    unresolved = failed("Lookup unavailable", search_error("Lookup unavailable", "internal"))
    assert not knowledge_step_evidence([correction], None)[2]
    _, blocker, needs_selection = knowledge_step_evidence([unresolved, correction], None)
    assert needs_selection and blocker["reason"] == "Lookup unavailable"
    assert not knowledge_step_evidence([unresolved], blocker)[2]


def test_native_receipt_reuses_the_sent_request_estimate(tmp_path, monkeypatch):
    gateway, model, _ = setup_gateway(tmp_path, [{"role": "assistant", "content": "Finished."}])
    estimate = context_budget.estimate_runtime_context_tokens
    post_dispatch_estimates = []

    def observe_estimate(text):
        if model.requests:
            post_dispatch_estimates.append(len(text))
        return estimate(text)

    monkeypatch.setattr(context_budget, "estimate_runtime_context_tokens", observe_estimate)
    response = run(gateway, tmp_path, message='Inspect "部品" and its path.')
    assert response["plan"]["nextStep"] == "done"
    sent, = model.requests
    measured = dict(sent)
    measured.pop("_requestMetadata")
    serialized = json.dumps(measured, ensure_ascii=False, separators=(",", ":"))
    usage = response["contextUsage"]
    assert usage["lastPromptEstimatedTokens"] == estimate(serialized)
    assert usage["lastPromptCharacterCount"] == len(serialized)
    assert not post_dispatch_estimates, "Receipt accounting should not rescan the sent request"


@pytest.mark.parametrize("question_count", [3, 4])
def test_live_runtime_events_use_the_same_identity_as_the_run_ledger(tmp_path, question_count):
    gateway, _, _ = setup_gateway(tmp_path, [{"role": "assistant", "content": "Finished"}])
    session_id = "s" * 180
    client_turn_id = "turn-1700000000000-0123456789abcd"
    for index in range(question_count):
        question_id = f"question_20261117_1420{index:02d}_000001_fixture"
        client_turn_id = continuation_client_turn_id(client_turn_id, "question", question_id)
    status_events, timeline_events = [], []
    gateway.turns._runtime_status_changed = status_events.append
    gateway.turns._runtime_timeline_changed = timeline_events.append

    response = run(gateway, tmp_path, sessionId=session_id, clientTurnId=client_turn_id)
    records = gateway.runtime_runs.read_events(limit=0)
    start = next(row for row in records if row["event"] == "runtime_turn_started")
    terminal = next(row for row in records if row["event"] == "runtime_turn_completed")

    assert len(client_turn_id) > 160
    assert status_events and timeline_events
    for event in [start, terminal, response, *status_events, *timeline_events]:
        assert (event["sessionId"], event["turnId"], event["clientTurnId"]) == (
            session_id, start["turnId"], client_turn_id,
        )


def test_queued_dispatch_timing_attributes_prior_persistence_without_extra_events(tmp_path, monkeypatch):
    batch = call("first", "vrcforge_read_text_file", {"path": "one"})
    batch["tool_calls"] += call("second", "vrcforge_read_text_file", {"path": "two"})["tool_calls"]
    gateway, model, invoked = setup_gateway(tmp_path, [batch])
    clock = [100.0]
    monkeypatch.setattr("backend.agent.turn_progress.time.perf_counter", lambda: clock[0])
    original_append = gateway._runtime_run_ledger.append_timeline_event
    emitted = []

    def append(_self, **kwargs):
        emitted.append(kwargs)
        original_append(**kwargs)
        clock[0] += 0.025

    def publish(payload):
        assert "timing" not in payload["timelineEvent"]
        clock[0] += 0.015

    monkeypatch.setattr(type(gateway._runtime_run_ledger), "append_timeline_event", append)
    gateway.turns._runtime_timeline_changed = publish
    result = run(gateway, tmp_path, maxAgenticTurns=1)
    assert len(invoked) == 2 and len(model.requests) == 1
    assert result["plan"]["nextStep"] == "paused"
    calls = [row for row in emitted if row["event"]["kind"] == "tool_call"]
    assert [row["timing"]["queuedNativeCall"] for row in calls] == [False, True]
    first, queued = (row["timing"]["segmentsMs"] for row in calls)
    assert "plan.provider" in first and "plan.provider" not in queued
    assert "plan.queue" in queued and "plan.queue" not in first
    assert "settle.observe" in queued and "settle.observe" not in first
    for row in calls:
        timing = row["timing"]
        reads = {key: cost["count"] for key, cost in timing["includedCosts"].items()
                 if key.endswith(".catalogRead")}
        if timing["queuedNativeCall"]:
            assert sum(reads.values()) == 1
        else:
            # Recheck authority after the provider returns.
            assert reads == {"plan.catalog.catalogRead": 1, "plan.decodeAction.catalogRead": 1}
        for prefix, total in (("settle.", "settleMs"), ("ready.", "readinessMs"),
                              ("plan.", "plannerMs"), ("prepare.", "prepareMs")):
            values = [ms for key, ms in timing["segmentsMs"].items() if key.startswith(prefix)]
            assert values and min(values) >= 0
            assert sum(values) == pytest.approx(timing[total], abs=0.01)
    assert [row["event"]["kind"] for row in emitted] == [
        "tool_call", "tool_result", "tool_call", "tool_result",
    ]
    for previous, current in zip(emitted, emitted[1:]):
        timing = current["timing"]
        assert timing["clock"] == "monotonic_turn_ms"
        assert timing["previousEvent"] == {
            "eventId": previous["event"]["id"], "persistMs": 25.0, "publishMs": 15.0,
        }
        assert timing["eventReadyMs"] >= previous["timing"]["eventReadyMs"]
    rows = [json.loads(line) for line in gateway._runtime_run_ledger.log_path.read_text(encoding="utf-8").splitlines()]
    persisted = [row for row in rows if row["event"] == "runtime_turn_timeline_event"]
    assert len(persisted) == len(emitted)
    assert [row["timing"] for row in persisted] == [row["timing"] for row in emitted]
    assert all("timing" not in row["timelineEvent"] for row in persisted)


def test_parallel_read_spans_keep_worker_times_separate_from_owner_wait(tmp_path):
    batch = call("left", "fixture_read", {"path": "left"})
    batch["tool_calls"] += call("right", "fixture_read", {"path": "right"})["tool_calls"]
    gateway, model, _ = setup_gateway(tmp_path, [batch, finish])
    both = threading.Barrier(2, timeout=3)

    def read(args):
        both.wait()
        return {"text": args["path"]}

    gateway.register_tool("fixture_read", "Read the fixture.", "read/debug", read, effect="read")
    result = run(gateway, tmp_path, maxAgenticTurns=2)
    events = [e for e in gateway.runtime_runs.read_events(limit=0) if e.get("timelineEvent")]
    calls = [e["timing"] for e in events if e["timelineEvent"]["kind"] == "tool_call"]
    first, second = [e["timing"] for e in events if e["timelineEvent"]["kind"] == "tool_result"]
    assert calls[0]["replyReceivedMs"] == calls[1]["replyReceivedMs"]
    spans = [row["worker"]["intervalsMs"] for row in (first, second)]
    starts, ends = zip(*(worker["execute"][0] for worker in spans))
    assert max(starts) < min(ends) <= first["eventReadyMs"] <= calls[1]["eventReadyMs"]
    assert all(calls[0]["replyReceivedMs"] <= worker["workerQueue"][0][0]
               <= worker["workerQueue"][0][1] <= start for worker, start in zip(spans, starts))
    assert first["intervalsMs"]["parallelJoin"][0][1] >= max(ends)
    assert "parallelJoin" not in second.get("intervalsMs", {})
    assert "intervalsMs" not in json.dumps([result["timeline"], model.requests])


@pytest.mark.parametrize("failed", [False, True])
def test_manual_approval_records_checkpoint_and_handler_on_its_own_ledger(tmp_path, failed):
    from tests.test_native_permission_modes import _set_mode, _write_gateway_for_mode

    request = call("write", "fixture_write", {"projectRoot": str(tmp_path / "UnityProject"), "value": 2})
    gateway, _, invoked = _write_gateway_for_mode(tmp_path, [request], **(
        {"handler_result": {"ok": False, "error": "fixture failure"}} if failed else {}))
    _set_mode(gateway, "approval")
    pending = run(gateway, tmp_path, message="Apply this fixture")
    assert not invoked
    approval_id = pending["approval_id"]
    gateway.approval_transactions.approve(approval_id)
    applied = gateway.approval_transactions.apply_approved({"approval_id": approval_id})
    assert len(invoked) == 1 and "intervalsMs" not in json.dumps(applied)
    record, = [e for e in gateway.runtime_runs.read_events(limit=0)
               if e.get("approvalId") == approval_id and e["event"] in {"approval_applied", "approval_failed"}]
    timing = record["timing"]
    assert timing["clock"] == "monotonic_apply_ms"
    checkpoint, = timing["intervalsMs"]["checkpoint"]
    handler, = timing["intervalsMs"]["execute"]
    assert 0 <= checkpoint[0] <= checkpoint[1] <= handler[0] <= handler[1] <= timing["eventReadyMs"]
    assert record["status"] != "applied" if failed else record["status"] == "applied"
