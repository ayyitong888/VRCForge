"""Answer dispatch order and recovery at native turn boundaries."""
from threading import Event

from tests.test_native_runtime_continuations import _run, _write_gateway
from tests.test_native_runtime_gateway import call


SESSION = "native-continuation-session"
FINAL = {"role": "assistant", "content": "Done."}


def _ask(key):
    return call(key, "vrcforge_ask_user", {"question": key + "?", "blocking": False})


def _gateway(path, replies):
    gateway, model = _write_gateway(path, replies, [])
    gateway.register_tool(
        "vrcforge_ask_user", "When to use: ask. When NOT to use: otherwise.", "plan/preview",
        gateway.continuations.create_runtime_question, effect="session",
    )
    return gateway, model


def _user_messages(request):
    return [row["content"] for row in request["messages"] if row["role"] == "user"]


def test_later_answer_worker_waits_for_earliest_answer_before_admission(tmp_path, monkeypatch):
    gateway, model = _gateway(tmp_path, [_ask("B"), _ask("A"), FINAL, FINAL, FINAL])
    _run(gateway, tmp_path)
    questions = {q["question"]: q["questionId"] for q in gateway.questions.list(session_id=SESSION)["questions"]}
    first, second = questions["A?"], questions["B?"]
    started, release, second_scheduled, completed = Event(), Event(), Event(), Event()
    claim = gateway.questions.claim_runtime_continuation
    condition = gateway.continuations._runtime_continuation_condition
    wait = condition.wait

    def pause_first(question_id, **kwargs):
        if question_id == first:
            started.set()
            assert release.wait(5)
        return claim(question_id, **kwargs)

    def observe_wait(*args, **kwargs):
        if started.is_set() and not release.is_set():
            second_scheduled.set()
        return wait(*args, **kwargs)

    monkeypatch.setattr(gateway.questions, "claim_runtime_continuation", pause_first)
    monkeypatch.setattr(condition, "wait", observe_wait)
    gateway.turns._runtime_turn_completed = lambda _: (completed.set(), second_scheduled.set())
    try:
        gateway.questions.answer(first, {"sessionId": SESSION, "answer": "First"})
        assert started.wait(5)
        gateway.questions.answer(second, {"sessionId": SESSION, "answer": "Second"})
        # Let the second worker reach the session slot before the first can claim it.
        assert second_scheduled.wait(5)
    finally:
        release.set()
    assert completed.wait(5)
    assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]
    assert [_user_messages(req) for req in model.requests[3:]] == [["First", "Second"]]
    assert all(gateway.questions.get_public(q)["runtimeContinuationStatus"] == "delivered" for q in (first, second))


def test_answer_receipt_io_failure_does_not_repeat_confirmed_steer_on_restart(tmp_path, monkeypatch):
    def answer(_):
        question, = gateway.questions.list(session_id=SESSION)["questions"]
        sent = gateway.questions.answer(question["questionId"], {"sessionId": SESSION, "answer": "Blue"})
        assert sent["runtimeContinuation"]["status"] == "steered"
        return FINAL

    gateway, model = _gateway(tmp_path, [_ask("Choice"), answer, FINAL])
    append = gateway.questions._persistence.append

    def unavailable(event):
        if event.get("event") == "question_runtime_continuation_delivered":
            raise OSError("Question journal temporarily unavailable")
        return append(event)

    monkeypatch.setattr(gateway.questions._persistence, "append", unavailable)
    result = _run(gateway, tmp_path, chatId="owner")
    question, = gateway.questions.list(session_id=SESSION, include_answered=True)["questions"]
    assert result["consumedSteerInputIds"] == ["question-answer:" + question["questionId"]]
    assert _user_messages(model.requests[-1]) == ["Blue"]
    assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]
    restored, fresh = _gateway(tmp_path, [FINAL])
    restored.questions.reconcile_runtime_continuations()
    assert restored.continuations.shutdown_runtime_continuations(5)["ok"]
    assert restored.questions.get_public(question["questionId"])["runtimeContinuationStatus"] == "delivered"
    assert not fresh.requests
    assert result["plan"]["nextStep"] == "done"


def test_budget_pause_preserves_an_answer_accepted_on_the_last_request(tmp_path):
    def answer(_):
        question, = gateway.questions.list(session_id=SESSION)["questions"]
        sent = gateway.questions.answer(question["questionId"], {"sessionId": SESSION, "answer": "Green"})
        assert sent["runtimeContinuation"]["status"] == "steered"
        return FINAL

    gateway, model = _gateway(tmp_path, [_ask("Choice"), answer, FINAL])
    completed = Event()
    gateway.turns._runtime_turn_completed = lambda _: completed.set()
    result = _run(gateway, tmp_path, maxAgenticTurns=2, chatId="owner")
    assert result["plan"]["nextStep"] == "paused" and not result.get("consumedSteerInputIds")
    question, = gateway.questions.list(session_id=SESSION, include_answered=True)["questions"]
    assert question["status"] == "answered"
    assert completed.wait(5)
    assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]
    assert [_user_messages(req) for req in model.requests[2:]] == [["Green"]]
    assert gateway.questions.get_public(question["questionId"])["runtimeContinuationStatus"] == "delivered"
