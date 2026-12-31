"""Confirmed steer receipts survive an unexpected terminal runtime failure."""
import json
import os
from pathlib import Path
from threading import Event

import pytest

from backend.host.gateway import AgentGateway
from agent_runtime_native_turn import NativeRuntimeTurn
from tests.test_native_runtime_gateway import call, run, setup_gateway
from tests.test_native_runtime_continuations import _write_gateway, _run


def _native(gateway, sid="receipt-session", cid="receipt-client"):
    gateway.runtime_sessions.begin_turn(session_id=sid, turn_id="receipt-turn", client_turn_id=cid)
    return NativeRuntimeTurn(
        gateway.runtime_sessions, lambda item, **_kw: item, sid, "receipt-turn",
        "offline-binding", "original task", [], None, None, None, client_turn_id=cid,
    )


def test_partial_steer_insertion_is_not_replayed_as_user_history(tmp_path, monkeypatch):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    native = _native(gateway)
    native.queue_steers([{"inputId": "first", "message": "same text"}, {"inputId": "second", "message": "same text"}])
    original = gateway.runtime_sessions.__class__.append_native_user

    def append(state, *args, **kwargs):
        if kwargs.get("input_id") == "second":
            raise ValueError("context insertion failed")
        return original(state, *args, **kwargs)

    monkeypatch.setattr(gateway.runtime_sessions.__class__, "append_native_user", append)
    with pytest.raises(ValueError, match="context insertion failed"):
        native.settle()
    assert native.messages()[-1]["messageId"] == "first"
    native.settle({"nextStep": "interrupted"})
    assert not any(row.get("messageId") in {"first", "second"} for row in native.messages())


@pytest.mark.parametrize("terminal", ["cancelled", "interrupted"])
def test_terminal_cleanup_never_confirms_queued_but_unconsumed_inputs(tmp_path, terminal):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    native = _native(gateway)
    native.queue_steers([{"inputId": "not-confirmed", "message": "pending input"},
                         {"inputId": "question-answer:q", "message": "pending question", "authenticatedAnswer": "answer"}])
    native.settle({"nextStep": terminal})
    assert not any(row.get("content") in {"pending input", "pending question", "answer"} for row in native.messages())


def test_live_delta_receipt_is_published_only_after_the_model_returns(tmp_path):
    events = []
    holder = {}

    def first_request(_request):
        assert holder["gateway"].runtime_sessions.submit_steer(
            session_id="native-session", target_client_turn_id="native-turn",
            input_id="live-confirmed", message="ordinary added direction",
        )["accepted"]
        return {"role": "assistant", "content": "Earlier response"}

    def second_request(request):
        receipts = [event for event in events if event.get("consumedSteerInputIds")]
        assert receipts == []
        assert any(message.get("role") == "user" and message.get("content") == "ordinary added direction"
                   for message in request["messages"])
        return {"role": "assistant", "content": "Final response"}

    gateway, _, _ = setup_gateway(tmp_path, [first_request, second_request])
    holder["gateway"] = gateway
    gateway.turns._runtime_status_changed = events.append
    result = run(gateway, tmp_path)
    assert result["plan"]["nextStep"] == "done"
    assert result["consumedSteerInputIds"] == ["live-confirmed"]
    assert [e["consumedSteerInputIds"] for e in events if e.get("consumedSteerInputIds")] == [["live-confirmed"]]


@pytest.mark.parametrize("failure", ["rejected", "stopped", "success"])
def test_multiple_steers_have_one_consumer_across_provider_failure_and_stop(tmp_path, failure):
    from agent_native_history_store import project_native_binding

    updates = ["Use the original outfit.", "Actually, use the second outfit.", "Also set up face tracking."]
    ids = ["first", "second", "third"]
    events = []
    snapshots = []

    def submit(_request):
        for input_id, message in zip(ids, updates):
            accepted = gateway.turns.steering.submit_runtime_steer({
                "chatId": "chat", "sessionId": "native-session", "targetClientTurnId": "native-turn",
                "laneId": "chat", "clientTurnId": input_id, "message": message,
            })
            assert accepted["accepted"]
        return call("stale", "vrcforge_read_text_file", {"path": "stale"})

    def sample(request):
        snapshots.append([row["content"] for row in request["messages"]
                          if row["role"] == "user" and row["content"] in updates])
        if failure != "success":
            if failure == "stopped":
                gateway.turns.cancellation.request_runtime_cancel({"sessionId": "native-session", "clientTurnId": "native-turn"})
            raise RuntimeError("Unconfirmed provider request")
        return {"role": "assistant", "content": "Updated instructions received."}

    gateway, model, dispatched = setup_gateway(tmp_path, [submit, sample])
    gateway.turns._runtime_status_changed = events.append
    result = run(gateway, tmp_path, chatId="chat")
    assert snapshots == [updates] and len(model.requests) == 2 and not dispatched
    confirmed = failure == "success"
    assert result.get("consumedSteerInputIds", []) == (ids if confirmed else [])
    assert [e["consumedSteerInputIds"] for e in events if e.get("consumedSteerInputIds")] == ([ids] if confirmed else [])
    restarted, provider, _ = setup_gateway(tmp_path, [{"role": "assistant", "content": "Separate task."}])
    records = restarted.turns.steering.list_runtime_followups(session_id="chat")
    assert [entry["status"] for entry in records] == ["acked" if confirmed else "paused"] * len(ids)
    if not confirmed:
        assert [entry["message"] for entry in records] == updates
        assert not restarted.turns.steering.claim_runtime_followups(session_id="chat", owner_id="auto")
    run(restarted, tmp_path, chatId="chat", clientTurnId="other", message="Read a separate file.")
    history = restarted.runtime_sessions.native_conversation("native-session", binding=project_native_binding(str(tmp_path)))
    assert [row["messageId"] for row in history["messages"] if row.get("messageId") in ids] == (ids if confirmed else [])
    assert [row["content"] for row in provider.requests[0]["messages"]
            if row["role"] == "user" and row["content"] in updates] == (updates if confirmed else [])


def test_retry_acknowledges_only_the_batch_that_was_sampled(tmp_path):
    snapshots = []
    events = []

    def submit(number):
        assert gateway.turns.steering.submit_runtime_steer({
            "chatId": "chat", "sessionId": "native-session", "targetClientTurnId": "native-turn",
            "laneId": "chat", "clientTurnId": f"id-{number}", "message": f"Update {number}",
        })["accepted"]

    def sample(request):
        if not snapshots:
            submit(1)
        records = gateway._runtime_followup_queue.list(session_id="chat")
        snapshots.append(([row["content"] for row in request["messages"]
                           if row["role"] == "user" and row["content"].startswith("Update ")],
                          [row["status"] for row in records]))
        if len(snapshots) == 2:
            disconnected = ConnectionError("provider disconnected before returning any output")
            disconnected.stream_started = False
            raise disconnected
        if len(snapshots) == 3:
            submit(2)
            return call("superseded", "vrcforge_read_text_file", {"path": "obsolete"})
        return {"role": "assistant", "content": "Read the latest directions."}

    gateway, _, dispatched = setup_gateway(tmp_path, [sample] * 4)
    gateway.turns._runtime_status_changed = events.append
    result = run(gateway, tmp_path, chatId="chat")
    assert result.get("consumedSteerInputIds") == ["id-1", "id-2"] and not dispatched
    assert snapshots[1:] == [
        (["Update 1"], ["steer_inflight"]),
        (["Update 1"], ["steer_inflight"]),
        (["Update 1", "Update 2"], ["acked", "steer_inflight"]),
    ]
    assert [e["consumedSteerInputIds"] for e in events if e.get("consumedSteerInputIds")] == [["id-1"], ["id-2"]]


def test_failed_steer_is_not_in_a_pending_questions_resume_authority(tmp_path):
    sid = "native-continuation-session"
    message = "Remember that the second outfit is the default."

    def while_reading(_params):
        assert gateway.turns.steering.submit_runtime_steer({
            "chatId": "chat", "sessionId": sid, "targetClientTurnId": "native-continuation-turn",
            "laneId": "chat", "clientTurnId": "update", "message": message,
        })["accepted"]
        return {"ok": True, "summary": "Independent inspection"}

    def rejected(_request):
        raise RuntimeError("provider rejected request")

    gateway, model = _write_gateway(tmp_path, [
        call("ask", "vrcforge_ask_user", {"question": "Which hat?", "blocking": False}),
        call("inspect", "vrcforge_fixture_read", {}), rejected,
    ], [])
    gateway.register_tool("vrcforge_ask_user", "When to use: ask. When NOT to use: otherwise.",
                          "plan/preview", gateway.continuations.create_runtime_question, effect="session")
    gateway.register_tool("vrcforge_fixture_read", "When to use: read. When NOT to use: write.",
                          "read/debug", while_reading, write=False)
    result = _run(gateway, tmp_path, chatId="chat")
    assert result["plan"]["nextStep"] == "planner_failed"
    assert any(row.get("content") == message for row in model.requests[-1]["messages"])
    [pending] = gateway.questions._project(include_answered=True).values()
    seed = pending["runtimeTaskSeed"]
    assert message not in str(seed)
    assert "vrcforge_remember_memory" not in str(seed["requirements"])
    assert any(row.get("tool_call_id") == "inspect" for row in seed["_nativeConversation"]["messages"])
    assert gateway.turns.steering.list_runtime_followups(session_id="chat")[0]["status"] == "paused"


def test_history_io_error_after_model_reply_does_not_requeue_a_confirmed_input(tmp_path, monkeypatch):
    def submit(_request):
        assert gateway.turns.steering.submit_runtime_steer({
            "chatId": "chat", "sessionId": "native-session", "targetClientTurnId": "native-turn",
            "laneId": "chat", "clientTurnId": "confirmed", "message": "Use the second outfit.",
        })["accepted"]
        return {"role": "assistant", "content": "Earlier reply"}

    gateway, model, _ = setup_gateway(tmp_path, [submit, {"role": "assistant", "content": "Understood."}])
    store = type(gateway.runtime_sessions._ports.native_history_store)
    save = store.save
    failures = []

    def fault(self, sid, snapshot, selections):
        if not failures and any(row.get("messageId") == "confirmed" for row in snapshot["messages"]):
            failures.append(len(model.requests))
            raise OSError("history not writable")
        return save(self, sid, snapshot, selections)

    monkeypatch.setattr(store, "save", fault)
    result = run(gateway, tmp_path, chatId="chat")
    assert failures == [2] and result["plan"]["nextStep"] == "planner_failed"
    assert result.get("consumedSteerInputIds") == ["confirmed"]
    assert gateway.turns.steering.list_runtime_followups(session_id="chat")[0]["status"] == "acked"


def test_blocking_answer_delayed_behind_an_admitted_read_is_kept_after_the_model_reply(tmp_path):
    from agent_native_history_store import project_native_binding

    proposal = call("blocking", "vrcforge_ask_user", {"question": "Continue?"})
    proposal["tool_calls"] += call("independent", "vrcforge_fixture_read", {})["tool_calls"]
    gateway, model = _write_gateway(tmp_path, [proposal, {"role": "assistant", "content": "Done."}], [])
    gateway.register_tool("vrcforge_ask_user", "When to use: ask. When NOT to use: otherwise.",
                          "plan/preview", gateway.continuations.create_runtime_question, effect="session")
    gateway.register_tool("vrcforge_fixture_read", "When to use: read. When NOT to use: write.",
                          "read/debug", lambda _: {"ok": True}, write=False)
    sid = "native-continuation-session"
    _run(gateway, tmp_path, chatId="chat")
    [question] = gateway.questions.list(session_id=sid)["questions"]
    done = Event()
    gateway.turns._runtime_turn_completed = lambda _: done.set()
    gateway.questions.answer(question["questionId"], {"sessionId": sid, "answer": "yes"})
    assert done.wait(5) and gateway.continuations.shutdown_runtime_continuations(5)["ok"]
    history = gateway.runtime_sessions.native_conversation(sid, binding=project_native_binding(str(tmp_path)))
    assert len(model.requests) == 2
    for rows in (model.requests[-1]["messages"], history["messages"]):
        assert sum(row.get("role") == "user" and row.get("content") == "yes" for row in rows) == 1
        assert sum(row.get("tool_call_id") == "independent" for row in rows) == 1


@pytest.mark.parametrize("steer_message", ["inspect these", ""])
def test_live_steer_binds_attachments_to_its_own_provider_input(tmp_path, steer_message):

    initial_image = "data:image/png;base64,aW5pdGlhbA=="
    steer_image = "data:image/png;base64,c3RlZXI="
    vault_hash = "a" * 64
    shared_message = "inspect these"
    attachments = [
        {"name": "Selected text", "payloadKind": "text", "text": "quote fixture"},
        {"name": "steer.png", "payloadKind": "data_url", "dataUrl": steer_image},
        {"name": "notes.zip", "payloadKind": "vault_file", "payloadHash": vault_hash},
        *({"name": f"steer-{i}.png", "payloadKind": "data_url", "dataUrl": steer_image} for i in range(8)),
        *({"name": "Selected text", "payloadKind": "text", "text": f"quoted selection {i}"} for i in range(4)),
    ]

    def first_request(_request):
        receipt = gateway.runtime_sessions.submit_steer(
            session_id="native-session", target_client_turn_id="native-turn",
            input_id="steer-with-attachments", message=steer_message, attachments=attachments,
        )
        assert receipt["accepted"]
        attachments[0]["text"] = "caller mutation"
        return {"role": "assistant", "content": "Earlier response"}

    def second_request(request):
        multimodal = [item["content"] for item in request["messages"] if isinstance(item.get("content"), list)]
        assert len(multimodal) == 2
        assert multimodal[0][0]["text"] == shared_message
        assert multimodal[0][1]["image_url"]["url"] == initial_image
        assert multimodal[1][0]["text"].startswith(steer_message or "See attached materials.")
        assert len(multimodal[1]) == 10
        assert multimodal[1][-1]["image_url"]["url"] == steer_image
        assert "quote fixture" in multimodal[1][0]["text"]
        assert "notes.zip" in multimodal[1][0]["text"]
        assert vault_hash in multimodal[1][0]["text"]
        assert "quoted selection 3" in multimodal[1][0]["text"]
        return {"role": "assistant", "content": "Final response"}

    gateway, _, _ = setup_gateway(tmp_path, [first_request, second_request])
    gateway.turns._vision_profile_enabled = lambda: False
    result = run(gateway, tmp_path, message=shared_message, attachments=[{
        "id": "initial", "name": "initial.png", "type": "image/png", "size": 7,
        "payloadKind": "data_url", "dataUrl": initial_image,
    }])
    assert result["consumedSteerInputIds"] == ["steer-with-attachments"]
    with gateway.turns.runtime_planner.turn_scope.bind({}):
        binding = gateway.turns.runtime_planner.turn_scope.native_conversation_binding(str(tmp_path))
    snapshot = gateway.runtime_sessions.native_conversation("native-session", binding=binding)
    assert all(isinstance(item.get("content"), (str, type(None))) for item in snapshot["messages"])
    assert "data:image/" not in json.dumps(snapshot)


def test_presentation_callback_failure_does_not_retract_consumption(tmp_path):
    def submit(_request):
        gateway.runtime_sessions.submit_steer(session_id="native-session", target_client_turn_id="native-turn",
                                               input_id="confirmed", message="added direction")
        return {"role": "assistant", "content": "Initial response"}

    def failed_callback(event):
        if event.get("consumedSteerInputIds"):
            raise RuntimeError("event listener unavailable")

    gateway, _, _ = setup_gateway(tmp_path, [submit, {"role": "assistant", "content": "Read the update."}])
    gateway.turns._runtime_status_changed = failed_callback
    result = run(gateway, tmp_path)
    assert result["consumedSteerInputIds"] == ["confirmed"]
    assert result["plan"]["nextStep"] == "done"


def test_original_unexpected_failure_preserves_exact_confirmed_ids_and_replay(tmp_path, monkeypatch):
    from backend.agent.turn_progress import TurnProgress
    receipt_ids = ["original-steer-1", "original-steer-2"]
    error_message = "'ExecutionTargetBindingRegistry' object has no attribute 'bound_target_snapshot'"
    fixture_path = os.environ.get("VRCFORGE_STEER_FAILURE_REPLAY")
    if fixture_path:
        raw = json.loads(Path(fixture_path).read_text(encoding="utf-8-sig"))
        error_message = raw["terminal"]["error"]["message"]
        if raw.get("replayInputIds"):
            receipt_ids = raw["replayInputIds"]
    def submit(_request):
        for input_id in receipt_ids:
            gateway.runtime_sessions.submit_steer(session_id="receipt-session", target_client_turn_id="receipt-client",
                                                   input_id=input_id, message="same input text")
        return {"role": "assistant", "content": "Earlier response"}

    def after_model_return(*_args):
        if len(model.requests) < 2:
            return
        gateway.runtime_sessions.submit_steer(session_id="receipt-session", target_client_turn_id="receipt-client",
                                              input_id="late-unconsumed", message="same input text")
        raise AttributeError(error_message)

    published = []
    gateway, model, _ = setup_gateway(tmp_path, [submit, {"role": "assistant", "content": "Read both."}])
    monkeypatch.setattr(gateway.turns, "_runtime_turn_completed", published.append)
    monkeypatch.setattr(TurnProgress, "finish_retry", after_model_return)
    with pytest.raises(AttributeError, match="bound_target_snapshot"):
        run(gateway, tmp_path, message="ordinary task", sessionId="receipt-session", clientTurnId="receipt-client")
    terminal = next(row for row in reversed(gateway._runtime_run_ledger.read_events(limit=20))
                    if row.get("event") == "runtime_turn_completed")
    event = terminal["continuationEvent"]
    assert event["consumedSteerInputIds"] == receipt_ids
    assert event["plan"]["nextStep"] == "failed"
    assert event["plan"]["reply"] == ""
    assert terminal["error"]["type"] == "AttributeError"
    assert terminal["error"]["message"] == error_message
    assert published == [event]
    turn = gateway.continuations.get_runtime_session("receipt-session")["session"]["turns"][-1]
    assert turn["consumedSteerInputIds"] == receipt_ids
    assert turn["error"]["message"] == error_message
    assert "late-unconsumed" not in event["consumedSteerInputIds"]
    replay = gateway._runtime_run_ledger.list_runtime_continuations(limit=20)
    assert any(row.get("consumedSteerInputIds") == receipt_ids for row in replay)
    replay_output = os.environ.get("VRCFORGE_STEER_FAILURE_OUTPUT")
    if replay_output:
        Path(replay_output).write_text(json.dumps({
            "events": [event],
            "chat": {"id": "failure-replay-chat", "sessionId": "receipt-session", "items": [
                {"id": "original-user", "type": "user", "text": "ordinary task"},
            ]},
        }), encoding="utf-8")
