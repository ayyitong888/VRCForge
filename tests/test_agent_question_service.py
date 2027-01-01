from __future__ import annotations

import threading
import json
import os
from pathlib import Path

import pytest

from agent_question_service import (
    AgentQuestionPersistence,
    AgentQuestionPersistencePorts,
    AgentQuestionScopePorts,
    AgentQuestionService,
    AgentQuestionServiceError,
    GoalQuestionResolutionPort,
    QUESTION_INPUT_SCHEMA,
    RuntimeQuestionResolutionPort,
)
from backend.tasks.visual_feedback import needs_clarification

HANDOFF = {
    "completedWork": "Opened the setup window.",
    "userAction": "Select Apply once.",
    "afterUserAction": "Verify the resulting setup.",
}


def _summarize(value: str, limit: int) -> str:
    return " ".join(value.split())[:limit]


def _service(root: Path, lock: threading.RLock, resolved: list[tuple[str, str]]) -> AgentQuestionService:
    return AgentQuestionService(
        AgentQuestionPersistence(
            AgentQuestionPersistencePorts(
                log_path=lambda: root / "agent-questions.jsonl",
                shared_state_lock=lock,
                redact=lambda value: value,
            )
        ),
        AgentQuestionScopePorts(
            normalize_path=lambda value: value.strip().replace("/", "\\").casefold(),
            summarize=_summarize,
            redact_goal_persistence=lambda value: str(value).replace("secret", "[redacted]"),
        ),
        GoalQuestionResolutionPort(
            resolve=lambda question_id, continuation_prompt: resolved.append((question_id, continuation_prompt))
            or {"ok": True, "questionId": question_id}
        ),
    )


def test_retired_tool_loop_pause_is_read_only_history_and_does_not_block(tmp_path: Path) -> None:
    original = os.environ.get("VRCFORGE_OLD_LOOP_QUESTION_REPLAY")
    old = json.loads(Path(original).read_text(encoding="utf-8-sig"))["questions"][0] if original else {
        "event": "question_created", "questionId": "legacy-pause", "status": "pending",
        "sourceTool": "runtime_tool_loop", "blocking": True, "question": "Runtime diagnostic",
        "sessionId": "session", "projectRoot": r"E:\Project", "originClientTurnId": "turn",
    }
    answered = {**old, "questionId": "answered", "event": "question_answered",
                "status": "answered", "answer": "Genuine recorded answer"}
    live = {**old, "questionId": "live", "sourceTool": "vrcforge_ask_user", "question": "Genuine question"}
    service = _service(tmp_path, threading.RLock(), [])
    service.log_path.write_text("".join(json.dumps(row) + "\n" for row in [old, answered, live]), encoding="utf-8")
    before = service.log_path.read_bytes()
    scope = {"session_id": old["sessionId"], "project_root": old["projectRoot"]}
    assert [row["questionId"] for row in service.list(limit=0, include_answered=True, keep_active=True, **scope)["questions"]] == ["live"]
    history = {row["questionId"]: row for row in service.list(include_answered=True, **scope)["questions"]}
    retired = history[old["questionId"]]
    assert retired["retiredLoopPause"] is True
    assert retired["status"] == "cancelled" and not retired["needsUserAction"]
    assert retired["originClientTurnId"] == old["originClientTurnId"]
    assert "question" not in retired and "options" not in retired
    assert history["answered"]["answer"] == "Genuine recorded answer"
    with pytest.raises(AgentQuestionServiceError, match="stopped"):
        service.answer(old["questionId"], {**scope, "answer": "continue"})
    assert service.log_path.read_bytes() == before


def test_question_service_is_a_narrow_independent_owner(tmp_path: Path) -> None:
    source = (Path(__file__).parents[1] / "agent_question_service.py").read_text(encoding="utf-8")
    for forbidden in ("from agent_gateway", "import agent_gateway", "AGENT_GATEWAY", "getattr(", "_host", "_impl", "sys.modules"):
        assert forbidden not in source

    service = _service(tmp_path, threading.RLock(), [])
    assert service.log_path == tmp_path / "agent-questions.jsonl"


def test_question_projection_only_replays_new_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock = threading.RLock()
    writer = _service(tmp_path, lock, [])
    reader = _service(tmp_path, lock, [])
    first = writer.create({"question": "First", "options": ["One", "Two"]})["question"]
    assert first["purpose"] == "decision"
    original_loads = json.loads
    parsed = []

    def counted_loads(source, *args, **kwargs):
        event = original_loads(source, *args, **kwargs)
        if "event" in event:
            parsed.append(event["event"])
        return event

    monkeypatch.setattr(json, "loads", counted_loads)
    reader.list()["questions"][0]["options"][0]["label"] = "Changed by caller"
    assert reader.list()["questions"][0]["options"][0]["label"] == "One"
    assert parsed == []

    writer.answer(first["questionId"], {"answer": "One"})
    parsed.clear()
    assert reader.list()["questions"] == []
    assert reader.list(include_answered=True)["questions"][0]["answer"] == "One"
    assert parsed == ["question_answered"]

    replacement = tmp_path / "replacement.jsonl"
    replacement.write_text(
        '{"event":"question_created","questionId":"replacement","status":"pending","question":"New file"}',
        encoding="utf-8",
    )
    replacement.replace(reader.log_path)
    assert [row["questionId"] for row in reader.list(include_answered=True)["questions"]] == ["replacement"]
    assert reader.list()["questions"][0]["question"] == "New file"
    with reader.log_path.open("ab") as stream:
        stream.write(b'\n{"event":"question_created","questionId":"torn"')
    assert [row["questionId"] for row in reader.list()["questions"]] == ["replacement"]
    with reader.log_path.open("ab") as stream:
        stream.write(b',"status":"pending","question":"Complete after restart"}\n')
    assert {row["questionId"] for row in reader.list()["questions"]} == {"replacement", "torn"}


def test_question_checkpoint_replays_only_active_seed_and_new_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock = threading.RLock()
    service = _service(tmp_path, lock, [])
    history_seed = {"sessionId": "s", "taskId": "old", "_nativeConversation": {"history": "archived-" * 150_000}}
    active_seed = {"sessionId": "s", "taskId": "live", "_nativeConversation": {"history": "live-" * 150_000}}
    events = [
        {"event": "question_created", "status": "pending", "questionId": "old", "runtimeTaskSeed": history_seed},
        {"event": "question_answered", "status": "answered", "questionId": "old", "answer": "accepted"},
        {"event": "question_runtime_continuation_delivered", "questionId": "old", "runtimeContinuationStatus": "delivered"},
        {"event": "question_created", "status": "pending", "questionId": "live", "runtimeTaskSeed": active_seed},
    ]
    service.log_path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    projected = service._project(include_answered=True)
    assert "_nativeConversation" not in projected["old"]["runtimeTaskSeed"]
    checkpoint_path = service.log_path.with_suffix(".projection.json")
    checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    assert checkpoint_path.stat().st_size < 8_192
    assert set(checkpoint["seedOffsets"]) == {"live"}

    answer = {"event": "question_answered", "status": "answered", "questionId": "live", "answer": "continue",
              "runtimeContinuationStatus": "queued"}
    with service.log_path.open("a", encoding="utf-8") as journal:
        journal.write(json.dumps(answer) + "\n")

    parsed = []
    original_loads = json.loads

    def track_read(source, *args, **kwargs):
        event = original_loads(source, *args, **kwargs)
        if "event" in event:
            parsed.append((event["questionId"], event["event"]))
        return event

    monkeypatch.setattr(json, "loads", track_read)
    restarted = _service(tmp_path, lock, [])
    assert restarted._project(include_answered=True)["live"]["runtimeTaskSeed"] == active_seed
    assert parsed == [("live", "question_created"), ("live", "question_answered")]

    assert restarted.claim_runtime_continuation("live")
    restarted.record_runtime_continuation("live", "delivered")
    assert "_nativeConversation" not in restarted._project(include_answered=True)["live"]["runtimeTaskSeed"]
    parsed.clear()
    after_delivery = _service(tmp_path, lock, [])
    assert after_delivery._project(include_answered=True)["live"]["answer"] == "continue"
    assert parsed == []
    assert checkpoint_path.stat().st_size < 8_192

    # The same inode can grow after an in-place edit. Its saved prefix must
    # still end at the original boundary before the reader can resume at EOF.
    last_line = service.log_path.read_bytes().splitlines(keepends=True)[-1]
    updated_at = json.loads(last_line)["updatedAt"].encode()
    edited_line = last_line.replace(b'"delivered"', b'"cancelled"').replace(updated_at, b"x" * len(updated_at))
    with service.log_path.open("r+b") as journal:
        journal.seek(-len(last_line), os.SEEK_END)
        journal.write(edited_line)
        journal.write(b'{"event":"question_created","questionId":"new","status":"pending"}\n')
    assert _service(tmp_path, lock, [])._project(include_answered=True)["live"]["runtimeContinuationStatus"] == "cancelled"


def test_question_skipped_native_receipt_retains_binding_without_replay(tmp_path: Path) -> None:
    lock = threading.RLock()
    service = _service(tmp_path, lock, [])
    created = service.create({"question": "Which outfit?", "sessionId": "s", "_runtimeTaskSeed": {
        "sessionId": "s", "_nativeCallId": "ask-call", "_nativeConversation": {"binding": "s", "history": "private"},
    }})["question"]
    question_id = created["questionId"]
    answer = service.answer(question_id, {"selectedOptionId": "skip"})
    assert "runtimeNativeSkipBinding" not in answer["question"]
    restarted = _service(tmp_path, lock, [])
    assert restarted.skipped_native_questions(session_id="s", project_root="", binding="s") == [
        {"callId": "ask-call", "questionId": question_id, "question": "Which outfit?"},
    ]
    assert "_nativeConversation" not in restarted._project(include_answered=True)[question_id]["runtimeTaskSeed"]
    assert restarted.skipped_native_questions(session_id="s", project_root="", binding="other") == []


@pytest.mark.parametrize(("source", "seed", "notify"), [
    ("", {"requestedTool": "vrcforge_ask_user", "agentName": "desktop-agent"}, True),
    ("", {"requestedTool": "vrcforge_ask_user", "agentName": "sub-agent"}, False),
    ("call_user", {"requestedTool": "vrcforge_call_user", "agentName": "sub-agent"}, False),
    ("call_user", {}, True),
    ("", {}, False),
])
def test_question_notification_uses_the_requesting_agent(tmp_path: Path, source, seed, notify):
    service = _service(tmp_path, threading.RLock(), [])
    question = service.create({
        "question": "Keep the current outfit?", "sessionId": "session",
        "blocking": False, "sourceTool": source, "_runtimeTaskSeed": seed,
        "notifyOnCreate": not notify, **HANDOFF,
    })["question"]
    assert question["notifyOnCreate"] is notify


def test_question_notification_urgency_comes_from_runtime_wait_not_caller_label(tmp_path: Path) -> None:
    service = _service(tmp_path, threading.RLock(), [])
    ordinary = service.create({
        "question": "Optional feedback", "sessionId": "external-session",
        "sourceTool": "call_user", "needsUserAction": True, **HANDOFF,
    })["question"]
    assert ordinary["needsUserAction"] is False
    blocked = service.create({
        "question": "Please inspect before continuing", "sessionId": "runtime-session",
        "_runtimeTaskSeed": {"taskId": "task-a", "sessionId": "runtime-session"},
    })["question"]
    assert blocked["needsUserAction"] is True
    assert "runtimeTaskSeed" not in blocked
    qid = blocked["questionId"]
    service.record_runtime_continuation(qid, "claimed")
    current = next(q for q in service.list(include_answered=True)["questions"] if q["questionId"] == qid)
    assert current["needsUserAction"] is False
    service.record_runtime_continuation(qid, "delivered")
    current = next(q for q in service.list(include_answered=True)["questions"] if q["questionId"] == qid)
    assert current["needsUserAction"] is True
    service.answer(qid, {"answer": "Done"})
    current = next(q for q in service.list(include_answered=True)["questions"] if q["questionId"] == qid)
    assert current["needsUserAction"] is False


def test_question_service_preserves_scope_and_answer_exactly_once(tmp_path: Path) -> None:
    shared_lock = threading.RLock()
    from datetime import datetime, timedelta, timezone
    from backend.host.gateway import AgentGateway

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    store = gateway.goal._store
    goal = store.create({"title": "Choose a proof", "chatId": "session-a",
                         "wakeAt": (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()})
    _, delivery = store.wake(goal["goalId"])
    def open_service():
        fixture = _service(tmp_path, shared_lock, [])
        return AgentQuestionService(fixture._persistence, fixture._scope, gateway.questions._goal_resolution)
    first, second = open_service(), open_service()

    created = first.create(
        {
            "question": "Choose a proof",
            "options": [
                {"id": "a", "label": "Actual", "value": "Run actual proof"},
                {"id": "b", "label": "Browser", "value": "Run browser proof"},
            ],
            "sessionId": "session-a",
            "projectRoot": "D:/ProjectA",
            "goalDeliveryId": delivery["deliveryId"],
        }
    )
    question_id = str(created["question"]["questionId"])

    store.block_delivery_for_question(delivery["deliveryId"], question_id)

    try:
        second.answer(question_id, {"sessionId": "session-b", "projectRoot": "D:/ProjectA"})
    except AgentQuestionServiceError as exc:
        assert exc.status_code == 404
        assert "session" in str(exc)
    else:  # pragma: no cover - the assertion above is the behavior under test.
        raise AssertionError("cross-session Question answer was accepted")

    answered = first.answer(
        question_id,
        {"sessionId": "session-a", "projectRoot": "d:\\projecta", "selectedOptionId": "a", "answer": "secret proof"},
    )
    repeated = second.answer(question_id, {"sessionId": "session-a", "projectRoot": "D:/ProjectA"})

    assert answered["question"]["answer"] == "[redacted] proof"
    assert repeated["idempotent"] is True
    assert answered["goalDelivery"]["delivery"]["status"] == "interrupted"
    assert answered["goalDelivery"]["delivery"]["revision"] == repeated["goalDelivery"]["delivery"]["revision"]
    assert [event["deliveryId"] for event in store._events()
            if event.get("event") == "goal_delivery_question_answered"] == [delivery["deliveryId"]]
    records = [
        line
        for line in (tmp_path / "agent-questions.jsonl").read_text(encoding="utf-8").splitlines()
        if '"event": "question_answered"' in line
    ]
    assert len(records) == 1
    assert first.list(session_id="session-a", project_root="D:/ProjectA")["count"] == 0
    assert first.list(session_id="session-a", project_root="D:/ProjectA", include_answered=True)["count"] == 1


@pytest.mark.parametrize("selection,answer", [
    ("custom", "工程里面有"),
    ("skip", "跳过此问题"),
    ("", "工程里面有"),
    ("option-1", ""),
])
def test_question_answer_accepts_custom_skip_and_declared_choices(tmp_path, selection, answer):
    service = _service(tmp_path, threading.RLock(), [])
    question = service.create({
        "question": "要保留的面捕目前在哪里？", "sessionId": "s", "projectRoot": "D:/fixture/project",
        "options": [{"id": "option-1", "label": "工程里面有"}, {"id": "option-2", "label": "稍后提供"}],
    })["question"]
    request = {"sessionId": "s", "projectRoot": "D:/fixture/project",
               "selectedOptionId": selection, "answer": answer}
    result = service.answer(question["questionId"], request)
    assert result["question"]["status"] == "answered"
    assert result["question"]["answer"] == (answer or "工程里面有")
    assert result["question"]["selectedOptionId"] == (selection if selection == "option-1" else "")
    assert result["question"]["answerAction"] == ("option" if selection == "option-1" else selection or "custom")
    assert service.answer(question["questionId"], request)["idempotent"] is True


@pytest.mark.parametrize("with_options", [True, False])
def test_question_rejects_unknown_option_without_saving_answer(tmp_path, with_options):
    service = _service(tmp_path, threading.RLock(), [])
    question = service.create({"question": "Where is it?", "options": ["Here", "Elsewhere"] if with_options else []})["question"]
    before = service.log_path.read_bytes()
    with pytest.raises(AgentQuestionServiceError, match="does not belong"):
        service.answer(question["questionId"], {"selectedOptionId": "another-question-option", "answer": "Here"})
    assert service.log_path.read_bytes() == before


@pytest.mark.parametrize("selection", ["custom", "skip"])
def test_visual_custom_or_skip_does_not_infer_acceptance_from_text(tmp_path, selection):
    service = _service(tmp_path, threading.RLock(), [])
    question = service.create({
        "kind": "visual_checkpoint", "question": "Does this pass?",
        "options": [{"id": "pass", "label": "Pass", "resolution": "pass"},
                    {"id": "fail", "label": "Fail", "resolution": "fail"}],
    })["question"]
    if selection == "skip":
        with pytest.raises(AgentQuestionServiceError, match="cannot record a visual resolution"):
            service.answer(question["questionId"], {"selectedOptionId": selection, "resolution": "pass"})
    result = service.answer(question["questionId"], {"selectedOptionId": selection, "answer": "Pass"})
    assert result["question"]["status"] == "answered"
    assert result["question"]["resolution"] == ""


def test_goal_visual_defer_closes_question_and_delivers_without_accepting(tmp_path: Path) -> None:
    resolutions: list[tuple[str, str]] = []
    service = _service(tmp_path, threading.RLock(), resolutions)
    values = {
        "kind": "visual_checkpoint",
        "question": "Does the avatar preview pass the visual gate?",
        "options": [
            {"id": "pass", "label": "Pass", "resolution": "pass"},
            {"id": "fail", "label": "Fail", "resolution": "fail"},
            {"id": "uncertain", "label": "Uncertain", "resolution": "uncertain"},
            {"id": "later", "label": "Later", "resolution": "later"},
        ],
        "sessionId": "visual-session",
        "projectRoot": "D:/ProjectA",
        "goalDeliveryId": "visual-delivery",
        "sourceTool": "call_user",
        **HANDOFF,
    }
    created = service.create(values)
    duplicate = service.create(values)
    question_id = str(created["question"]["questionId"])
    assert created["question"]["kind"] == "visual_checkpoint"
    assert duplicate["deduplicated"] is True
    assert duplicate["question"]["questionId"] == question_id

    deferred = service.answer(
        question_id,
        {
            "sessionId": "visual-session",
            "projectRoot": "D:/ProjectA",
            "resolution": "later",
            "answer": "The screenshot is ambiguous.",
        },
    )
    assert deferred["question"]["status"] == "answered"
    assert deferred["question"]["resolution"] == "later"
    assert len(resolutions) == 1
    assert resolutions[0][0] == question_id
    assert "It does not approve the preview." in resolutions[0][1]
    assert "The screenshot is ambiguous." in resolutions[0][1]
    assert '"event": "question_answered"' in (tmp_path / "agent-questions.jsonl").read_text(encoding="utf-8")

    passed = service.answer(
        question_id,
        {
            "sessionId": "visual-session",
            "projectRoot": "D:/ProjectA",
            "selectedOptionId": "pass",
            "answer": "Pass",
        },
    )
    assert passed["idempotent"] is True
    assert passed["question"]["status"] == "answered"
    assert passed["question"]["resolution"] == "later"


def test_legacy_full_owned_pass_label_settles_and_repeats_idempotently(tmp_path: Path) -> None:
    service = _service(tmp_path, threading.RLock(), [])
    question = service.create({
        "kind": "visual_checkpoint",
        "question": "Confirm the original visual design.",
        "options": [
            {"id": "option-1", "label": "通过：这是需要保留的原装设计", "value": "通过：这是需要保留的原装设计"},
            {"id": "option-2", "label": "不通过：这处是穿模，需要修整", "value": "不通过：这处是穿模，需要修整"},
            {"id": "option-3", "label": "看不清／不确定，需要局部近景", "value": "看不清／不确定，需要局部近景"},
        ],
        "sessionId": "s",
    })["question"]
    qid = question["questionId"]
    # Replays the exact persisted pre-fix card payload: owned option ID plus full label.
    payload = {"sessionId": "s", "selectedOptionId": "option-1", "answer": "通过：这是需要保留的原装设计"}
    passed = service.answer(qid, payload)
    assert passed["question"]["status"] == "answered"
    assert passed["question"]["resolution"] == "pass"
    repeated = service.answer(qid, payload)
    assert repeated["idempotent"] is True
    events = [
        json.loads(line)
        for line in (tmp_path / "agent-questions.jsonl").read_text(encoding="utf-8").splitlines()
        if '"questionId": "' + qid + '"' in line
    ]
    assert sum(event.get("event") == "question_answered" for event in events) == 1


def test_legacy_pending_feedback_with_same_pass_option_can_be_settled(tmp_path: Path) -> None:
    service = _service(tmp_path, threading.RLock(), [])
    question = service.create({
        "kind": "visual_checkpoint", "question": "Confirm the original visual design.",
        "options": [
            {"id": "option-1", "label": "通过：这是需要保留的原装设计"},
            {"id": "option-2", "label": "不通过：这处是穿模，需要修整"},
        ], "sessionId": "s",
    })["question"]
    qid = question["questionId"]
    # Pre-fix app persisted this exact choice as feedback while leaving it pending.
    service._persistence.append({
        "event": "question_feedback", "questionId": qid, "status": "pending",
        "answer": "通过：这是需要保留的原装设计", "selectedOptionId": "option-1",
        "questionFeedbackRevision": 1,
    })
    payload = {"sessionId": "s", "selectedOptionId": "option-1", "answer": "通过：这是需要保留的原装设计"}
    answered = service.answer(qid, payload)
    assert answered["question"]["status"] == "answered"
    assert answered["question"]["resolution"] == "pass"
    assert service.answer(qid, payload)["idempotent"] is True
    records = [json.loads(line) for line in (tmp_path / "agent-questions.jsonl").read_text(encoding="utf-8").splitlines()]
    assert sum(event.get("event") == "question_answered" and event.get("questionId") == qid for event in records) == 1


@pytest.mark.parametrize("resolution", ["fail", "uncertain"])
def test_visual_fail_and_uncertain_close_question_without_acceptance(tmp_path: Path, resolution) -> None:
    dispatched: list[tuple[str, dict, str]] = []
    service = AgentQuestionService(
        AgentQuestionPersistence(AgentQuestionPersistencePorts(
            log_path=lambda: tmp_path / "agent-questions.jsonl",
            shared_state_lock=threading.RLock(), redact=lambda value: value,
        )),
        AgentQuestionScopePorts(
            normalize_path=lambda value: value,
            summarize=_summarize,
            redact_goal_persistence=lambda value: value,
        ),
        GoalQuestionResolutionPort(resolve=lambda _question_id, _prompt: None),
        RuntimeQuestionResolutionPort(
            resolve=lambda question_id, seed, prompt: dispatched.append((question_id, dict(seed), prompt)) or {"ok": True},
        ),
    )
    question = service.create({
        "kind": "visual_checkpoint", "question": "Inspect the capture", "sessionId": "s",
        "_runtimeTaskSeed": {"taskId": "task-a", "sessionId": "s"},
        "options": [
            {"id": "pass", "label": "Pass", "resolution": "pass"},
            {"id": "fail", "label": "Fail", "resolution": "fail"},
            {"id": "uncertain", "label": "Uncertain", "resolution": "uncertain"},
        ],
    })["question"]
    qid = question["questionId"]
    answer = {"sessionId": "s", "selectedOptionId": resolution, "answer": resolution.title()}
    submitted = service.answer(qid, answer)
    assert submitted["question"]["status"] == "answered"
    assert submitted["question"]["resolution"] == resolution
    assert submitted["question"]["runtimeQuestionFeedbackPending"] is True
    duplicate = service.answer(qid, answer)
    assert duplicate["idempotent"] is True
    assert len(dispatched) == 1
    assert dispatched[0][1]["_authenticatedQuestionFeedbackPending"] is True
    assert ("No specific defect was described." if resolution == "fail" else "unassessed, not rejected") in dispatched[0][2]


def test_question_schema_exposes_structured_visual_resolution() -> None:
    option_schema = QUESTION_INPUT_SCHEMA["properties"]["options"]["items"]["anyOf"][1]["properties"]
    assert option_schema["resolution"]["enum"] == ["pass", "fail", "uncertain", "later"]


def test_visual_checkpoint_rejects_inferred_or_unknown_resolution(tmp_path: Path) -> None:
    service = _service(tmp_path, threading.RLock(), [])
    created = service.create({"kind": "visual_checkpoint", "question": "Inspect the preview", "sessionId": "s"})
    with pytest.raises(AgentQuestionServiceError, match="Unsupported visual checkpoint resolution"):
        service.answer(created["question"]["questionId"], {"sessionId": "s", "answer": "Looks okay", "resolution": "unknown"})
    feedback = service.answer(created["question"]["questionId"], {"sessionId": "s", "answer": "Looks okay"})
    assert feedback["question"]["status"] == "answered"
    assert feedback["question"]["resolution"] == ""


@pytest.mark.parametrize(("answer", "expected_answer", "clarification"), [
    ("", "Needs adjustment", True),
    ("Needs adjustment", "Needs adjustment", True),
    ("The lower body is missing", "The lower body is missing", False),
])
def test_visual_fail_choice_persists_feedback_and_clarification_state_across_reload(
    tmp_path: Path, answer: str, expected_answer: str, clarification: bool,
) -> None:
    lock = threading.RLock()
    service = _service(tmp_path, lock, [])
    created = service.create({
        "kind": "visual_checkpoint", "question": "Inspect the appearance.", "sessionId": "s",
        "options": [
            {"id": "pass", "label": "Pass", "resolution": "pass"},
            {"id": "fail", "label": "Needs adjustment", "resolution": "fail"},
        ],
    })["question"]
    payload = {"sessionId": "s", "selectedOptionId": "fail", "answer": answer}
    answered = service.answer(created["questionId"], payload)["question"]
    reloaded = _service(tmp_path, lock, []).list(session_id="s", include_answered=True)["questions"][0]
    assert answered["resolution"] == reloaded["resolution"] == "fail"
    assert answered["answer"] == reloaded["answer"] == expected_answer
    assert needs_clarification(answered) is clarification
    assert needs_clarification(reloaded) is clarification


def test_visual_checkpoint_settle_only_records_superseded_fail_without_dispatch(tmp_path: Path) -> None:
    dispatches: list[str] = []
    service = AgentQuestionService(
        AgentQuestionPersistence(AgentQuestionPersistencePorts(
            log_path=lambda: tmp_path / "agent-questions.jsonl",
            shared_state_lock=threading.RLock(), redact=lambda value: value,
        )),
        AgentQuestionScopePorts(
            normalize_path=lambda value: value,
            summarize=_summarize,
            redact_goal_persistence=lambda value: value,
        ),
        GoalQuestionResolutionPort(resolve=lambda _question_id, _prompt: None),
        RuntimeQuestionResolutionPort(
            resolve=lambda question_id, _seed, _prompt: dispatches.append(question_id) or {"status": "queued"},
        ),
    )
    question = service.create({
        "kind": "visual_checkpoint", "question": "Inspect the old preview", "sessionId": "s",
        "_runtimeTaskSeed": {"sessionId": "s", "taskId": "old-task"},
    })["question"]
    qid = str(question["questionId"])
    service._persistence.append({
        "event": "question_feedback", "questionId": qid, "status": "pending",
        "answer": "The old preview needs repair.", "questionFeedbackRevision": 1,
    })
    service.record_runtime_continuation(qid, "interrupted", error="superseded by a later foreground turn")
    settled = service.answer(qid, {
        "sessionId": "s", "resolution": "fail", "settleOnly": True,
        "answer": "Rejected; repair was handled in the later turn.",
    })
    assert settled["question"]["status"] == "answered"
    assert settled["question"]["resolution"] == "fail"
    assert settled["question"]["runtimeContinuationStatus"] == "settled_without_dispatch"
    assert dispatches == []
    repeated = service.answer(qid, {"sessionId": "s", "resolution": "fail", "settleOnly": True})
    assert repeated["idempotent"] is True
    assert dispatches == []


def test_question_dedup_is_call_user_scoped_and_persists_source(tmp_path: Path) -> None:
    service = _service(tmp_path, threading.RLock(), [])
    params = {"question": "Confirm once", "sessionId": "s", "sourceTool": "call_user", **HANDOFF}
    first = service.create(params)
    second = service.create(params)
    legacy = service.create({"question": "Confirm once", "sessionId": "s"})
    assert second["deduplicated"] is True
    assert legacy["question"]["questionId"] != first["question"]["questionId"]
    assert '"sourceTool": "call_user"' in (tmp_path / "agent-questions.jsonl").read_text(encoding="utf-8")


def test_runtime_question_reuses_only_the_same_pending_choice_and_capture(tmp_path):
    service = _service(tmp_path, threading.RLock(), [])
    params = {"sessionId": "s", "kind": "visual_checkpoint", "question": "Which look?", "blocking": False,
              "_runtimeTaskSeed": {"requestedTool": "vrcforge_ask_user", "turnId": "t", "clientTurnId": "c"},
              "_validatedVisualEvidence": {"reviewedVisualReceiptIds": ["t:capture1"]}, "options": ["Blue", "Red"]}
    original = service.create(params)["question"]["questionId"]
    assert service.create(params)["question"]["questionId"] == original
    assert service.create({**params, "options": ["Black", "White"]})["question"]["questionId"] != original
    assert service.create({**params, "_validatedVisualEvidence": {"reviewedVisualReceiptIds": ["t:capture2"]}})["question"]["questionId"] != original


def test_reposting_an_old_pending_handoff_keeps_its_question_id(tmp_path: Path) -> None:
    service = _service(tmp_path, threading.RLock(), [])
    legacy = {
        "event": "question_created", "questionId": "old-question", "status": "pending",
        "sourceTool": "call_user", "question": "Confirm once", "sessionId": "s",
    }
    service._persistence.append(legacy)
    stored = service.list(session_id="s")["questions"][0]
    assert stored["questionId"] == "old-question" and "userActionSummary" not in stored

    result = service.create({"sourceTool": "call_user", "question": "Confirm once", "sessionId": "s", **HANDOFF})
    assert result["deduplicated"] is True
    assert result["question"]["questionId"] == "old-question"
    assert _service(tmp_path, threading.RLock(), []).list(session_id="s")["questions"][0]["userActionSummary"] == HANDOFF


@pytest.mark.parametrize("verdict", [{"answer": "Please inspect this image."}, {"selectedOptionId": "fail"}])
def test_visual_feedback_attachment_reaches_runtime_without_resolving_acceptance(tmp_path: Path, verdict) -> None:
    dispatched: list[tuple[str, dict, str]] = []
    service = AgentQuestionService(
        AgentQuestionPersistence(AgentQuestionPersistencePorts(
            log_path=lambda: tmp_path / "agent-questions.jsonl",
            shared_state_lock=threading.RLock(), redact=lambda value: value,
        )),
        AgentQuestionScopePorts(
            normalize_path=lambda value: value,
            summarize=_summarize,
            redact_goal_persistence=lambda value: value,
        ),
        GoalQuestionResolutionPort(resolve=lambda _question_id, _prompt: None),
        RuntimeQuestionResolutionPort(
            resolve=lambda question_id, seed, prompt: dispatched.append((question_id, dict(seed), prompt)) or {"ok": True},
        ),
    )
    created = service.create({
        "kind": "visual_checkpoint", "sourceTool": "call_user",
        "question": "Inspect the preview", "sessionId": "s", "projectRoot": "D:/P",
        "_runtimeTaskSeed": {"sessionId": "s", "taskId": "task-1"},
        **HANDOFF,
    })
    feedback = service.answer(created["question"]["questionId"], {
        "sessionId": "s", "projectRoot": "D:/P", **verdict,
        "attachments": [{"name": "preview.png", "payloadHash": "a" * 64, "payloadKind": "vault_file"}],
    })
    assert feedback["question"]["status"] == "answered"
    assert feedback["question"]["runtimeQuestionFeedbackPending"] is True
    assert dispatched[0][1]["_authenticatedUserAttachments"][0]["payloadHash"] == "a" * 64
    assert "_visualClarification" not in dispatched[0][1]
    assert '"event": "question_answered"' in (tmp_path / "agent-questions.jsonl").read_text(encoding="utf-8")
    replayed: list[dict] = []
    restarted = AgentQuestionService(
        service._persistence, service._scope, GoalQuestionResolutionPort(resolve=lambda _id, _prompt: None),
        RuntimeQuestionResolutionPort(resolve=lambda _id, seed, _prompt: replayed.append(dict(seed)) or {"ok": True}),
    )
    assert restarted.reconcile_runtime_continuations()["queued"] == 1
    assert replayed[0]["_authenticatedUserAttachments"][0]["payloadHash"] == "a" * 64
    assert service.claim_runtime_continuation(created["question"]["questionId"]) is True


def test_question_service_allows_free_text_and_rejects_single_option_or_empty_answer(tmp_path: Path) -> None:
    service = _service(tmp_path, threading.RLock(), [])
    created = service.create({"question": "Describe the proof", "sessionId": "s"})
    question_id = str(created["question"]["questionId"])
    answered = service.answer(question_id, {"sessionId": "s", "answer": "A bounded answer"})
    assert answered["question"]["answer"] == "A bounded answer"

    with pytest.raises(AgentQuestionServiceError, match="at least two"):
        service.create({"question": "Pick one", "options": ["Only one"]})

    second = service.create({"question": "Answer required", "sessionId": "s"})
    with pytest.raises(AgentQuestionServiceError, match="answer is required"):
        service.answer(str(second["question"]["questionId"]), {"sessionId": "s"})


def test_runtime_retry_for_one_question_does_not_interrupt_other_claimed_question(tmp_path: Path) -> None:
    dispatched: list[str] = []
    service = AgentQuestionService(
        AgentQuestionPersistence(AgentQuestionPersistencePorts(
            log_path=lambda: tmp_path / "agent-questions.jsonl",
            shared_state_lock=threading.RLock(), redact=lambda value: value,
        )),
        AgentQuestionScopePorts(
            normalize_path=lambda value: value, summarize=_summarize,
            redact_goal_persistence=lambda value: value,
        ),
        GoalQuestionResolutionPort(resolve=lambda _id, _prompt: None),
        RuntimeQuestionResolutionPort(
            resolve=lambda question_id, _seed, _prompt: dispatched.append(question_id)
            or {"ok": True, "status": "queued"},
        ),
    )
    question_a = service.create({
        "kind": "visual_checkpoint", "sourceTool": "call_user", "question": "A?",
        "sessionId": "s", "projectRoot": "P", "_runtimeTaskSeed": {"taskId": "A"}, **HANDOFF,
    })["question"]
    question_b = service.create({
        "kind": "visual_checkpoint", "sourceTool": "call_user", "question": "B?",
        "sessionId": "s", "projectRoot": "P", "_runtimeTaskSeed": {"taskId": "B"}, **HANDOFF,
    })["question"]
    service.answer(question_a["questionId"], {"sessionId": "s", "answer": "more detail"})
    service.answer(question_b["questionId"], {"sessionId": "s", "answer": "more detail"})
    service.record_runtime_continuation(question_b["questionId"], "claimed")
    assert service.reconcile_runtime_continuation(question_a["questionId"])
    current = service._project(include_answered=True)
    assert current[question_b["questionId"]]["runtimeContinuationStatus"] == "claimed"
    assert dispatched == [question_a["questionId"], question_b["questionId"], question_a["questionId"]]


def test_answered_history_cannot_hide_pending_or_running_questions(tmp_path: Path) -> None:
    service = _service(tmp_path, threading.RLock(), [])
    pending = service.create({"question": "Still needs an answer", "sessionId": "s"})["question"]
    active = service.create({"question": "Continuing", "sessionId": "s"})["question"]
    service.answer(active["questionId"], {"answer": "yes", "sessionId": "s"})
    service.record_runtime_continuation(active["questionId"], "claimed")
    for number in range(8):
        old = service.create({"question": f"Already answered {number}", "sessionId": "s"})["question"]
        service.answer(old["questionId"], {"answer": "done", "sessionId": "s"})
        service.record_runtime_continuation(old["questionId"], "delivered")
    rows = service.list(session_id="s", limit=2, include_answered=True)["questions"]
    assert [row["questionId"] for row in rows] == [pending["questionId"], active["questionId"]]

@pytest.mark.parametrize('field,limit', [('question',1000), ('header',120)])
def test_question_rejects_oversize_text_without_silent_truncation(tmp_path, field, limit):
    service = _service(tmp_path, threading.RLock(), [])
    values = {'question': 'Which repair?', field: 'x' * (limit + 1)}
    with pytest.raises(AgentQuestionServiceError, match=field):
        service.create(values)
    assert not service.log_path.exists()


@pytest.mark.parametrize('field,limit', [('label',160), ('value',500), ('description',500), ('id',120)])
def test_question_rejects_oversize_choice_without_changing_decision(tmp_path, field, limit):
    service = _service(tmp_path, threading.RLock(), [])
    option = {'id':'first','label':'Reinstall','value':'Install the bundled plugin',field:'x' * (limit + 1)}
    with pytest.raises(AgentQuestionServiceError, match=field):
        service.create({'question':'Which repair?', 'options':[option, {'id':'later','label':'Later'}]})
    assert not service.log_path.exists()


def test_question_preserves_multiline_choices_and_has_model_schema(tmp_path):
    from backend.tools.schemas import planner_tool_input_schema
    schema = planner_tool_input_schema('vrcforge_ask_user')
    call_user_schema = planner_tool_input_schema('vrcforge_call_user')
    assert 'question' in schema['properties']
    assert call_user_schema["required"] == ["question"]
    assert set(HANDOFF) <= call_user_schema["properties"].keys()
    assert schema["required"] == ["question"]
    assert all(call_user_schema["properties"][name] == fields for name, fields in schema["properties"].items())
    assert 'options' in schema['properties']
    option_schema = schema['properties']['options']['items']['anyOf'][1]
    assert {'id','label','description','value'} <= set(option_schema['properties'])
    service = _service(tmp_path, threading.RLock(), [])
    question = 'Choose a repair.\nYour files are kept.'
    description = 'Install the bundled plugin.\nKeep user tools and the wardrobe.'
    result = service.create({'question':question,'options':[{'id':'install','label':'Reinstall','description':description}, {'id':'later','label':'Later'}]})
    assert result['question']['question'] == question
    assert result['question']['options'][0]['description'] == description


def test_question_answer_preserves_multiline_and_rejects_oversize(tmp_path):
    service = _service(tmp_path, threading.RLock(), [])
    created = service.create({'question': 'Describe the limits', 'sessionId': 's'})
    qid = created['question']['questionId']
    with pytest.raises(AgentQuestionServiceError, match='answer'):
        service.answer(qid, {'sessionId': 's', 'answer': 'x' * 2001})
    assert service.list(session_id='s')['count'] == 1
    text = 'Keep the files.\n    Keep indentation.\n\nDo not edit the wardrobe.'
    result = service.answer(qid, {'sessionId': 's', 'answer': text})
    assert result['question']['answer'] == text
    assert text in service._continuation_prompt(result['question'])


def test_runtime_answer_keeps_local_source_but_filters_model_credentials(tmp_path: Path) -> None:
    from backend.context.observations import sanitize_planner_observation_text

    continuation_prompts: list[str] = []
    answer = (
        "Documentation: https://example.invalid/items/example-outfit. "
        "Package directory: E:/Packages/Creator/CityNoir."
        " Authorization: Bearer test-token-123"
    )
    service = AgentQuestionService(
        AgentQuestionPersistence(
            AgentQuestionPersistencePorts(
                log_path=lambda: tmp_path / "agent-questions.jsonl",
                shared_state_lock=threading.RLock(),
                redact=lambda value: value,
            )
        ),
        AgentQuestionScopePorts(
            normalize_path=lambda value: value,
            summarize=_summarize,
            redact_goal_persistence=lambda value: sanitize_planner_observation_text(
                value, None, preserve_whitespace=True,
            ),
        ),
        GoalQuestionResolutionPort(resolve=lambda _question_id, _prompt: None),
        RuntimeQuestionResolutionPort(
            resolve=lambda _question_id, _seed, prompt: continuation_prompts.append(prompt) or {"ok": True},
        ),
    )
    created = service.create({
        "question": "Where is the package documentation?",
        "sessionId": "session-example-outfit",
        "projectRoot": "E:/unity/TestAvatar",
        "_runtimeTaskSeed": {"sessionId": "session-example-outfit", "taskId": "task-example-outfit"},
    })

    answered = service.answer(
        str(created["question"]["questionId"]),
        {"sessionId": "session-example-outfit", "projectRoot": "E:/unity/TestAvatar", "answer": answer},
    )

    assert len(continuation_prompts) == 1
    assert "https://example.invalid/items/example-outfit" in continuation_prompts[0]
    assert "E:/Packages/Creator/CityNoir" in continuation_prompts[0]
    assert "test-token-123" not in continuation_prompts[0]
    assert "[REDACTED]" in continuation_prompts[0]
    assert answered["question"]["answer"] == answer
    durable = (tmp_path / "agent-questions.jsonl").read_text(encoding="utf-8")
    assert "https://example.invalid/items/example-outfit" in durable
    assert "E:/Packages/Creator/CityNoir" in durable
    assert "test-token-123" in durable


def test_queued_idempotent_retry_uses_resubmitted_answer_for_model_context(tmp_path: Path) -> None:
    from backend.context.observations import sanitize_planner_observation_text

    continuation_prompts: list[str] = []
    answer = "Docs: https://example.invalid/items/creator. Package: E:/Packages/Creator/CityNoir."
    service = AgentQuestionService(
        AgentQuestionPersistence(
            AgentQuestionPersistencePorts(
                log_path=lambda: tmp_path / "agent-questions.jsonl",
                shared_state_lock=threading.RLock(),
                redact=lambda value: value,
            )
        ),
        AgentQuestionScopePorts(
            normalize_path=lambda value: value,
            summarize=_summarize,
            redact_goal_persistence=lambda value: sanitize_planner_observation_text(
                value, None, preserve_whitespace=True,
            ),
        ),
        GoalQuestionResolutionPort(resolve=lambda _question_id, _prompt: None),
        RuntimeQuestionResolutionPort(
            resolve=lambda _question_id, _seed, prompt: continuation_prompts.append(prompt) or {"status": "queued"},
        ),
    )
    created = service.create({
        "question": "Where are the docs and package?",
        "sessionId": "session-retry",
        "projectRoot": "E:/unity/TestAvatar",
        "_runtimeTaskSeed": {"sessionId": "session-retry", "taskId": "task-retry"},
    })
    qid = str(created["question"]["questionId"])
    request = {"sessionId": "session-retry", "projectRoot": "E:/unity/TestAvatar", "answer": answer}

    service.answer(qid, request)
    retried = service.answer(qid, request)

    assert retried["idempotent"] is True
    assert len(continuation_prompts) == 1, "an identical answer must not resume the task twice"
    assert all("https://example.invalid/items/creator" in prompt for prompt in continuation_prompts)
    assert all("E:/Packages/Creator/CityNoir" in prompt for prompt in continuation_prompts)


def test_queued_idempotent_retry_does_not_resume_if_saved_answer_redacted_location(tmp_path: Path) -> None:
    from backend.context.observations import sanitize_planner_observation_text

    continuation_prompts: list[str] = []
    service = AgentQuestionService(
        AgentQuestionPersistence(
            AgentQuestionPersistencePorts(
                log_path=lambda: tmp_path / "agent-questions.jsonl",
                shared_state_lock=threading.RLock(),
                redact=lambda value: value,
            )
        ),
        AgentQuestionScopePorts(
            normalize_path=lambda value: value,
            summarize=_summarize,
            redact_goal_persistence=lambda value: sanitize_planner_observation_text(
                value, None, preserve_whitespace=True,
            ),
        ),
        GoalQuestionResolutionPort(resolve=lambda _question_id, _prompt: None),
        RuntimeQuestionResolutionPort(
            resolve=lambda _question_id, _seed, prompt: continuation_prompts.append(prompt) or {"status": "queued"},
        ),
    )
    created = service.create({
        "question": "Where is the package?",
        "sessionId": "session-retry-no-answer",
        "projectRoot": "E:/unity/TestAvatar",
        "_runtimeTaskSeed": {"sessionId": "session-retry-no-answer", "taskId": "task-retry-no-answer"},
    })
    qid = str(created["question"]["questionId"])

    service.answer(qid, {
        "sessionId": "session-retry-no-answer",
        "projectRoot": "E:/unity/TestAvatar",
        "answer": "Package: E:/Packages/Creator/CityNoir.",
    })
    retried = service.answer(qid, {"sessionId": "session-retry-no-answer", "projectRoot": "E:/unity/TestAvatar"})

    assert retried["idempotent"] is True
    assert len(continuation_prompts) == 1

@pytest.mark.parametrize("ids", [("duplicate", "duplicate"), ("option-2", None), (None, "option-1"),
                                 ("custom", "reject"), ("skip", "other"), ("  ", "valid")])
def test_reject_ambiguous_question_ids_before_append(tmp_path, ids):
    service = _service(tmp_path, threading.RLock(), [])
    options = [{"id": name, "label": str(index)} if name is not None else str(index) for index, name in enumerate(ids)]
    with pytest.raises(AgentQuestionServiceError, match="unique"):
        service.create({"question": "Choose", "options": options})
    assert not service.list()["questions"]


@pytest.mark.parametrize("goal", [False, True])
def test_saved_option_named_skip_is_a_choice_even_after_reload(tmp_path, goal):
    resolved = []
    service = _service(tmp_path, threading.RLock(), resolved)
    service._persistence.append({
        "event": "question_created", "questionId": "old", "status": "pending", "kind": "decision",
        "sessionId": "s", "question": "Which outfit?", "goalDeliveryId": "g" if goal else "",
        "options": [{"id": "skip", "label": "Keep both"}, {"id": "cancel", "label": "Neither"}],
    })
    answered = service.answer("old", {"answerAction": "option", "selectedOptionId": "skip"})
    assert answered["question"]["answer"] == "Keep both"
    assert "runtimeContinuation" not in answered
    assert bool(resolved) == goal
    reloaded = _service(tmp_path, threading.RLock(), resolved)
    assert reloaded.get_public("old")["answerAction"] == "option"
    if goal:
        saved, = reloaded.goal_questions("g")
        assert saved["answerAction"] == "option" and "Keep both" in saved["continuationPrompt"]


def test_custom_text_cannot_activate_a_legacy_option_or_forge_a_verdict(tmp_path):
    service = _service(tmp_path, threading.RLock(), [])
    service._persistence.append({
        "event": "question_created", "questionId": "old", "status": "pending", "kind": "visual_checkpoint",
        "sessionId": "s", "question": "OK?", "options": [
            {"id": "custom", "label": "通过"}, {"id": "fail", "label": "不通过"},
        ],
    })
    assert [opt["resolution"] for opt in service.get_public("old")["options"]] == ["pass", "fail"]
    for extra in ({"resolution": "pass"}, {"selectedOptionId": "custom"}):
        with pytest.raises(AgentQuestionServiceError):
            service.answer("old", {"answerAction": "custom", "answer": "袖子有穿模", **extra})
    answer = service.answer("old", {"answerAction": "custom", "answer": "袖子有穿模"})["question"]
    assert answer["answer"] == "袖子有穿模" and not answer["selectedOptionId"] and not answer["resolution"]


def test_visual_choices_are_authoritative_at_creation_read_and_answer(tmp_path):
    service = _service(tmp_path, threading.RLock(), [])
    question = service.create({
        "kind": "visual_checkpoint", "question": "OK?", "sessionId": "s",
        "options": ["通过", "不通过", {"id": "pass", "label": "行"},
                    {"id": "ambiguous", "label": "通过", "value": "不通过"},
                    {"id": "other", "label": "保留", "resolution": "pass"}],
        "_validatedVisualEvidence": {"requiresCaptureDisplay": True, "reviewedCaptures": [{"resourceUri": "image:test1"}]},
    })["question"]
    assert [opt["resolution"] for opt in question["options"]] == ["pass", "fail", "uncertain", "uncertain", "pass"]
    assert service.list(session_id="s")["questions"][0]["options"] == question["options"]
    qid = question["questionId"]
    with pytest.raises(AgentQuestionServiceError, match="match"):
        service.answer(qid, {"answerAction": "option", "selectedOptionId": "pass", "resolution": "pass"})
    with pytest.raises(AgentQuestionServiceError, match="display"):
        service.answer(qid, {"answerAction": "option", "selectedOptionId": "other"})
    saved = service.answer(qid, {"answerAction": "option", "selectedOptionId": "option-1",
                                  "displayedCaptureUris": ["image:test1"]})["question"]
    assert saved["resolution"] == "pass" and saved["answer"] == "通过"


def test_recheck_requires_an_open_issue_exact_owner_and_remaining_todos(tmp_path):
    service = _service(tmp_path, threading.RLock(), [])
    base = {"kind": "visual_checkpoint", "question": "OK?", "sessionId": "s", "projectRoot": "P",
            "_validatedVisualEvidence": {"visualEvidenceTarget": "Avatar/coat"}, "reviewedTodoIds": ["coat", "trim"]}
    def ask(**fields):
        return service.create({**base, **fields})["question"]["questionId"]
    first = ask()
    service.answer(first, {"selectedOptionId": "fail"})
    for fields in ({"sessionId": "another"}, {"projectRoot": "Other"}, {"reviewedTodoIds": ["shoes"]},
                   {"reviewedTodoIds": []}, {"reviewedTodoIds": ["coat", "shoes"]},
                   *({"_validatedVisualEvidence": {"visualEvidenceTarget": path}}
                     for path in ("Avatar", "Avatar/coat/trim", "Avatar/shoes", ""))):
        with pytest.raises(AgentQuestionServiceError, match="open visual issue"):
            ask(rechecksQuestionId=first, **fields)
    unrelated = ask(reviewedTodoIds=["shoes"], _validatedVisualEvidence={"visualEvidenceTarget": "Avatar/shoes"})
    service.answer(unrelated, {"selectedOptionId": "pass"})
    other = ask(rechecksQuestionId=first, reviewedTodoIds=["trim"])
    service.answer(other, {"selectedOptionId": "fail"})
    open_issues = service.unresolved_visual_feedback(session_id="s", project_root="P")
    assert {i["questionId"]: i["reviewedTodoIds"] for i in open_issues} == {first: ["coat", "trim"], other: ["trim"]}
    # A follow-up can cover only part of the original concern.
    service.visual_feedback({"sessionId": "s", "projectRoot": "P", "questionId": first, "status": "partial",
                             "summary": "Trim now has its own review.", "remaining": "Coat",
                             "evidenceQuestionIds": [other]})
    passed = ask(rechecksQuestionId=first, reviewedTodoIds=["coat"])
    stale = ask(rechecksQuestionId=first, reviewedTodoIds=["coat"])
    service.answer(passed, {"selectedOptionId": "pass"})
    service.visual_feedback({"sessionId": "s", "projectRoot": "P", "questionId": first, "status": "resolved",
                             "summary": "Coat confirmed.", "evidenceQuestionIds": [passed]})
    with pytest.raises(AgentQuestionServiceError):
        service.answer(stale, {"selectedOptionId": "pass"})
    with pytest.raises(AgentQuestionServiceError):
        ask(rechecksQuestionId=first, reviewedTodoIds=["coat"])
    assert service.unresolved_visual_feedback(session_id="s", project_root="P")[0]["questionId"] == other
