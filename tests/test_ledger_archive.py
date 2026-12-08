from __future__ import annotations

from datetime import datetime, timedelta, timezone
import gzip
import json
from pathlib import Path
import threading

from sub_agent_roles import SubAgentRole
from backend.host.gateway import AgentGateway
from ledger_archive import (
    LEDGER_ARCHIVE_CHECK_INTERVAL_SECONDS,
    LEDGER_ARCHIVE_RETENTION_DAYS,
    archive_dir_for_ledger,
    archive_jsonl_ledger,
    iter_archived_jsonl_paths,
)
from sub_agent_tasks import SubAgentTaskRegistry
from tests.test_agent_runtime_run_ledger import make_ledger


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def test_archive_jsonl_ledger_is_lossless_and_preserves_prior_archives(tmp_path: Path) -> None:
    ledger_path = tmp_path / "audit" / "sample.jsonl"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    old_ts = _iso(now - timedelta(days=45))
    older_ts = _iso(now - timedelta(days=40))
    recent_ts = _iso(now - timedelta(days=5))

    rows_round_1 = [
        {"id": "old-settled", "status": "completed", "createdAt": old_ts},
        {"id": "old-protected", "status": "pending", "createdAt": old_ts},
        {"id": "recent", "status": "completed", "createdAt": recent_ts},
    ]
    ledger_path.write_text("".join(json.dumps(row) + "\n" for row in rows_round_1), encoding="utf-8")

    receipt_1 = archive_jsonl_ledger(
        ledger_path,
        keep_predicate=lambda row: row.get("status") == "pending",
        retention_days=LEDGER_ARCHIVE_RETENTION_DAYS,
        now=now,
        force=True,
    )
    assert receipt_1["ok"] is True
    assert receipt_1["archived"] is True
    assert receipt_1["archivedCount"] == 1
    assert receipt_1["keptCount"] == 2

    # Second round adds another old settled row later in time; prior archive must remain intact.
    row_extra = {"id": "old-settled-2", "status": "completed", "createdAt": older_ts}
    with ledger_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row_extra) + "\n")

    receipt_2 = archive_jsonl_ledger(
        ledger_path,
        keep_predicate=lambda row: row.get("status") == "pending",
        retention_days=LEDGER_ARCHIVE_RETENTION_DAYS,
        now=now + timedelta(seconds=2),
        force=True,
    )
    assert receipt_2["archived"] is True
    archives = iter_archived_jsonl_paths(ledger_path, newest_first=False)
    assert len(archives) == 2

    reconstructed: list[str] = []
    for archive in archives:
        with gzip.open(archive, "rt", encoding="utf-8") as stream:
            reconstructed.extend(line.strip() for line in stream if line.strip())
    reconstructed.extend(
        line.strip() for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()
    )
    expected = [json.dumps(row) for row in [*rows_round_1, row_extra]]
    assert sorted(reconstructed) == sorted(expected)


def test_archive_jsonl_ledger_guards_min_size_and_24h_cadence(tmp_path: Path) -> None:
    ledger_path = tmp_path / "audit" / "guarded.jsonl"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    old_ts = _iso(now - timedelta(days=90))
    row = {"id": "small-old", "createdAt": old_ts}
    ledger_path.write_text(json.dumps(row) + "\n", encoding="utf-8")

    below_min = archive_jsonl_ledger(ledger_path, keep_predicate=lambda _r: False, now=now)
    assert below_min["archived"] is False
    assert below_min["reason"] == "below_min_active_bytes"

    forced = archive_jsonl_ledger(
        ledger_path,
        keep_predicate=lambda _r: False,
        min_active_bytes=1,
        min_archivable_bytes=1,
        now=now,
    )
    assert forced["archived"] is True
    assert (archive_dir_for_ledger(ledger_path) / ".last-archive-check").exists()

    # Subsequent non-forced check before 24h must skip via interval_not_elapsed.
    with ledger_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"id": "small-old-2", "createdAt": old_ts}) + "\n")
    skipped_interval = archive_jsonl_ledger(
        ledger_path,
        keep_predicate=lambda _r: False,
        min_active_bytes=1,
        min_archivable_bytes=1,
        now=now + timedelta(seconds=LEDGER_ARCHIVE_CHECK_INTERVAL_SECONDS - 60),
    )
    assert skipped_interval["archived"] is False
    assert skipped_interval["reason"] == "interval_not_elapsed"

    due_again = archive_jsonl_ledger(
        ledger_path,
        keep_predicate=lambda _r: False,
        min_active_bytes=1,
        min_archivable_bytes=1,
        now=now + timedelta(seconds=LEDGER_ARCHIVE_CHECK_INTERVAL_SECONDS + 1),
    )
    assert due_again["archived"] is True


def test_runtime_run_ledger_archives_old_settled_runs_while_keeping_active_and_recent(tmp_path: Path) -> None:
    ledger, _ = make_ledger(tmp_path)
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    old_ts = _iso(now - timedelta(days=45))
    recent_ts = _iso(now - timedelta(days=2))

    # Write more than 64 continuations? Here we test fewer than 64 total, so keep one
    # old run WITHOUT a continuation (so it is settled and not in latest 64 continuations)
    # plus an old owned unfinished start, an old pending shell, and a recent run.
    rows = [
        {
            "event": "runtime_turn_started",
            "sessionId": "chat-old",
            "turnId": "turn-old",
            "clientTurnId": "client-old",
            "projectRoot": "D:/Proj/Old",
            "createdAt": old_ts,
            "updatedAt": old_ts,
        },
        {
            "event": "runtime_turn_completed",
            "sessionId": "chat-old",
            "turnId": "turn-old",
            "clientTurnId": "client-old",
            "projectRoot": "D:/Proj/Old",
            "status": "completed",
            "createdAt": old_ts,
            "updatedAt": old_ts,
        },
        {
            "event": "runtime_turn_started",
            "sessionId": "chat-owned",
            "turnId": "turn-owned",
            "clientTurnId": "client-owned",
            "projectRoot": "D:/Proj/Owned",
            "runtimeOwnerNonce": "nonce-owned",
            "createdAt": old_ts,
            "updatedAt": old_ts,
        },
        {
            "event": "shell_task_updated",
            "sessionId": "chat-shell",
            "turnId": "turn-shell",
            "clientTurnId": "client-shell",
            "shellSessionId": "shell-old-pending",
            "shellContinuationState": "pending",
            "createdAt": old_ts,
            "updatedAt": old_ts,
        },
        {
            "event": "runtime_turn_started",
            "sessionId": "chat-recent",
            "turnId": "turn-recent",
            "clientTurnId": "client-recent",
            "projectRoot": "D:/Proj/Recent",
            "createdAt": recent_ts,
            "updatedAt": recent_ts,
        },
        {
            "event": "runtime_turn_completed",
            "sessionId": "chat-recent",
            "turnId": "turn-recent",
            "clientTurnId": "client-recent",
            "projectRoot": "D:/Proj/Recent",
            "status": "completed",
            "createdAt": recent_ts,
            "updatedAt": recent_ts,
        },
    ]
    ledger.log_path.parent.mkdir(parents=True, exist_ok=True)
    ledger.log_path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    receipt = ledger.archive_old_records(retention_days=30, now=now, force=True)
    assert receipt["ok"] is True
    assert receipt["archived"] is True
    assert receipt["archivedCount"] == 2
    assert receipt["keptCount"] == 4

    # Active ledger retains owned, pending shell, and recent runs; old settled run archived.
    active_runs = ledger.list_runs(limit=50)
    active_ids = {item["clientTurnId"] for item in active_runs["runs"]}
    assert "client-old" not in active_ids
    assert "client-owned" in active_ids
    assert "client-recent" in active_ids

    # Archived rows remain queryable on demand via include_archived=True & read_timeline.
    all_runs = ledger.list_runs(limit=50, include_archived=True)
    all_ids = {item["clientTurnId"] for item in all_runs["runs"]}
    assert "client-old" in all_ids

    timeline = ledger.read_timeline(session_id="chat-old", client_turn_id="client-old")
    assert timeline["ok"] is True
    assert timeline["run"]["clientTurnId"] == "client-old"


def test_question_ledger_archives_old_answered_questions_and_reads_from_archive(tmp_path: Path) -> None:
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    old_ts = _iso(now - timedelta(days=60))
    recent_ts = _iso(now - timedelta(days=3))

    old_q = gateway.continuations.create_runtime_question({"question": "Old answered?", "sessionId": "s-old", "projectRoot": str(tmp_path)})["question"]
    gateway.questions.answer(old_q["questionId"], {"sessionId": "s-old", "answer": "yes"})
    pending_q = gateway.continuations.create_runtime_question({"question": "Still pending?", "sessionId": "s-pending", "projectRoot": str(tmp_path)})["question"]

    # Rewrite createdAt/updatedAt on disk for old_q and pending_q so both look 60 days old,
    # while adding a recent answered question.
    recent_q = gateway.continuations.create_runtime_question({"question": "Recent answered?", "sessionId": "s-recent", "projectRoot": str(tmp_path)})["question"]
    gateway.questions.answer(recent_q["questionId"], {"sessionId": "s-recent", "answer": "recent-yes"})

    q_log = gateway.questions._persistence.log_path
    updated_lines = []
    for line in q_log.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if row.get("questionId") in {old_q["questionId"], pending_q["questionId"]}:
            for k in ("createdAt", "updatedAt", "answeredAt"):
                if k in row and row[k]:
                    row[k] = old_ts
        else:
            for k in ("createdAt", "updatedAt", "answeredAt"):
                if k in row and row[k]:
                    row[k] = recent_ts
        updated_lines.append(json.dumps(row))
    q_log.write_text("\n".join(updated_lines) + "\n", encoding="utf-8")
    # Force projection reload on next read
    gateway.questions._persistence._projection_file = None

    receipt = gateway.questions.archive_old_records(retention_days=30, now=now, force=True)
    assert receipt["ok"] is True
    assert receipt["archived"] is True
    assert receipt["archivedCount"] >= 2

    # Pending old question and recent answered question stay in active list.
    active_listed = gateway.questions.list(include_answered=True)["questions"]
    active_q_ids = {item["questionId"] for item in active_listed}
    assert pending_q["questionId"] in active_q_ids
    assert recent_q["questionId"] in active_q_ids
    assert old_q["questionId"] not in active_q_ids

    # Archived question remains queryable via include_archived=True, get_public, get_scoped.
    with_archived = gateway.questions.list(include_answered=True, include_archived=True)["questions"]
    assert old_q["questionId"] in {item["questionId"] for item in with_archived}
    assert gateway.questions.get_public(old_q["questionId"])["answer"] == "yes"
    assert gateway.questions.get_scoped(
        old_q["questionId"], session_id="s-old", project_root=str(tmp_path)
    )["answer"] == "yes"


def test_sub_agent_registry_archives_old_settled_tasks_and_recovers_from_archive(tmp_path: Path) -> None:
    artifact_dir = tmp_path / "artifacts"
    registry = SubAgentTaskRegistry(
        artifact_dir,
        roles=[SubAgentRole(id="reader", title="Reader", description="Reads files")],
        handlers={"reader": lambda _task, _ctx: {"summary": "done"}},
        reconcile_on_init=False,
    )
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    old_ts = _iso(now - timedelta(days=50))
    recent_ts = _iso(now - timedelta(days=2))

    # Build event log entries representing:
    # 1) an old completed task (should archive)
    # 2) an old running task (must stay active)
    # 3) a recent completed task (within 30 days, must stay active)
    log_path = registry._event_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "event": "sub_agent_task_updated",
            "at": old_ts,
            "task": {
                "id": "task-old-done",
                "role": "reader",
                "displayName": "Reader",
                "task": "old work",
                "parentChatId": "chat-1",
                "parentSessionId": "chat-1",
                "status": "completed",
                "parentContinuationStatus": "delivered",
                "handoffStatus": "delivered",
                "createdAt": old_ts,
                "stoppedAt": old_ts,
                "updatedAt": old_ts,
                "summary": "old summary",
            },
        },
        {
            "event": "sub_agent_task_updated",
            "at": old_ts,
            "task": {
                "id": "task-old-running",
                "role": "reader",
                "displayName": "Reader",
                "task": "still running",
                "parentChatId": "chat-1",
                "parentSessionId": "chat-1",
                "status": "running",
                "createdAt": old_ts,
                "updatedAt": old_ts,
            },
        },
        {
            "event": "sub_agent_task_updated",
            "at": recent_ts,
            "task": {
                "id": "task-recent-done",
                "role": "reader",
                "displayName": "Reader",
                "task": "recent work",
                "parentChatId": "chat-1",
                "parentSessionId": "chat-1",
                "status": "completed",
                "parentContinuationStatus": "delivered",
                "createdAt": recent_ts,
                "stoppedAt": recent_ts,
                "updatedAt": recent_ts,
                "summary": "recent summary",
            },
        },
    ]
    log_path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    with registry._lock:
        registry._load_projection_locked()

    receipt = registry.archive_old_records(retention_days=30, now=now, force=True)
    assert receipt["ok"] is True
    assert receipt["archived"] is True
    assert receipt["archivedCount"] == 1
    assert receipt["keptCount"] == 2

    active_ids = {item["id"] for item in registry.list_tasks(limit=50)["tasks"]}
    assert "task-old-done" not in active_ids
    assert "task-old-running" in active_ids
    assert "task-recent-done" in active_ids

    with_archived_ids = {item["id"] for item in registry.list_tasks(limit=50, include_archived=True)["tasks"]}
    assert "task-old-done" in with_archived_ids
    fetched = registry.get_task("task-old-done")
    assert fetched["task"]["summary"] == "old summary"
