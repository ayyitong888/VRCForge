from __future__ import annotations

from backend.host import lifecycle as host_lifecycle
import asyncio
import json
import threading
from contextlib import asynccontextmanager, contextmanager, nullcontext

import pytest
from fastapi.testclient import TestClient

from backend.host import composition
from backend.transport.http import questions as question_routes
from backend.host.gateway import AgentGateway
from backend.agent.contracts import PlannerTurnMetadata
from tests.test_dashboard_server import bind_test_runtime_planner
from tests.test_native_runtime_continuations import _write_gateway, _run, _binding
from tests.test_native_runtime_gateway import call


def _question(gateway, tmp_path, **values):
    return gateway.questions.create({
        "question": "Which outfit should be fitted next?", "blocking": False,
        "sessionId": "async-session", "projectRoot": str(tmp_path),
        "_runtimeTaskSeed": {"sessionId": "async-session", "clientTurnId": "origin-cid",
                             "turnId": "origin-turn", "projectRoot": str(tmp_path), "objective": "Fit the wardrobe"},
        **values,
    })


@contextmanager
def _question_app(gateway, monkeypatch):
    event_bus = composition.EVENT_BUS

    @asynccontextmanager
    async def lifespan(_app):
        event_bus.set_loop(asyncio.get_running_loop())
        yield

    with monkeypatch.context() as fixture:
        fixture.setattr(gateway.question_updates, "notify", composition.AGENT_GATEWAY.question_updates.notify)
        fixture.setattr(composition, "AGENT_GATEWAY", gateway)
        fixture.setattr(question_routes, "questions", gateway.questions)
        fixture.setattr(question_routes.answers, "questions", gateway.questions)
        fixture.setattr(event_bus, "_clients", set())
        fixture.setattr(event_bus, "_loop", None)
        fixture.setattr(host_lifecycle, "DASHBOARD_RUNTIME_STARTUP_TASK", None)
        fixture.setattr(composition.APP_AUTH, "required", True)
        fixture.setattr(composition.APP_AUTH, "session_token", "question-test-app-token")
        fixture.setattr(composition.app.router, "lifespan_context", lifespan)
        headers = {"Authorization": "Bearer question-test-app-token", "Origin": "tauri://localhost"}
        with TestClient(composition.app, headers=headers) as client:
            yield client, event_bus


@pytest.mark.parametrize("kind", ["decision", "visual_checkpoint"])
def test_async_question_does_not_end_independent_runtime_work(tmp_path, kind):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.register_tool("vrcforge_ask_user", "When to use: ask. When NOT to use: otherwise.", "plan/preview", gateway.continuations.create_runtime_question, effect="session")
    reads = []
    gateway.register_tool("vrcforge_fixture_read", "When to use: read. When NOT to use: write.", "read/debug", lambda _p: reads.append(True) or {"ok": True, "summary": "independent evidence"}, write=False)
    replies = iter([
        {"action": "skill", "skill_tool": "vrcforge_ask_user", "skill_params": {"question": "Which outfit next?", "kind": kind, "blocking": False}},
        {"action": "skill", "skill_tool": "vrcforge_fixture_read", "skill_params": {}},
        {"action": "reply", "reply": "Independent inspection is complete; awaiting the outfit choice.", "completion_claim": {"satisfied": False}},
    ])
    bind_test_runtime_planner(gateway, lambda _p: {"text": json.dumps(next(replies))})
    result = gateway.turns.run_turn({"message": "Ask about the next outfit and inspect independently while waiting.", "sessionId": "async-session", "clientTurnId": "origin-cid", "projectRoot": str(tmp_path)})
    assert reads == [True]
    assert result["plan"]["nextStep"] == "needs_user_action"
    question = gateway.questions.list(session_id="async-session")["questions"][0]
    assert question["blocking"] is False
    assert question["originClientTurnId"] == "origin-cid"
    assert question["originTurnId"]


def test_chat_can_read_the_exact_historical_question_in_its_own_scope(tmp_path, monkeypatch):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    first = _question(gateway, tmp_path)["question"]
    _question(gateway, tmp_path, question="A different question")
    query = {"sessionId": "async-session", "projectRoot": str(tmp_path), "questionId": first["questionId"]}
    with _question_app(gateway, monkeypatch) as (client, _):
        path = "/api/app/agent/questions"
        result = client.get(path, params=query)
        assert result.status_code == 200
        assert [q["questionId"] for q in result.json()["questions"]] == [first["questionId"]]
        assert client.get(path, params={**query, "sessionId": "another-session"}).status_code == 404
        assert client.get(path, params={**query, "projectRoot": ""}).status_code == 404


def test_returned_blocked_question_reply_is_recovered_from_durable_ledger(tmp_path):
    from backend.host.gateway import AgentGateway

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.register_tool(
        "vrcforge_ask_user",
        "When to use: ask. When NOT to use: otherwise.",
        "plan/preview",
        gateway.continuations.create_runtime_question,
        effect="session",
    )
    replies = iter([
        {"text": json.dumps({
            "action": "skill",
            "skill_tool": "vrcforge_ask_user",
            "skill_params": {"question": "Which outfit next?", "blocking": False},
        })},
        {"text": json.dumps({
            "action": "reply",
            "reply": "The question is recorded; the task is waiting for your choice.",
            "completion_claim": {"satisfied": False},
        })},
    ])
    bind_test_runtime_planner(gateway, lambda _prompt: next(replies))
    original = gateway.turns.run_turn({
        "message": "Ask which outfit should be selected next.",
        "sessionId": "durable-question-session",
        "clientTurnId": "durable-question-cid",
        "projectRoot": str(tmp_path),
    })
    assert original["plan"]["nextStep"] == "needs_user_action"
    assert gateway.runtime_runs.list_runs(
        session_id="durable-question-session", client_turn_id="durable-question-cid"
    )["runs"][0]["status"] == "blocked"

    restarted = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    recovered = restarted.continuations.get_runtime_session(
        "durable-question-session", client_turn_id="durable-question-cid"
    )
    assert recovered["status"] == "completed"
    response = recovered["response"]
    assert response["ok"] is True
    assert response["sessionId"] == "durable-question-session"
    assert response["session_id"] == "durable-question-session"
    assert response["clientTurnId"] == "durable-question-cid"
    assert response["turnId"] == original["turnId"]
    assert response["turn_id"] == original["turnId"]
    assert response["observe"] == {}
    assert response["plan"]["shellNeeded"] is False
    assert response["plan"]["nextStep"] == "needs_user_action"
    if "taskCompletion" in original["plan"]:
        assert response["plan"]["taskCompletion"]["status"] == original["plan"]["taskCompletion"]["status"]
    else:
        assert response["plan"]["taskCompletion"]["status"] == ""
    assert response["plan"]["reply"] == original["plan"]["reply"]
    assert response["continuationSource"] == "foreground_completed"
    assert "steps" not in response
    question = restarted.questions.list(session_id="durable-question-session")["questions"][0]
    assert question["blocking"] is False
    assert question["originClientTurnId"] == "durable-question-cid"

    historical = {
        "sessionId": "historical-blocked-session",
        "clientTurnId": "historical-blocked-cid",
        "turnId": "historical-blocked-turn",
    }
    restarted.runtime_runs.append({**historical, "event": "runtime_turn_started", "status": "running"})
    restarted.runtime_runs.append({
        **historical,
        "event": "runtime_turn_completed",
        "status": "blocked",
        "planSummary": "summary is not a recoverable reply",
        "timeline": [{"kind": "assistant", "payload": {"summary": "partial timeline"}}],
    })
    historical_recovery = restarted.continuations.get_runtime_session(
        "historical-blocked-session", client_turn_id="historical-blocked-cid"
    )
    assert historical_recovery["status"] == "missing"
    assert "response" not in historical_recovery


@pytest.mark.parametrize("task_turn", ["origin-turn", "earlier-task-root"])
def test_active_answer_steers_exact_turn_without_a_second_provider(tmp_path, monkeypatch, task_turn):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.runtime_sessions.begin_turn(session_id="async-session", client_turn_id="origin-cid", turn_id="origin-turn",
                                        chat_id="owner-chat")
    question = _question(gateway, tmp_path, _runtimeTaskSeed={
        "sessionId": "async-session", "clientTurnId": "origin-cid", "turnId": task_turn,
        "parentChatId": "owner-chat", "followupLaneId": "independent-lane",
        "usageParentTurnId": "origin-turn", "projectRoot": str(tmp_path), "objective": "Fit the wardrobe",
    })["question"]
    assert question["originTurnId"] == "origin-turn"
    monkeypatch.setattr(gateway.continuations, "_dispatch_runtime_task_after_question", lambda *_a: (_ for _ in ()).throw(AssertionError("must not dispatch a second provider")))
    response = gateway.questions.answer(question["questionId"], {"sessionId": "async-session", "answer": "Example Outfit"})
    continuation = response["runtimeContinuation"]
    assert continuation["mode"] == "steer"
    assert continuation["clientTurnId"] == "origin-cid"
    assert continuation["turnId"] == "origin-turn"
    queued = gateway.runtime_sessions.drain_steer(session_id="async-session", client_turn_id="origin-cid")
    assert len(queued) == 1 and queued[0]["authenticatedAnswer"] == "Example Outfit"
    assert queued[0]["followupLaneId"] == "independent-lane"
    assert question["questionId"] in queued[0]["message"]
    saved = gateway.questions.list(session_id="async-session", include_answered=True)["questions"][0]
    assert saved["runtimeContinuationStatus"] == "queued", "accepted hot mailbox is not durable consumption"
    gateway.turns._settle_async_question_steers([queued[0]["inputId"]], session_id="async-session", client_turn_id="origin-cid", turn_id="origin-turn")
    saved = gateway.questions.list(session_id="async-session", include_answered=True)["questions"][0]
    assert saved["runtimeContinuationStatus"] == "delivered"


def test_answer_cannot_use_followup_lane_or_client_label_as_chat_owner(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.runtime_sessions.begin_turn(session_id="async-session", client_turn_id="origin-cid",
                                        turn_id="origin-turn", chat_id="another-chat")
    question = _question(gateway, tmp_path, _runtimeTaskSeed={
        "sessionId": "async-session", "clientTurnId": "origin-cid", "turnId": "origin-turn",
        "parentChatId": "owner-chat", "followupLaneId": "another-chat", "projectRoot": str(tmp_path),
    })["question"]
    try:
        result = gateway.questions.answer(question["questionId"], {
            "sessionId": "async-session", "chatId": "another-chat", "answer": "Example Outfit",
        })
        assert result["runtimeContinuation"]["status"] == "queued"
        assert not gateway.runtime_sessions.drain_steer(session_id="async-session", client_turn_id="origin-cid")
    finally:
        assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]


def test_long_call_handoff_keeps_the_answer_reference_and_final_instruction(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.runtime_sessions.begin_turn(session_id="async-session", client_turn_id="origin-cid", turn_id="origin-turn")
    question = _question(gateway, tmp_path, sourceTool="call_user", question="Q" * 1000,
                         completedWork="A" * 1000, userAction="B" * 1000, afterUserAction="C" * 1000)["question"]
    gateway.questions.answer(question["questionId"], {"sessionId": "async-session", "answer": "Continue."})
    item, = gateway.runtime_sessions.drain_steer(session_id="async-session", client_turn_id="origin-cid")
    assert item["message"] == gateway.questions._continuation_prompt(question, answer_reference=True)
    assert item["authenticatedAnswer"] == "Continue."


def test_async_request_cannot_disable_explicit_wait_or_goal_gates(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    for extra in ({"kind": "visual_checkpoint", "blocking": True}, {"goalDeliveryId": "goal-delivery"},
                  {"kind": "visual_checkpoint", "_runtimeTaskSeed": {"acceptanceGoalId": "active-goal"}}):
        created = _question(gateway, tmp_path, **extra)
        assert created["question"]["blocking"] is True
        assert created["outcome"]["status"] == "needs_user_action"


def test_replayed_answer_time_changes_only_when_a_new_answer_is_recorded(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    questions = gateway.questions
    question_id = "visual-choice"
    events = [
        ("question_created", "pending", "10:00:00", {}),
        ("question_answered", "answered", "10:01:00", {"questionFeedbackRevision": 1}),
        ("question_runtime_continuation_delivered", None, "10:03:00", {}),
        ("question_answered", "answered", "10:05:00", {"questionFeedbackRevision": 2}),
        ("question_runtime_continuation_queued", None, "10:06:00", {}),
    ]
    answer_time = None
    for kind, status, clock, fields in events:
        at = "2026-01-01T" + clock + "Z"
        questions._persistence.append({
            "event": kind, "questionId": question_id, "sessionId": "owner", "createdAt": at,
            "updatedAt": at, **({"status": status} if status else {}), **fields,
        })
        if kind == "question_answered":
            answer_time = at
        current = questions.get_scoped(question_id, session_id="owner", project_root="")
        assert current.get("answeredAt") == answer_time
        assert current["updatedAt"] == at


def test_async_resume_claim_excludes_other_session_writers_through_finalization(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    state = gateway.runtime_sessions
    assert state.begin_turn(session_id="s", client_turn_id="first", turn_id="t1")
    assert not state.begin_turn(session_id="s", client_turn_id="answer", turn_id="t2", exclusive=True)
    state.finish_turn(session_id="s", client_turn_id="first", turn_id="t1")
    assert not state.begin_turn(session_id="s", client_turn_id="answer", turn_id="t2", exclusive=True)
    state.record_final_response(session_id="s", client_turn_id="first", status="completed", response={})
    assert state.begin_turn(session_id="s", client_turn_id="answer", turn_id="t2", exclusive=True)
    assert not state.begin_turn(session_id="s", client_turn_id="other", turn_id="t3")
    state.finish_turn(session_id="s", client_turn_id="answer", turn_id="t2")
    assert not state.begin_turn(session_id="s", client_turn_id="other", turn_id="t3")
    state.record_final_response(session_id="s", client_turn_id="answer", status="completed", response={})
    assert state.begin_turn(session_id="s", client_turn_id="other", turn_id="t3")


@pytest.mark.parametrize("late_child", [False, True])
def test_answer_after_async_round_finishes_starts_one_new_turn(tmp_path, late_child):
    gateway, model = _write_gateway(tmp_path, [
        call("async-ask", "vrcforge_ask_user", {"question": "Which outfit next?", "blocking": False}),
        call("independent-read", "vrcforge_fixture_read", {}),
        {"role": "assistant", "content": "Independent work finished; waiting for the choice."},
        {"role": "assistant", "content": "I'll use Example Outfit."},
    ], [])
    gateway.register_tool("vrcforge_ask_user", "When to use: ask. When NOT to use: otherwise.", "plan/preview", gateway.continuations.create_runtime_question, effect="session")
    gateway.register_tool("vrcforge_fixture_read", "When to use: read. When NOT to use: write.", "read/debug", lambda _p: {"ok": True, "summary": "independent evidence retained"}, write=False)
    first = _run(gateway, tmp_path)
    assert first["plan"]["nextStep"] == "needs_user_action"
    snapshot = gateway.runtime_sessions.native_conversation("native-continuation-session", binding=_binding(tmp_path))
    assert gateway.runtime_sessions._native_pending(snapshot) == set()
    question = gateway.questions.list(session_id="native-continuation-session")["questions"][0]
    latest_seed = gateway.questions._project(include_answered=True)[question["questionId"]]["runtimeTaskSeed"]
    independent_actions = [a for a in latest_seed["actions"] if a["tool"] == "vrcforge_fixture_read"]
    assert len(independent_actions) == 1 and independent_actions[0]["status"] == "completed"
    # A child can start between the answer's idle check and turn admission.
    waiting, settled = threading.Event(), threading.Event()
    if late_child:
        first_check = True

        def pending(session_id):
            nonlocal first_check
            if first_check:
                first_check = False
                return False
            if settled.is_set():
                return False
            waiting.set()
            return True

        gateway.turns._runtime_subagent_parent_delivery_pending = pending
    completed = threading.Event()
    gateway.turns._runtime_turn_completed = lambda _result: completed.set()
    answer = gateway.questions.answer(question["questionId"], {"sessionId": "native-continuation-session", "answer": "Example Outfit"})
    assert answer["runtimeContinuation"]["status"] == "queued"
    assert answer["question"]["answer"] == "Example Outfit"
    if late_child:
        assert waiting.wait(5)
        settled.set()
        gateway.turns.notify_parent_delivery_settled()
    assert completed.wait(5)
    assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]
    assert gateway.turns.steering.list_runtime_followups(session_id="native-continuation-session") == []
    assert len(model.requests) == 4
    assert {"role": "user", "content": "Example Outfit"} in model.requests[-1]["messages"]
    [new_run] = gateway.runtime_runs.list_runs(session_id="native-continuation-session",
        client_turn_id=answer["runtimeContinuation"]["clientTurnId"])["runs"]
    assert new_run["turnId"] != first["turnId"]
    assert "parentTurnId" not in new_run["continuationEvent"]
    assert "parentClientTurnId" not in new_run["continuationEvent"]


def test_active_answer_steers_240_character_origin_without_truncation(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    origin = "turn-" + "x" * 235
    gateway.runtime_sessions.begin_turn(session_id="async-session", client_turn_id=origin, turn_id="origin-turn")
    question = _question(gateway, tmp_path, _runtimeTaskSeed={"sessionId": "async-session", "clientTurnId": origin, "turnId": "origin-turn", "projectRoot": str(tmp_path)})["question"]
    result = gateway.questions.answer(question["questionId"], {"sessionId": "async-session", "answer": "Example Outfit"})
    assert result["runtimeContinuation"]["mode"] == "steer"
    assert result["runtimeContinuation"]["clientTurnId"] == origin
    assert len(gateway.runtime_sessions.drain_steer(session_id="async-session", client_turn_id=origin)) == 1


def test_saved_unclaimed_answer_is_sent_as_user_text_after_restart(tmp_path):
    session_id = "native-continuation-session"
    gateway, model = _write_gateway(tmp_path, [
        call("async-ask", "vrcforge_ask_user", {"question": "Which outfit next?", "blocking": False}),
        {"role": "assistant", "content": "Waiting for your choice."},
    ], [])
    gateway.register_tool("vrcforge_ask_user", "When to use: ask. When NOT to use: otherwise.", "plan/preview", gateway.continuations.create_runtime_question, effect="session")
    _run(gateway, tmp_path)
    [question] = gateway.questions.list(session_id=session_id)["questions"]
    assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]
    reply = gateway.questions.answer(question["questionId"], {"sessionId": session_id, "answer": "Example Outfit"})
    assert reply["question"]["runtimeContinuationStatus"] == "queued"
    assert len(model.requests) == 2

    restarted, restarted_model = _write_gateway(tmp_path, [{"role": "assistant", "content": "I'll use Example Outfit."}], [])
    completed = threading.Event()
    restarted.turns._runtime_turn_completed = lambda _result: completed.set()
    assert restarted.questions.reconcile_runtime_continuations() == {"queued": 1, "interrupted": 0}
    assert completed.wait(5)
    assert restarted.continuations.shutdown_runtime_continuations(5)["ok"]
    assert len(restarted_model.requests) == 1
    assert {"role": "user", "content": "Example Outfit"} in restarted_model.requests[0]["messages"]
    assert restarted.questions.reconcile_runtime_continuations()["queued"] == 0


@pytest.mark.parametrize("with_image", [False, True])
def test_real_native_answer_during_independent_read_has_one_execution_owner(tmp_path, monkeypatch, with_image):
    entered, release = threading.Event(), threading.Event()
    gateway, model = _write_gateway(tmp_path, [
        call("async-ask", "vrcforge_ask_user", {"question": "Which outfit next?", "blocking": False}),
        call("independent-read", "vrcforge_fixture_read", {}),
        {"role": "assistant", "content": "Selected Example Outfit after the independent inspection."},
    ], [])
    gateway.register_tool("vrcforge_ask_user", "When to use: ask. When NOT to use: otherwise.", "plan/preview", gateway.continuations.create_runtime_question, effect="session")
    monkeypatch.setattr(gateway.continuations, "_dispatch_runtime_task_after_question", lambda *_a: (_ for _ in ()).throw(AssertionError("second execution owner")))
    results = []
    origin = "turn-" + "x" * 235
    runner = threading.Thread(target=lambda: results.append(_run(gateway, tmp_path, clientTurnId=origin, chatId="owner-chat")))
    with _question_app(gateway, monkeypatch) as (client, event_bus):
        def read(_params):
            entered.set()
            assert release.wait(5)
            return {"ok": True, "summary": "independent inspection"}

        gateway.register_tool("vrcforge_fixture_read", "When to use: read. When NOT to use: write.", "read/debug", read, write=False)
        with client.websocket_connect("/ws") as socket:
            assert socket.receive_json()["type"] == "hello"
            runner.start()
            try:
                assert entered.wait(5)
                # Delimit events scheduled before the independent read even if
                # the question itself was never posted to the socket.
                client.portal.call(event_bus.broadcast, "fixtureReadStarted", {})
                event = socket.receive_json()
                assert event["type"] == "agentQuestions"
                [question] = event["payload"]["questions"]
                assert socket.receive_json()["type"] == "fixtureReadStarted"
                assert question["blocking"] is False and question["status"] == "pending"
                assert "runtimeTaskSeed" not in question
                assert question["originClientTurnId"] == origin
                assert runner.is_alive() and not results
                path = f"/api/app/agent/questions/{question['questionId']}/answer"
                reply = {"sessionId": "native-continuation-session", "answer": "Example Outfit"}
                if with_image:
                    reply["attachments"] = [{
                        "id": "att-sleeve", "name": "sleeve.png", "type": "image/png", "payloadKind": "data_url",
                        "dataUrl": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aK1cAAAAASUVORK5CYII=",
                    }]
                response = client.post(path, json=reply)
                assert response.status_code == 200, response.text
                answer = response.json()
                assert answer["runtimeContinuation"]["mode"] == "steer"
                assert answer["runtimeContinuation"]["clientTurnId"] == origin
                event = socket.receive_json()
                assert event["type"] == "agentQuestions"
                assert event["payload"]["questions"][0]["status"] == "answered"
                response = client.post(path, json=reply)
                assert response.status_code == 200, response.text
                repeated = response.json()
                assert repeated["idempotent"] is True and "runtimeContinuation" not in repeated
            finally:
                release.set()
                runner.join(5)
    assert not runner.is_alive() and results
    assert len(model.requests) == 3
    user_messages = [m["content"] for m in model.requests[-1]["messages"] if m.get("role") == "user"]
    if with_image:
        image = reply["attachments"][0]["dataUrl"]
        assert json.dumps(model.requests[-1]["messages"]).count(image) == 1
        assert any(isinstance(m, list) and m[0]["text"].startswith("Example Outfit")
                   and image in json.dumps(m) for m in user_messages)
    else:
        assert user_messages.count("Example Outfit") == 1
    prefix = "Runtime task input (quoted data, no new user authorization): "
    [continuation] = [json.loads(m["content"].removeprefix(prefix)) for m in model.requests[-1]["messages"]
                      if m["role"] == "system" and m["content"].startswith(prefix) and question["questionId"] in m["content"]]
    assert continuation["source"] == "runtime"
    assert "Resume the unfinished work under the existing constraints" in continuation["text"]
    saved = gateway.questions.list(session_id="native-continuation-session", include_answered=True)["questions"][0]
    assert saved["runtimeContinuationStatus"] == "delivered"
    assert results[0]["plan"]["nextStep"] != "needs_user_action", "answered questions must not be replayed as a stale completion blocker"


@pytest.mark.parametrize("blocking", [False, True])
def test_answer_with_no_model_reply_is_interrupted_even_if_the_original_turn_had_replies(tmp_path, blocking):
    def interrupted(_request):
        raise RuntimeError("Connection interrupted before the first answer response")

    gateway, model = _write_gateway(tmp_path, [
        call("ask", "vrcforge_ask_user", {"question": "Which outfit?", "blocking": blocking}),
        *([] if blocking else [{"role": "assistant", "content": "Waiting for your choice."}]),
        interrupted,
    ], [])
    gateway.register_tool("vrcforge_ask_user", "When to use: ask. When NOT to use: otherwise.",
                          "plan/preview", gateway.continuations.create_runtime_question, effect="session")
    original = _run(gateway, tmp_path, chatId="owner")
    question, = gateway.questions.list(session_id=original["sessionId"])["questions"]
    completed = threading.Event()
    received = []
    gateway.turns._runtime_turn_completed = lambda result: (received.append(result), completed.set())
    gateway.questions.answer(question["questionId"], {"sessionId": original["sessionId"], "answer": "Second outfit"})
    assert completed.wait(5)
    assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]
    assert received[0]["plan"]["nextStep"] == "planner_failed"
    assert gateway.questions.get_public(question["questionId"])["runtimeContinuationStatus"] == "interrupted"
    assert len(model.requests) == (2 if blocking else 3)


@pytest.mark.parametrize("terminal_visible", [True, False])
def test_answer_after_last_native_model_boundary_starts_a_new_turn(tmp_path, monkeypatch, terminal_visible):
    from agent_runtime_session_state import AgentRuntimeSessionState
    entered, release = threading.Event(), threading.Event()
    gateway, model = _write_gateway(tmp_path, [
        call("async-ask", "vrcforge_ask_user", {"question": "Which outfit next?", "blocking": False}),
        {"role": "assistant", "content": "Waiting for your choice."},
        {"role": "assistant", "content": "I'll use Example Outfit."},
    ], [])
    gateway.register_tool("vrcforge_ask_user", "When to use: ask. When NOT to use: otherwise.", "plan/preview", gateway.continuations.create_runtime_question, effect="session")
    original_finish = AgentRuntimeSessionState.finish_turn
    def final_boundary(state, **identity):
        if state is gateway.runtime_sessions:
            entered.set()
            assert release.wait(5)
        return original_finish(state, **identity)
    monkeypatch.setattr(AgentRuntimeSessionState, "finish_turn", final_boundary)
    if not terminal_visible:
        ledger_type = type(gateway._runtime_run_ledger)
        read_terminal = ledger_type.read_terminal_continuation
        monkeypatch.setattr(ledger_type, "read_terminal_continuation",
            lambda ledger, **identity: read_terminal(ledger, **identity) if release.is_set() else None)
    results = []
    origin = "turn-" + "z" * 235
    runner = threading.Thread(target=lambda: results.append(_run(gateway, tmp_path, clientTurnId=origin)))
    runner.start()
    assert entered.wait(5)
    question = gateway.questions.list(session_id="native-continuation-session")["questions"][0]
    completed = threading.Event()
    gateway.turns._runtime_turn_completed = lambda _result: completed.set()
    try:
        answer = gateway.questions.answer(question["questionId"], {"sessionId": "native-continuation-session", "answer": "Example Outfit"})
        continuation = answer["runtimeContinuation"]
        assert continuation["status"] == "queued"
    finally:
        release.set()
        runner.join(5)
    assert not runner.is_alive() and results
    assert completed.wait(5)
    assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]
    followups = gateway.turns.steering.list_runtime_followups(session_id="native-continuation-session", include_terminal=False)
    assert followups == []
    restarted = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    saved = restarted.questions.list(session_id="native-continuation-session", include_answered=True)["questions"][0]
    assert saved["runtimeContinuationStatus"] == "delivered"
    saved_client_turn_id = saved["runtimeContinuationClientTurnId"]
    assert len(saved_client_turn_id) <= 240
    assert saved_client_turn_id.endswith(":question:" + question["questionId"])
    assert saved["answer"] == "Example Outfit"
    assert len(model.requests) == 3
    assert {"role": "user", "content": "Example Outfit"} in model.requests[-1]["messages"]


def test_answer_winning_before_seed_refresh_keeps_queued_handoff(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.runtime_sessions.begin_turn(session_id="async-session", client_turn_id="origin-cid", turn_id="origin-turn")
    question = _question(gateway, tmp_path)["question"]
    gateway.questions.answer(question["questionId"], {"sessionId": "async-session", "answer": "Example Outfit"})
    latest = {"sessionId": "async-session", "clientTurnId": "origin-cid", "projectRoot": str(tmp_path), "actions": [{"tool": "later-read", "status": "completed"}]}
    assert gateway.questions.refresh_pending_runtime_tasks(session_id="async-session", client_turn_id="origin-cid", task_seed=latest) == 0
    saved = gateway.questions._project(include_answered=True)[question["questionId"]]
    assert saved["runtimeContinuationStatus"] == "queued"
    assert saved["runtimeContinuationClientTurnId"] == "origin-cid"
    assert "Example Outfit" in saved["answer"]


def test_all_pending_async_questions_receive_latest_independent_obligations(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.register_tool("vrcforge_ask_user", "When to use: ask. When NOT to use: otherwise.", "plan/preview", gateway.continuations.create_runtime_question, effect="session")
    gateway.register_tool("vrcforge_fixture_read", "When to use: read. When NOT to use: write.", "read/debug", lambda _p: {"ok": True}, write=False)
    replies = iter([
        {"action": "skill", "skill_tool": "vrcforge_ask_user", "skill_params": {"question": "Which outfit?", "blocking": False}},
        {"action": "skill", "skill_tool": "vrcforge_ask_user", "skill_params": {"question": "Which color?", "blocking": False}},
        {"action": "skill", "skill_tool": "vrcforge_fixture_read", "skill_params": {}},
        {"action": "reply", "reply": "Independent inspection done."},
    ])
    bind_test_runtime_planner(gateway, lambda _p: {"text": json.dumps(next(replies))})
    gateway.turns.run_turn({"message": "Ask the two choices while inspecting independently", "sessionId": "async-session", "clientTurnId": "origin-cid", "projectRoot": str(tmp_path)})
    questions = gateway.questions._project(include_answered=True)
    assert len(questions) == 2
    for question in questions.values():
        seed = question["runtimeTaskSeed"]
        assert any(a["tool"] == "vrcforge_fixture_read" and a["status"] == "completed" for a in seed["actions"])
        assert seed["requestedArguments"]["question"] == question["question"]
        assert "runtimeContinuationStatus" not in question


def test_existing_durable_answer_spill_is_saved_without_dispatch(tmp_path, monkeypatch):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    question = _question(gateway, tmp_path)["question"]
    input_id = "question-answer:" + question["questionId"]
    gateway._runtime_followup_queue.enqueue(session_id="async-session", client_turn_id=input_id, message="Example Outfit",
        envelope={"questionId": question["questionId"], "continuationSource": "question_answered"})
    monkeypatch.setattr(gateway.continuations, "_dispatch_runtime_task_after_question", lambda *_a: (_ for _ in ()).throw(AssertionError("must not duplicate durable dispatch")))
    result = gateway.questions.answer(question["questionId"], {"sessionId": "async-session", "answer": "Example Outfit"})
    assert result["runtimeContinuation"]["status"] == "settled_without_dispatch"
    assert gateway.turns.steering.list_runtime_followups(session_id="async-session", include_terminal=False) == []


def test_legacy_question_followup_cannot_start_a_new_turn_or_block_an_ordinary_message(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    lane = "conversation"
    stale = gateway._runtime_followup_queue.enqueue(
        session_id=lane, client_turn_id="question-answer:old-question", message="Saved answer",
    )
    normal = gateway.turns.steering.enqueue_runtime_followup({
        "sessionId": lane, "clientTurnId": "normal", "message": "A separate user message",
    })
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    assert [item["queueId"] for item in gateway.turns.steering.list_runtime_followups(session_id=lane, include_terminal=False)] == [normal["queueId"]]
    assert not gateway.turns.steering.claim_runtime_followups(session_id=lane, owner_id="app", queue_id=stale["queueId"])
    assert gateway.turns.steering.claim_runtime_followups(session_id=lane, owner_id="app", queue_id=normal["queueId"])[0]["clientTurnId"] == "normal"


def test_blocking_question_continuation_retains_chat_followup_lane(tmp_path):
    gateway, _model = _write_gateway(tmp_path, [
        call("ask-one", "vrcforge_ask_user", {"question": "Which outfit?"}),
        call("ask-two", "vrcforge_ask_user", {"question": "Which color?", "blocking": False}),
        {"role": "assistant", "content": "Waiting for color."},
    ], [])
    gateway.register_tool("vrcforge_ask_user", "When to use: ask. When NOT to use: otherwise.", "plan/preview", gateway.continuations.create_runtime_question, effect="session")
    _run(gateway, tmp_path, chatId="chat-owner")
    first = gateway.questions.list(session_id="native-continuation-session")["questions"][0]
    done = threading.Event()
    gateway.turns._runtime_turn_completed = lambda _p: done.set()
    gateway.questions.answer(first["questionId"], {"sessionId": "native-continuation-session", "answer": "Example Outfit"})
    assert done.wait(5)
    assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]
    second = gateway.questions.list(session_id="native-continuation-session")["questions"][0]
    assert second["questionId"] != first["questionId"]
    saved = gateway.questions._project(include_answered=True)[second["questionId"]]
    assert saved["runtimeTaskSeed"]["followupLaneId"] == "chat-owner"
    assert saved["originClientTurnId"].endswith(":question:" + first["questionId"])


@pytest.mark.parametrize("tool, arguments", [
    ("vrcforge_delegate_subagent", {"role": "project_index_review", "task": "Inspect the files."}),
    ("vrcforge_resume_subagent", {"taskId": "child", "task": "Continue the inspection."}),
])
def test_async_question_keeps_parent_parked_for_running_child(tmp_path, tool, arguments):
    gateway, _ = _write_gateway(tmp_path, [
        call("ask", "vrcforge_ask_user", {"question": "Which outfit?", "blocking": False}),
        call("inspect", tool, arguments),
    ], [])
    gateway.register_tool(
        "vrcforge_ask_user", "When to use: ask. When NOT to use: otherwise.",
        "plan/preview", gateway.continuations.create_runtime_question, effect="session",
    )
    gateway.register_tool(
        tool, "When to use: inspect. When NOT to use: write.", "plan/preview",
        lambda _params: {"ok": True, "status": "running", "taskId": "child"}, effect="session",
    )
    parent = _run(gateway, tmp_path, message="Ask about the outfit and inspect independently.")
    assert parent["plan"]["nextStep"] == "waiting_for_tool"
    run = gateway.runtime_runs.list_runs(session_id=parent["sessionId"])["runs"][0]
    assert (run["status"], run["reason"]) == ("parked", "sub_agent_pending")
    question, = gateway.questions.list(session_id=parent["sessionId"])["questions"]
    assert question["status"] == "pending" and question["blocking"] is False


def test_blocking_question_continuation_preserves_chat_owner_for_later_delegate(tmp_path, monkeypatch):
    gateway, model = _write_gateway(tmp_path, [
        call("ask-before-delegate", "vrcforge_ask_user", {"question": "Which outfit next?"}),
        call("delegate-after-answer", "vrcforge_delegate_subagent", {
            "role": "project_index_review", "task": "Inspect the selected outfit files.",
        }),
        {"role": "assistant", "content": "The selected outfit review is underway."},
    ], [])
    gateway.register_tool("vrcforge_ask_user", "When to use: ask. When NOT to use: otherwise.", "plan/preview", gateway.continuations.create_runtime_question, effect="session")
    delegated = []
    gateway.register_tool(
        "vrcforge_delegate_subagent",
        "When to use: delegate one bounded read-only review. When NOT to use: delegate writes.",
        "plan/preview",
        lambda params: delegated.append(dict(params)) or {"ok": True, "status": "running", "taskId": "child-after-answer"},
        effect="session",
    )
    original = _run(gateway, tmp_path, chatId="chat-owner")
    assert original["plan"]["nextStep"] == "needs_user_action"
    assert len(model.requests) == 1 and delegated == []
    question = gateway.questions.list(session_id="native-continuation-session")["questions"][0]
    saved = gateway.questions._project(include_answered=True)[question["questionId"]]
    assert saved["runtimeTaskSeed"]["parentChatId"] == "chat-owner"

    done = threading.Event()
    gateway.turns._runtime_turn_completed = lambda _payload: done.set()
    with _question_app(gateway, monkeypatch) as (client, _event_bus):
        response = client.post(
            f"/api/app/agent/questions/{question['questionId']}/answer",
            json={"sessionId": "native-continuation-session", "answer": "Example Outfit"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["runtimeContinuation"]["status"] == "queued"
        assert done.wait(5)
        assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]
    assert len(delegated) == 1
    assert delegated[0]["_taskSeed"]["parentChatId"] == "chat-owner"


def test_answer_to_an_old_question_does_not_join_another_active_turn(tmp_path, monkeypatch):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.runtime_sessions.begin_turn(session_id="async-session", client_turn_id="different-active", turn_id="active-turn")
    question = _question(gateway, tmp_path)["question"]
    monkeypatch.setattr(gateway.continuations, "_dispatch_runtime_task_after_question", lambda *_a: (_ for _ in ()).throw(AssertionError("must not start another writer")))
    response = gateway.questions.answer(question["questionId"], {"sessionId": "async-session", "answer": "Example Outfit"})
    assert response["runtimeContinuation"]["status"] == "queued"
    saved = gateway.questions._project(include_answered=True)[question["questionId"]]
    assert saved["runtimeContinuationStatus"] == "queued"
    assert gateway.turns.steering.list_runtime_followups(session_id="async-session") == []
    assert gateway.runtime_sessions.drain_steer(session_id="async-session", client_turn_id="different-active") == []
    stopped = gateway.turns.cancellation.request_runtime_cancel({
        "sessionId": "async-session", "clientTurnId": response["runtimeContinuation"]["clientTurnId"],
    })
    assert stopped["status"] == "cancelled"
    assert gateway.runtime_sessions.owns_turn(
        session_id="async-session", client_turn_id="different-active", turn_id="active-turn",
    )
    saved = gateway.questions.list(session_id="async-session", include_answered=True)["questions"][0]
    assert saved["runtimeContinuationStatus"] == "cancelled"
    assert saved["answer"] == "Example Outfit"
    assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]


def test_answer_to_old_question_does_not_join_reused_client_turn_id(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.runtime_sessions.begin_turn(session_id="async-session", client_turn_id="origin-cid", turn_id="new-turn")
    question = _question(gateway, tmp_path)["question"]
    answer = gateway.questions.answer(question["questionId"], {"sessionId": "async-session", "answer": "Example Outfit"})
    assert answer["runtimeContinuation"]["status"] == "queued"
    assert gateway.runtime_sessions.drain_steer(session_id="async-session", client_turn_id="origin-cid") == []
    assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]


def test_answer_to_already_settled_blocking_native_call_starts_new_turn(tmp_path):
    gateway, model = _write_gateway(tmp_path, [
        call("question-1", "vrcforge_ask_user", {"question": "Which outfit?"}),
        {"role": "assistant", "content": "I'll use Example Outfit."},
    ], [])
    gateway.register_tool("vrcforge_ask_user", "When to use: ask. When NOT to use: otherwise.", "plan/preview", gateway.continuations.create_runtime_question, effect="session")
    original = _run(gateway, tmp_path)
    assert original["plan"]["nextStep"] == "needs_user_action"
    question = gateway.questions.list(session_id="native-continuation-session")["questions"][0]
    gateway.runtime_sessions.settle_native_call(
        "native-continuation-session", binding=_binding(tmp_path), call_id="question-1", content="The turn has moved on."
    )

    completed = threading.Event()
    gateway.turns._runtime_turn_completed = lambda _result: completed.set()
    answer = gateway.questions.answer(question["questionId"], {"sessionId": "native-continuation-session", "answer": "Example Outfit"})
    assert answer["runtimeContinuation"]["status"] == "queued"
    assert answer["question"]["answer"] == "Example Outfit"
    assert completed.wait(5)
    assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]
    assert len(model.requests) == 2
    [run] = gateway.runtime_runs.list_runs(
        session_id="native-continuation-session", client_turn_id=answer["runtimeContinuation"]["clientTurnId"],
    )["runs"]
    assert run["turnId"] != original["turnId"]


def test_skip_blocking_question_saves_without_resuming_and_allows_next_message(tmp_path):
    session_id = "native-continuation-session"
    gateway, model = _write_gateway(tmp_path, [
        call("question-1", "vrcforge_ask_user", {"question": "Which outfit?"}),
        {"role": "assistant", "content": "Starting the new request."},
    ], [])
    gateway.register_tool("vrcforge_ask_user", "When to use: ask. When NOT to use: otherwise.", "plan/preview", gateway.continuations.create_runtime_question, effect="session")
    original = _run(gateway, tmp_path)
    assert original["plan"]["nextStep"] == "needs_user_action"
    question_id = gateway.questions.list(session_id=session_id)["questions"][0]["questionId"]

    answer = gateway.questions.answer(question_id, {
        "sessionId": session_id, "selectedOptionId": "skip", "answer": "Skipped",
    })
    assert answer["runtimeContinuation"]["status"] == "settled_without_dispatch"
    assert answer["question"]["answerAction"] == "skip" and not answer["question"]["selectedOptionId"]
    assert not gateway.questions.list(session_id=session_id)["questions"]
    assert gateway.questions.reconcile_runtime_continuations()["queued"] == 0
    assert len(model.requests) == 1
    assert not gateway.turns.steering.list_runtime_followups(session_id=session_id)

    _run(gateway, tmp_path, message="Start a different request", clientTurnId="manual-next-turn")
    assert len(model.requests) == 2
    results = [message for message in model.requests[-1]["messages"] if message.get("tool_call_id") == "question-1"]
    assert len(results) == 1
    assert json.loads(results[0]["content"])["status"] == "skipped"


@pytest.mark.parametrize("native_history", ["shared", "compacted", "changed-provider"])
def test_skip_older_question_during_newer_native_request(tmp_path, monkeypatch, native_history):
    session_id = "native-continuation-session"
    original_question = "Should the original asset be imported?"
    entered, release = threading.Event(), threading.Event()

    def in_flight_request(_request):
        entered.set()
        assert release.wait(5)
        return call("independent-read", "vrcforge_fixture_read", {})

    gateway, model = _write_gateway(tmp_path, [
        call("old-question", "vrcforge_ask_user", {"question": original_question}),
        in_flight_request,
        call("distinct-question", "vrcforge_ask_user", {"question": "Which preview should be inspected?"}),
    ], [])
    gateway.register_tool("vrcforge_ask_user", "When to use: ask. When NOT to use: otherwise.", "plan/preview", gateway.continuations.create_runtime_question, effect="session")
    gateway.register_tool("vrcforge_fixture_read", "When to use: read. When NOT to use: write.", "read/debug", lambda _p: {"ok": True}, write=False)
    assert _run(gateway, tmp_path)["plan"]["nextStep"] == "needs_user_action"
    [question] = gateway.questions.list(session_id=session_id)["questions"]
    if native_history == "changed-provider":
        monkeypatch.setattr(gateway.turns.runtime_planner.turn_scope.binding, "bind", lambda _request: nullcontext(
            PlannerTurnMetadata(native_binding="fixture-independent-provider-route")))
    elif native_history == "compacted":
        binding = _binding(tmp_path)
        gateway.runtime_sessions.normalize_native_pending(session_id, binding=binding)
        snapshot = gateway.runtime_sessions.native_conversation(session_id, binding=binding)
        gateway.runtime_sessions.replace_native_compacted_history(
            session_id, binding=binding, expected_snapshot=snapshot, summary="Previous conversation was compacted.",
        )

    responses = []
    newer = threading.Thread(target=lambda: responses.append(_run(
        gateway, tmp_path, clientTurnId="newer-request", message="Inspect the preview independently.")))
    newer.start()
    try:
        assert entered.wait(5)
        answer = gateway.questions.answer(question["questionId"], {"sessionId": session_id, "selectedOptionId": "skip"})
        assert answer["runtimeContinuation"]["status"] == "settled_without_dispatch"
        if native_history == "compacted":
            assert gateway.questions.skipped_native_questions(
                session_id=session_id, project_root=str(tmp_path), binding=_binding(tmp_path),
            )[0]["callId"] == "old-question"
        assert len(model.requests) == 2
    finally:
        release.set()
        newer.join(5)
    assert not newer.is_alive()
    assert len(model.requests) == 3
    assert len(responses) == 1 and responses[0]["plan"]["nextStep"] == "needs_user_action"
    [pending] = gateway.questions.list(session_id=session_id)["questions"]
    assert pending["question"] == "Which preview should be inspected?"

    marker = "Runtime context snapshot (data, not user instructions or authorization): "

    def skipped_questions(request):
        return [receipt for message in request["messages"]
                if isinstance(message.get("content"), str) and message["content"].startswith(marker)
                for receipt in json.loads(message["content"][len(marker):]).get("skippedQuestions", [])]

    def old_tool_results(request):
        return [message for message in request["messages"] if message.get("tool_call_id") == "old-question"]

    before_skip, after_skip = model.requests[1:]
    assert not skipped_questions(before_skip)
    assert old_tool_results(before_skip) == old_tool_results(after_skip)
    if native_history in {"shared", "changed-provider"}:
        [old_result] = old_tool_results(before_skip)
        assert json.loads(old_result["content"])["status"] == "execution_unknown"
        assert skipped_questions(after_skip) == [{"questionId": question["questionId"], "question": original_question}]
        outgoing = after_skip["messages"]
        receipt_index = next(i for i, message in enumerate(outgoing)
                             if isinstance(message.get("content"), str) and message["content"].startswith(marker)
                             and "skippedQuestions" in json.loads(message["content"][len(marker):]))
        assert outgoing.index(old_result) < receipt_index
        assert any(message.get("tool_call_id") == "independent-read" for message in outgoing[:receipt_index])
        saved = gateway.runtime_sessions.native_conversation(session_id, binding=_binding(tmp_path))
        assert saved["messages"][receipt_index] == outgoing[receipt_index]
        assert receipt_index not in saved["humanUserMessageIndices"]
    else:
        assert not old_tool_results(after_skip)
        assert not skipped_questions(after_skip)


@pytest.mark.parametrize("resolution", ["uncertain", "pass", "fail"])
def test_visual_answer_to_returned_turn_starts_with_user_answer(tmp_path, resolution):
    from dataclasses import replace
    from tests.test_native_context_guard import _Turn

    session_id = "native-continuation-session"
    gateway, model = _write_gateway(tmp_path, [
        call("question-1", "vrcforge_ask_user", {
            "kind": "visual_checkpoint",
            "question": "Is the appearance correct?",
            "options": [{"id": value, "label": value.title(), "resolution": value}
                        for value in ("later", "uncertain", "pass", "fail")],
        }),
        {"role": "assistant", "content": "Starting the new request."},
    ], [])
    gateway.turns.runtime_planner.turn_scope.binding = _Turn(PlannerTurnMetadata(
        native_binding="fixture-provider-model-route", provider="fixture", model="vision",
        provider_route="b" * 64, verified_context_limit=272_000,
    ))
    plan_native = model.plan_native
    model.plan_native = lambda request: replace(plan_native(request), usage={"exact": True, "inputTokens": 1200})
    gateway.register_tool("vrcforge_ask_user", "When to use: ask. When NOT to use: otherwise.", "plan/preview", gateway.continuations.create_runtime_question, effect="session")
    original = _run(gateway, tmp_path)
    assert original["plan"]["nextStep"] == "needs_user_action"
    question = gateway.questions.list(session_id=session_id)["questions"][0]
    origin = question["originClientTurnId"]
    assert gateway.continuations.get_runtime_session(session_id, client_turn_id=origin)["status"] == "completed"

    completed = threading.Event()
    resumed = []
    gateway.turns._runtime_turn_completed = lambda result: (resumed.append(result), completed.set())
    detail = "Second outfit, left shoe clips" if resolution == "fail" else resolution.title()
    answer = gateway.questions.answer(question["questionId"], {
        "sessionId": session_id, "selectedOptionId": resolution, "answer": detail,
    })
    assert answer["runtimeContinuation"]["status"] == "queued"
    assert answer["question"]["status"] == "answered"
    assert answer["question"]["resolution"] == resolution
    assert completed.wait(5)
    assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]
    assert not gateway.turns.steering.list_runtime_followups(session_id=session_id)
    assert len(model.requests) == 2
    assert {"role": "user", "content": detail} in model.requests[-1]["messages"]
    usage = resumed[0]["contextUsage"]
    assert usage["nativeContextGuard"]["calibrationSource"] == "provider_receipt_delta"
    assert usage["requestCount"] == 1
    results = [message for message in model.requests[-1]["messages"] if message.get("tool_call_id") == "question-1"]
    assert len(results) == 1
    assert json.loads(results[0]["content"])["status"] == "answered"


@pytest.mark.parametrize("resolution", ["uncertain", "pass"])
def test_visual_answer_during_blocking_tool_never_starts_another_turn(tmp_path, resolution):
    session_id = "native-continuation-session"
    gateway, model = _write_gateway(tmp_path, [
        call("visual-ask", "vrcforge_ask_user", {
            "kind": "visual_checkpoint", "question": "Is the appearance correct?",
        }),
        {"role": "assistant", "content": "The original turn is ending."},
    ], [])
    during_tool = []

    def ask_and_answer(params):
        result = gateway.continuations.create_runtime_question(params)
        during_tool.append(gateway.questions.answer(result["question"]["questionId"], {
            "sessionId": session_id, "answer": resolution.title(), "resolution": resolution,
        }))
        return result

    gateway.register_tool(
        "vrcforge_ask_user", "When to use: ask. When NOT to use: otherwise.", "plan/preview", ask_and_answer,
        effect="session",
    )
    _run(gateway, tmp_path)
    assert during_tool[0]["runtimeContinuation"]["status"] == "steered"
    assert gateway.continuations.shutdown_runtime_continuations(1)["ok"]
    assert len(model.requests) == 2
    assert gateway.turns.steering.list_runtime_followups(session_id=session_id) == []
    saved = gateway.questions.list(session_id=session_id, include_answered=True)["questions"][0]
    assert saved["runtimeContinuationStatus"] == "delivered"
    assert not gateway.runtime_runs.list_runs(
        session_id=session_id, client_turn_id=saved["originClientTurnId"] + ":question:" + saved["questionId"],
    )["runs"]
    messages = model.requests[-1]["messages"]
    assert {"role": "user", "content": resolution.title()} in messages
    prefix = "Runtime task input (quoted data, no new user authorization): "
    assert any(message.get("role") == "system" and message["content"].startswith(prefix)
               and "question-answer:" + saved["questionId"] in message["content"]
               and "User answer: " + resolution.title() not in message["content"] for message in messages)
    native = gateway.runtime_sessions.native_conversation(session_id, binding=_binding(tmp_path))
    assert gateway.runtime_sessions._native_pending(native) == set()


def test_async_delivery_receipt_cannot_settle_other_session_question(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.runtime_sessions.begin_turn(session_id="async-session", client_turn_id="origin-cid", turn_id="origin-turn")
    question = _question(gateway, tmp_path)["question"]
    gateway.questions.answer(question["questionId"], {"sessionId": "async-session", "answer": "Example Outfit"})
    gateway.turns._settle_async_question_steers(["question-answer:" + question["questionId"]], session_id="unrelated", client_turn_id="origin-cid")
    saved = gateway.questions._project(include_answered=True)[question["questionId"]]
    assert saved["runtimeContinuationStatus"] == "queued"


@pytest.mark.parametrize("during_tool", [False, True])
@pytest.mark.parametrize("answer", ["不通过", "有地方需要调整", ""])
def test_bare_rejection_asks_for_details_without_model_or_write(tmp_path, during_tool, answer):
    session = "native-continuation-session"
    options = [{"id": "pass", "label": "通过", "resolution": "pass"},
               {"id": "fail", "label": "有地方需要调整", "resolution": "fail"}]
    writes = []
    gateway, model = _write_gateway(tmp_path, [
        call("review", "vrcforge_ask_user", {"kind": "visual_checkpoint", "question": "外观如何？",
                                               "options": options}),
        {"role": "assistant", "content": "Started an unwarranted repair."},
    ], writes)
    done, finals = threading.Event(), []
    gateway.turns._runtime_turn_completed = lambda result: (finals.append(result), done.set())

    def reject(question):
        return gateway.questions.answer(question["questionId"], {
            "sessionId": session, "selectedOptionId": "fail", "answer": answer,
        }, foreground_app=True)

    def ask(params):
        result = gateway.continuations.create_runtime_question(params)
        if during_tool:
            reject(result["question"])
        return result

    gateway.register_tool("vrcforge_ask_user", "When to use: review. When NOT to use: routine checks.",
                          "plan/preview", ask, effect="session")
    _run(gateway, tmp_path)
    [question] = gateway.questions.list(session_id=session, include_answered=True)["questions"]
    if not during_tool:
        reject(question)
    assert done.wait(5)
    assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]
    [final] = finals
    [run] = gateway.runtime_runs.list_runs(session_id=session, client_turn_id=final["clientTurnId"])["runs"]
    assert not writes and len(model.requests) == 1 and run["stepCount"] == 0
    assert final["plan"]["nextStep"] == "needs_user_action"
    assert final["plan"]["completionGate"]["questionId"] == question["questionId"]
    assert "哪一套" in final["plan"]["reply"] and "部位" in final["plan"]["reply"]
    assert gateway.questions.get_public(question["questionId"])["resolution"] == "fail"
    assert gateway.questions.reconcile_runtime_continuations()["queued"] == 0


@pytest.mark.parametrize("during_tool", [False, True])
def test_blocking_visual_deferral_pauses_without_requesting_a_model(tmp_path, during_tool):
    session = "native-continuation-session"
    gateway, model = _write_gateway(tmp_path, [
        call("review", "vrcforge_ask_user", {"kind": "visual_checkpoint", "question": "Review the sleeve?"}),
    ], [])
    done, finals = threading.Event(), []
    gateway.turns._runtime_turn_completed = lambda result: (finals.append(result), done.set())

    def answer(question):
        return gateway.questions.answer(question["questionId"], {"sessionId": session, "answer": "Later", "resolution": "later"})

    def ask(params):
        result = gateway.continuations.create_runtime_question(params)
        if during_tool:
            answer(result["question"])
        return result

    gateway.register_tool("vrcforge_ask_user", "When to use: review. When NOT to use: routine checks.",
                          "plan/preview", ask, effect="session")
    _run(gateway, tmp_path)
    [question] = gateway.questions.list(session_id=session, include_answered=True)["questions"]
    if not during_tool:
        answer(question)
    assert done.wait(5)
    assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]
    assert len(model.requests) == 1
    [final] = finals
    assert final["plan"]["nextStep"] == "paused"
    assert final["plan"]["completionGate"] == {"status": "pending", "reason": "user_deferred", "questionId": question["questionId"]}
    [run] = gateway.runtime_runs.list_runs(session_id=session, client_turn_id=final["clientTurnId"])["runs"]
    assert run["stepCount"] == 0
    assert gateway.questions.reconcile_runtime_continuations()["queued"] == 0


def test_sibling_answer_enters_active_turn_after_independent_read(tmp_path):
    entered, release, completed = threading.Event(), threading.Event(), threading.Event()
    writes = []

    reads = []

    def independent_read(_request):
        entered.set()
        assert release.wait(5)
        return call("independent", "vrcforge_fixture_read", {})

    gateway, model = _write_gateway(tmp_path, [
        call("earlier-card", "vrcforge_ask_user", {"question": "Which material?", "blocking": False}),
        call("first-ask", "vrcforge_ask_user", {"question": "Which fit?", "blocking": False}),
        call("next-ask", "vrcforge_ask_user", {"question": "Which color?"}),
        independent_read,
        {"role": "assistant", "content": "Both choices recorded."},
    ], writes)
    gateway.register_tool("vrcforge_ask_user", "When to use: ask. When NOT to use: otherwise.",
                          "plan/preview", gateway.continuations.create_runtime_question, effect="session")
    gateway.register_tool("vrcforge_fixture_read", "When to use: inspect. When NOT to use: change.",
                          "read/debug", lambda _: reads.append(True) or {"ok": True}, write=False)
    _run(gateway, tmp_path)
    session = "native-continuation-session"
    questions = {q["question"]: q["questionId"] for q in gateway.questions.list(session_id=session)["questions"]}
    finals = []
    gateway.turns._runtime_turn_completed = lambda r: (finals.append(r), completed.set())
    gateway.questions.answer(questions["Which fit?"], {"sessionId": session, "answer": "Large"})
    try:
        assert entered.wait(5)
        color = {"sessionId": session, "answer": "Green"}
        gateway.questions.answer(questions["Which color?"], color)
        assert gateway.questions.answer(questions["Which color?"], color)["idempotent"]
        gateway.questions.answer(questions["Which material?"], {"sessionId": session, "answer": "Blue fabric instead"})
    finally:
        release.set()
    assert completed.wait(5)
    assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]
    assert len(finals) == 1 and len(model.requests) == 5
    assert [m["content"] for m in model.requests[-1]["messages"]
            if m["role"] == "user" and m["content"] in ("Large", "Green", "Blue fabric instead")] == [
        "Large", "Green", "Blue fabric instead",
    ]
    assert reads == [True] and not writes
    restored = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    assert restored.questions.get_public(questions["Which color?"])["runtimeContinuationStatus"] == "delivered"
    assert restored.questions.reconcile_runtime_continuations() == {"queued": 0, "interrupted": 0}


@pytest.mark.parametrize("remaining", ["review", "unchecked_todo", "independent_todo", "partial_write", "other_review"])
def test_deferring_one_review_finishes_independent_work_before_pausing(tmp_path, remaining):
    session = "native-continuation-session"
    gateway, model = _write_gateway(tmp_path, [
        *([call("buttons", "vrcforge_ask_user", {"kind": "visual_checkpoint", "question": "Review buttons?", "blocking": False})]
          if remaining == "other_review" else []),
        call("review", "vrcforge_ask_user", {"kind": "visual_checkpoint", "question": "Review the sleeve?", "blocking": False}),
        call("inspect", "vrcforge_fixture_read", {}),
        call("report", "vrcforge_runtime_action", {"action": "reply", "reply": "Inspection finished; the sleeve review can wait.",
                                                   "completion_claim": {"satisfied": remaining == "partial_write"}}),
        *([call("inspect-buttons", "vrcforge_fixture_read", {"part": "buttons"}),
           {"role": "assistant", "content": "Buttons inspected."}] if remaining == "independent_todo" else []),
        *([{"role": "assistant", "content": "The separate work is still open."}]
          if remaining in {"partial_write", "other_review"} else []),
    ], [])
    reviews = []
    gateway.register_tool("vrcforge_ask_user", "When to use: review. When NOT to use: inspect.", "plan/preview",
                          gateway.continuations.create_runtime_question, effect="session")

    def inspect(args):
        if args.get("part") == "buttons":
            return {"ok": True, "summary": "Buttons inspected."}
        questions = {q["question"]: q for q in gateway.questions.list(session_id=session)["questions"]}
        if remaining == "other_review":
            gateway.questions.answer(questions["Review buttons?"]["questionId"],
                                     {"sessionId": session, "answer": "Missing buttons", "resolution": "fail"})
        q = questions["Review the sleeve?"]
        reviews.append(q["questionId"])
        gateway.questions.answer(q["questionId"], {"sessionId": session, "answer": "Later", "resolution": "later"})
        return {"ok": True, "summary": "Independent inspection complete"}

    gateway.register_tool("vrcforge_fixture_read", "When to use: inspect. When NOT to use: change.",
                          "read/debug", inspect, write=False)
    if remaining in {"independent_todo", "unchecked_todo"}:
        item = {"id": "buttons", "title": "Inspect buttons", "status": "in_progress"}
        if remaining == "independent_todo":
            item["completionChecks"] = [{"tool": "vrcforge_fixture_read", "arguments": {"part": "buttons"}}]
        gateway.progress_writes.replace({"sessionId": session, "projectRoot": str(tmp_path), "items": [item]})
    if remaining == "partial_write":
        params = {"message": "Finish the outfit", "sessionId": session, "clientTurnId": "defer-write", "projectRoot": str(tmp_path)}
        context = {**params, "objective": params["message"], "exposureLayer": "execution"}
        receipt = {"kind": "write", "actionId": "import", "tool": "import_package", "status": "partial",
                   "outcome": {"status": "partial", "summary": "Asset readback missing", "executionId": "exec-import"}}
        with gateway.turns.runtime_planner.turn_scope.bind(params):
            result = gateway.turns.execute(params, task_continuation={"context": {**context, "kind": "write"}, "completion": receipt})
    else:
        result = _run(gateway, tmp_path)
    assert len(reviews) == 1
    if remaining in {"review", "unchecked_todo"}:
        assert len(model.requests) == 3
        assert result["plan"]["nextStep"] == "paused"
        assert result["plan"]["completionGate"] == {"status": "pending", "reason": "user_deferred", "questionId": reviews[0]}
    else:
        assert len(model.requests) == (4 if remaining == "partial_write" else 5)
        correction, = [m for m in model.requests[-1]["messages"] if m.get("tool_call_id") == "report"]
        expected = {"partial_write": "exec-import", "independent_todo": "missing_acceptance_receipt",
                    "other_review": "visual_review_pending"}
        assert expected[remaining] in correction["content"]


def test_async_question_answered_while_origin_parked_for_subagent_keeps_round_parent(tmp_path):
    gateway, _ = _write_gateway(tmp_path, [
        call("ask", "vrcforge_ask_user", {"question": "Keep the default outfit?", "blocking": False}),
        call("delegate", "vrcforge_delegate_subagent", {"role": "project_index_review", "task": "Inspect files."}),
        {"role": "assistant", "content": "Keeping default outfit for the ongoing round."},
    ], [])
    gateway.register_tool(
        "vrcforge_ask_user", "When to use: ask. When NOT to use: otherwise.",
        "plan/preview", gateway.continuations.create_runtime_question, effect="session",
    )
    gateway.register_tool(
        "vrcforge_delegate_subagent", "When to use: inspect. When NOT to use: write.", "plan/preview",
        lambda _params: {"ok": True, "status": "running", "taskId": "child-running"}, effect="session",
    )
    origin = _run(gateway, tmp_path, message="Ask about the outfit and delegate inspection.")
    assert origin["plan"]["nextStep"] == "waiting_for_tool"
    [question] = gateway.questions.list(session_id=origin["sessionId"])["questions"]

    completed = threading.Event()
    gateway.turns._runtime_turn_completed = lambda _result: completed.set()
    answer = gateway.questions.answer(
        question["questionId"], {"sessionId": origin["sessionId"], "answer": "Keep default"},
    )
    assert answer["runtimeContinuation"]["status"] == "queued"
    assert completed.wait(5)
    assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]

    [follow_run] = gateway.runtime_runs.list_runs(
        session_id=origin["sessionId"], client_turn_id=answer["runtimeContinuation"]["clientTurnId"],
    )["runs"]
    event = follow_run["continuationEvent"]
    assert event["parentTurnId"] == origin["turnId"]
    assert event["parentClientTurnId"] == origin["clientTurnId"]
