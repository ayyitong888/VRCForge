"""Compare crash recovery from the same durable sub-agent log."""
import json
import os
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

from sub_agent_roles import SubAgentRole
import sub_agent_tasks
from sub_agent_tasks import SubAgentTask, SubAgentTaskRegistry


STAMP = "2026-01-01T00:00:00+00:00"
LOG_NAME = "sub-agent-events.jsonl"
CHECKPOINT_NAME = "sub-agent-recovery.json"
CRASH_EXIT_CODE = 47
TORN_ROW = b'{"schema":"vrcforge.sub_agent_lifecycle.v2","taskId":"torn-row"'
ROLES = [SubAgentRole("project_index_review", "Project", "Read local project index.")]


def _registry(path, callback=None, *, defer=False):
    return SubAgentTaskRegistry(
        path, roles=ROLES, handlers={}, task_finished=callback,
        reconcile_on_init=False, defer_projection_load=defer,
    )


def _write_task(registry, task_id, status, *, result=None, native_conversation=None):
    seed = {"schema": "vrcforge.agent_task_loop.v2", "taskId": f"owner-{task_id}"}
    if native_conversation is not None:
        seed["_nativeConversation"] = native_conversation
    task = SubAgentTask(
        id=task_id, role=ROLES[0].id, display_name=task_id, task="scan",
        status=status, parent_chat_id="chat-owner", parent_session_id="session-owner",
        created_at=STAMP, started_at=STAMP, updated_at=STAMP,
        params={"_taskSeed": seed},
    )
    with registry._lock:
        registry._commit_task_event_locked(None, task, status, {}, result=result)


def _write_legacy(registry, task_id, event):
    with registry._lock:
        registry._append_event_locked({
            "taskId": task_id, "event": event, "timestamp": STAMP,
            "data": {"task": "legacy task", "summary": "legacy summary", "decision": "adopted"},
        })


def test_desktop_list_keeps_lifecycle_without_reloading_worker_results(tmp_path, monkeypatch):
    from backend.transport.http import subagents
    from sub_agent_collaboration_service import SubAgentCollaborationService

    result = {"rawResult": {"model": "reported-child", "steps": [{"result": "full-worker-detail"}]}}
    _write_task(_registry(tmp_path), "child", "completed", result=result)
    registry = _registry(tmp_path)
    service = SubAgentCollaborationService.from_registry_for_testing(registry)
    monkeypatch.setattr(subagents, "queries", service, raising=False)
    reads = []
    load = registry._load_result_sidecar_locked

    def tracked_load(task_id):
        reads.append(task_id)
        return load(task_id)

    monkeypatch.setattr(registry, "_load_result_sidecar_locked", tracked_load)
    page = subagents.app_list_sub_agents(includeEvents=True)
    row, = page["tasks"]
    assert "result" not in row and "full-worker-detail" not in json.dumps(page)
    assert row["reportedModel"] == "reported-child" and row["resultAvailable"]
    assert row["events"][0]["event"] == "completed" and "task" not in row["events"][0]
    assert page["roles"] == registry.list_roles()
    assert subagents.app_list_sub_agents(includeEvents=True, parentChatId="chat-owner") == page
    assert subagents.app_list_sub_agents(parentChatId="other")["tasks"] == []
    assert reads == ["child"]
    assert registry._tasks["child"].result is None
    detail = subagents.app_get_sub_agent("child")["task"]
    assert detail["result"] == result == service.list_tasks()["tasks"][0]["result"]
    for key in ("id", "revision", "status", "taskSource", "summary", "parentChatId", "canResume", "resumedBy"):
        assert row[key] == detail[key]
    registry._result_path("child").unlink()
    missing, = subagents.app_list_sub_agents()["tasks"]
    assert missing["resultUnavailable"] and not missing["resultAvailable"]
    registry._write_result_sidecar_locked("child", {"rawResult": {"model": "recovered"}}, "")
    recovered, = subagents.app_list_sub_agents()["tasks"]
    assert recovered["reportedModel"] == "recovered" and recovered["resultAvailable"]


def test_lifecycle_list_reads_event_log_once_until_it_changes(tmp_path, monkeypatch):
    registry = _registry(tmp_path)
    _write_task(registry, "first", "running")
    _write_task(registry, "second", "completed")
    log = tmp_path / LOG_NAME
    with log.open("ab") as stream:
        stream.write(TORN_ROW)
    original_open = Path.open
    reads = []

    def tracked_open(path, mode="r", *args, **kwargs):
        if path == log and mode in {"r", "rb"}:
            reads.append(mode)
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", tracked_open)
    first = registry.list_tasks(include_events=True)
    assert {task["id"]: [event["event"] for event in task["events"]] for task in first["tasks"]} == {
        "first": ["running"], "second": ["completed"],
    }
    assert registry.recent_events(limit=1) == []
    first["tasks"][0]["events"][0]["data"]["changed"] = True
    assert all("changed" not in event["data"] for event in registry.recent_events())
    assert len(reads) == 1

    _write_task(registry, "third", "completed")
    assert registry.recent_events(limit=1)[0]["taskId"] == "third"
    assert registry.get_task("third")["task"]["events"][0]["event"] == "completed"
    # One separator check at append and one fresh read after the file changed.
    assert len(reads) == 3


def test_parent_continuation_reuses_native_conversation_after_restart(tmp_path):
    native = {"turnId": "parent-turn", "compactionRecovery": [{"sourceEntries": ["dialogue " * 10000]}]}
    incremental = tmp_path / "incremental"
    full = tmp_path / "full"
    log = incremental / LOG_NAME
    _write_task(_registry(incremental), "pending", "completed", native_conversation=native)
    initial_bytes = log.read_bytes()

    calls = []
    registry = _registry(incremental, calls.append, defer=True)
    assert registry.reconcile_startup(refresh_from_disk=True, replay_parent_continuations=False)
    assert registry.replay_parent_continuations() == 1
    assert calls[0]["taskSeed"]["_nativeConversation"] == native
    appended = log.read_bytes()[len(initial_bytes):]
    assert len(appended) < len(initial_bytes) // 10
    assert b'"_nativeConversation"' not in appended
    shutil.copytree(incremental, full, ignore=shutil.ignore_patterns(CHECKPOINT_NAME))

    for path in (incremental, full):
        reopened = _registry(path, calls.append, defer=True)
        assert reopened.reconcile_startup(refresh_from_disk=True)
        assert "_taskSeed" not in reopened._tasks["pending"].params
        assert reopened.get_task("pending")["task"]["parentContinuationStatus"] == "delivered"

    missing_seed = tmp_path / "missing-seed"
    missing_seed.mkdir()
    dispatching_row = appended.splitlines(keepends=True)[0]
    (missing_seed / LOG_NAME).write_bytes(dispatching_row)
    reopened = _registry(missing_seed, calls.append, defer=True)
    assert reopened.reconcile_startup(refresh_from_disk=True)
    assert reopened.get_task("pending")["task"]["parentContinuationStatus"] == "interrupted"
    assert len(calls) == 1


def test_pending_transition_references_seed_and_delivery_compacts_checkpoint(tmp_path):
    from agent_task_loop import AgentTaskLoop, prepare_sub_agent_task_continuation

    native = {"messages": [{"content": "parent history " * 100000}]}
    seed = {
        **AgentTaskLoop("inspect project", provider_request_count=150).approval_seed(
            requested_tool="vrcforge_delegate_subagent", requested_arguments={"task": "inspect"},
        ),
        "_nativeConversation": native,
        "providerUsage": {"inputTokens": 234, "outputTokens": 56, "cacheReadTokens": 100},
        "_outputTruncation": {"max_output_tokens": None},
        "turnId": "parent-turn",
        "clientTurnId": "parent-input",
        "model": "parent-model",
        "sessionId": "session-owner",
        "parentChatId": "chat-owner",
    }
    registry = _registry(tmp_path)
    task = SubAgentTask(
        "child", ROLES[0].id, "Child", "scan", status="running",
        parent_chat_id="chat-owner", parent_session_id="session-owner",
        params={"_taskSeed": seed},
    )
    with registry._lock:
        task = registry._commit_task_event_locked(None, task, "started", {})
        registry._commit_task_event_locked(task, replace(task, status="completed"), "completed", {})
    rows = [json.loads(row) for row in (tmp_path / LOG_NAME).read_bytes().splitlines()]
    assert rows[1]["task"]["parentContinuationStatus"] == "pending"
    assert rows[1]["task"]["taskSeedRevision"] == rows[0]["task"]["revision"]
    assert "_taskSeed" not in rows[1]["task"]["params"]

    calls = []
    reopened = _registry(tmp_path, calls.append, defer=True)
    assert reopened.reconcile_startup(refresh_from_disk=True, replay_parent_continuations=False)
    assert reopened.replay_parent_continuations() == 1
    assert calls[0]["taskSeed"] == seed
    context = prepare_sub_agent_task_continuation(calls[0]["taskSeed"], calls[0])["taskContinuation"]["context"]
    assert context["providerRequestCount"] == 150
    assert context["providerUsage"]["inputTokens"] == 234
    checkpoint_path = tmp_path / CHECKPOINT_NAME
    checkpoint = json.loads(checkpoint_path.read_bytes())
    snapshot = checkpoint["tasks"][0]
    assert snapshot["parentContinuationStatus"] == "delivered"
    assert "_taskSeed" not in snapshot["params"]
    assert "_taskSeed" not in reopened._tasks["child"].params

    # Older checkpoints embedded the consumed seed even when the event log
    # had no new rows. Refresh that cache without discarding the original log.
    snapshot["params"]["_taskSeed"] = seed
    checkpoint_path.write_text(json.dumps(checkpoint), encoding="utf-8")
    again = _registry(tmp_path, calls.append, defer=True)
    assert again.reconcile_startup(refresh_from_disk=True)
    assert b'"_taskSeed"' not in checkpoint_path.read_bytes()
    view = again.get_task("child")["task"]
    assert (view["parentTurnId"], view["parentClientTurnId"], view["parentModel"]) == (
        "parent-turn", "parent-input", "parent-model",
    )
    assert view["taskSource"] == "parent_agent"
    assert len(calls) == 1


def test_startup_defers_terminal_sidecars_until_result_requested(tmp_path, monkeypatch):
    original = _registry(tmp_path)
    for task_id in ("first", "second"):
        task = SubAgentTask(task_id, ROLES[0].id, "Child", "scan", status="completed")
        with original._lock:
            original._commit_task_event_locked(
                None, task, "completed", {}, result={"ok": True, "rawResult": {"result": task_id}},
            )
    reopened = _registry(tmp_path, defer=True)
    reads = []
    original_load = reopened._load_result_sidecar_locked

    def record_load(task_id):
        reads.append(task_id)
        return original_load(task_id)

    monkeypatch.setattr(reopened, "_load_result_sidecar_locked", record_load)
    assert reopened.reconcile_startup(refresh_from_disk=True)
    assert reads == []
    assert reopened.get_task("second", include_events=False)["task"]["result"]["rawResult"] == {
        "result": "second",
    }
    assert reads == ["second"]
    assert all(task.result is None for task in reopened._tasks.values())


def test_pending_delivery_is_retryable_if_its_sidecar_is_temporarily_unreadable(tmp_path, monkeypatch):
    _write_task(_registry(tmp_path), "pending", "completed", result={"ok": True, "summaryText": "saved"})
    calls = []
    reopened = _registry(tmp_path, calls.append, defer=True)
    assert reopened.reconcile_startup(refresh_from_disk=True, replay_parent_continuations=False)

    def locked(_task_id):
        raise PermissionError("temporary sharing violation")

    with monkeypatch.context() as patch:
        patch.setattr(reopened, "_load_result_sidecar_locked", locked)
        assert reopened.replay_parent_continuations() == 1
    assert reopened._tasks["pending"].parent_continuation_status == "pending"
    assert not calls
    assert reopened.replay_parent_continuations() == 1
    assert calls[0]["result"]["summaryText"] == "saved"


def test_batch_scope_survives_consuming_the_owner_seed_before_sibling_ack(tmp_path, monkeypatch):
    registry = _registry(tmp_path)
    with registry._lock:
        for task_id in ("first", "owner"):
            task = SubAgentTask(
                task_id, ROLES[0].id, "Child", "scan", status="completed",
                parent_session_id="session-owner",
                params={"_taskSeed": {
                    "clientTurnId": "parent-input",
                    "_nativeSubAgentBatchCallIds": ["first", "owner"],
                    "_nativeCallId": task_id,
                }},
            )
            registry._commit_task_event_locked(None, task, "completed", {})
    calls = []
    active = _registry(tmp_path, calls.append, defer=True)
    assert active.reconcile_startup(refresh_from_disk=True, replay_parent_continuations=False)
    append = active._append_event_locked

    def fail_sibling_ack(entry):
        if entry["event"] == "parent_continuation_delivered" and entry["taskId"] == "first":
            raise OSError("process stopped before sibling acknowledgement")
        append(entry)

    monkeypatch.setattr(active, "_append_event_locked", fail_sibling_ack)
    assert active.replay_parent_continuations() == 2
    assert "_taskSeed" not in active._tasks["owner"].params
    assert active._tasks["first"].parent_continuation_status == "pending"
    restored = _registry(tmp_path, calls.append, defer=True)
    assert restored.reconcile_startup(refresh_from_disk=True)
    assert len(calls) == 1
    assert [event["subAgentTaskId"] for event in calls[0]["batchResults"]] == ["first", "owner"]
    assert all(task.parent_continuation_status == "delivered" for task in restored._tasks.values())
    assert all("_taskSeed" not in task.params for task in restored._tasks.values())


def test_recent_events_reuses_rows_after_append(tmp_path, monkeypatch):
    registry = _registry(tmp_path)
    for task_id in ("first", "second"):
        _write_legacy(registry, task_id, "completed")
    assert [event["taskId"] for event in registry.recent_events()] == ["first", "second"]
    _write_legacy(registry, "third", "completed")

    loaded = []
    original_loads = sub_agent_tasks.json.loads

    def record_loads(source):
        entry = original_loads(source)
        loaded.append(entry["taskId"])
        return entry

    monkeypatch.setattr(sub_agent_tasks.json, "loads", record_loads)
    assert [event["taskId"] for event in registry.recent_events()] == ["first", "second", "third"]
    assert loaded == ["third"]


def _make_crashed_log(path):
    log = path / LOG_NAME

    def crash_after_dispatch(event):
        assert event["subAgentTaskId"] == "dispatching"
        with log.open("ab") as stream:
            stream.write(TORN_ROW)
            stream.flush()
            os.fsync(stream.fileno())
        os._exit(CRASH_EXIT_CODE)

    registry = _registry(path)
    _write_legacy(registry, "legacy", "completed")
    _write_task(registry, "pending", "completed", result={"ok": True, "summaryText": "retained result"})
    _write_task(registry, "delivered", "completed")
    assert registry.replay_parent_continuations(["delivered"]) == 1
    _write_task(registry, "dispatching", "completed")

    registry = _registry(path, crash_after_dispatch, defer=True)
    assert registry.reconcile_startup(refresh_from_disk=True, replay_parent_continuations=False)
    # These unfinished tasks and the result sidecar belong to the crashing process.
    _write_task(registry, "running", "running")
    _write_task(registry, "orphan-result", "running")
    with registry._lock:
        registry._write_result_sidecar_locked("orphan-result", {"ok": True, "summaryText": "orphan result"}, "orphan result")
    _write_legacy(registry, "legacy", "merged")
    registry.replay_parent_continuations(["dispatching"])
    raise AssertionError("the dispatched callback must terminate the subprocess")


def _run_crash_subprocess(path):
    root = Path(__file__).resolve().parents[1]
    script = (
        "import runpy, sys; from pathlib import Path; "
        "runpy.run_path(sys.argv[1])['_make_crashed_log'](Path(sys.argv[2]))"
    )
    completed = subprocess.run(
        [sys.executable, "-B", "-c", script, str(Path(__file__).resolve()), str(path)],
        cwd=root, capture_output=True, text=True, timeout=15,
    )
    assert completed.returncode == CRASH_EXIT_CODE, completed.stdout + completed.stderr
    assert (path / LOG_NAME).read_bytes().endswith(TORN_ROW)


def _recover(path):
    callbacks = []
    registry = _registry(path, callbacks.append, defer=True)
    assert registry.reconcile_startup(refresh_from_disk=True, replay_parent_continuations=False)
    staged = registry.list_tasks(include_events=True)
    interrupted = registry.interrupted_parent_continuations()
    assert callbacks == []
    assert registry.replay_parent_continuations() == 3
    settled = registry.list_tasks(include_events=True)
    reopened = _registry(path, callbacks.append, defer=True)
    assert reopened.reconcile_startup(refresh_from_disk=True)
    assert reopened.list_tasks(include_events=True) == settled
    return staged, interrupted, callbacks, settled


def test_checkpoint_and_full_replay_agree_after_abrupt_dispatch_exit(tmp_path, monkeypatch):
    incremental = tmp_path / "incremental"
    full = tmp_path / "full"
    _run_crash_subprocess(incremental)
    original = (incremental / LOG_NAME).read_bytes()
    checkpoint = json.loads((incremental / CHECKPOINT_NAME).read_text(encoding="utf-8"))
    offset = checkpoint["offset"]
    assert 0 < offset < len(original) and original[offset - 1:offset] == b"\n"
    assert b'"event": "parent_continuation_dispatching"' in original[offset:]
    shutil.copytree(incremental, full, ignore=shutil.ignore_patterns(CHECKPOINT_NAME))

    seen_legacy_events = {incremental: [], full: []}
    project_legacy = SubAgentTaskRegistry._project_legacy_event

    def track_legacy(self, entry, tasks):
        seen_legacy_events[self.artifact_dir].append(entry["event"])
        return project_legacy(self, entry, tasks)

    monkeypatch.setattr(sub_agent_tasks, "utc_now", lambda: STAMP)
    monkeypatch.setattr(SubAgentTaskRegistry, "_project_legacy_event", track_legacy)
    accelerated = _recover(incremental)
    assert accelerated == _recover(full)
    assert seen_legacy_events == {incremental: ["merged"], full: ["completed", "merged"]}

    staged, interrupted, callbacks, settled = accelerated
    tasks = {task["id"]: task for task in staged["tasks"]}
    assert {key: (task["status"], task["parentContinuationStatus"]) for key, task in tasks.items()} == {
        "pending": ("completed", "pending"),
        "delivered": ("completed", "delivered"),
        "dispatching": ("completed", "interrupted"),
        "running": ("interrupted", "pending"),
        "orphan-result": ("completed", "pending"),
        "legacy": ("completed", ""),
    }
    assert tasks["pending"]["result"]["summaryText"] == "retained result"
    assert tasks["orphan-result"]["result"]["summaryText"] == "orphan result"
    assert tasks["legacy"]["mergeDecision"] == "adopted"
    assert [notice["subAgentTaskId"] for notice in interrupted] == ["dispatching"]
    assert [event["subAgentTaskId"] for event in callbacks] == ["pending", "running", "orphan-result"]
    assert all(task["parentContinuationStatus"] != "pending" for task in settled["tasks"])
    assert (incremental / LOG_NAME).read_bytes() == (full / LOG_NAME).read_bytes()


def test_replaced_log_invalidates_checkpoint_even_at_the_same_size(tmp_path):
    original = tmp_path / "original"
    replacement = tmp_path / "replacement"
    _write_legacy(_registry(original), "before", "completed")
    _write_legacy(_registry(replacement), "after_", "completed")
    assert _registry(original, defer=True).reconcile_startup(refresh_from_disk=True)
    assert (original / CHECKPOINT_NAME).is_file()
    assert (original / LOG_NAME).stat().st_size == (replacement / LOG_NAME).stat().st_size
    os.replace(replacement / LOG_NAME, original / LOG_NAME)

    reopened = _registry(original, defer=True)
    assert reopened.reconcile_startup(refresh_from_disk=True)
    assert [(task["id"], task["status"]) for task in reopened.list_tasks()["tasks"]] == [("after_", "completed")]


def test_valid_final_row_without_newline_is_projected_but_not_checkpointed(tmp_path):
    _write_legacy(_registry(tmp_path), "before", "completed")
    assert _registry(tmp_path, defer=True).reconcile_startup(refresh_from_disk=True)
    checkpoint = tmp_path / CHECKPOINT_NAME
    offset = json.loads(checkpoint.read_text(encoding="utf-8"))["offset"]
    final_row = json.dumps({"taskId": "no-newline", "event": "failed", "timestamp": STAMP}).encode()
    with (tmp_path / LOG_NAME).open("ab") as stream:
        stream.write(final_row)

    reopened = _registry(tmp_path, defer=True)
    assert reopened.reconcile_startup(refresh_from_disk=True)
    assert reopened.get_task("no-newline")["task"]["status"] == "failed"
    assert json.loads(checkpoint.read_text(encoding="utf-8"))["offset"] == offset
