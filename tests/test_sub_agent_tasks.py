from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from sub_agent_roles import SubAgentRole
from background_goal_runtime import RuntimeLaneBudget
from memory_review_runtime import MemoryReviewIdleGate
from sub_agent_tasks import (
    SUB_AGENT_LOG_SCHEMA,
    SUB_AGENT_MAX_CONCURRENT_HARD_LIMIT,
    SUB_AGENT_RESULT_SCHEMA,
    SubAgentTaskRegistry,
)


def test_restart_reconciles_only_a_finished_worker_without_live_approval(tmp_path):
    from functools import partial
    from backend.application.subagents import recover_blocked_worker

    role = SubAgentRole("worker", "Worker", "Inspect", handler="llm_worker")
    handler = lambda *_: {"ok": True, "status": "waiting_for_approval", "resumable": True}
    original = SubAgentTaskRegistry(tmp_path, [role], {role.id: handler})
    task = original.create_task(role=role.id, task="Inspect", parent_session_id="parent",
                                params={"_taskSeed": {"taskId": "original"}})["task"]
    original._threads[task["id"]].join(3)
    row = {"event": "runtime_turn_completed", "status": "blocked", "approvalIds": ["a"],
           "updatedAt": "2026-01-01T00:03:00Z", "steps": [{"status": "failed", "issues": [{"code": "tool_not_visible"}]}],
           "chatTurnFields": {"plan": {"nextStep": "done", "reply": "Partial result. Parent must take over."}}}
    approvals = [{"id": "a", "status": "pending"}]
    events = []

    def read_events(*, session_id, client_turn_id, predicate, limit):
        assert (session_id, client_turn_id) == (task["childSessionId"], task["id"])
        return [row] if predicate(row) else []

    def restart():
        registry = SubAgentTaskRegistry(tmp_path, [role], {role.id: handler}, task_finished=events.append,
            recover_blocked_worker=partial(recover_blocked_worker, read_events, lambda: approvals))
        return registry.get_task(task["id"])["task"]

    assert restart()["status"] == "waiting_for_approval"
    approvals.clear()
    restored = restart()
    assert restored["status"] == "failed" and restored["canResume"]
    assert restored["errorCode"] == "tool_not_visible" and restored["stoppedAt"] == row["updatedAt"]
    assert restored["result"]["finalReport"] == row["chatTurnFields"]["plan"]["reply"]
    assert restart()["revision"] == restored["revision"] and not events


def test_background_task_metadata_is_owner_scoped_without_result_sidecar_read(tmp_path, monkeypatch):
    role = SubAgentRole("reader", "Reader", "Inspect", handler="llm_readonly", read_only=True)
    project = str(tmp_path / "project")
    registry = SubAgentTaskRegistry(
        tmp_path / "registry", [role], {role.id: lambda *_: {
            "ok": True, "summaryText": "Verified body bindings.",
            "plannerEvidence": {"bindingCount": 3}, "rawResult": {"large": "detail" * 10000},
        }},
    )
    row = registry.create_task(
        role=role.id, task="Review the scoped body bindings.", parent_session_id="parent", project_path=project,
        params={"_taskSeed": {"sessionId": "parent", "projectRoot": project, "_backgroundRead": True}},
    )["task"]
    registry._threads[row["id"]].join(2)

    def fail_sidecar_read(_task_id):
        raise AssertionError("metadata lookup must not read the result sidecar")

    monkeypatch.setattr(registry, "_load_result_sidecar_locked", fail_sidecar_read)
    metadata = registry.read_task_metadata(row["id"], session_id="parent", project_path=project)
    assert metadata == {"ok": True, "taskId": row["id"], "role": "reader", "readOnly": True,
                       "status": "completed", "canResume": False}
    assert not registry.read_task_metadata(row["id"], session_id="other", project_path=project)["ok"]
    assert not registry.read_task_metadata(row["id"], session_id="parent", project_path=str(tmp_path))["ok"]


def test_sub_agent_registry_runs_records_and_retries(tmp_path):
    calls: list[dict[str, object]] = []

    def handler(payload: dict[str, object], cancel_event: threading.Event) -> dict[str, object]:
        calls.append(payload)
        assert not cancel_event.is_set()
        return {"ok": True, "summaryText": f"indexed {payload.get('projectPath')}"}

    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("project_index_review", "Project", "Read local project index.")],
        handlers={"project_index_review": handler},
    )
    created = registry.create_task(role="project_index_review", task="scan", display_name="Manuka", project_path="ProjectA")
    task_id = created["task"]["id"]

    deadline = time.time() + 3
    payload = registry.get_task(task_id)
    while payload["task"]["status"] not in {"completed", "failed"} and time.time() < deadline:
        time.sleep(0.02)
        payload = registry.get_task(task_id)

    assert payload["task"]["status"] == "completed"
    assert payload["task"]["summary"] == "indexed ProjectA"
    assert payload["task"]["displayName"] == "Manuka"
    assert payload["task"]["events"]
    assert calls and calls[0]["projectPath"] == "ProjectA"

    retried = registry.retry_task(task_id, display_name="Kikyo")
    assert retried["ok"] is True
    assert retried["task"]["displayName"] == "Kikyo"


def test_llm_task_fields_and_child_identity_are_durable_and_retry_gets_new_identity(tmp_path):
    entered = threading.Event()
    release = threading.Event()

    def handler(payload, _cancel):
        entered.set()
        release.wait(2)
        return {"ok": True, "summaryText": "done"}

    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("llm_readonly", "Read only", "LLM", tool_profile="read-only",
                            handler="llm_readonly")],
        handlers={"llm_readonly": handler},
    )
    created = registry.create_task(role="llm_readonly", task="Review", display_name="Manuka",
                                   params={"model": "fixture-model", "systemPrompt": "Only inspect",
                                           "maxSteps": 3, "selectedMaterials": [{"name": "note", "text": "fact"}]})
    task_id = created["task"]["id"]
    assert entered.wait(1)
    task = created["task"]
    assert task["model"] == "fixture-model"
    assert task["systemPrompt"] == "Only inspect"
    assert task["maxSteps"] == 3
    assert task["childSessionId"].startswith("sub-session-")
    snapshot = registry._task_snapshot(registry._tasks[task_id])
    restored = registry._task_from_snapshot(snapshot)
    assert restored is not None and restored.child_session_id == task["childSessionId"]
    release.set()
    deadline = time.time() + 2
    while registry.get_task(task_id)["task"]["status"] == "running" and time.time() < deadline:
        time.sleep(.01)
    retried = registry.retry_task(task_id)
    assert retried["task"]["childSessionId"] != task["childSessionId"]


def test_task_linked_sub_agent_notifies_once_after_terminal_state_is_durable(tmp_path):
    terminal_events: list[dict[str, object]] = []
    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("project_index_review", "Project", "Read local project index.")],
        handlers={
            "project_index_review": lambda _payload, _cancel: {
                "ok": True,
                "summaryText": "found three relevant files",
            }
        },
        task_finished=terminal_events.append,
    )
    created = registry.create_task(
        role="project_index_review",
        task="scan",
        display_name="Manuka",
        parent_session_id="owner-session",
        params={"_taskSeed": {"schema": "vrcforge.agent_task_loop.v2", "taskId": "owner-task"}},
    )
    task_id = created["task"]["id"]

    deadline = time.time() + 3
    while not terminal_events and time.time() < deadline:
        time.sleep(0.02)

    assert len(terminal_events) == 1
    event = terminal_events[0]
    assert event["subAgentTaskId"] == task_id
    assert event["status"] == "completed"
    assert event["taskSeed"]["taskId"] == "owner-task"
    delivered = _wait_for_parent_continuation(registry, task_id, "delivered")["task"]
    assert delivered["status"] == "completed"


def test_background_read_stays_nonblocking_and_exposes_only_scoped_compact_status(tmp_path):
    entered = threading.Event()
    release = threading.Event()
    callbacks = []

    def handler(_payload, _cancel_event):
        entered.set()
        release.wait(3)
        return {"ok": True, "summaryText": "The requested files agree.",
                "plannerEvidence": {"fileCount": 2},
                "rawResult": {"largeEvidence": "private detail" * 10000}}

    project = str(tmp_path / "project")
    registry = SubAgentTaskRegistry(
        tmp_path / "registry",
        roles=[SubAgentRole("reader", "Reader", "Inspect files.", handler="llm_readonly", read_only=True)],
        handlers={"reader": handler},
        task_finished=callbacks.append,
    )
    task = registry.create_task(
        role="reader", task="Compare the files.", parent_session_id="parent-session", project_path=project,
        params={"_taskSeed": {"sessionId": "parent-session", "projectRoot": project,
                              "_backgroundRead": True, "_nativeSnapshot": "private" * 10000}},
    )["task"]
    assert entered.wait(1)
    assert registry.parent_delivery_pending("parent-session") is False

    running = registry.read_background_task(task["id"], session_id="parent-session", project_path=project)
    assert running["ok"] and running["status"] in {"queued", "running"}
    assert running["taskId"] == task["id"]
    assert "result" not in running
    assert not registry.read_background_task(task["id"], session_id="other-session", project_path=project)["ok"]
    assert not registry.read_background_task(task["id"], session_id="parent-session", project_path=str(tmp_path))["ok"]

    release.set()
    registry._threads[task["id"]].join(3)
    terminal = registry.read_background_task(task["id"], session_id="parent-session", project_path=project)
    assert terminal["status"] == "completed"
    assert terminal["summary"] == "The requested files agree."
    assert terminal["plannerEvidence"] == {"fileCount": 2}
    assert terminal["canResume"] is False
    assert "_taskSeed" not in registry._tasks[task["id"]].params
    assert callbacks == []


def test_background_read_requires_explicit_keepalive_for_resume(tmp_path):
    role = SubAgentRole("reader", "Reader", "Inspect files.", handler="llm_readonly", read_only=True)
    registry = SubAgentTaskRegistry(
        tmp_path, roles=[role], handlers={role.id: lambda *_: {"ok": True, "resumable": True}},
    )

    def completed(keep_alive):
        row = registry.create_task(
            role=role.id, task="Inspect one bounded question.", parent_session_id="parent-session",
            project_path=str(tmp_path / "project"), params={
                "keepAlive": keep_alive,
                "_taskSeed": {"sessionId": "parent-session", "projectRoot": str(tmp_path / "project"),
                              "_backgroundRead": True, "keepAlive": keep_alive},
            },
        )["task"]
        registry._threads[row["id"]].join(2)
        return registry.get_task(row["id"])["task"]

    one_shot = completed(False)
    assert one_shot["canResume"] is False
    report = registry.read_background_task(
        one_shot["id"], session_id="parent-session", project_path=str(tmp_path / "project"),
    )
    assert report["status"] == "completed" and not report["summary"]
    assert registry.resume_task(one_shot["id"], task="Continue a one-shot task.")["ok"] is False
    assert completed(True)["canResume"] is True


def test_parent_continuation_callback_failure_is_not_replayed_after_restart(tmp_path):
    callback_attempts: list[dict[str, object]] = []

    def fail_callback(event: dict[str, object]) -> None:
        callback_attempts.append(event)
        raise RuntimeError("temporary callback fault")

    roles = [SubAgentRole("project_index_review", "Project", "Read local project index.")]
    handlers = {
        "project_index_review": lambda _payload, _cancel: {
            "ok": True,
            "summaryText": "durable result",
        }
    }
    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=roles,
        handlers=handlers,
        task_finished=fail_callback,
    )
    task_id = registry.create_task(
        role="project_index_review",
        task="scan",
        display_name="Manuka",
        parent_session_id="owner-session",
        params={"_taskSeed": {"schema": "vrcforge.agent_task_loop.v2", "taskId": "owner-task"}},
    )["task"]["id"]

    interrupted = _wait_for_parent_continuation(registry, task_id, "interrupted")["task"]
    registry._threads[task_id].join(3)
    assert interrupted["status"] == "completed"
    assert len(callback_attempts) == 1
    interrupted_events = registry.interrupted_parent_continuations()
    assert [event["subAgentTaskId"] for event in interrupted_events] == [task_id]
    assert interrupted_events[0]["taskSeed"]["taskId"] == "owner-task"

    replayed_events: list[dict[str, object]] = []
    restarted = SubAgentTaskRegistry(
        tmp_path,
        roles=roles,
        handlers=handlers,
        task_finished=replayed_events.append,
    )
    recovered = restarted.get_task(task_id)["task"]
    assert recovered["parentContinuationStatus"] == "interrupted"
    assert replayed_events == []

    duplicate_events: list[dict[str, object]] = []
    reopened = SubAgentTaskRegistry(
        tmp_path,
        roles=roles,
        handlers=handlers,
        task_finished=duplicate_events.append,
    )
    assert reopened.get_task(task_id)["task"]["parentContinuationStatus"] == "interrupted"
    assert duplicate_events == []


def test_startup_can_stage_parent_replay_without_blocking_on_the_callback(tmp_path):
    roles = [SubAgentRole("project_index_review", "Project", "Read local project index.")]
    handlers = {
        "project_index_review": lambda _payload, _cancel: {
            "ok": True,
            "summaryText": "durable result",
        }
    }

    task_id = "sub_pending_parent_replay"
    _write_task_projection(
        tmp_path,
        task_id,
        "completed",
        task_seed={"schema": "vrcforge.agent_task_loop.v2", "taskId": "owner-task"},
        parent_continuation_status="pending",
    )

    replayed: list[dict[str, object]] = []
    restarted = SubAgentTaskRegistry(
        tmp_path,
        roles=roles,
        handlers=handlers,
        task_finished=replayed.append,
        reconcile_on_init=False,
    )
    assert restarted.reconcile_startup(replay_parent_continuations=False) is True
    assert replayed == []
    assert restarted.get_task(task_id)["task"]["parentContinuationStatus"] == "pending"

    assert restarted.replay_parent_continuations() == 1
    assert len(replayed) == 1
    assert restarted.get_task(task_id)["task"]["parentContinuationStatus"] == "delivered"


def test_deferred_projection_load_reads_once_during_owner_reconcile(tmp_path):
    task_id = "sub_deferred_projection"
    _write_task_projection(tmp_path, task_id, "completed")
    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("project_index_review", "Project", "Read local project index.")],
        handlers={},
        reconcile_on_init=False,
        defer_projection_load=True,
    )
    reads = 0
    read_projection = registry._read_projection_state_locked

    def count_projection_reads(*, strict_io):
        nonlocal reads
        reads += 1
        return read_projection(strict_io=strict_io)

    registry._read_projection_state_locked = count_projection_reads
    assert reads == 0
    assert registry.reconcile_startup(refresh_from_disk=True, replay_parent_continuations=False)
    assert reads == 1
    assert registry.get_task(task_id)["task"]["status"] == "completed"


def test_delivered_marker_failure_never_replays_a_dispatched_side_effect(tmp_path):
    task_id = "sub_dispatched_once"
    _write_task_projection(
        tmp_path,
        task_id,
        "completed",
        task_seed={"schema": "vrcforge.agent_task_loop.v2", "taskId": "owner-task"},
        parent_continuation_status="pending",
    )
    roles = [SubAgentRole("project_index_review", "Project", "Read local project index.")]
    handlers = {"project_index_review": lambda _payload, _cancel: {"ok": True}}
    effects: list[str] = []
    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=roles,
        handlers=handlers,
        task_finished=lambda _event: effects.append("executed"),
        reconcile_on_init=False,
    )
    original_commit = registry._commit_task_event_locked

    def fail_delivered_commit(current, next_task, event, data, **kwargs):
        if event == "parent_continuation_delivered":
            raise OSError("durable marker unavailable")
        return original_commit(current, next_task, event, data, **kwargs)

    registry._commit_task_event_locked = fail_delivered_commit
    assert registry.replay_parent_continuations() == 1
    assert effects == ["executed"]
    assert registry.get_task(task_id)["task"]["parentContinuationStatus"] == "dispatching"

    replayed: list[dict[str, object]] = []
    restarted = SubAgentTaskRegistry(
        tmp_path,
        roles=roles,
        handlers=handlers,
        task_finished=replayed.append,
    )
    assert restarted.get_task(task_id)["task"]["parentContinuationStatus"] == "interrupted"
    assert effects == ["executed"]
    assert replayed == []


def test_hung_handler_times_out_and_produces_terminal_event(tmp_path):
    """A hung sub-agent must eventually fail so the parent turn is never parked
    in waiting_for_tool forever (Codex bounds wait_agent at 1h hard max)."""
    import threading as _threading

    release = _threading.Event()

    def hung_handler(_payload, cancel_event):
        # Simulate a hung model turn: never returns until cancelled.
        while not cancel_event.is_set():
            cancel_event.wait(0.05)

    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("project_index_review", "Project", "Read local project index.")],
        handlers={"project_index_review": hung_handler},
    )
    task_id = registry.create_task(
        role="project_index_review",
        task="scan",
        display_name="Manuka",
        params={"timeoutSeconds": 1},
    )["task"]["id"]

    failed = _wait_for_status(registry, task_id, {"failed"}, timeout=6.0)["task"]
    assert failed["status"] == "failed", failed
    assert failed.get("errorCode") == "sub_agent_task_timeout", failed.get("errorCode")
    assert "watchdog" in failed.get("error", "").lower() or "exceeded" in failed.get("error", "").lower()


def test_watchdog_keeps_execution_capacity_until_handlers_exit(tmp_path):
    max_concurrent = SUB_AGENT_MAX_CONCURRENT_HARD_LIMIT
    lane_budget = RuntimeLaneBudget(total_limit=max_concurrent, background_limit=1)
    release = [threading.Event() for _ in range(max_concurrent)]
    finished = threading.Condition()
    reports = set()

    def handler(payload, _cancel):
        task = payload["task"]
        if task != "replacement":
            release[int(task)].wait()
        return {"ok": True, "summaryText": "finished"}

    def report(event):
        with finished:
            reports.add(event["subAgentTaskId"])
            finished.notify_all()
        return {"status": "enqueued"}

    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("worker", "Worker", "Read-only worker.")],
        handlers={"worker": handler},
        max_concurrent=max_concurrent,
        lane_budget=lane_budget,
        task_finished=report,
    )

    def start(task):
        return registry.create_task(
            role="worker", task=str(task), display_name="Worker",
            parent_session_id=f"parent-{task}",
            params={"timeoutSeconds": 1, "_taskSeed": {"task": str(task)}},
        )["task"]["id"]

    task_ids = []
    try:
        task_ids = [start(i) for i in range(max_concurrent)]
        for task_id in task_ids:
            assert _wait_for_status(registry, task_id, {"failed"})["task"]["errorCode"] == "sub_agent_task_timeout"
        with finished:
            assert finished.wait_for(lambda: reports == set(task_ids), timeout=2)
        with pytest.raises(RuntimeError, match="Sub-agent concurrency limit reached"):
            start("replacement")
        assert registry.list_tasks()["runningCount"] == max_concurrent
        assert not lane_budget.acquire("background", "background")

        release[0].set()
        registry._threads[task_ids[0]].join(2)
        assert registry.list_tasks()["runningCount"] == max_concurrent - 1
        replacement = start("replacement")
        _wait_for_status(registry, replacement, {"completed"})
        assert registry.shutdown(timeout_seconds=0)["timedOutTaskIds"] == sorted(task_ids[1:])
    finally:
        for gate in release:
            gate.set()
        assert registry.shutdown(timeout_seconds=3)["ok"]
        assert lane_budget.snapshot()["total"] == 0


def test_task_crash_failure_never_leaks_raw_exception_text(tmp_path):
    """A crashing handler preserves its explanation but sanitizes private values."""
    def crashing_handler(_payload, _cancel):
        raise RuntimeError(
            "Failed to open secret local path 'C:/Users/Example Name/token.json'; "
            "api_key=fixture-key-private; endpoint https://auth-user:fixture-password@invalid.test.",
        )

    parent_events = []
    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("project_index_review", "Project", "Read local project index.")],
        handlers={"project_index_review": crashing_handler},
        task_finished=parent_events.append,
    )
    task_id = registry.create_task(
        role="project_index_review",
        task="scan",
        display_name="Manuka",
        params={"_taskSeed": {"taskId": "parent"}},
    )["task"]["id"]

    failed = _wait_for_status(registry, task_id, {"failed"})["task"]
    assert failed["status"] == "failed"
    assert failed.get("errorCode") == "sub_agent_task_failed"
    assert failed["error"].startswith("RuntimeError: Failed to open")
    assert "token.json" not in failed.get("error", "")
    assert failed.get("error", "").strip(), "a controlled human message must remain"
    registry._threads[task_id].join(2)
    diagnostic = failed["runtimeError"]
    assert diagnostic["detail"]["exceptionType"] == "RuntimeError"
    assert "Failed to open" in diagnostic["detail"]["reason"]
    assert parent_events[0]["runtimeError"] == diagnostic
    assert "fixture-key-private" not in json.dumps(parent_events)
    assert "fixture-password" not in json.dumps(parent_events)
    assert "token.json" not in json.dumps(parent_events)
    log = registry._event_log_path().read_text(encoding="utf-8")
    assert all(secret not in log for secret in ("fixture-key-private", "fixture-password", "token.json"))

    # Durable replay keeps the code: restart the registry from the same dir.
    restarted = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("project_index_review", "Project", "Read local project index.")],
        handlers={},
    )
    replayed = restarted.get_task(task_id)["task"]
    assert replayed.get("errorCode") == "sub_agent_task_failed"
    assert "token.json" not in replayed.get("error", "")
    assert replayed["runtimeError"] == diagnostic


@pytest.mark.parametrize("max_steps, requested_budget, expected", [(None, None, None), (7, None, 7), (7, 40, 40)])
def test_create_stamps_role_name_route_budget_and_full_parent_identity(tmp_path, max_steps, requested_budget, expected):
    role = SubAgentRole(
        "verifier", "Fixture verifier", "Read files.", handler="llm_readonly", model="role-model", max_steps=max_steps,
    )
    route_requests = []
    worker_payloads = []
    parent_client_id = "parent-" + "x" * 260

    def route(provider, model, thinking_level, inherited):
        route_requests.append((provider, model))
        return provider or "fixture-provider", model, thinking_level or ""

    def handler(payload, _cancel):
        worker_payloads.append(payload)
        return {"ok": True, "resumable": True}

    registry = SubAgentTaskRegistry(tmp_path, [role], {role.id: handler}, resolve_model_route=route)
    task = registry.create_task(
        role=role.id, task="Inspect", parent_session_id="parent",
        params={"maxSteps": requested_budget, "_taskSeed": {"clientTurnId": parent_client_id}},
    )["task"]
    assert task["displayName"] == "Fixture verifier"
    assert task["provider"] == "fixture-provider"
    assert task["model"] == "role-model"
    assert task["maxSteps"] == expected
    assert task["parentClientTurnId"] == parent_client_id
    registry._threads[task["id"]].join(2)
    assert worker_payloads[0]["maxSteps"] == expected
    assert worker_payloads[0]["parentClientTurnId"] == parent_client_id
    assert route_requests == [("", "role-model")]

    reopened = SubAgentTaskRegistry(tmp_path, [role], {role.id: handler}, resolve_model_route=route)
    restored = reopened.get_task(task["id"])["task"]
    assert restored["maxSteps"] == expected
    assert restored["parentClientTurnId"] == parent_client_id
    resumed = reopened.resume_task(task["id"], task="Inspect again")["task"]
    reopened._threads[resumed["id"]].join(2)
    assert route_requests == [("", "role-model")]
    assert resumed["providerRoute"] == restored["providerRoute"]


def test_handler_ok_false_is_a_durable_failed_task(tmp_path):
    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("project_index_review", "Project", "Read local project index.")],
        handlers={
            "project_index_review": lambda _payload, _cancel: {
                "ok": False,
                "summaryText": "project review could not finish",
                "error": "project index unavailable",
            }
        },
    )
    task_id = registry.create_task(
        role="project_index_review",
        task="scan",
        display_name="Manuka",
    )["task"]["id"]

    failed = _wait_for_status(registry, task_id, {"failed"})["task"]
    assert failed["status"] == "failed"
    assert failed["summary"] == "project review could not finish"
    assert failed["error"] == "project index unavailable"
    assert failed["result"]["ok"] is False
    assert failed["resultAvailable"] is True
    assert [
        event["event"]
        for event in registry.recent_events()
        if event.get("taskId") == task_id and event.get("event") in {"completed", "failed"}
    ] == ["failed"]

    reopened = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("project_index_review", "Project", "Read local project index.")],
        handlers={"project_index_review": lambda _payload, _cancel: {"ok": True}},
    )
    assert reopened.get_task(task_id)["task"]["status"] == "failed"


def test_worker_failure_keeps_model_report_and_safe_error_separate(tmp_path):
    report = "The first material binding was verified."
    reason = "Model response timed out while reading '/home/user/private/model.txt'."
    role = SubAgentRole("fixture", "Fixture", "Read only")
    parent_events = []
    registry = SubAgentTaskRegistry(tmp_path, [role], {
        role.id: lambda _p, _e: {
            "ok": False,
            "status": "interrupted",
            "finalReport": report,
            "runtimeError": {
                "code": "provider_timeout",
                "message": reason,
                "detail": {"exceptionType": "TimeoutError", "statusCode": 504},
            },
        },
    }, task_finished=parent_events.append)
    task_id = registry.create_task(role=role.id, task="Read", params={"_taskSeed": {"taskId": "parent"}})["task"]["id"]
    registry._threads[task_id].join(2)
    task = registry.get_task(task_id)["task"]
    assert task["status"] == "interrupted"
    assert task["errorCode"] == "provider_timeout"
    assert task["runtimeError"]["detail"]["statusCode"] == 504
    assert task["result"]["finalReport"] == report
    assert "response timed out" in task["error"]
    assert "timed out" not in task["result"]["finalReport"]
    assert parent_events[0]["runtimeError"] == task["runtimeError"]
    assert parent_events[0]["result"]["finalReport"] == report
    for artifact in (registry._event_log_path(), registry._result_path(task_id)):
        assert "/home/user/private" not in artifact.read_text(encoding="utf-8")


def test_interactive_lane_signal_never_inverts_registry_and_idle_commit_locks(
    tmp_path: Path,
) -> None:
    budget = RuntimeLaneBudget()
    gate = MemoryReviewIdleGate()
    budget.set_interactive_acquire_callback(gate.signal_activity)
    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("project_index_review", "Project", "Read local project index.")],
        handlers={
            "project_index_review": lambda _payload, _cancel: {
                "ok": True,
                "summaryText": "done",
            }
        },
        lane_budget=budget,
    )
    generation = gate.try_acquire(lambda: "", lambda: None)
    assert generation is not None
    commit_entered = threading.Event()
    allow_commit = threading.Event()
    commit_finished = threading.Event()
    create_finished = threading.Event()
    results: dict[str, object] = {}

    def commit() -> None:
        def critical_section() -> None:
            commit_entered.set()
            assert allow_commit.wait(timeout=5)
            with registry._lock:  # noqa: SLF001 - exact lock-order regression.
                pass

        results["commit"] = gate.run_if_current(generation, critical_section)
        commit_finished.set()

    def create() -> None:
        results["create"] = registry.create_task(
            role="project_index_review",
            task="scan",
            display_name="Worker",
        )
        create_finished.set()

    commit_thread = threading.Thread(target=commit)
    create_thread = threading.Thread(target=create)
    commit_thread.start()
    assert commit_entered.wait(timeout=2)
    create_thread.start()
    assert not create_finished.wait(timeout=0.1)
    allow_commit.set()
    commit_thread.join(timeout=5)
    create_thread.join(timeout=5)

    assert not commit_thread.is_alive()
    assert not create_thread.is_alive()
    assert commit_finished.is_set()
    assert create_finished.is_set()
    assert results["commit"] is True
    assert isinstance(results["create"], dict)


def test_sub_agent_registry_cancel_sets_event(tmp_path):
    entered = threading.Event()
    released = threading.Event()

    def handler(_payload: dict[str, object], cancel_event: threading.Event) -> dict[str, object]:
        entered.set()
        while not cancel_event.is_set():
            time.sleep(0.01)
        released.set()
        return {"ok": True, "summaryText": "should not complete"}

    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("validation_triage", "Validation", "Read-only validation.")],
        handlers={"validation_triage": handler},
    )
    created = registry.create_task(role="validation_triage", task="validate", display_name="Rindo")
    task_id = created["task"]["id"]
    assert entered.wait(1)

    cancelled = registry.cancel_task(task_id)
    assert cancelled["ok"] is True
    assert cancelled["task"]["cancelRequested"] is True
    assert released.wait(1)

    deadline = time.time() + 3
    payload = registry.get_task(task_id)
    while payload["task"]["status"] not in {"cancelled", "failed"} and time.time() < deadline:
        time.sleep(0.02)
        payload = registry.get_task(task_id)

    assert payload["task"]["status"] == "cancelled"


@pytest.mark.parametrize("wait_status", ["waiting_for_approval", "waiting_for_continuation"])
def test_waiting_worker_can_be_cancelled_and_late_child_settlement_is_ignored(tmp_path, wait_status):
    delivered: list[dict[str, object]] = []
    cancelled_child: list[dict[str, str]] = []
    deferred = []

    def handler(_payload: dict[str, object], _cancel_event: threading.Event) -> dict[str, object]:
        return {"status": wait_status, "summaryText": "waiting for child", "sessionId": "child-session"}

    def cancel_child(params):
        cancelled_child.append(params)
        assert not registry.cancel_task(task_id)["ok"]
        registry.settle_worker_turn(task_id, {"sessionId": "child-session", "status": "completed", "summary": "late"})
        return {"ok": len(cancelled_child) > 1, "error": "retry child cancellation"}

    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("llm_worker", "Worker", "Worker.", handler="llm_worker", read_only=False)],
        handlers={"llm_worker": handler},
        task_finished=delivered.append,
        cancel_child_runtime=cancel_child,
        defer_cancelled_parent_delivery=deferred.append,
    )
    task_id = registry.create_task(
        role="llm_worker", task="continue", display_name="Worker", parent_session_id="parent-session",
        params={"_taskSeed": {"sessionId": "parent-session", "turnId": "parent-turn", "clientTurnId": "parent-client"}},
        _child_session_id="child-session",
    )["task"]["id"]
    task = _wait_for_status(registry, task_id, {wait_status})["task"]
    assert task_id in registry.active_parent_task_ids("parent-session", parent_turn_id="parent-turn")
    assert registry.parent_delivery_pending("parent-session") is False

    failed = registry.cancel_task(task_id)
    assert not failed["ok"] and failed["task"]["status"] == wait_status
    assert not delivered
    cancelled = registry.cancel_task(task_id)
    assert cancelled["ok"] is True
    assert cancelled["task"]["status"] == "cancelled"
    assert not delivered and cancelled["task"]["parentContinuationStatus"] == "pending"
    [deliver] = deferred
    deliver()
    assert cancelled_child == [{"sessionId": "child-session", "reason": "sub_agent_cancelled"}] * 2
    assert registry.active_parent_task_ids("parent-session", parent_turn_id="parent-turn") == []
    registry.settle_worker_turn(task_id, {"sessionId": "child-session", "status": "completed", "summary": "late"})
    assert registry.get_task(task_id)["task"]["status"] == "cancelled"
    assert delivered and delivered[-1]["status"] == "cancelled"


def test_registry_shutdown_rejects_admission_cancels_worker_and_defers_continuation(tmp_path):
    entered = threading.Event()
    continuations: list[dict[str, object]] = []

    def handler(_payload: dict[str, object], cancel_event: threading.Event) -> dict[str, object]:
        entered.set()
        assert cancel_event.wait(2)
        return {"ok": True, "summaryText": "cancelled during shutdown"}

    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("validation_triage", "Validation", "Read-only validation.")],
        handlers={"validation_triage": handler},
        task_finished=continuations.append,
    )
    task_id = registry.create_task(
        role="validation_triage",
        task="validate",
        display_name="Rindo",
        parent_session_id="owner-session",
        params={"_taskSeed": {"schema": "vrcforge.agent_task_loop.v2", "taskId": "owner-task"}},
    )["task"]["id"]
    assert entered.wait(1)

    result = registry.shutdown(timeout_seconds=1)

    assert result == {
        "ok": True,
        "shutdown": True,
        "cancelRequestedTaskIds": [task_id],
        "joinedTaskIds": [task_id],
        "timedOutTaskIds": [],
        "timedOutContinuationTaskIds": [],
        "cancellationErrors": [],
    }
    task = registry.get_task(task_id)["task"]
    assert task["status"] == "cancelled"
    assert task["parentContinuationStatus"] == "pending"
    assert continuations == []
    assert registry.replay_parent_continuations() == 0
    with pytest.raises(RuntimeError, match="registry is shut down"):
        registry.create_task(
            role="validation_triage",
            task="new work",
            display_name="Rindo",
        )
    with pytest.raises(RuntimeError, match="registry is shut down"):
        registry.retry_task(task_id)

    registry.start()
    registry.reconcile_startup(refresh_from_disk=True)
    restarted_task_id = registry.create_task(
        role="validation_triage",
        task="validate after restart",
        display_name="Rindo",
    )["task"]["id"]
    restarted_shutdown = registry.shutdown(timeout_seconds=1)
    assert restarted_shutdown["cancelRequestedTaskIds"] == [restarted_task_id]
    assert restarted_shutdown["timedOutTaskIds"] == []


def test_registry_shutdown_join_is_bounded_for_uncooperative_worker(tmp_path):
    entered = threading.Event()
    release = threading.Event()

    def handler(_payload: dict[str, object], _cancel_event: threading.Event) -> dict[str, object]:
        entered.set()
        release.wait(3)
        return {"ok": True, "summaryText": "released"}

    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("validation_triage", "Validation", "Read-only validation.")],
        handlers={"validation_triage": handler},
    )
    task_id = registry.create_task(
        role="validation_triage",
        task="validate",
        display_name="Rindo",
    )["task"]["id"]
    assert entered.wait(1)

    try:
        result = registry.shutdown(timeout_seconds=0.01)
        assert result["ok"] is False
        assert result["joinedTaskIds"] == []
        assert result["timedOutTaskIds"] == [task_id]
        assert registry._threads[task_id].is_alive()  # noqa: SLF001 - bounded join ownership proof.
    finally:
        release.set()
        registry._threads[task_id].join(2)  # noqa: SLF001 - test-owned uncooperative worker cleanup.
    assert registry.get_task(task_id)["task"]["status"] == "cancelled"


def test_shutdown_wins_lane_admission_race_without_leaking_capacity(tmp_path):
    callback_entered = threading.Event()
    release_callback = threading.Event()
    create_finished = threading.Event()
    errors: list[Exception] = []
    budget = RuntimeLaneBudget()

    def block_after_lane_acquire(_token: str) -> None:
        callback_entered.set()
        assert release_callback.wait(2)

    budget.set_interactive_acquire_callback(block_after_lane_acquire)
    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("validation_triage", "Validation", "Read-only validation.")],
        handlers={"validation_triage": lambda _payload, _cancel: {"ok": True}},
        lane_budget=budget,
    )

    def create() -> None:
        try:
            registry.create_task(
                role="validation_triage",
                task="validate",
                display_name="Rindo",
            )
        except Exception as exc:  # noqa: BLE001 - exact rejected admission is asserted below.
            errors.append(exc)
        finally:
            create_finished.set()

    creator = threading.Thread(target=create)
    creator.start()
    assert callback_entered.wait(1)
    assert registry.shutdown(timeout_seconds=0)["ok"] is True
    release_callback.set()
    creator.join(2)

    assert create_finished.is_set()
    assert len(errors) == 1
    assert "registry is shut down" in str(errors[0])
    assert registry.list_tasks()["count"] == 0
    assert budget.snapshot()["total"] == 0


def test_shutdown_stops_startup_parent_replay_before_dispatch(tmp_path):
    task_id = "sub_pending_shutdown_replay"
    _write_task_projection(
        tmp_path,
        task_id,
        "completed",
        task_seed={"schema": "vrcforge.agent_task_loop.v2", "taskId": "owner-task"},
        parent_continuation_status="pending",
    )
    replayed: list[dict[str, object]] = []
    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("project_index_review", "Project", "Read local project index.")],
        handlers={"project_index_review": lambda _payload, _cancel: {"ok": True}},
        task_finished=replayed.append,
        reconcile_on_init=False,
    )

    assert registry.shutdown(timeout_seconds=0)["ok"] is True
    assert registry.reconcile_startup() is False
    assert registry.replay_parent_continuations() == 0
    assert replayed == []
    assert registry.get_task(task_id)["task"]["parentContinuationStatus"] == "pending"


def test_shutdown_boundedly_reports_an_inflight_parent_continuation(tmp_path):
    task_id = "sub_inflight_shutdown"
    _write_task_projection(
        tmp_path,
        task_id,
        "completed",
        task_seed={"schema": "vrcforge.agent_task_loop.v2", "taskId": "owner-task"},
        parent_continuation_status="pending",
    )
    entered = threading.Event()
    release = threading.Event()

    def block_continuation(_event: dict[str, object]) -> None:
        entered.set()
        assert release.wait(2)

    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("project_index_review", "Project", "Read local project index.")],
        handlers={"project_index_review": lambda _payload, _cancel: {"ok": True}},
        task_finished=block_continuation,
        reconcile_on_init=False,
    )
    replay = threading.Thread(target=registry.replay_parent_continuations)
    replay.start()
    assert entered.wait(1)

    result = registry.shutdown(timeout_seconds=0.01)
    assert result["ok"] is False
    assert result["timedOutContinuationTaskIds"] == [task_id]
    assert result["timedOutTaskIds"] == []

    release.set()
    replay.join(2)
    assert registry.get_task(task_id)["task"]["parentContinuationStatus"] == "delivered"


def test_shutdown_during_parent_replay_does_not_dispatch_the_next_pending_task(tmp_path):
    task_ids = ["sub_pending_replay_first", "sub_pending_replay_second"]
    event_log = tmp_path / "sub-agent-events.jsonl"
    projections: list[str] = []
    for task_id in task_ids:
        _write_task_projection(
            tmp_path,
            task_id,
            "completed",
            task_seed={"schema": "vrcforge.agent_task_loop.v2", "taskId": task_id},
            parent_continuation_status="pending",
        )
        projections.append(event_log.read_text(encoding="utf-8"))
    event_log.write_text("".join(projections), encoding="utf-8")

    replayed: list[str] = []
    registry: SubAgentTaskRegistry

    def stop_after_first(event: dict[str, object]) -> None:
        replayed.append(str(event.get("subAgentTaskId") or ""))
        registry.shutdown(timeout_seconds=0)

    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("project_index_review", "Project", "Read local project index.")],
        handlers={"project_index_review": lambda _payload, _cancel: {"ok": True}},
        task_finished=stop_after_first,
        reconcile_on_init=False,
    )

    assert registry.replay_parent_continuations(task_ids) == 1
    assert replayed == [task_ids[0]]
    assert registry.get_task(task_ids[0])["task"]["parentContinuationStatus"] == "delivered"
    assert registry.get_task(task_ids[1])["task"]["parentContinuationStatus"] == "pending"


def _wait_for_status(registry: SubAgentTaskRegistry, task_id: str, statuses: set[str], timeout: float = 3.0) -> dict:
    deadline = time.time() + timeout
    payload = registry.get_task(task_id)
    while payload["task"]["status"] not in statuses and time.time() < deadline:
        time.sleep(0.02)
        payload = registry.get_task(task_id)
    return payload


def _wait_for_parent_continuation(
    registry: SubAgentTaskRegistry,
    task_id: str,
    status: str,
    timeout: float = 3.0,
) -> dict:
    deadline = time.time() + timeout
    payload = registry.get_task(task_id)
    while payload["task"].get("parentContinuationStatus") != status and time.time() < deadline:
        time.sleep(0.02)
        payload = registry.get_task(task_id)
    return payload


def _write_task_projection(
    tmp_path,
    task_id: str,
    status: str,
    *,
    task_seed: dict[str, object] | None = None,
    parent_continuation_status: str = "",
) -> None:
    timestamp = "2026-01-01T00:00:00+00:00"
    snapshot = {
        "id": task_id,
        "role": "project_index_review",
        "displayName": "Manuka",
        "task": "scan",
        "parentChatId": "chat-recovery",
        "parentSessionId": "session-recovery",
        "projectPath": "ProjectA",
        "toolProfile": "read-only",
        "status": status,
        "createdAt": timestamp,
        "startedAt": timestamp if status != "queued" else "",
        "stoppedAt": "",
        "updatedAt": timestamp,
        "cancelRequested": status == "cancelling",
        "summary": "",
        "error": "",
        "eventCount": 2,
        "revision": 2,
        "retryOf": "",
        "handoffStatus": "",
        "handoffAt": "",
        "mergedAt": "",
        "mergedChatId": "",
        "mergeDecision": "",
        "parentContinuationStatus": parent_continuation_status,
        "resultAvailable": False,
        "resultUnavailable": False,
        "params": {"_taskSeed": task_seed} if task_seed is not None else {},
    }
    event = {
        "schema": SUB_AGENT_LOG_SCHEMA,
        "timestamp": timestamp,
        "taskId": task_id,
        "event": "started",
        "revision": 2,
        "data": {},
        "task": snapshot,
    }
    (tmp_path / "sub-agent-events.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")


def _write_result_sidecar(tmp_path, task_id: str, payload: dict) -> None:
    result_dir = tmp_path / "results"
    result_dir.mkdir(parents=True, exist_ok=True)
    (result_dir / f"{task_id}.json").write_text(json.dumps(payload) + "\n", encoding="utf-8")


def test_restart_preserves_jsonl_records_containing_unicode_line_separators(tmp_path):
    task_id = "sub_unicode_separator"
    _write_task_projection(tmp_path, task_id, "completed")
    log = tmp_path / "sub-agent-events.jsonl"
    entry = json.loads(log.read_text(encoding="utf-8"))
    entry["task"]["task"] = "first paragraph\u2028second paragraph"
    log.write_text(json.dumps(entry, ensure_ascii=False) + '\n{"task":', encoding="utf-8")

    registry = SubAgentTaskRegistry(tmp_path, roles=[], handlers={}, reconcile_on_init=False)

    restored = registry.get_task(task_id)
    assert restored["ok"] is True
    assert restored["task"]["task"] == entry["task"]["task"]
    assert [event["taskId"] for event in restored["task"]["events"]] == [task_id]
    assert registry.recent_events(limit=1) == []


def test_merge_task_adopted_records_terminal_decision_and_event(tmp_path):
    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("project_index_review", "Project", "Read local project index.")],
        handlers={"project_index_review": lambda _payload, _cancel_event: {"ok": True, "summaryText": "done"}},
    )
    created = registry.create_task(
        role="project_index_review",
        task="scan",
        display_name="Manuka",
        parent_chat_id="chat-1",
    )
    task_id = created["task"]["id"]
    payload = _wait_for_status(registry, task_id, {"completed", "failed"})
    assert payload["task"]["status"] == "completed"
    assert payload["task"]["mergeDecision"] == ""

    merged = registry.merge_task(task_id, decision="adopted", chat_id="chat-1")
    assert merged["ok"] is True
    assert merged["task"]["mergeDecision"] == "adopted"
    assert merged["task"]["mergedChatId"] == "chat-1"
    assert merged["task"]["mergedAt"]
    merge_events = [event for event in registry.recent_events() if event.get("event") == "merged"]
    assert merge_events and merge_events[-1]["data"]["decision"] == "adopted"
    assert merge_events[-1]["data"]["chatId"] == "chat-1"

    # Repeating the same decision is idempotent; a conflicting decision is rejected.
    replay = registry.merge_task(task_id, decision="adopted", chat_id="chat-1")
    assert replay["ok"] is True
    assert replay["message"] == "task already merged"
    assert replay["task"]["mergeDecision"] == "adopted"
    assert replay["task"]["mergedChatId"] == "chat-1"
    conflict = registry.merge_task(task_id, decision="dismissed", chat_id="chat-1")
    assert conflict["ok"] is False
    assert "already adopted" in conflict["error"]
    assert len([event for event in registry.recent_events() if event.get("event") == "merged"]) == 1


def test_merge_task_rejects_non_completed_unknown_and_bad_decision(tmp_path):
    entered = threading.Event()

    def handler(_payload: dict[str, object], cancel_event: threading.Event) -> dict[str, object]:
        entered.set()
        cancel_event.wait(3)
        return {"ok": True}

    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("validation_triage", "Validation", "Read-only validation.")],
        handlers={"validation_triage": handler},
    )
    created = registry.create_task(role="validation_triage", task="validate", display_name="Rindo")
    task_id = created["task"]["id"]
    assert entered.wait(1)

    running_merge = registry.merge_task(task_id, decision="adopted")
    assert running_merge["ok"] is False
    assert "only completed" in running_merge["error"]

    missing = registry.merge_task("sub_missing", decision="adopted")
    assert missing["ok"] is False
    assert "not found" in missing["error"]

    bad_decision = registry.merge_task(task_id, decision="archived")
    assert bad_decision["ok"] is False
    assert "adopted or dismissed" in bad_decision["error"]

    registry.cancel_task(task_id)
    payload = _wait_for_status(registry, task_id, {"cancelled", "failed"})
    assert payload["task"]["status"] == "cancelled"
    cancelled_merge = registry.merge_task(task_id, decision="dismissed")
    assert cancelled_merge["ok"] is False
    assert "only completed" in cancelled_merge["error"]


def test_merge_task_dismissed_keeps_task_serialized_fields(tmp_path):
    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("project_index_review", "Project", "Read local project index.")],
        handlers={"project_index_review": lambda _payload, _cancel_event: {"ok": True, "summaryText": "done"}},
    )
    created = registry.create_task(
        role="project_index_review",
        task="scan",
        display_name="Kikyo",
        parent_chat_id="chat-2",
    )
    task_id = created["task"]["id"]
    payload = _wait_for_status(registry, task_id, {"completed", "failed"})
    assert payload["task"]["status"] == "completed"

    merged = registry.merge_task(task_id, decision="dismissed")
    assert merged["ok"] is True
    assert merged["task"]["mergeDecision"] == "dismissed"
    assert merged["task"]["mergedChatId"] == "chat-2"
    listed = registry.list_tasks()["tasks"]
    target = next(item for item in listed if item["id"] == task_id)
    assert target["mergeDecision"] == "dismissed"
    assert target["mergedAt"]


def test_sub_agent_registry_clamps_configured_concurrency_to_hard_limit(tmp_path):
    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("project_index_review", "Project", "Read local project index.")],
        handlers={"project_index_review": lambda _payload, _cancel_event: {"ok": True}},
        max_concurrent=99,
    )

    assert registry.max_concurrent == SUB_AGENT_MAX_CONCURRENT_HARD_LIMIT
    assert registry.list_tasks()["maxConcurrent"] == SUB_AGENT_MAX_CONCURRENT_HARD_LIMIT


def test_shared_runtime_lane_reserves_interactive_headroom(tmp_path):
    release = threading.Event()

    def handler(_payload: dict[str, object], _cancel_event: threading.Event) -> dict[str, object]:
        release.wait(3)
        return {"ok": True, "summaryText": "done"}

    lanes = RuntimeLaneBudget()
    background_tokens = [f"goal-{index}" for index in range(12)]
    assert all(lanes.acquire("background", token) for token in background_tokens)
    assert lanes.acquire("background", "goal-over-limit") is False
    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("project_index_review", "Project", "Read local project index.")],
        handlers={"project_index_review": handler},
        max_concurrent=5,
        lane_budget=lanes,
    )
    task_ids: list[str] = []
    try:
        for index in range(4):
            created = registry.create_task(
                role="project_index_review",
                task=f"scan {index}",
                display_name=f"Worker {index}",
            )
            task_ids.append(created["task"]["id"])
        assert lanes.snapshot()["total"] == 16
        with pytest.raises(RuntimeError, match="Shared runtime concurrency limit"):
            registry.create_task(
                role="project_index_review",
                task="blocked only at total cap",
                display_name="Worker blocked",
            )

        assert lanes.release(background_tokens.pop()) is True
        created = registry.create_task(
            role="project_index_review",
            task="interactive slot after one background release",
            display_name="Worker 4",
        )
        task_ids.append(created["task"]["id"])
        assert lanes.snapshot()["total"] == 16
    finally:
        release.set()
        for task_id in task_ids:
            _wait_for_status(registry, task_id, {"completed", "failed", "cancelled"})
        for token in background_tokens:
            lanes.release(token)

    assert lanes.snapshot()["total"] == 0


def test_completed_task_and_result_rehydrate_with_immutable_owner(tmp_path):
    roles = [SubAgentRole("project_index_review", "Project", "Read local project index.")]
    handlers = {
        "project_index_review": lambda _payload, _cancel_event: {
            "ok": True,
            "summaryText": "durable result",
            "details": {"finding": "kept"},
        }
    }
    registry = SubAgentTaskRegistry(tmp_path, roles=roles, handlers=handlers)
    created = registry.create_task(
        role="project_index_review",
        task="scan",
        display_name="Manuka",
        parent_chat_id="chat-a",
        parent_session_id="session-a",
        project_path="ProjectA",
    )
    task_id = created["task"]["id"]
    completed = _wait_for_status(registry, task_id, {"completed", "failed"})["task"]
    assert completed["status"] == "completed"
    assert completed["handoffStatus"] == "handoff_pending"
    assert completed["resultAvailable"] is True

    reopened = SubAgentTaskRegistry(tmp_path, roles=roles, handlers=handlers)
    restored = reopened.get_task(task_id)["task"]
    assert restored["status"] == "completed"
    assert restored["result"]["details"] == {"finding": "kept"}
    assert restored["parentChatId"] == "chat-a"
    assert restored["parentSessionId"] == "session-a"
    assert restored["projectPath"] == "ProjectA"
    assert restored["revision"] == completed["revision"]

    wrong_chat = reopened.merge_task(task_id, decision="adopted", chat_id="chat-b")
    assert wrong_chat["ok"] is False
    assert "does not match" in wrong_chat["error"]


def test_task_snapshot_projects_parent_turn_owner_from_seed(tmp_path):
    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("project_index_review", "Project", "Read local project index.")],
        handlers={"project_index_review": lambda _payload, _cancel_event: {"ok": True, "summaryText": "done"}},
    )
    created = registry.create_task(
        role="project_index_review",
        task="scan",
        display_name="Owner probe",
        parent_chat_id="chat-owner",
        parent_session_id="session-owner",
        params={"_taskSeed": {"turnId": "turn-owner", "clientTurnId": "client-owner"}},
    )
    task = created["task"]
    assert task["parentTurnId"] == "turn-owner"
    assert task["parentClientTurnId"] == "client-owner"
    payload = registry._task_payload(registry._tasks[task["id"]])
    assert payload["parentTurnId"] == "turn-owner"
    assert payload["parentClientTurnId"] == "client-owner"
    registry.shutdown()


def test_retry_is_new_attempt_and_merge_revision_is_idempotent(tmp_path):
    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("project_index_review", "Project", "Read local project index.")],
        handlers={"project_index_review": lambda _payload, _cancel_event: {"ok": True, "summaryText": "done"}},
    )
    created = registry.create_task(
        role="project_index_review",
        task="scan",
        display_name="Kikyo",
        parent_chat_id="chat-1",
        parent_session_id="session-1",
        project_path="ProjectA",
    )
    original_id = created["task"]["id"]
    original = _wait_for_status(registry, original_id, {"completed", "failed"})["task"]
    stale = registry.merge_task(
        original_id,
        decision="adopted",
        chat_id="chat-1",
        expected_revision=original["revision"] - 1,
    )
    assert stale["ok"] is False
    assert stale["currentRevision"] == original["revision"]
    merged = registry.merge_task(
        original_id,
        decision="adopted",
        chat_id="chat-1",
        expected_revision=original["revision"],
    )
    assert merged["ok"] is True
    replay = registry.merge_task(
        original_id,
        decision="adopted",
        chat_id="chat-1",
        expected_revision=original["revision"],
    )
    assert replay["ok"] is True
    assert replay["message"] == "task already merged"

    retried = registry.retry_task(original_id)
    assert retried["ok"] is True
    assert retried["task"]["id"] != original_id
    assert retried["task"]["retryOf"] == original_id
    assert retried["task"]["parentChatId"] == "chat-1"
    assert retried["task"]["parentSessionId"] == "session-1"
    assert retried["task"]["projectPath"] == "ProjectA"


def test_cancel_transition_wins_worker_completion_race(tmp_path):
    entered = threading.Event()
    release = threading.Event()

    def handler(_payload: dict[str, object], _cancel_event: threading.Event) -> dict[str, object]:
        entered.set()
        release.wait(2)
        return {"ok": True, "summaryText": "too late"}

    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("validation_triage", "Validation", "Read-only validation.")],
        handlers={"validation_triage": handler},
    )
    task_id = registry.create_task(role="validation_triage", task="validate", display_name="Rindo")["task"]["id"]
    assert entered.wait(1)
    cancelled = registry.cancel_task(task_id)
    assert cancelled["task"]["status"] == "cancelling"
    release.set()
    terminal = _wait_for_status(registry, task_id, {"completed", "cancelled", "failed"})["task"]
    assert terminal["status"] == "cancelled"
    assert terminal["result"] is None
    assert not [event for event in registry.recent_events() if event.get("taskId") == task_id and event.get("event") == "completed"]


def test_restart_reconciles_running_and_cancelling_tasks(tmp_path):
    entered = threading.Event()
    release = threading.Event()

    def handler(_payload: dict[str, object], cancel_event: threading.Event) -> dict[str, object]:
        entered.set()
        while not release.is_set() and not cancel_event.is_set():
            time.sleep(0.01)
        return {"ok": True}

    roles = [SubAgentRole("validation_triage", "Validation", "Read-only validation.")]
    handlers = {"validation_triage": handler}
    first = SubAgentTaskRegistry(tmp_path, roles=roles, handlers=handlers)
    task_id = first.create_task(role="validation_triage", task="validate", display_name="Rindo")["task"]["id"]
    assert entered.wait(1)

    reopened = SubAgentTaskRegistry(tmp_path, roles=roles, handlers=handlers)
    restored = reopened.get_task(task_id)["task"]
    assert restored["status"] == "interrupted"
    assert "process restart" in restored["error"]

    first.cancel_task(task_id)
    release.set()


def test_startup_reconcile_can_be_deferred_and_runs_only_once(tmp_path):
    task_id = "sub_deferred_reconcile"
    _write_task_projection(tmp_path, task_id, "running")
    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("project_index_review", "Project", "Read local project index.")],
        handlers={"project_index_review": lambda _payload, _cancel_event: {"ok": True}},
        reconcile_on_init=False,
    )

    imported = registry.get_task(task_id)["task"]
    assert imported["status"] == "running"
    assert not [event for event in registry.recent_events() if event.get("event") == "interrupted"]

    assert registry.reconcile_startup() is True
    reconciled = registry.get_task(task_id)["task"]
    assert reconciled["status"] == "interrupted"
    assert registry.reconcile_startup() is False
    replayed = registry.get_task(task_id)["task"]
    assert replayed["revision"] == reconciled["revision"]
    assert len(
        [
            event
            for event in registry.recent_events()
            if event.get("taskId") == task_id and event.get("event") == "interrupted"
        ]
    ) == 1


@pytest.mark.parametrize(
    ("active_status", "terminal_status"),
    [("running", "interrupted"), ("cancelling", "cancelled")],
)
def test_startup_replays_seeded_interrupted_and_cancelled_tasks_once(
    tmp_path,
    active_status,
    terminal_status,
):
    task_id = f"sub_seeded_{active_status}"
    _write_task_projection(
        tmp_path,
        task_id,
        active_status,
        task_seed={"schema": "vrcforge.agent_task_loop.v2", "taskId": "owner-task"},
    )
    roles = [SubAgentRole("project_index_review", "Project", "Read local project index.")]
    handlers = {"project_index_review": lambda _payload, _cancel_event: {"ok": True}}
    terminal_events: list[dict[str, object]] = []

    restarted = SubAgentTaskRegistry(
        tmp_path,
        roles=roles,
        handlers=handlers,
        task_finished=terminal_events.append,
    )
    terminal = restarted.get_task(task_id)["task"]
    assert terminal["status"] == terminal_status
    assert terminal["parentContinuationStatus"] == "delivered"
    assert len(terminal_events) == 1
    assert terminal_events[0]["status"] == terminal_status
    assert terminal_events[0]["taskSeed"]["taskId"] == "owner-task"

    duplicate_events: list[dict[str, object]] = []
    reopened = SubAgentTaskRegistry(
        tmp_path,
        roles=roles,
        handlers=handlers,
        task_finished=duplicate_events.append,
    )
    assert reopened.get_task(task_id)["task"]["parentContinuationStatus"] == "delivered"
    assert duplicate_events == []


def test_refresh_from_disk_observes_failed_event_written_after_registry_import(tmp_path):
    entered = threading.Event()
    release = threading.Event()

    def failing_handler(_payload, _cancel_event):
        entered.set()
        release.wait(2)
        raise RuntimeError("old owner failed")

    roles = [SubAgentRole("project_index_review", "Project", "Read local project index.")]
    old_owner = SubAgentTaskRegistry(tmp_path, roles=roles, handlers={"project_index_review": failing_handler})
    task_id = old_owner.create_task(role="project_index_review", task="scan", display_name="Manuka")["task"]["id"]
    assert entered.wait(1)

    new_owner = SubAgentTaskRegistry(
        tmp_path,
        roles=roles,
        handlers={"project_index_review": lambda _payload, _cancel_event: {"ok": True}},
        reconcile_on_init=False,
    )
    assert new_owner.get_task(task_id)["task"]["status"] == "running"

    release.set()
    assert _wait_for_status(old_owner, task_id, {"failed"})["task"]["status"] == "failed"
    assert new_owner.reconcile_startup(refresh_from_disk=True) is True
    refreshed = new_owner.get_task(task_id)["task"]
    assert refreshed["status"] == "failed"
    assert refreshed.get("errorCode") == "sub_agent_task_failed"
    assert refreshed.get("error", "").strip()
    assert not [
        event
        for event in new_owner.recent_events()
        if event.get("taskId") == task_id and event.get("event") == "interrupted"
    ]


def test_refresh_from_disk_observes_cancelled_event_written_after_registry_import(tmp_path):
    entered = threading.Event()

    def cancellable_handler(_payload, cancel_event):
        entered.set()
        cancel_event.wait(2)
        return {"ok": True}

    roles = [SubAgentRole("project_index_review", "Project", "Read local project index.")]
    old_owner = SubAgentTaskRegistry(tmp_path, roles=roles, handlers={"project_index_review": cancellable_handler})
    task_id = old_owner.create_task(role="project_index_review", task="scan", display_name="Manuka")["task"]["id"]
    assert entered.wait(1)

    new_owner = SubAgentTaskRegistry(
        tmp_path,
        roles=roles,
        handlers={"project_index_review": lambda _payload, _cancel_event: {"ok": True}},
        reconcile_on_init=False,
    )
    assert new_owner.get_task(task_id)["task"]["status"] == "running"

    assert old_owner.cancel_task(task_id)["ok"] is True
    assert _wait_for_status(old_owner, task_id, {"cancelled"})["task"]["status"] == "cancelled"
    assert new_owner.reconcile_startup(refresh_from_disk=True) is True
    refreshed = new_owner.get_task(task_id)["task"]
    assert refreshed["status"] == "cancelled"
    assert refreshed["cancelRequested"] is True
    assert not [
        event
        for event in new_owner.recent_events()
        if event.get("taskId") == task_id and event.get("event") == "interrupted"
    ]


def test_refresh_from_disk_is_transactional_on_projection_read_error(tmp_path, monkeypatch):
    task_id = "sub_refresh_io_error"
    _write_task_projection(tmp_path, task_id, "running")
    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("project_index_review", "Project", "Read local project index.")],
        handlers={"project_index_review": lambda _payload, _cancel_event: {"ok": True}},
        reconcile_on_init=False,
    )
    original_task = registry.get_task(task_id, include_events=False)["task"]
    registry.start()
    event_log = registry._event_log_path()
    original_open = Path.open

    def fail_event_log_read(path: Path, *args, **kwargs):
        if path == event_log:
            raise PermissionError("event log temporarily locked")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_event_log_read)
    with pytest.raises(PermissionError, match="temporarily locked"):
        registry.reconcile_startup(refresh_from_disk=True)

    assert registry.get_task(task_id, include_events=False)["task"] == original_task
    assert registry._startup_reconciled is False
    assert registry.replay_parent_continuations() == 0
    with pytest.raises(RuntimeError, match="has not completed startup recovery"):
        registry.create_task(
            role="project_index_review",
            task="must remain blocked after a failed recovery",
            display_name="Manuka",
        )


def test_refresh_from_disk_rejects_live_local_workers(tmp_path):
    entered = threading.Event()
    release = threading.Event()

    def handler(_payload, _cancel_event):
        entered.set()
        release.wait(2)
        return {"ok": True}

    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("project_index_review", "Project", "Read local project index.")],
        handlers={"project_index_review": handler},
        reconcile_on_init=False,
    )
    task_id = registry.create_task(role="project_index_review", task="scan", display_name="Manuka")["task"]["id"]
    assert entered.wait(1)
    try:
        with pytest.raises(RuntimeError, match="local workers are alive"):
            registry.reconcile_startup(refresh_from_disk=True)
        assert registry.get_task(task_id)["task"]["status"] == "running"
        assert registry._startup_reconciled is False
    finally:
        release.set()
        registry._threads[task_id].join(3)


@pytest.mark.parametrize("active_status", ["queued", "running", "cancelling"])
def test_restart_recovers_valid_orphan_result_sidecar_once(tmp_path, active_status):
    task_id = f"sub_orphan_{active_status}"
    _write_task_projection(tmp_path, task_id, active_status)
    result = {"ok": True, "summaryText": "recovered result", "details": {"finding": "kept"}}
    _write_result_sidecar(
        tmp_path,
        task_id,
        {
            "schema": SUB_AGENT_RESULT_SCHEMA,
            "taskId": task_id,
            "summary": "recovered result",
            "result": result,
        },
    )
    roles = [SubAgentRole("project_index_review", "Project", "Read local project index.")]
    handlers = {"project_index_review": lambda _payload, _cancel_event: {"ok": True}}

    reopened = SubAgentTaskRegistry(tmp_path, roles=roles, handlers=handlers)
    restored = reopened.get_task(task_id)["task"]
    assert restored["status"] == "completed"
    assert restored["resultAvailable"] is True
    assert restored["resultUnavailable"] is False
    assert restored["result"] == result
    assert restored["summary"] == "recovered result"
    assert restored["handoffStatus"] == "handoff_pending"
    assert restored["cancelRequested"] is False
    assert restored["error"] == ""
    recovered_events = [
        event
        for event in reopened.recent_events()
        if event.get("taskId") == task_id and event.get("event") == "recovered"
    ]
    assert len(recovered_events) == 1
    assert recovered_events[0]["data"]["previousStatus"] == active_status
    assert recovered_events[0]["data"]["terminalStatus"] == "completed"

    # The recovered full projection is replayable and does not append again.
    recovered_revision = restored["revision"]
    replayed = SubAgentTaskRegistry(tmp_path, roles=roles, handlers=handlers)
    replayed_task = replayed.get_task(task_id)["task"]
    assert replayed_task["status"] == "completed"
    assert replayed_task["result"] == result
    assert replayed_task["revision"] == recovered_revision
    assert len(
        [
            event
            for event in replayed.recent_events()
            if event.get("taskId") == task_id and event.get("event") == "recovered"
        ]
    ) == 1


@pytest.mark.parametrize("invalid_kind", ["schema", "foreign", "result", "json"])
def test_restart_rejects_invalid_or_foreign_orphan_result_sidecar(tmp_path, invalid_kind):
    task_id = f"sub_invalid_{invalid_kind}"
    _write_task_projection(tmp_path, task_id, "running")
    payload = {
        "schema": SUB_AGENT_RESULT_SCHEMA,
        "taskId": task_id,
        "summary": "must not recover",
        "result": {"ok": True},
    }
    if invalid_kind == "schema":
        payload["schema"] = "vrcforge.sub_agent_result.future"
    elif invalid_kind == "foreign":
        payload["taskId"] = "sub_someone_else"
    elif invalid_kind == "result":
        payload["result"] = ["not", "an", "object"]
    if invalid_kind == "json":
        result_dir = tmp_path / "results"
        result_dir.mkdir(parents=True, exist_ok=True)
        (result_dir / f"{task_id}.json").write_text('{"schema":', encoding="utf-8")
    else:
        _write_result_sidecar(tmp_path, task_id, payload)

    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("project_index_review", "Project", "Read local project index.")],
        handlers={"project_index_review": lambda _payload, _cancel_event: {"ok": True}},
    )
    task = registry.get_task(task_id)["task"]
    assert task["status"] == "interrupted"
    assert task["result"] is None
    assert task["resultAvailable"] is False
    assert task["handoffStatus"] == ""
    assert not [
        event
        for event in registry.recent_events()
        if event.get("taskId") == task_id and event.get("event") == "recovered"
    ]


def test_orphan_result_sidecar_does_not_override_existing_terminal_projection(tmp_path):
    task_id = "sub_already_failed"
    _write_task_projection(tmp_path, task_id, "failed")
    _write_result_sidecar(
        tmp_path,
        task_id,
        {
            "schema": SUB_AGENT_RESULT_SCHEMA,
            "taskId": task_id,
            "summary": "stale result",
            "result": {"ok": True},
        },
    )

    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("project_index_review", "Project", "Read local project index.")],
        handlers={"project_index_review": lambda _payload, _cancel_event: {"ok": True}},
    )
    task = registry.get_task(task_id)["task"]
    assert task["status"] == "failed"
    assert task["result"] is None
    assert task["resultAvailable"] is False
    assert not [event for event in registry.recent_events() if event.get("event") == "recovered"]


def test_completed_event_append_failure_recovers_the_durable_sidecar(tmp_path, monkeypatch):
    entered = threading.Event()
    release = threading.Event()

    def handler(_payload, _cancel_event):
        entered.set()
        release.wait(2)
        return {"ok": True, "summaryText": "durable success", "details": {"kept": True}}

    roles = [SubAgentRole("project_index_review", "Project", "Read local project index.")]
    registry = SubAgentTaskRegistry(tmp_path, roles=roles, handlers={"project_index_review": handler})
    task_id = registry.create_task(
        role="project_index_review",
        task="scan",
        display_name="Manuka",
        parent_chat_id="chat-append-recovery",
    )["task"]["id"]
    assert entered.wait(1)
    original_append = registry._append_event_locked
    failed_once = False

    def fail_first_completed_append(entry):
        nonlocal failed_once
        if entry.get("event") == "completed" and not failed_once:
            failed_once = True
            raise OSError("transient completed append failure")
        return original_append(entry)

    monkeypatch.setattr(registry, "_append_event_locked", fail_first_completed_append)
    release.set()
    registry._threads[task_id].join(3)

    task = registry.get_task(task_id)["task"]
    assert failed_once is True
    assert task["status"] == "completed"
    assert task["resultAvailable"] is True
    assert task["result"]["details"] == {"kept": True}
    assert task["summary"] == "durable success"
    assert registry._result_path(task_id).exists()
    events = [event for event in registry.recent_events() if event.get("taskId") == task_id]
    assert [event["event"] for event in events] == ["created", "started", "recovered"]
    assert events[-1]["data"]["source"] == "result_sidecar_after_append_error"

    reopened = SubAgentTaskRegistry(
        tmp_path,
        roles=roles,
        handlers={"project_index_review": lambda _payload, _cancel_event: {"ok": True}},
    )
    replayed = reopened.get_task(task_id)["task"]
    assert replayed["status"] == "completed"
    assert replayed["result"]["details"] == {"kept": True}


def test_persistent_completed_event_append_failure_stays_running_until_restart(tmp_path, monkeypatch):
    entered = threading.Event()
    release = threading.Event()

    def handler(_payload, _cancel_event):
        entered.set()
        release.wait(2)
        return {"ok": True, "summaryText": "recover after restart"}

    roles = [SubAgentRole("project_index_review", "Project", "Read local project index.")]
    registry = SubAgentTaskRegistry(tmp_path, roles=roles, handlers={"project_index_review": handler})
    task_id = registry.create_task(role="project_index_review", task="scan", display_name="Manuka")["task"]["id"]
    assert entered.wait(1)
    original_append = registry._append_event_locked

    def fail_completion_projection(entry):
        if entry.get("event") in {"completed", "recovered"}:
            raise OSError("persistent completed append failure")
        return original_append(entry)

    monkeypatch.setattr(registry, "_append_event_locked", fail_completion_projection)
    release.set()
    registry._threads[task_id].join(3)

    stranded = registry.get_task(task_id)["task"]
    assert stranded["status"] == "running"
    assert stranded["resultAvailable"] is False
    assert registry._result_path(task_id).exists()
    assert not [
        event
        for event in registry.recent_events()
        if event.get("taskId") == task_id and event.get("event") in {"completed", "failed", "recovered"}
    ]

    reopened = SubAgentTaskRegistry(
        tmp_path,
        roles=roles,
        handlers={"project_index_review": lambda _payload, _cancel_event: {"ok": True}},
    )
    recovered = reopened.get_task(task_id)["task"]
    assert recovered["status"] == "completed"
    assert recovered["result"] == {"ok": True, "summaryText": "recover after restart"}
    assert len(
        [
            event
            for event in reopened.recent_events()
            if event.get("taskId") == task_id and event.get("event") == "recovered"
        ]
    ) == 1


def test_transient_orphan_sidecar_read_error_is_retryable(tmp_path, monkeypatch):
    task_id = "sub_transient_sidecar_lock"
    _write_task_projection(tmp_path, task_id, "running")
    _write_result_sidecar(
        tmp_path,
        task_id,
        {
            "schema": SUB_AGENT_RESULT_SCHEMA,
            "taskId": task_id,
            "summary": "kept",
            "result": {"ok": True},
        },
    )
    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("project_index_review", "Project", "Read local project index.")],
        handlers={"project_index_review": lambda _payload, _cancel_event: {"ok": True}},
        reconcile_on_init=False,
    )
    original_load = registry._load_result_sidecar_locked

    def fail_locked_sidecar(_task_id):
        raise PermissionError("sidecar temporarily locked")

    monkeypatch.setattr(registry, "_load_result_sidecar_locked", fail_locked_sidecar)
    with pytest.raises(PermissionError, match="temporarily locked"):
        registry.reconcile_startup()
    assert registry.get_task(task_id)["task"]["status"] == "running"

    monkeypatch.setattr(registry, "_load_result_sidecar_locked", original_load)
    assert registry.reconcile_startup() is True
    assert registry.get_task(task_id)["task"]["status"] == "completed"


def test_legacy_terminal_event_without_sidecar_is_marked_unavailable(tmp_path):
    path = tmp_path / "sub-agent-events.jsonl"
    path.write_text(
        "\n".join(
            json.dumps(entry)
            for entry in (
                {
                    "schema": "vrcforge.sub_agent_lifecycle.v1",
                    "timestamp": "2026-01-01T00:00:00+00:00",
                    "taskId": "sub_legacy",
                    "event": "created",
                    "data": {"role": "project_index_review", "task": "legacy scan"},
                },
                {
                    "schema": "vrcforge.sub_agent_lifecycle.v1",
                    "timestamp": "2026-01-01T00:00:01+00:00",
                    "taskId": "sub_legacy",
                    "event": "completed",
                    "data": {"summary": "legacy done"},
                },
            )
        )
        + "\n",
        encoding="utf-8",
    )
    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("project_index_review", "Project", "Read local project index.")],
        handlers={"project_index_review": lambda _payload, _cancel_event: {"ok": True}},
    )
    task = registry.get_task("sub_legacy")["task"]
    assert task["status"] == "completed"
    assert task["result"] is None
    assert task["resultUnavailable"] is True
    assert task["handoffStatus"] == "handoff_pending"


def test_event_append_failure_does_not_mutate_cancel_state(tmp_path, monkeypatch):
    entered = threading.Event()

    def handler(_payload: dict[str, object], cancel_event: threading.Event) -> dict[str, object]:
        entered.set()
        cancel_event.wait(2)
        return {"ok": True}

    registry = SubAgentTaskRegistry(
        tmp_path,
        roles=[SubAgentRole("validation_triage", "Validation", "Read-only validation.")],
        handlers={"validation_triage": handler},
    )
    task_id = registry.create_task(role="validation_triage", task="validate", display_name="Rindo")["task"]["id"]
    assert entered.wait(1)
    original_append = registry._append_event_locked

    def fail_append(_entry):
        raise OSError("disk full")

    monkeypatch.setattr(registry, "_append_event_locked", fail_append)
    try:
        registry.cancel_task(task_id)
        raise AssertionError("cancel should fail when the lifecycle event cannot be persisted")
    except OSError as exc:
        assert "disk full" in str(exc)
    current = registry.get_task(task_id)["task"]
    assert current["status"] == "running"
    assert current["cancelRequested"] is False

    monkeypatch.setattr(registry, "_append_event_locked", original_append)
    registry.cancel_task(task_id)


def test_new_events_survive_a_crash_truncated_jsonl_tail(tmp_path):
    path = tmp_path / "sub-agent-events.jsonl"
    path.write_text('{"schema":"vrcforge.sub_agent_lifecycle.v2"', encoding="utf-8")
    roles = [SubAgentRole("project_index_review", "Project", "Read local project index.")]
    handlers = {"project_index_review": lambda _payload, _cancel_event: {"ok": True, "summaryText": "done"}}
    registry = SubAgentTaskRegistry(tmp_path, roles=roles, handlers=handlers)
    task_id = registry.create_task(
        role="project_index_review",
        task="scan",
        display_name="Manuka",
        parent_chat_id="chat-1",
    )["task"]["id"]
    assert _wait_for_status(registry, task_id, {"completed", "failed"})["task"]["status"] == "completed"

    reopened = SubAgentTaskRegistry(tmp_path, roles=roles, handlers=handlers)
    assert reopened.get_task(task_id)["task"]["status"] == "completed"
