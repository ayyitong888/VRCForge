"""Crash between a synced continuation result and the dispatch acknowledgement."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from time import perf_counter
from types import SimpleNamespace

import pytest

from agent_runtime_event_projection import project_runtime_turn_event
from agent_runtime_turn_identity import continuation_client_turn_id, continuation_identity
from backend.application.subagents import SubAgentCompletion, replay_sub_agent_parent_continuations
from backend.host.gateway import AgentGateway
from backend.host.subagent_wiring import build_collaboration
from sub_agent_roles import SubAgentRole
from sub_agent_tasks import SubAgentTask


SEED = dict(sessionId="s", clientTurnId="root", turnId="parent", taskId="task")
SOURCES = {"shell": "shell_process_finished", "question": "question_answered", "subagent": "sub_agent_finished"}
IDS = {"shell": "sh1", "question": "q1", "subagent": "sub_f7"}


def claim(gateway, kind, client, *, continues=True, revision=0, dispatch=None):
    if kind == "shell":
        assert gateway.runtime_runs.stage_shell_continuation(
            shell_session_id="sh1", task_seed=SEED,
            terminal_event=dict(shellSessionId="sh1", runtimeSessionId="s", turnId="parent", clientTurnId="root"))
        if dispatch:
            gateway.continuations.resume_runtime_task_after_shell = dispatch
            assert gateway.continuations._dispatch_runtime_shell_continuation_owned("sh1")
        else:
            assert gateway.runtime_runs.claim_shell_continuation("sh1")
    else:
        questions = gateway.questions
        questions._persistence.append(dict(
            event="question_created", questionId="q1", status="pending", runtimeTaskSeed=SEED,
            kind="visual_checkpoint" if revision else "decision", sessionId="s", originTurnId="parent",
            originClientTurnId="root"))
        questions._persistence.append(dict(
            event="question_answered", questionId="q1", status="answered", runtimeContinuationStatus="queued",
            questionFeedbackRevision=revision))
        assert questions.claim_runtime_continuation("q1", client_turn_id=client, continues_parent=continues)


def settle(gateway, kind, client, *, continues=True, change=None):
    owner = dict(sessionId="s", turnId="real_turn_1", clientTurnId=client,
                 **continuation_identity(SOURCES[kind], SEED if continues else None))
    start = dict(event="runtime_turn_started", status="running", **owner)
    public = project_runtime_turn_event(dict(**owner, plan=dict(
        nextStep="done", taskCompletion=dict(status="completed"), reply="OK")))
    end = dict(event="runtime_turn_completed", status="completed", **owner, continuationEvent=public, modelReplyCount=1)
    if change:
        change(start, end, public)
    gateway.runtime_runs.append(start)
    gateway.runtime_runs.append(end)
    return public


def reconcile(gateway, kind):
    if kind == "shell":
        counts = gateway.continuations.reconcile_runtime_shell_continuations()
        assert counts["pendingDispatched"] == 0
        status = gateway.runtime_runs.read_shell_continuation_state("sh1")["shellContinuationState"]
    else:
        counts = gateway.questions.reconcile_runtime_continuations()
        assert counts["queued"] == 0
        status = gateway.questions.get_public("q1")["runtimeContinuationStatus"]
    return status, counts["interrupted"]


def child(folder, kind, case, phase):
    gateway = AgentGateway(folder / "config.json", folder / "audit", load_mcp_resources=False)
    runs = gateway.runtime_runs
    client = continuation_client_turn_id("root", kind, IDS[kind])

    def dispatch(_):
        assert phase == "write"
        if case in {"unsettled", "stale"}:
            os._exit(23)
        result = settle(gateway, kind, client)
        if case == "gap":
            os._exit(23)
        return result

    def unexpected(*args):
        raise AssertionError(args)

    if kind == "subagent":
        role = SubAgentRole("project_index_review", "Project", "Inspect.")
        completion = SubAgentCompletion(dispatch, lambda _: None, gateway.continuations.record_interrupted_runtime_task,
                                        unexpected)
        service = build_collaboration(gateway, [role], folder / "registry", None, completion,
            SimpleNamespace(event_loop=None, broadcast_from_sync=lambda *args: None), lambda: None, None)
        registry = service._registry
    start = perf_counter()
    if phase == "write":
        if case == "stale":
            settle(gateway, kind, client)
        if kind == "subagent":
            task = SubAgentTask(id=IDS[kind], role=role.id, display_name="Review", task="Check",
                                status="completed", parent_session_id="s", params={"_taskSeed": SEED})
            with registry._lock:
                registry._commit_task_event_locked(None, task, "completed", {}, result={"ok": True})
            assert service.replay_parent_continuations() == 1
        elif kind == "shell":
            claim(gateway, kind, client, dispatch=dispatch)
        else:
            claim(gateway, kind, client)
            dispatch(None)
            gateway.questions.record_runtime_continuation("q1", "delivered")
        print(json.dumps(dict(write_ms=(perf_counter() - start) * 1000)))
        return
    if kind == "subagent":
        service.start()
        assert service.reconcile_startup(refresh_from_disk=True, replay_parent_continuations=False)
    assert runs.recover_interrupted_runs() == 0
    maintenance = perf_counter()
    if kind == "subagent":
        asyncio.run(replay_sub_agent_parent_continuations(
            service, gateway.continuations.record_interrupted_runtime_task,
            gateway.continuations.reconcile_runtime_shell_continuations,
            gateway.questions.reconcile_runtime_continuations, unexpected))
        status = registry.get_task(IDS[kind], include_events=False)["task"]["parentContinuationStatus"]
        interrupted = None
    else:
        status, interrupted = reconcile(gateway, kind)
    finish = perf_counter()
    default = runs.read_terminal_continuation(session_id="s", client_turn_id=client)
    exact = runs.read_terminal_continuation(session_id="s", client_turn_id=client, turn_id="real_turn_1")
    listed = runs.list_runtime_continuations()
    events = runs.read_events(limit=0)
    if kind == "subagent":
        events += [json.loads(line) for line in registry._event_log_path().read_text("utf-8").splitlines()]
    if kind == "question":
        events += [json.loads(line) for line in gateway.questions.log_path.read_text("utf-8").splitlines()]
    print(json.dumps(dict(
        maintenance_ms=(maintenance - start) * 1000, reconcile_ms=(finish - maintenance) * 1000,
        status=status, interrupted=interrupted, default=default["turnId"], step=default["plan"]["nextStep"],
        listed=[(row["turnId"], row["plan"]["nextStep"]) for row in listed],
        exact=exact and exact["plan"]["nextStep"], rows=len(events),
        starts=sum(row["event"] == "runtime_turn_started" for row in events),
        delivered=sum(row["event"].endswith("_delivered") for row in events),
        synthetic=sum(str(row.get("turnId", "")).startswith("interrupted:") for row in events))))


@pytest.mark.parametrize("kind", SOURCES)
@pytest.mark.parametrize("case", ["gap", "unsettled", "normal", "stale"])
def test_process_restart_preserves_exact_receipt(tmp_path, kind, case):
    def run(phase):
        result = subprocess.run(
            [sys.executable, "-m", "tests.test_continuation_receipt_recovery", str(tmp_path), kind, case, phase],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=45)
        print(kind, case, phase, result.returncode, result.stdout.strip())
        assert result.returncode == (23 if phase == "write" and case != "normal" else 0), result.stderr
        if not result.returncode:
            return json.loads(result.stdout.splitlines()[-1])

    run("write")
    first, second = run("restart"), run("restart-again")
    assert first["rows"] == second["rows"]
    for result in (first, second):
        assert result["listed"] == [[result["default"], result["step"]]]
        if case in {"unsettled", "stale"}:
            assert result["status"] == "interrupted" and result["step"] == "needs_user_action"
            assert result["synthetic"] == 1 and result["delivered"] == 0
            assert result["starts"] == int(case == "stale")
            if kind != "subagent":
                assert result["interrupted"] == int(result is first)
        else:
            assert result["exact"] == result["step"] == "done"
            assert result["default"] == "real_turn_1" and result["status"] == "delivered"
            assert result["synthetic"] == 0 and not result["interrupted"]
            assert result["delivered"] == result["starts"] == 1


@pytest.mark.parametrize("kind", ["shell", "question"])
@pytest.mark.parametrize("change", [
    lambda start, end, public: public.update(parentTurnId="another"),
    lambda start, end, public: end.update(parentClientTurnId="another"),
    lambda start, end, public: public.update(continuationSource="foreground_completed"),
    lambda start, end, public: end.update(continuationSource="foreground_completed"),
    lambda start, end, public: start.update(turnId="another"),
    lambda start, end, public: public.update(turnId="another"),
    lambda start, end, public: public.update(sessionId="another"),
    lambda start, end, public: public.update(clientTurnId="another"),
    lambda start, end, public: start.update(createdAt="2000-01-01T00:00:00Z"),
    lambda start, end, public: end.update(createdAt="2000-01-01T00:00:00Z"),
    lambda start, end, public: end.update(event="runtime_turn_interrupted", status="interrupted"),
    lambda start, end, public: end.update(event="runtime_turn_parked", status="parked"),
    lambda start, end, public: end.update(status="running"),
    lambda start, end, public: end.update(status="cancelled"),
], ids=["parent", "parent-client", "source", "outer-source", "start-turn", "turn", "session", "client",
        "old-start", "old-end", "interrupted", "false-park", "running", "cancelled-done"])
def test_mismatched_receipt_cannot_confirm_dispatch(tmp_path, kind, change):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    client = continuation_client_turn_id("root", kind, "sh1" if kind == "shell" else "q1")
    claim(gateway, kind, client)
    settle(gateway, kind, client, change=change)
    assert reconcile(gateway, kind) == ("interrupted", 1)


@pytest.mark.parametrize("kind", ["shell", "question"])
def test_new_start_disowns_the_previous_result(tmp_path, kind):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    client = continuation_client_turn_id("root", kind, IDS[kind])
    claim(gateway, kind, client)
    settle(gateway, kind, client)
    gateway.runtime_runs.append(dict(event="runtime_turn_started", sessionId="s", turnId="new",
                                     clientTurnId=client, **continuation_identity(SOURCES[kind], SEED)))
    assert reconcile(gateway, kind) == ("interrupted", 1)


@pytest.mark.parametrize("kind", ["shell", "question"])
def test_late_interruption_for_old_turn_does_not_hide_current_receipt(tmp_path, kind):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    client = continuation_client_turn_id("root", kind, IDS[kind])
    old = dict(sessionId="s", turnId="old", clientTurnId=client, **continuation_identity(SOURCES[kind], SEED))
    gateway.runtime_runs.append(dict(event="runtime_turn_started", **old))
    claim(gateway, kind, client)
    settle(gateway, kind, client)
    restarted = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    assert restarted.runtime_runs.recover_interrupted_runs() == 1
    assert restarted.runtime_runs.read_terminal_continuation(session_id="s", client_turn_id=client)["turnId"] == "real_turn_1"
    assert reconcile(restarted, kind) == ("delivered", 0)
    assert restarted.runtime_runs.read_terminal_continuation(session_id="s", client_turn_id=client)["turnId"] == "real_turn_1"
    assert [row["turnId"] for row in restarted.runtime_runs.list_runtime_continuations()] == ["real_turn_1"]


@pytest.mark.parametrize("persisted", [True, False])
def test_new_question_turn_uses_feedback_revision_before_lookup(tmp_path, persisted):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    client = continuation_client_turn_id("root", "question", "q1", feedback_revision=2)
    claim(gateway, "question", client if persisted else "", continues=False, revision=2)
    settle(gateway, "question", client, continues=False)
    assert reconcile(gateway, "question") == ("delivered", 0)
    assert [row["turnId"] for row in gateway.runtime_runs.list_runtime_continuations()] == ["real_turn_1"]


def test_new_question_can_link_an_exact_parked_parent(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    origin = project_runtime_turn_event(dict(**SEED, continuationSource="sub_agent_waiting",
        plan={"nextStep": "waiting_for_tool", "reason": "sub_agent_pending"}))
    gateway.runtime_runs.append(dict(**SEED, event="runtime_turn_parked", status="parked", continuationEvent=origin))
    client = continuation_client_turn_id("root", "question", "q1")
    claim(gateway, "question", client, continues=False)
    settle(gateway, "question", client)
    assert reconcile(gateway, "question") == ("delivered", 0)


@pytest.mark.parametrize("replies,expected", [(0, ("interrupted", 1)), (1, ("delivered", 0))])
def test_failed_question_turn_needs_a_reply_to_confirm_the_answer(tmp_path, replies, expected):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    client = continuation_client_turn_id("root", "question", "q1")
    claim(gateway, "question", client)

    def fail(_start, end, public):
        end.update(status="failed", modelReplyCount=replies)
        public["plan"] = {"nextStep": "planner_failed"}

    settle(gateway, "question", client, change=fail)
    restarted = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    assert reconcile(restarted, "question") == expected


def test_question_ack_error_after_actual_turn_settlement(tmp_path, monkeypatch):
    from tests.test_agent_question_runtime_continuation import _answer, _scripted_question

    gateway, _, question, prompts, _, _ = _scripted_question(tmp_path)
    record = gateway.questions.record_runtime_continuation
    failed = threading.Event()

    def fail_first_ack(qid, status, **fields):
        if status == "delivered" and not failed.is_set():
            failed.set()
            raise OSError("Lost acknowledgement")
        return record(qid, status, **fields)

    monkeypatch.setattr(gateway.questions, "record_runtime_continuation", fail_first_ack)
    answer = _answer(gateway, question, tmp_path)
    assert failed.wait(5)
    assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]
    assert len(prompts) == 2
    assert gateway.questions.get_public(question["questionId"])["runtimeContinuationStatus"] == "delivered"
    receipt = gateway.runtime_runs.read_terminal_continuation(
        session_id="runtime-session", client_turn_id=answer["runtimeContinuation"]["clientTurnId"])
    assert receipt["plan"]["nextStep"] == "done"


def test_goal_question_read_is_scoped_and_contains_only_handoff_fields(tmp_path):
    from tests.test_agent_question_service import _service

    resolved = []
    questions = _service(tmp_path, threading.RLock(), resolved)
    def create(delivery):
        return questions.create({"question": "Continue?", "goalDeliveryId": delivery})["question"]["questionId"]

    answered, skipped, other = create("one"), create("one"), create("other")
    assert questions.goal_questions("one", other) == questions.goal_questions("") == ()
    assert "continuationPrompt" not in questions.goal_questions("one", answered)[0]
    questions.answer(answered, {"answer": "Yes"})
    questions.answer(skipped, {"selectedOptionId": "skip"})
    rows = {row["questionId"]: row for row in questions.goal_questions("one")}
    assert set(rows) == {answered, skipped}
    fields = {"questionId", "goalDeliveryId", "sessionId", "projectRoot", "createdAt",
              "status", "blocking", "selectedOptionId"}
    assert set(rows[skipped]) == fields
    assert set(rows[answered]) == fields | {"continuationPrompt"}
    assert rows[answered]["continuationPrompt"] == resolved[0][1]
    rows[answered]["status"] = "altered"
    assert questions.goal_questions("one", answered)[0]["status"] == "answered"


if __name__ == "__main__":
    child(Path(sys.argv[1]), *sys.argv[2:])
