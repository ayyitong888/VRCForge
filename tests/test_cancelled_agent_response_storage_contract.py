"""Cancelled producer responses must remain valid saved-chat records."""
from backend.agent.compaction import LegacyCompaction
from copy import deepcopy
import json
import os
from pathlib import Path
from threading import Event, Thread

import pytest

from agent_general_no_progress import ToolLoopProgress
from session_store_integrity import _is_valid_agent_response, is_valid_chat_record
from tests.test_native_runtime_gateway import call, finish, run, setup_gateway


def cancelled_response(tmp_path, monkeypatch, boundary):
    gateway, model, invoked = setup_gateway(tmp_path, [
        call("read-before-stop", "vrcforge_read_text_file", {"path": "fixture.txt"}),
        finish,
    ])
    state = gateway.runtime_sessions
    consume = type(state).consume_cancel_reason
    injected = False

    def stop_at_boundary(owner, **identity):
        nonlocal injected
        if owner is state and state.owns_turn(**identity) and not injected and boundary == (len(model.requests), len(invoked)):
            injected = True
            assert state.mark_cancel_requested(**identity)
        return consume(owner, **identity)

    # Inject Stop at an existing cancellation seam, then use real ownership and
    # cancellation consumption through the complete native Gateway loop.
    monkeypatch.setattr(type(state), "consume_cancel_reason", stop_at_boundary)
    response = run(gateway, tmp_path)
    assert injected
    assert response["plan"]["nextStep"] == "cancelled"
    assert response["task"]["status"] == "cancelled"
    return response, model, invoked


@pytest.mark.parametrize("model_calls,tool_calls", [
    pytest.param(0, 0, id="before-model"),
    pytest.param(1, 0, id="after-model-before-dispatch"),
    pytest.param(1, 1, id="between-iterations-after-compaction-check"),
])
def test_cancelled_native_response_is_valid_for_saved_chat(
    tmp_path, monkeypatch, model_calls, tool_calls,
):
    response, model, invoked = cancelled_response(tmp_path, monkeypatch, (model_calls, tool_calls))

    assert len(model.requests) == model_calls
    assert len(invoked) == tool_calls
    assert response["plan"].get("shellNeeded") is False
    assert response["plan"]["businessStatus"]["code"] == "cancelled"
    assert not response["plan"].get("reply")
    assert not any(event.get("kind") == "assistant" and event.get("payload", {}).get("phase") == "final_answer"
                   for event in response.get("timeline", []))
    assert _is_valid_agent_response(response)
    assert is_valid_chat_record({
        "id": "cancelled-chat", "sessionId": "native-session",
        "items": [{"id": "cancelled-agent-item", "type": "agent", "response": response}],
    })
    # A malformed producer still fails the unchanged strict storage contract.
    for malformed in (None, 0, "false"):
        broken = deepcopy(response)
        broken["plan"]["shellNeeded"] = malformed
        assert not _is_valid_agent_response(broken)


def test_cancelled_after_model_reply_drops_dialogue_before_reconnect(tmp_path):
    """A late public reply and a stale client history cannot restore a stopped turn."""
    old_reply = "Checked the fixture before cancellation."

    def stop_after_model(_request):
        assert state.mark_cancel_requested(session_id="native-session", client_turn_id="native-turn")
        return call("stop-1", "vrcforge_runtime_action", {"action": "reply", "reply": old_reply})

    gateway, _, _ = setup_gateway(tmp_path, [{"role": "assistant", "content": "Noted."}, stop_after_model])
    state = gateway.runtime_sessions
    run(gateway, tmp_path, clientTurnId="retained", message="Another instruction")
    response = run(gateway, tmp_path)
    assert response["plan"]["nextStep"] == "cancelled"
    assert response["task"]["status"] == "cancelled"
    assert not response["plan"].get("reply")
    assert response["plan"]["businessStatus"]["code"] == "cancelled"
    assert response["plan"]["summary"] != "Runtime turn was cancelled by the user."
    assert not response["plan"].get("publicMessages")
    assert not response.get("timeline")
    assert _is_valid_agent_response(response)
    assert is_valid_chat_record({
        "id": "cancelled-replied-chat", "sessionId": "native-session",
        "items": [{"id": "cancelled-replied-agent", "type": "agent", "response": response}],
    })
    assert [row["clientTurnId"] for row in state.get_session("native-session")["turns"]] == ["retained"]
    receipt = state.final_response(session_id="native-session", client_turn_id="native-turn")
    assert old_reply not in str(receipt) and "Read this file" not in str(receipt)
    log = gateway.turns._runtime_run_ledger.log_path.read_text(encoding="utf-8")
    assert "Another instruction" in log and old_reply not in log and "Read this file" not in log
    restarted, planner, _ = setup_gateway(tmp_path, [{"role": "assistant", "content": "Ready."}])
    run(restarted, tmp_path, clientTurnId="next", message="New request", history=[
        {"role": "user", "messageId": "native-turn", "text": "Read this file"},
        {"role": "agent", "clientTurnId": "native-turn", "text": old_reply},
        {"role": "user", "messageId": "retained", "text": "Another instruction"},
    ])
    context = json.dumps(planner.requests[0]["messages"])
    assert "Read this file" not in context and old_reply not in context
    assert "New request" in context and "Another instruction" in context


@pytest.mark.parametrize("edit", [False, True])
@pytest.mark.parametrize("prior", ["exchange", "assistant"])
def test_withdraw_compacted_input_keeps_previous_reply_and_executed_facts(edit, prior):
    from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX as prefix, native_runtime_observation
    from backend.sessions.turn_history import closed_native_turn, replace_native_input
    from context_compaction import MODEL_HANDOFF_PREFIX

    previous = "The earlier change was saved."
    removed = "Discard this request."
    context = native_runtime_observation(prefix + json.dumps({
        "investigationContext": {"latestFeedback": {"clientTurnId": "discard", "text": removed}},
        "currentTaskChecks": {"taskId": "old", "outstandingChecks": {"checks": ["withdrawn-target"]}},
    }))
    messages = [
        context, {"role": "user", "messageId": "keep", "content": "Previous request"},
        {"role": "user", "messageId": "discard", "content": removed},
        {"role": "assistant", "content": MODEL_HANDOFF_PREFIX + "Earlier work."},
    ]
    snapshot = {"messages": messages, "activeTurnStart": 2, "compactionEpoch": 1,
                "humanUserMessageIndices": [1, 2], "handoffArchive": {
                    "discard": {"source": "user", "id": "discard", "text": removed}}}
    if prior == "assistant":
        snapshot.update(handoffPriorReply=True, handoffLastReplyIndex=len(messages), handoffLastReplyId="earlier")
        snapshot["handoffArchive"]["earlier"] = {"source": "assistant", "id": "earlier", "text": previous}
        messages.append({"role": "assistant", "content": previous})
    else:
        messages.append(native_runtime_observation(prefix + json.dumps({
            "recentUserExchange": {"messageId": "discard", "user": removed, "assistant": previous},
        })))
    messages.extend([
        native_runtime_observation(prefix + json.dumps({
            "historicalReplyAttempt": {"messageId": "keep", "status": "withheld", "reason": "earlier-failure"},
        })),
        call("saved", "unity_write_animation_curve", {"value": 97}),
        {"role": "tool", "tool_call_id": "saved", "content": '{"status":"done","persisted":true}'},
        call("proposal", "vrcforge_runtime_action", {"action": "reply", "reply": "Withdrawn reply"}),
        {"role": "tool", "tool_call_id": "proposal", "content": '{"status":"incomplete"}'},
    ])
    closed = replace_native_input(snapshot, "discard", prefix) if edit else closed_native_turn(snapshot, prefix)
    assert removed not in str(closed) and "Withdrawn reply" not in str(closed)
    assert "withdrawn-target" not in str(closed)
    assert "earlier-failure" in str(closed) and "withdrawn" in str(closed["messages"])
    assert [row["content"] for row in closed["messages"] if row["role"] == "assistant"].count(previous) == 1
    assert [row.get("tool_call_id") for row in closed["messages"] if row["role"] == "tool"] == ["saved"]
    assert closed["messages"][-1] == messages[-3]


def test_stop_after_native_compaction_keeps_committed_compaction_receipt(tmp_path, monkeypatch):
    from backend.agent.contracts import PlannerTurnMetadata
    from tests.test_native_context_compaction import Compactor
    from tests.test_native_context_guard import _Turn

    gateway, model, invoked = setup_gateway(tmp_path, [
        call("read-after-compact", "vrcforge_read_text_file", {"path": "fixture.txt"}),
        finish,
    ])
    gateway.turns.runtime_planner.turn_scope.binding = _Turn(PlannerTurnMetadata(
        native_binding="fixture-provider-model-route", verified_context_limit=24_000,
    ))
    with gateway.turns.runtime_planner.turn_scope.bind({}):
        binding = gateway.turns.runtime_planner.turn_scope.native_conversation_binding(str(tmp_path))
    compactor = Compactor()
    gateway.turns.runtime_planner._compactor = compactor
    state = gateway.runtime_sessions
    state.begin_native_turn("native-session", binding=binding, turn_id="older-turn", message="Keep this instruction")
    state.append_native_assistant("native-session", binding=binding, message={
        "role": "assistant", "content": "old context " * 5_000,
    })
    for index in range(2):
        state.begin_native_turn("native-session", binding=binding, turn_id=f"settled-{index}",
                                message=f"Keep prior fixture note {index}")
        state.append_native_assistant("native-session", binding=binding, message={
            "role": "assistant", "content": f"Read-only fixture note {index}.",
        })
    consume = type(state).consume_cancel_reason

    def stop_after_tool(owner, **identity):
        if owner is state and invoked and state.owns_turn(**identity):
            assert state.mark_cancel_requested(**identity)
        return consume(owner, **identity)

    monkeypatch.setattr(type(state), "consume_cancel_reason", stop_after_tool)
    response = run(gateway, tmp_path)

    assert response["task"]["status"] == "cancelled", response.get("contextCompaction")
    assert len(compactor.calls) == len(model.requests) == len(invoked) == 1
    assert response["contextCompaction"]["applied"] is True, json.dumps(response["contextCompaction"])
    stored = state.native_conversation("native-session", binding=binding)
    assert sum(compactor.summary in str(row.get("content", "")) for row in stored["messages"]) == 1
    assert "Read this file" not in str(stored["messages"]) and "native-turn" not in stored["handoffArchive"]
    assert "Read-only fixture note 1." in str(stored["messages"])
    assert any(row.get("tool_call_id") == "read-after-compact" for row in stored["messages"])
    assert sum(row.get("role") == "user" and row.get("content") == "Keep this instruction"
               for row in stored["messages"]) == 1
    assert response["contextCompaction"].get("failureClass") != "cancelled"
    assert response["contextUsage"]["compactionCount"] == 1
    assert any(event["kind"] == "context_compaction" for event in response["timeline"])


def test_stop_during_tool_keeps_result_and_skips_loop_analysis(tmp_path, monkeypatch):
    gateway, model, invoked = setup_gateway(tmp_path, [
        call("read-before-stop", "vrcforge_read_text_file", {"path": "fixture.txt"}), finish,
    ])
    tool_started = Event()
    release_tool = Event()
    identity = {}
    response = {}
    loop_analysis = []

    def record_tool_phase(payload):
        if payload["phase"] == "running_tool":
            identity.update({key: payload[key] for key in ("sessionId", "turnId", "clientTurnId")})

    def slow_read(params):
        invoked.append(params)
        tool_started.set()
        assert release_tool.wait(5)
        return {"text": "completed read before stop settled"}

    gateway.register_tool("vrcforge_read_text_file", "When to use: read. When NOT to use: write.",
                          "plan/preview", slow_read, write=False)
    monkeypatch.setattr(gateway.turns, "_runtime_status_changed", record_tool_phase)

    original_record = ToolLoopProgress.record

    def spy_record(self, **kwargs):
        value = kwargs.get("result")
        if isinstance(value, dict) and value.get("text") == "completed read before stop settled":
            loop_analysis.append(value)
        return original_record(self, **kwargs)

    monkeypatch.setattr(ToolLoopProgress, "record", spy_record)
    worker = Thread(target=lambda: response.update(run(gateway, tmp_path)))
    worker.start()
    try:
        assert tool_started.wait(5)
        assert gateway.turns.cancellation.request_runtime_cancel({**identity, "reason": "user_stop"})["ok"]
        assert worker.is_alive(), "an already dispatched tool must settle before the turn ends"
    finally:
        release_tool.set()
        worker.join(5)

    assert response["task"]["status"] == "cancelled"
    assert len(model.requests) == len(invoked) == 1
    assert response["steps"][-1]["result"]["text"] == "completed read before stop settled"
    assert not loop_analysis
    events = gateway.runtime_runs.read_events(limit=0)
    assert not any(row.get("timelineEvent", {}).get("kind") == "tool_result" for row in events)
    assert gateway.runtime_runs.list_runs(session_id=identity["sessionId"])["runs"][0]["status"] == "cancelled"


def test_stop_at_tool_dispatch_stops_work_and_survives_delayed_cleanup(tmp_path, monkeypatch):
    gateway, model, invoked = setup_gateway(tmp_path, [
        call("read-before-stop", "vrcforge_read_text_file", {"path": "fixture.txt"}), finish,
    ])
    cleanup_entered = Event()
    release_cleanup = Event()
    cleanup = gateway.turns.cancellation._cancel_runtime_owned_work
    cancellation = {}
    cancel_worker = None
    phases = []

    def delayed_cleanup(**identity):
        cleanup_entered.set()
        assert release_cleanup.wait(5)
        return cleanup(**identity)

    def observe_phase(payload):
        nonlocal cancel_worker
        phases.append(payload["phase"])
        if payload["phase"] == "running_tool" and cancel_worker is None:
            cancel_worker = Thread(target=lambda: cancellation.update(gateway.turns.cancellation.request_runtime_cancel({
                "sessionId": payload["sessionId"], "turnId": payload["turnId"],
                "clientTurnId": payload["clientTurnId"], "reason": "user_stop",
            })))
            cancel_worker.start()
            assert cleanup_entered.wait(5)

    monkeypatch.setattr(gateway.turns.cancellation, "_cancel_runtime_owned_work", delayed_cleanup)
    monkeypatch.setattr(gateway.turns, "_runtime_status_changed", observe_phase)
    try:
        response = run(gateway, tmp_path)
        assert len(model.requests) == 1
        assert not invoked, "Stop was accepted before the tool was dispatched"
        assert response["plan"]["nextStep"] == "cancelled"
        assert phases[-1] == "running_tool", "a stopped turn cannot return to a running phase"
        # The terminal row is consumed independently from the Stop HTTP reply.
        terminal = gateway.runtime_runs.list_runs(session_id="native-session")["runs"][0]
        assert terminal["status"] == "cancelled"
        assert terminal["cancellationReason"] == "user_stop"
        assert not cancellation, "terminal row must have the reason before cleanup completes"
    finally:
        release_cleanup.set()
        if cancel_worker:
            cancel_worker.join(5)
    assert cancellation.get("ok") is True


def test_original_cancelled_response_replays_with_producer_contract_only(tmp_path, monkeypatch):
    """Opt-in raw incident replay; private evidence never enters source fixtures."""
    source = os.environ.get("VRCFORGE_CANCELLED_RESPONSE_REPLAY")
    if not source:
        pytest.skip("Set VRCFORGE_CANCELLED_RESPONSE_REPLAY to retained raw result.json")
    raw = Path(source).read_bytes()
    recorded = json.loads(raw)["response"]
    original = deepcopy(recorded)
    assert recorded["plan"]["nextStep"] == "cancelled"
    assert "shellNeeded" not in recorded["plan"]
    assert not _is_valid_agent_response(recorded)

    produced, _, _ = cancelled_response(tmp_path, monkeypatch, (0, 0))
    # Replay the actual original envelope with only the producer's missing bool;
    # do not normalize write results, steps, timeline, usage or task evidence.
    replay = deepcopy(recorded)
    replay["plan"]["shellNeeded"] = produced["plan"]["shellNeeded"]
    assert _is_valid_agent_response(replay)
    assert is_valid_chat_record({"id": "incident-replay", "items": [
        {"id": "incident-agent", "type": "agent", "response": replay},
    ]})
    del replay["plan"]["shellNeeded"]
    assert replay == original
    assert recorded == original
    assert Path(source).read_bytes() == raw


def test_plan_mode_guard_terminal_is_valid_for_saved_chat(tmp_path, monkeypatch):
    gateway, model, invoked = setup_gateway(tmp_path, [])
    # Exercise the host guard against a planner proposal that ignores Plan mode;
    # no Shell dispatch or provider request is permitted.
    monkeypatch.setattr(gateway.turns.runtime_planner, "plan_agent_turn", lambda *a, **k: {
        "summary": "Planner proposed a command", "planner": "llm",
        "shellNeeded": True, "shellCommand": "must-not-execute",
    })
    response = run(gateway, tmp_path, planMode=True)

    assert response["plan"]["nextStep"] == "plan_mode_blocked"
    assert response["plan"]["businessStatus"]["code"] == "plan_mode_blocked"
    assert not response["plan"].get("reply")
    assert not model.requests and not invoked
    assert _is_valid_agent_response(response)
    assert response["plan"]["planner"] == "runtime"
    assert response["plan"]["shellNeeded"] is False
    assert is_valid_chat_record({"id": "plan-blocked-chat", "items": [
        {"id": "plan-blocked-agent", "type": "agent", "response": response},
    ]})


def test_compaction_guard_terminal_is_valid_for_saved_chat(tmp_path, monkeypatch):
    gateway, model, invoked = setup_gateway(tmp_path, [])
    planner = gateway.turns.runtime_planner
    # The legacy compaction guard runs between completed tool iterations.
    monkeypatch.setattr(planner.turn_scope, "native_conversation_binding", lambda _root: "")
    monkeypatch.setattr(planner, "plan_agent_turn", lambda *a, **k: {
        "summary": "Read fixture", "planner": "llm", "shellNeeded": False,
        "skillNeeded": True, "skillTool": "vrcforge_read_text_file",
        "skillParams": {"path": "fixture.txt"}, "continueLoop": True,
        "nextStep": "call_skill",
    })
    monkeypatch.setattr(LegacyCompaction, "compact", lambda _scope, **k: (
        k.get("history") or [], None, True,
    ))
    response = run(gateway, tmp_path)

    assert response["plan"]["nextStep"] == "planner_failed"
    assert response["plan"]["businessStatus"]["code"] == "context_compaction_failed"
    assert not response["plan"].get("reply")
    assert not model.requests and len(invoked) == 1
    assert _is_valid_agent_response(response)
    assert response["plan"]["planner"] == "llm"
    assert response["plan"]["shellNeeded"] is False
    assert is_valid_chat_record({"id": "compaction-blocked-chat", "items": [
        {"id": "compaction-blocked-agent", "type": "agent", "response": response},
    ]})
