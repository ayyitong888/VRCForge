"""Process-exit tests for the runtime -> Goal and Question -> Goal handoffs."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from backend.host.gateway import AgentGateway
from background_goal_delivery import (
    BackgroundGoalDeliveryCoordinator, GoalEventPort, GoalLifecyclePort, RuntimeExecutionPort,
)
from background_goal_runtime import ProviderPreflightCache, RuntimeLaneBudget


def gateway_at(root):
    return AgentGateway(root / "config.json", root / "audit")


def claim(gateway):
    goal = gateway.goal.create_agent_goal({
        "title": "Choose", "chatId": "s", "sessionId": "s",
        "wakeAt": (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat(),
    })["goal"]
    return gateway.goal.wake_agent_goal(goal["goalId"])["delivery"]


def record(root, name, **fields):
    with (root / "events.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"event": name, **fields}) + "\n")


def execute(gateway, delivery, root, case=""):
    from tests.test_dashboard_server import bind_test_runtime_planner

    def provider(_prompt):
        record(root, "model")
        if case in {"plan", "execute"}:
            os._exit(23)
        return {"text": json.dumps({"action": "reply", "reply": "finished",
                                    "completion_claim": {"satisfied": True, "evidence_action_ids": []}})}

    async def emit(_):
        pass

    bind_test_runtime_planner(gateway, provider)
    coordinator = BackgroundGoalDeliveryCoordinator(
        goal=gateway.goal, approval=gateway.goal,
        runtime=RuntimeExecutionPort(execute=gateway.turns.run_turn, request_cancel=lambda _: None),
        events=GoalEventPort(state_changed=emit),
        lifecycle=GoalLifecyclePort(lane_budget=RuntimeLaneBudget(),
                                    preflight=ProviderPreflightCache(lambda *_: True)),
    )
    return asyncio.run(coordinator.execute(
        delivery_id=delivery["deliveryId"], begin_params={"clientTurnId": delivery["clientTurnId"]},
        runtime_params={"session_id": "s", "clientTurnId": delivery["clientTurnId"],
                        "agentMode": "plan" if case == "plan" else "execute",
                        "goalDeliveryId": delivery["deliveryId"], "message": delivery["resumePrompt"]},
        agent_name="desktop-agent", provider="remote", base_url="https://example.invalid",
    ))


def question(gateway, delivery):
    return gateway.questions.create({
        "sessionId": "s", "goalDeliveryId": delivery["deliveryId"], "question": "Pick one",
        "options": [{"id": key, "label": key, "value": key} for key in ("a", "b")],
    })["question"]["questionId"]


def answer(gateway, qid, choice):
    return gateway.questions.answer(qid, {"sessionId": "s", "selectedOptionId": choice})


def block(gateway, delivery, qid):
    return gateway.goal.block_agent_goal_delivery(
        delivery["deliveryId"], kind="question", reference=qid, response={"questionId": qid},
    )["delivery"]


def child(root, case, choice):
    if case.startswith("old-"):
        old_run(root, case[4:])
        os._exit(23)
    gateway = gateway_at(root)
    delivery = claim(gateway)
    store = gateway.goal._store
    did = delivery["deliveryId"]
    if case in ("terminal", "sidecar", "normal", "ledger", "plan", "execute"):
        original = store._write_result
        ledger_type = type(gateway.runtime_runs)
        append = ledger_type.append

        def record_run(ledger, entry):
            saved = append(ledger, entry)
            if ledger is gateway.runtime_runs and case == "ledger" and entry["event"] == "runtime_turn_completed":
                os._exit(23)
            return saved

        def write(*args, **kwargs):
            if case == "terminal":
                os._exit(23)
            before = time.perf_counter()
            original(*args, **kwargs)
            record(root, "result_write_ms", ms=(time.perf_counter() - before) * 1000)
            if case == "sidecar":
                os._exit(23)

        store._write_result = write
        with patch.object(ledger_type, "append", record_run):
            started = time.perf_counter()
            execute(gateway, delivery, root, case)
        record(root, "normal_ms", ms=(time.perf_counter() - started) * 1000)
        return
    store.begin_delivery(did, {"clientTurnId": delivery["clientTurnId"]})
    store.mark_delivery_phase(did, "provider_call")
    gateway.runtime_runs.append({"event": "runtime_turn_started", "sessionId": "s", "turnId": "t",
                                 "clientTurnId": delivery["clientTurnId"], "goalDeliveryId": did})
    qid = question(gateway, delivery)
    if case == "created":
        os._exit(23)
    if case == "answered":
        block(gateway, delivery, qid)
    gateway.goal.resolve_agent_goal_question = lambda *_args, **_kwargs: os._exit(23)
    answer(gateway, qid, choice)


def produce(root, case, choice="a"):
    result = subprocess.run([
        sys.executable, "-B", "-m", "tests.test_background_goal_recovery", str(root), case, choice,
    ], cwd=Path(__file__).resolve().parents[1], timeout=60, env={
        **os.environ, "VRCFORGE_DATA_DIR": str(root / "data"), "VRCFORGE_USER_DATA_DIR": str(root / "user"),
    })
    assert result.returncode == (0 if case == "normal" else 23)


def restart(root):
    gateway = gateway_at(root)
    before = time.perf_counter()
    gateway.runtime_runs.recover_interrupted_runs()
    reconcile = time.perf_counter()
    gateway.goal.reconcile_stale_agent_goal_deliveries()
    after = time.perf_counter()
    gateway.goal.reconcile_agent_goal_watchdogs(finalize_orphans=True)
    record(root, "startup", goal_ms=(after - reconcile) * 1000, total_ms=(time.perf_counter() - before) * 1000)
    return gateway


def row(gateway):
    return next(iter(gateway.goal.project_deliveries().values()))


@pytest.mark.parametrize("case", ["terminal", "sidecar", "normal", "ledger"])
def test_completed_run_is_not_dispatched_again(tmp_path, case):
    produce(tmp_path, case)
    original = gateway_at(tmp_path)
    delivery = row(original)
    did = delivery["deliveryId"]
    terminal = [e for e in original.runtime_runs.read_events(limit=0) if e["event"] == "runtime_turn_completed"]
    assert len(terminal) == 1 and terminal[0]["status"] == "completed"
    assert (original.goal._store.read_result(did) is None) == (case in {"terminal", "ledger"})
    assert terminal[0]["writeStatus"] == "none"
    for _ in range(2):
        gateway = restart(tmp_path)
        for goal in gateway.goal.list_due_agent_goals()["goals"]:
            reclaimed = gateway.goal.wake_agent_goal(goal["goalId"])["delivery"]
            record(tmp_path, "reclaimed")
            execute(gateway, reclaimed, tmp_path)
        saved = row(gateway)
        assert (saved["status"], saved["attempt"]) == ("completed", 1)
        replay = gateway.goal.begin_agent_goal_delivery(did, {"clientTurnId": delivery["clientTurnId"]})
        assert replay["cached"] and replay["response"]["turnId"] == terminal[0]["turnId"]
        assert replay["response"]["plan"]["reply"] == "finished"
        assert replay["response"]["agentMode"] == "execute"
        assert replay["response"]["turnStatus"]["status"] == "completed"
        assert gateway.goal.project_goals()[delivery["goalId"]]["wakeCount"] == 1
    events = [json.loads(line)["event"] for line in (tmp_path / "events.jsonl").read_text().splitlines()]
    assert events.count("model") == 1 and events.count("reclaimed") == 0
    assert sum(e["event"] == "goal_delivery_completed" for e in gateway.goal._store._events()) == 1


@pytest.mark.parametrize("mode", ["plan", "execute"])
def test_only_a_proven_read_only_interruption_can_repeat(tmp_path, mode):
    produce(tmp_path, mode)
    for _ in range(2):
        gateway = restart(tmp_path)
        saved = row(gateway)
        assert saved["attempt"] == 1
        if mode == "plan":
            assert saved["status"] == "interrupted" and gateway.goal.list_due_agent_goals()["count"] == 1
        else:
            assert saved["blockedKind"] == "reconciliation" and gateway.goal.list_due_agent_goals()["count"] == 0
    if mode == "plan":
        assert gateway.goal.wake_agent_goal(saved["goalId"])["delivery"]["attempt"] == 2


@pytest.fixture(scope="module")
def recorded_run(tmp_path_factory):
    source = tmp_path_factory.mktemp("goal_replay")
    produce(source, "ledger")
    return source / "audit"


@pytest.mark.parametrize("case", ["goalAttempt", "goalRunRevision", "turnId", "sessionId", "goalDeliveryId",
                                  "missing_result", "stopped", "redaction"])
def test_recorded_run_validates_attempt_and_response(tmp_path, recorded_run, case):
    # Reuse the actual engine's fsynced records, with one conflicting fact per case.
    audit = tmp_path / "audit"
    audit.mkdir()
    (audit / "agent-goals.jsonl").write_bytes((recorded_run / "agent-goals.jsonl").read_bytes())
    events = [json.loads(line) for line in (recorded_run / "runtime-runs.jsonl").read_text(encoding="utf-8").splitlines()]
    terminal = next(e for e in events if e["event"] == "runtime_turn_completed")
    if case == "missing_result":
        terminal.pop("chatTurnFields")
    elif case == "stopped":
        terminal["unityWriteMayHaveExecuted"] = True
    elif case == "redaction":
        terminal["chatTurnFields"]["observe"] = {"password": "synthetic-private-value"}
    elif case in {"goalAttempt", "goalRunRevision"}:
        for entry in events:
            if case in entry:
                entry[case] += 1
    else:
        terminal[case] = "foreign"
    (audit / "runtime-runs.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    gateway = restart(tmp_path)
    saved = row(gateway)
    result = gateway.goal._store.read_result(saved["deliveryId"])
    if case == "redaction":
        assert result["plan"]["reply"] == "finished" and "synthetic-private-value" not in json.dumps(result)
    else:
        assert result is None and saved["blockedKind"] == "reconciliation"
    assert not gateway.goal.list_due_agent_goals()["count"]


@pytest.mark.parametrize("choice", ["a", "skip"])
@pytest.mark.parametrize("case", ["created", "answered", "answered_before_block"])
def test_question_disk_handoffs(tmp_path, choice, case):
    produce(tmp_path, case, choice)
    gateway = restart(tmp_path)
    qid = gateway.questions.goal_questions(row(gateway)["deliveryId"])[0]["questionId"]
    if case == "created":
        assert row(gateway)["status"] == "blocked" and row(gateway)["questionId"] == qid
        assert answer(gateway, qid, choice)["goalDelivery"]
    for current in (gateway, restart(tmp_path)):
        assert_reconciled(current, qid, choice)
    assert answer(current, qid, choice)["idempotent"]
    assert sum(e["event"] in {"goal_delivery_question_answered", "goal_delivery_question_skipped"}
               for e in current.goal._store._events()) == 1


def assert_reconciled(gateway, qid, choice):
    future = datetime.now(timezone.utc) + timedelta(hours=1)
    store = gateway.goal._store
    assert store.emit_due_question_reminders(now=future) == []
    saved = row(gateway)
    assert saved["questionId"] == qid and saved["attempt"] == 1
    assert saved["status"] == ("skipped" if choice == "skip" else "interrupted")
    assert len(store.list_due(limit=8, now=future)) == (0 if choice == "skip" else 1)
    if choice != "skip":
        assert "User answer: a" in saved["continuationPrompt"]


@pytest.mark.parametrize("choice", ["a", "skip"])
def test_answer_racing_block_is_delivered_without_restart(tmp_path, choice):
    gateway = gateway_at(tmp_path)
    delivery = claim(gateway)
    gateway.goal.begin_agent_goal_delivery(delivery["deliveryId"])
    qid = question(gateway, delivery)
    answer(gateway, qid, choice)
    padded = {**delivery, "deliveryId": f" {delivery['deliveryId']} "}
    assert block(gateway, padded, qid)["status"] == ("skipped" if choice == "skip" else "interrupted")
    assert_reconciled(gateway, qid, choice)


def test_only_current_question_can_park_or_resume(tmp_path):
    gateway = gateway_at(tmp_path)
    delivery = claim(gateway)
    did = delivery["deliveryId"]
    gateway.goal.begin_agent_goal_delivery(did)
    first = question(gateway, delivery)
    block(gateway, delivery, first)
    answer(gateway, first, "a")
    again = gateway.goal.wake_agent_goal(delivery["goalId"])["delivery"]
    assert again["attempt"] == 1
    gateway.goal.begin_agent_goal_delivery(did)
    current = question(gateway, delivery)
    block(gateway, delivery, current)
    assert answer(gateway, first, "a")["idempotent"]
    assert row(gateway)["status"] == "blocked"
    future = datetime.now(timezone.utc) + timedelta(hours=1)
    assert gateway.goal._store.emit_due_question_reminders(now=future)[0]["questionId"] == current
    reopened = restart(tmp_path)
    assert not reopened.goal._store.emit_due_question_reminders(now=future)
    assert answer(reopened, current, "skip")["goalDelivery"]["delivery"]["status"] == "skipped"


def test_repeated_block_completes_the_saved_answer(tmp_path):
    produce(tmp_path, "answered")
    gateway = gateway_at(tmp_path)
    delivery = row(gateway)
    assert block(gateway, delivery, delivery["questionId"])["status"] == "interrupted"
    assert block(gateway, delivery, delivery["questionId"])["status"] == "interrupted"
    assert_reconciled(gateway, delivery["questionId"], "a")


@pytest.mark.parametrize("choice", ["a", "skip"])
@pytest.mark.parametrize("watchdog", [False, True])
def test_saved_answer_precedes_first_reminder_tick(tmp_path, choice, watchdog):
    produce(tmp_path, "answered", choice)
    gateway = gateway_at(tmp_path)
    qid = row(gateway)["questionId"]
    with patch("agent_goal_store._utc_now", return_value=datetime.now(timezone.utc) + timedelta(hours=1)):
        tick = (gateway.goal.reconcile_agent_goal_watchdogs if watchdog
                else gateway.goal.tick_agent_goal_question_reminders)
        assert tick()["reminders"] == []
    assert_reconciled(gateway, qid, choice)
    assert_reconciled(restart(tmp_path), qid, choice)


def old_run(root, case):
    """Reproduce the pre-marker on-disk claim, invocation and plain reply."""
    from agent_runtime_event_projection import project_runtime_turn_event
    from backend.agent.events import cancel_requested_event

    gateway = gateway_at(root)
    store = gateway.goal._store
    delivery = claim(gateway)
    did = delivery["deliveryId"]
    append = store._append_event_callback

    def old_append(path, schema, event):
        return append(path, schema, {k: v for k, v in event.items() if k not in {"runRevision", "runtimeSessionId"}})

    store._append_event_callback = old_append
    store.begin_delivery(did, {})
    store.mark_delivery_phase(did, "provider_call")
    identity = dict(sessionId="s", turnId="t", clientTurnId=delivery["clientTurnId"], goalDeliveryId=did)
    ledger = gateway.runtime_runs
    ledger.append(dict(event="runtime_turn_started", status="running", **identity))
    if case == "ambiguous":
        ledger.append(dict(event="runtime_turn_started", status="running", **{**identity, "turnId": "another"}))
    if case == "write":
        ledger.append(cancel_requested_event("s", "t", identity["clientTurnId"], "stop", write_admitted=True))
    if case == "old_question":
        question(gateway, delivery)
    if case == "foreign_question":
        question(gateway, {"deliveryId": "another"})
    if case in {"turnId", "sessionId", "goalDeliveryId"}:
        identity[case] = "wrong"
    plan = {"nextStep": "done", "taskCompletion": {"status": "completed"}, "reply": "original"}
    event = project_runtime_turn_event(dict(**identity, plan=plan, continuationSource="foreground_completed"))
    if case not in {"old_question", "foreign_question", "write", "unfinished"}:
        ledger.append(ledger.build_run_from_turn(
            event="runtime_turn_completed", status="completed", agent_name="agent",
            session_id=identity["sessionId"], turn_id=identity["turnId"], client_turn_id=identity["clientTurnId"],
            message="run", attachments=[], params=identity, top_plan=plan, steps=[],
            shell_payload=None, skill_payload=None, write_payload=None, approval_id="",
            continuation_event=None if case == "missing" else event,
        ))
        if case != "no_end":
            store.mark_delivery_phase(did, "deliver")
    if case in {"prior_attempt", "old_question"}:
        store.fail_delivery(did, "retry", retryable=True, now=datetime.now(timezone.utc) - timedelta(minutes=2))
        _, another = store.wake(delivery["goalId"])
        assert another["attempt"] == 2 and another["clientTurnId"] == delivery["clientTurnId"]
        store.begin_delivery(did, {})
        store.mark_delivery_phase(did, "provider_call")
        store.mark_delivery_phase(did, "deliver")


@pytest.mark.parametrize("case", [
    "complete", "prior_attempt", "turnId", "sessionId", "goalDeliveryId", "missing", "write", "unfinished",
    "ambiguous", "no_end", "old_question", "foreign_question",
])
def test_original_run_requires_unique_owned_interval(tmp_path, case):
    produce(tmp_path, "old-" + case)
    gateway = restart(tmp_path)
    saved = row(gateway)
    assert not saved.get("questionId")
    assert gateway.goal.list_due_agent_goals()["count"] == 0
    result = gateway.goal._store.read_result(saved["deliveryId"])
    if case == "complete":
        assert saved["status"] == "completed" and saved["attempt"] == 1
        assert result["turnId"] == "t" and result["plan"]["reply"] == "original"
    else:
        assert result is None and saved["blockedKind"] == "reconciliation" and not saved["retryable"]
        assert gateway.goal.update_agent_goal(saved["goalId"], {"status": "cancelled"})["goal"]["status"] == "cancelled"
    assert row(restart(tmp_path))["revision"] == saved["revision"]


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    child(Path(sys.argv[1]), *sys.argv[2:])
