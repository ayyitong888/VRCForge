from __future__ import annotations

from backend.host.settings import configure_paths
import json
import os
import pickle
import subprocess
import sys
import threading
import time
from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from backend.sessions import runs as ledger_module
from backend.host.gateway import AgentGateway
from backend.sessions.runs import AgentRuntimeRunLedger, AgentRuntimeRunLedgerPorts
from agent_task_loop import AgentTaskLoop, prepare_shell_task_continuation
from backend.tools.contracts import PlannerCatalogSnapshot
from backend.agent.contracts import PlannerTurnMetadata
from backend.agent.planner import RuntimePlannerService


class LedgerError(RuntimeError):
    def __init__(self, detail: str, status_code: int) -> None:
        super().__init__(detail)
        self.status_code = status_code


def make_ledger(tmp_path: Path) -> tuple[AgentRuntimeRunLedger, threading.RLock]:
    lock = threading.RLock()
    path = tmp_path / "audit" / "runtime-runs.jsonl"

    def ensure_boundary(candidate: Path) -> None:
        if not candidate.exists() or candidate.stat().st_size == 0:
            return
        with candidate.open("r+b") as handle:
            handle.seek(-1, os.SEEK_END)
            if handle.read(1) not in {b"\n", b"\r"}:
                handle.seek(0, os.SEEK_END)
                handle.write(b"\n")

    ledger = AgentRuntimeRunLedger(
        AgentRuntimeRunLedgerPorts(
            log_path=lambda: path,
            ledger_lock=lock,
            now=lambda: "2026-08-09T00:00:00+00:00",
            normalize_path=lambda value: str(value).replace("\\", "/").lower(),
            normalize_visual_accent=lambda value: str(value or "blue").lower(),
            summarize_text=lambda value, limit: " ".join(str(value or "").split())[:limit],
            redact=lambda value: value,
            ensure_append_boundary=ensure_boundary,
            flush_and_fsync=lambda handle: handle.flush(),
            error_factory=lambda detail, status: LedgerError(detail, status),
        )
    )
    return ledger, lock


def test_historical_tool_receipts_use_only_the_exact_owned_ledger_and_model_visible_result(tmp_path):
    from agent_tool_result_reader import bind_tool_result_context, read_tool_result
    from backend.context.observations import sanitize_planner_observation_text

    ledger, _ = make_ledger(tmp_path)
    def append(session, project, action, text, *, historical=False, event="runtime_turn_completed"):
        ledger.append({"event": event, "sessionId": session, "projectRoot": project, "steps": [{
            "actionId": action, "tool": "shell", "historical": historical,
            "modelInformation": {"retainedBy": "agent_tool_result_reader", "payload": {"text": text}},
            "modelInformationRead": {"source": "owner_model"},
            "result": {"stdout": "raw owner-private data", "command": "raw source command"},
        }]})

    append("other", "project", "action_elsewhere", "needle another chat")
    append("this", "other-project", "action_other_project", "needle another project")
    append("this", "project", "action_pending", "needle only staged", event="runtime_turn_started")
    append("this", "project", "action_carried", "needle continuation", historical=True)
    append("this", "PROJECT", "action_source", "needle retained owner result")

    def lookup(identity):
        return ledger.iter_history_receipts(session_id="this", project_root="project", receipt_id=identity)

    with bind_tool_result_context("this", "later", "project", [], receipt_lookup=lookup):
        matches = read_tool_result({"historyQuery": "needle"}, sanitize=sanitize_planner_observation_text)["items"]
        assert [row["receiptId"] for row in matches] == ["action_source"]
        source = read_tool_result({"receiptId": "action_source"}, sanitize=sanitize_planner_observation_text)
        assert source["text"] == "needle retained owner result"
        for denied in ("action_elsewhere", "action_other_project", "action_pending", "action_carried"):
            with pytest.raises(ValueError, match="unavailable"):
                read_tool_result({"receiptId": denied}, sanitize=sanitize_planner_observation_text)
        assert not read_tool_result({"historyQuery": "raw owner-private data"}, sanitize=sanitize_planner_observation_text)["items"]


def test_startup_recovery_preserves_waiting_user_boundaries(tmp_path: Path) -> None:
    """Crash recovery must interrupt dead runs but keep live decision waits."""
    ledger, _lock = make_ledger(tmp_path)
    ledger.append({"event": "runtime_turn_started", "sessionId": "s-wait", "turnId": "t-wait",
                   "parentTurnId": "previous-turn", "parentClientTurnId": "previous-client",
                   "clientTurnId": "c-wait", "createdAt": "2026-01-01T00:00:00+00:00"})
    ledger.append_timeline_event(
        session_id="s-wait", turn_id="t-wait", client_turn_id="c-wait",
        event={"index": 0, "kind": "skill", "tool": "vrcforge_ask_user", "status": "needs_user_action",
               "outcome": {"status": "needs_user_action", "summary": "Waiting for the user's choice."}},
    )
    ledger.append({"event": "runtime_turn_started", "sessionId": "s-dead", "turnId": "t-dead",
                   "clientTurnId": "c-dead", "createdAt": "2026-01-01T00:00:01+00:00"})
    # Append stamps this instance's nonce; rewrite it to a dead owner so
    # recovery treats both runs as crashed leftovers.
    raw = ledger.log_path.read_text(encoding="utf-8").replace(ledger._instance_nonce, "old-owner")  # noqa: SLF001
    ledger.log_path.write_text(raw, encoding="utf-8")

    created = ledger.recover_interrupted_runs()
    assert created == 2
    continuations = {row["clientTurnId"]: row for row in ledger.list_runtime_continuations()}
    waiting = continuations["c-wait"]["plan"]
    restarted = ledger.read_terminal_continuation(session_id="s-wait", client_turn_id="c-wait")
    assert restarted["parentTurnId"] == "previous-turn"
    assert restarted["parentClientTurnId"] == "previous-client"
    assert restarted["status"] == "blocked" and restarted["plan"]["reason"] == "question_pending"
    assert waiting["taskCompletion"]["status"] == "waiting_user"
    assert waiting["reason"] == "question_pending"
    dead = continuations["c-dead"]["plan"]
    assert continuations["c-dead"]["status"] == "interrupted"
    assert dead["taskCompletion"]["status"] == "interrupted"
    assert dead["reason"] == "runtime_interrupted"


def test_gateway_wires_one_dynamic_ledger_with_the_gateway_lock(tmp_path: Path) -> None:
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit-a")

    assert gateway.runtime_runs is gateway.runtime_runs
    assert gateway.runtime_runs._ports.ledger_lock is not gateway._lock
    assert gateway.runtime_runs.log_path == tmp_path / "audit-a" / "runtime-runs.jsonl"
    assert not hasattr(gateway, "runtime_run_log_path")
    assert not hasattr(gateway, "_append_runtime_run")
    assert not hasattr(gateway, "_read_runtime_run_events")

    configure_paths(gateway, tmp_path / "next-config.json", tmp_path / "audit-b")
    assert gateway.runtime_runs.log_path == tmp_path / "audit-b" / "runtime-runs.jsonl"


def test_append_repairs_truncated_tail_and_read_skips_invalid_json(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    ledger.log_path.parent.mkdir(parents=True)
    ledger.log_path.write_bytes(b'{"schema":"broken"')

    ledger.append({"event": "runtime_started"})

    lines = ledger.log_path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == '{"schema":"broken"'
    events = ledger.read_events()
    assert len(events) == 1
    assert events[0]["schema"] == "vrcforge.runtime_run.v1"
    assert events[0]["event"] == "runtime_started"


def test_timeline_event_is_durable_before_projection_and_recovers_after_rebuild(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    ledger.append({
        "event": "runtime_turn_started", "status": "running",
        "sessionId": "s", "turnId": "t", "clientTurnId": "c",
        "provider": "p", "providerLabel": "Provider", "model": "m",
        "projectRoot": "P",
    })
    event = {"id": "timeline-t-0", "sequence": 0, "kind": "assistant",
             "payload": {"summary": "partial reply", "status": "streaming"}}
    ledger.append_timeline_event(
        session_id="s", turn_id="t", client_turn_id="c", event=event,
        provider="p", provider_label="Provider", model="m", project_root="P",
    )

    restarted, _ = make_ledger(tmp_path)
    assert restarted.recover_interrupted_runs() == 1
    continuations = restarted.list_runtime_continuations()
    assert len(continuations) == 1
    assert continuations[0]["continuationSource"] == "foreground_interrupted"
    assert continuations[0]["timeline"] == [event]
    assert restarted.list_runtime_continuations() == continuations


def test_live_ledger_is_not_interrupted_and_terminal_supersedes_recovery(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    started = {"event": "runtime_turn_started", "status": "running",
               "sessionId": "s", "turnId": "t", "clientTurnId": "c"}
    ledger.append(started)
    assert ledger.list_runtime_continuations() == []
    ledger.append({
        "event": "runtime_turn_completed", "status": "completed",
        "sessionId": "s", "turnId": "t", "clientTurnId": "c",
        "continuationEvent": {
            "schema": "vrcforge.runtime_turn_event.v1",
            "continuationSource": "foreground_completed", "sessionId": "s",
            "turnId": "t", "clientTurnId": "c", "plan": {"reply": "done"},
        },
    })
    assert ledger.list_runtime_continuations()[0]["continuationSource"] == "foreground_completed"


def test_continuation_projection_returns_independent_public_events(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    original_text = "detail" * 20_000
    native_snapshot = {"messages": [{"role": "assistant", "content": "private"}]}
    ledger.append({
        "event": "runtime_turn_completed", "status": "completed",
        "sessionId": "s", "turnId": "t", "clientTurnId": "c",
        "continuationEvent": {
            "schema": "vrcforge.runtime_turn_event.v1",
            "continuationSource": "foreground_completed", "sessionId": "s",
            "turnId": "t", "clientTurnId": "c", "plan": {"reply": "done"},
            "timeline": [{"id": "large-result", "sequence": 0, "kind": "tool_result",
                          "payload": {"result": {"text": original_text,
                                                  "_nativeConversation": native_snapshot}}}],
        },
    })
    restarted, _ = make_ledger(tmp_path)
    first = restarted.list_runtime_continuations()
    assert len(first) == 1
    assert first[0]["timeline"][0]["payload"]["result"]["text"] == original_text
    assert "_nativeConversation" not in first[0]["timeline"][0]["payload"]["result"]
    first[0]["timeline"][0]["payload"]["result"]["text"] = "caller mutation"
    second = restarted.list_runtime_continuations()
    assert second[0]["timeline"][0]["payload"]["result"]["text"] == original_text

    persisted = ledger.read_events(limit=0)[-1]["continuationEvent"]["timeline"][0]["payload"]["result"]
    assert persisted["text"] == original_text
    assert persisted["_nativeConversation"] == native_snapshot


def test_list_runs_reads_selected_rows_without_retaining_full_event_graph(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    original_text = "detail" * 20_000
    ledger.append({
        "event": "runtime_turn_completed", "status": "completed",
        "sessionId": "s", "turnId": "t", "clientTurnId": "c", "projectRoot": "P",
        "continuationEvent": {
            "schema": "vrcforge.runtime_turn_event.v1",
            "continuationSource": "foreground_completed", "sessionId": "s",
            "turnId": "t", "clientTurnId": "c", "projectRoot": "P",
            "plan": {"reply": "done"},
            "timeline": [{"id": "large-result", "sequence": 0, "kind": "tool_result",
                          "payload": {"result": {"text": original_text}}}],
        },
    })
    ledger.append({
        "event": "approval_applied", "approvalId": "later-link", "projectRoot": "P",
        "steps": [{"result": {"text": "other-branch-private" * 20_000}}],
    })
    restarted, _ = make_ledger(tmp_path)
    first = restarted.list_runs(limit=40, session_id="s", project_root="P")
    assert first["runs"][0]["continuationEvent"]["timeline"][0]["payload"]["result"]["text"] == original_text
    assert "other-branch-private" not in json.dumps(first, ensure_ascii=False)
    first["events"][0]["continuationEvent"]["timeline"][0]["payload"]["result"]["text"] = "caller mutation"

    second = restarted.list_runs(limit=40, session_id="s", project_root="P")
    assert second["events"][0]["continuationEvent"]["timeline"][0]["payload"]["result"]["text"] == original_text
    restarted.read_timeline(session_id="s", client_turn_id="c")
    restarted.list_runtime_continuations()

    # Inspect the data owned by the ledger across all query branches, excluding
    # its injected IO ports. A renamed cache must not hide either payload.
    state = {key: getattr(restarted, key) for key in restarted.__slots__ if key != "_ports"}
    resident = pickle.dumps(state)
    assert original_text.encode() not in resident
    assert b"other-branch-private" not in resident

    ledger.append({"event": "approval_requested", "sessionId": "s", "approvalId": "later-link", "projectRoot": "P"})
    linked = restarted.list_runs(limit=40, session_id="s", project_root="P")["events"]
    assert [event["event"] for event in linked] == ["runtime_turn_completed", "approval_applied", "approval_requested"]
    assert linked[1]["steps"][0]["result"]["text"] == "other-branch-private" * 20_000


def test_list_runtime_continuations_is_read_only_until_explicit_recovery(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    ledger.append({
        "event": "runtime_turn_started", "status": "running",
        "sessionId": "s", "turnId": "t", "clientTurnId": "c",
    })

    # Dashboard polling must not turn an ordinary read into a lifecycle write.
    restarted, _ = make_ledger(tmp_path)
    assert restarted.list_runtime_continuations() == []
    assert not any(row.get("event") == "runtime_turn_interrupted" for row in ledger.read_events(limit=0))

    assert restarted.recover_interrupted_runs() == 1
    assert restarted.list_runtime_continuations()[0]["continuationSource"] == "foreground_interrupted"


def test_recovery_uses_server_turn_when_client_turn_id_is_reused(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    old_identity = {"sessionId": "s", "turnId": "old-turn", "clientTurnId": "reused"}
    old_timeline = {"id": "old-event", "sequence": 0, "kind": "assistant",
                    "payload": {"summary": "Old finished turn"}}
    ledger.append({**old_identity, "event": "runtime_turn_started", "status": "running"})
    ledger.append_timeline_event(session_id="s", turn_id="old-turn", client_turn_id="reused",
                                 event=old_timeline)
    ledger.append({**old_identity, "event": "runtime_turn_completed", "status": "completed",
                   "continuationEvent": {
                       "schema": "vrcforge.runtime_turn_event.v1",
                       "continuationSource": "foreground_completed", **old_identity,
                       "timeline": [old_timeline], "plan": {"reply": "old done"},
                   }})
    ledger.append({"event": "runtime_turn_started", "status": "running", "sessionId": "s",
                   "turnId": "new-turn", "clientTurnId": "reused"})
    new_timeline = {"id": "new-event", "sequence": 0, "kind": "assistant",
                    "payload": {"summary": "New interrupted turn"}}
    ledger.append_timeline_event(session_id="s", turn_id="new-turn", client_turn_id="reused",
                                 event=new_timeline)

    restarted, _ = make_ledger(tmp_path)
    assert restarted.recover_interrupted_runs() == 1
    continuations = restarted.list_runtime_continuations()
    assert len(continuations) == 1
    assert continuations[0]["turnId"] == "new-turn"
    assert continuations[0]["continuationSource"] == "foreground_interrupted"
    assert continuations[0]["timeline"] == [new_timeline]
    old_terminal = restarted.read_terminal_continuation(
        session_id="s", client_turn_id="reused", turn_id="old-turn"
    )
    assert [event["id"] for event in old_terminal["timeline"]] == ["old-event"]


def test_recovery_seeds_continuation_reader_and_incrementally_adds_recovered_rows(tmp_path: Path, monkeypatch) -> None:
    ledger, _lock = make_ledger(tmp_path)
    legacy = {
        "event": "runtime_turn_completed",
        "sessionId": "legacy-session",
        "turnId": "legacy-turn",
        "clientTurnId": "legacy-client",
        "continuationEvent": {
            "schema": "vrcforge.runtime_turn_event.v1",
            "continuationSource": "foreground_completed",
            "sessionId": "legacy-session",
            "turnId": "legacy-turn",
            "clientTurnId": "legacy-client",
            "plan": {"reply": "legacy"},
        },
    }
    ledger.log_path.parent.mkdir(parents=True, exist_ok=True)
    ledger.log_path.write_text(json.dumps(legacy) + "\n", encoding="utf-8")
    old_owner = AgentRuntimeRunLedger(ledger._ports)
    old_owner.append({"event": "runtime_turn_started", "status": "running",
                      "sessionId": "recovered-session", "turnId": "recovered-turn",
                      "clientTurnId": "recovered-client"})
    restarted = AgentRuntimeRunLedger(ledger._ports)

    assert restarted.recover_interrupted_runs() == 1
    index = restarted._run_scope_index
    assert index is not None
    assert index.offset < restarted.log_path.stat().st_size
    read_start = index.offset

    read_offsets: list[int] = []
    scanned: list[int] = []
    original_open = Path.open

    class ReadSpy:
        def __init__(self, handle):
            self.handle = handle
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return self.handle.__exit__(*args)
        def seek(self, *args):
            return self.handle.seek(*args)
        def tell(self):
            return self.handle.tell()
        def fileno(self):
            return self.handle.fileno()
        def readline(self, size=-1):
            scanned.append(self.handle.tell())
            return self.handle.readline(size)
        def read(self, size=-1):
            read_offsets.append(self.handle.tell())
            return self.handle.read(size)

    def spy_open(path, *args, **kwargs):
        handle = original_open(path, *args, **kwargs)
        mode = args[0] if args else kwargs.get("mode", "r")
        return ReadSpy(handle) if path == restarted.log_path and "b" in mode else handle

    monkeypatch.setattr(Path, "open", spy_open)
    small = restarted.list_runtime_continuations(limit=10)
    assert {row["continuationSource"] for row in small} == {
        "foreground_completed", "foreground_interrupted"
    }
    assert scanned == [read_start]
    scanned.clear()
    read_offsets.clear()
    # A second limit reads only selected indexed rows, without rescanning the ledger.
    large = restarted.list_runtime_continuations(limit=64)
    assert len(large) == 2
    assert not scanned
    assert read_offsets == [row.offset for row in index.continuations]


def test_recovery_seed_leaves_partial_final_row_for_incremental_reader(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    ledger.log_path.parent.mkdir(parents=True, exist_ok=True)
    complete = {"event": "runtime_turn_completed", "continuationEvent": {
        "sessionId": "complete", "turnId": "turn", "clientTurnId": "client",
        "continuationSource": "foreground_completed",
    }}
    partial = json.dumps({"event": "runtime_turn_completed", "continuationEvent": {
        "sessionId": "partial", "turnId": "turn", "clientTurnId": "client",
        "continuationSource": "foreground_completed",
    }})
    prefix = (json.dumps(complete) + "\n").encode()
    ledger.log_path.write_bytes(prefix + partial.encode())
    ledger.recover_interrupted_runs()
    index = ledger._run_scope_index
    assert index is not None
    assert index.offset == len(prefix)
    assert [row.get("sessionId") for row in ledger.list_runtime_continuations()] == ["complete"]

    with ledger.log_path.open("ab") as handle:
        handle.write(b"\n")
    rows = ledger.list_runtime_continuations()
    assert {row.get("sessionId") for row in rows} == {"complete", "partial"}


def test_continuation_projection_reuses_incremental_reader_without_read_events_scan(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    ledger.append({
        "event": "runtime_turn_completed", "status": "completed",
        "sessionId": "s", "turnId": "t1", "clientTurnId": "c1",
        "continuationEvent": {
            "schema": "vrcforge.runtime_turn_event.v1", "continuationSource": "foreground_completed",
            "sessionId": "s", "turnId": "t1", "clientTurnId": "c1", "plan": {"reply": "one"},
        },
    })
    assert ledger.list_runtime_continuations()[0]["turnId"] == "t1"
    ledger.append({
        "event": "runtime_turn_completed", "status": "completed",
        "sessionId": "s", "turnId": "t2", "clientTurnId": "c2",
        "continuationEvent": {
            "schema": "vrcforge.runtime_turn_event.v1", "continuationSource": "foreground_completed",
            "sessionId": "s", "turnId": "t2", "clientTurnId": "c2", "plan": {"reply": "two"},
        },
    })
    with patch.object(AgentRuntimeRunLedger, "read_events", side_effect=AssertionError("continuation poll rescanned JSONL")):
        projected = ledger.list_runtime_continuations()
    assert [item["turnId"] for item in projected] == ["t1", "t2"]


def test_long_incomplete_turn_keeps_earlier_visible_messages(tmp_path: Path) -> None:
    ledger, _ = make_ledger(tmp_path)
    ledger.append({"event": "runtime_turn_started", "sessionId": "s", "turnId": "t", "clientTurnId": "c"})
    for index in range(300):
        ledger.append_timeline_event(session_id="s", turn_id="t", client_turn_id="c", event={
            "id": f"visible-{index}", "sequence": index, "kind": "assistant",
            "payload": {"summary": f"Message {index}"},
        })
    restored, _ = make_ledger(tmp_path)
    assert restored.recover_interrupted_runs() == 1
    timeline = restored.list_runtime_continuations()[0]["timeline"]
    assert [item["id"] for item in timeline] == [f"visible-{index}" for index in range(300)]


def test_visible_progress_survives_forced_process_termination(tmp_path: Path) -> None:
    marker = tmp_path / "visible.json"
    script = """
import json, sys, time
from pathlib import Path
from backend.host.gateway import AgentGateway
root = Path(sys.argv[1])
gateway = AgentGateway(root / 'config.json', root / 'audit')
gateway.runtime_runs.append({'event': 'runtime_turn_started', 'status': 'running',
    'sessionId': 'crash-session', 'turnId': 'crash-turn', 'clientTurnId': 'crash-client'})
event = {'id': 'visible-before-kill', 'sequence': 0, 'kind': 'assistant',
    'timestamp': '2026-01-01T00:00:00Z', 'payload': {'summary': 'Already visible before exit'}}
gateway.runtime_runs.append_timeline_event(session_id='crash-session',
    turn_id='crash-turn', client_turn_id='crash-client', event=event)
(root / 'visible.json').write_text(json.dumps(event), encoding='utf-8')
time.sleep(30)
"""
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 10
        while not marker.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert marker.exists(), "writer did not reach the visible-event boundary"
        visible = json.loads(marker.read_text(encoding="utf-8"))
        process.kill()
        process.wait(timeout=5)
        restored, _ = make_ledger(tmp_path)
        assert restored.recover_interrupted_runs() == 1
        events = restored.list_runtime_continuations()
        assert len(events) == 1
        assert events[0]["timeline"] == [visible]
        assert events[0]["plan"]["taskCompletion"]["status"] == "interrupted"
        assert restored.list_runtime_continuations() == events
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=5)


def test_usage_reconciliation_is_private_but_durable(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    reconciliation = {
        "schema": "vrcforge.request_usage_reconciliation.v1",
        "status": "verified",
        "chainId": "task-1",
        "parentTurnId": "turn-1",
        "turnId": "turn-2",
        "parentSnapshotSha256": "a" * 64,
        "delta": {"requestCount": 3},
    }
    record = ledger.build_run_from_turn(
        event="runtime_turn_completed",
        status="completed",
        agent_name="desktop-agent",
        session_id="session-1",
        turn_id="turn-2",
        client_turn_id="client-2",
        message="done",
        attachments=[],
        params={},
        top_plan={"reply": "done"},
        steps=[],
        shell_payload=None,
        skill_payload=None,
        write_payload=None,
        approval_id="",
        usage_reconciliation=reconciliation,
    )
    ledger.append(record)

    raw = ledger.read_events()[0]
    assert raw["usageReconciliation"] == reconciliation
    public = ledger.list_runs(session_id="session-1", limit=10)
    assert "usageReconciliation" not in json.dumps(public, ensure_ascii=False)


def test_queue_event_and_grouped_run_projection_preserve_filters(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    queued = ledger.record_queue_event(
        {
            "clientTurnId": "client-1",
            "sessionId": "session-1",
            "message": "  hello   run  ",
            "attachments": [{"kind": "image"}],
            "providerLabel": "Provider",
            "projectRoot": "D:\\Avatar",
        }
    )
    assert queued == {
        "ok": True,
        "status": "queued",
        "event": {
            "event": "runtime_turn_queued",
            "status": "queued",
            "sessionId": "session-1",
            "clientTurnId": "client-1",
            "messageSummary": "hello run",
            "attachmentCount": 1,
            "provider": "",
            "providerLabel": "Provider",
            "model": "",
            "projectRoot": "D:\\Avatar",
        },
    }
    ledger.append(
        {
            "event": "runtime_turn_completed",
            "status": "completed",
            "sessionId": "session-1",
            "clientTurnId": "client-1",
            "projectRoot": "d:/avatar",
            "approvalIds": ["approval-1"],
        }
    )
    ledger.append(
        {
            "event": "approval_applied",
            "status": "completed",
            "approvalId": "approval-1",
            "projectRoot": "",
        }
    )
    ledger.append(
        {
            "event": "unrelated",
            "status": "failed",
            "sessionId": "session-2",
            "projectRoot": "D:/Other",
        }
    )

    projected = ledger.list_runs(session_id="session-1", project_root="D:/AVATAR", limit=10)
    assert projected["schema"] == "vrcforge.runtime_runs.v1"
    assert projected["count"] == 2
    assert {event["event"] for event in projected["events"]} == {
        "runtime_turn_queued",
        "runtime_turn_completed",
        "approval_applied",
    }
    client_run = next(run for run in projected["runs"] if run.get("clientTurnId") == "client-1")
    assert client_run["eventCount"] == 2
    assert client_run["lastEvent"] == "runtime_turn_completed"

    with pytest.raises(LedgerError) as raised:
        ledger.record_queue_event({})
    assert raised.value.status_code == 400
    assert str(raised.value) == "clientTurnId is required."


def test_notification_runs_preserve_lifecycle_without_history_payload(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    identity = {"sessionId": "session", "clientTurnId": "client", "turnId": "turn"}
    ledger.append({**identity, "event": "runtime_turn_started", "status": "running"})
    start = ledger.list_runs()["runs"][0]["startedAt"]
    ledger.append({
        **identity,
        "event": "runtime_turn_completed",
        "status": "cancelled",
        "agent": "sub-agent",
        "nextStep": "paused",
        "reason": "interrupted",
        "messageSummary": "Inspect the wardrobe",
        "planSummary": "Generic plan headline",
        "continuationEvent": {"plan": {"reply": "The package check stopped.\nNo files were changed. " + "Long detail. " * 80}},
        "steps": [{"result": "large history payload" * 1000}],
    })
    ledger.append({
        "clientTurnId": "client",
        "event": "runtime_turn_cancel_requested",
        "status": "cancel_requested",
        "reason": "user_stop",
    })

    full = ledger.list_runs()
    with patch.object(ledger_module.copy, "deepcopy", side_effect=AssertionError("notification copied raw history")):
        notifications = ledger.list_runs(notification_only=True)
    assert notifications == {
        "ok": True,
        "schema": full["schema"],
        "count": 1,
        "runs": [{
            **identity,
            "status": "cancelled",
            "agent": "sub-agent",
            "nextStep": "paused",
            "reason": "interrupted",
            "cancellationReason": "user_stop",
            "messageSummary": "Inspect the wardrobe",
            "notificationPreview": notifications["runs"][0]["notificationPreview"],
            "startedAt": start,
            "completedAt": full["runs"][0]["completedAt"],
            "createdAt": full["runs"][0]["createdAt"],
            "updatedAt": full["runs"][0]["updatedAt"],
        }],
    }
    preview = notifications["runs"][0]["notificationPreview"]
    assert preview.startswith("The package check stopped. No files were changed.")
    assert len(preview) <= 420 and "large history payload" not in preview
    assert full["runs"][0]["steps"] and len(full["events"]) == 3


def test_run_overview_omits_steps_and_is_smaller_than_on_demand_detail(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    identity = {"sessionId": "overview-session", "clientTurnId": "overview-client", "turnId": "overview-turn"}
    ledger.append({
        **identity,
        "event": "runtime_turn_completed",
        "status": "completed",
        "messageSummary": "overview",
        "steps": [{"tool": "vrcforge_read", "result": {"text": "retained detail " * 2000}}],
        "continuationEvent": {"timeline": [{"kind": "tool_result", "payload": {"result": "large" * 2000}}]},
    })

    overview = ledger.list_runs(session_id=identity["sessionId"], include_details=False)
    detail = ledger.list_runs(session_id=identity["sessionId"], include_details=True)
    overview_json = json.dumps(overview, ensure_ascii=False, separators=(",", ":"))
    detail_json = json.dumps(detail, ensure_ascii=False, separators=(",", ":"))
    assert "steps" not in overview_json
    assert "continuationEvent" not in overview_json
    assert len(overview_json) < len(detail_json)
    assert detail["runs"][0]["steps"][0]["tool"] == "vrcforge_read"


def test_run_detail_selects_exact_turn_when_client_id_is_reused(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    for turn, text in (("turn-a", "first"), ("turn-b", "second")):
        ledger.append({
            "sessionId": "same-session", "clientTurnId": "reused-client", "turnId": turn,
            "event": "runtime_turn_completed", "status": "completed",
            "messageSummary": text, "steps": [{"summary": text}],
        })
    detail = ledger.read_run_detail(
        session_id="same-session", client_turn_id="reused-client", turn_id="turn-a",
    )
    assert detail.keys() == {"ok", "schema", "run"}
    assert detail["run"]["turnId"] == "turn-a"
    assert detail["run"]["messageSummary"] == "first"
    assert "events" not in detail and "runs" not in detail


def test_run_detail_does_not_page_or_truncate_old_exact_invocation(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    for index in range(240):
        ledger.append({
            "sessionId": "long-session", "clientTurnId": "same-client", "turnId": f"turn-{index}",
            "event": "runtime_turn_completed", "status": "completed", "messageSummary": str(index),
            "steps": [{"summary": str(index)}],
        })
    detail = ledger.read_run_detail(session_id="long-session", client_turn_id="same-client", turn_id="turn-0")
    assert detail["run"]["turnId"] == "turn-0"
    assert detail["run"]["messageSummary"] == "0"


@pytest.mark.parametrize(("gate", "status", "expected"), [
    ({"reason": "question_pending", "questionId": "wake"}, "blocked", "wake"),
    ({"reason": "question_pending", "questionId": "ordinary"}, "blocked", "ordinary"),
    ({"reason": "question_pending", "questionId": "internal"}, "blocked", None),
    ({"reason": "verification_required", "questionId": "wake"}, "blocked", None),
    ({"reason": "question_pending", "questionId": "wake"}, "failed", None),
])
def test_pending_question_owns_its_notification(tmp_path, gate, status, expected):
    ledger, _lock = make_ledger(tmp_path)
    ledger.append({
        "sessionId": "session", "clientTurnId": "client", "turnId": "turn",
        "event": "runtime_turn_completed", "status": status,
        "continuationEvent": {"plan": {"completionGate": gate}},
        "steps": [
            {"tool": "vrcforge_call_user", "result": {"question": {"questionId": "wake"}}},
            {"tool": "vrcforge_ask_user", "result": {"question": {"questionId": "ordinary"}}},
            {"tool": "vrcforge_ask_user", "result": {"question": {"questionId": "internal", "notifyOnCreate": False}}},
        ],
    })
    projected = ledger.list_runs(notification_only=True)["runs"][0]
    assert projected.get("notificationQuestionId") == expected
    assert projected.get("completionReason") == (gate["reason"] if status == "blocked" else None)


def test_run_listing_does_not_fold_distinct_owners_reusing_client_id(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    owners = [
        ("old-session", "prior-turn", "completed"),
        ("old-session", "current-turn", "running"),
        ("other-session", "other-turn", "completed"),
    ]
    for session, turn, status in owners:
        ledger.append({"sessionId": session, "turnId": turn, "clientTurnId": "reused",
                       "event": "runtime_turn_started" if status == "running" else "runtime_turn_completed",
                       "status": status})
    ledger.append({"clientTurnId": "reused", "event": "runtime_turn_cancel_requested", "status": "cancel_requested"})
    result = ledger.list_runs()
    assert {(row["sessionId"], row["turnId"], row["status"]) for row in result["runs"]} == set(owners)
    assert len(result["events"]) == len(owners) + 1


def test_batched_continuation_identity_does_not_collide_on_colons(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    owners = {("a:b", "c"), ("a", "b:c")}
    for index, (session, client) in enumerate(sorted(owners)):
        identity = {"sessionId": session, "turnId": f"turn-{index}", "clientTurnId": client}
        ledger.append({**identity, "event": "runtime_turn_completed", "status": "completed", "continuationEvent": {
            **identity, "continuationSource": "foreground_completed", "plan": {"reply": "done", "nextStep": "done"},
        }})
    assert {(row["sessionId"], row["clientTurnId"]) for row in ledger.list_runtime_continuations()} == owners


def test_list_runs_advances_from_append_and_invalidates_on_replacement(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    identity = {"sessionId": "session-cache", "turnId": "turn-1", "clientTurnId": "client-1"}
    ledger.append({**identity, "event": "runtime_turn_started", "status": "running"})

    first = ledger.list_runs(session_id="session-cache", limit=10)
    first_events = list(first["events"])
    assert [row["event"] for row in first_events] == ["runtime_turn_started"]
    assert ledger._run_scope_index is not None
    first_offset = ledger._run_scope_index.offset

    ledger.append({**identity, "event": "runtime_turn_completed", "status": "completed"})
    second = ledger.list_runs(session_id="session-cache", limit=10)
    assert [row["event"] for row in second["events"]] == [
        "runtime_turn_started", "runtime_turn_completed"
    ]
    assert ledger._run_scope_index is not None
    assert ledger._run_scope_index.offset > first_offset

    same_size = ledger.log_path.read_bytes().replace(b'"status": "running"', b'"status": "pending"')
    assert len(same_size) == ledger.log_path.stat().st_size
    ledger.log_path.write_bytes(same_size)
    rewritten_stat = ledger.log_path.stat()
    os.utime(ledger.log_path, ns=(rewritten_stat.st_atime_ns, rewritten_stat.st_mtime_ns + 2_000_000_000))
    same_size_rewrite = ledger.list_runs(session_id="session-cache", limit=10)
    assert same_size_rewrite["events"][0]["status"] == "pending"

    ledger.log_path.write_text(
        json.dumps({**identity, "event": "runtime_turn_failed", "status": "failed"}) + "\n",
        encoding="utf-8",
    )
    truncated = ledger.list_runs(session_id="session-cache", limit=10)
    assert [row["event"] for row in truncated["events"]] == ["runtime_turn_failed"]

    replacement = ledger.log_path.with_suffix(".replacement")
    replacement.write_text(
        json.dumps({**identity, "event": "runtime_turn_queued", "status": "queued"}) + "\n",
        encoding="utf-8",
    )
    os.replace(replacement, ledger.log_path)
    replaced = ledger.list_runs(session_id="session-cache", limit=10)
    assert [row["event"] for row in replaced["events"]] == ["runtime_turn_queued"]


def test_list_runs_append_reads_only_new_bytes_and_filters_unrelated_approvals(tmp_path: Path, monkeypatch) -> None:
    ledger, _lock = make_ledger(tmp_path)
    identity = {"sessionId": "session-isolated", "turnId": "turn-1", "clientTurnId": "client-1"}
    ledger.append({**identity, "event": "runtime_turn_started", "status": "running"})
    ledger.list_runs(session_id=identity["sessionId"], limit=10)

    for index in range(500):
        ledger.append({"event": "approval_applied", "status": "completed",
                       "approvalId": f"unrelated-{index}", "sessionId": "other-session"})
    ledger.append({**identity, "event": "runtime_turn_completed", "status": "completed",
                   "approvalIds": ["wanted-approval"]})
    ledger.append({"event": "approval_applied", "status": "completed",
                   "approvalId": "wanted-approval"})
    assert ledger._run_scope_index is not None
    read_start = ledger._run_scope_index.offset

    original_open = Path.open
    reads: list[tuple[int, int, str]] = []

    class SpyHandle:
        def __init__(self, handle):
            self.handle = handle
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return self.handle.__exit__(*args)
        def seek(self, *args):
            return self.handle.seek(*args)
        def tell(self):
            return self.handle.tell()
        def fileno(self):
            return self.handle.fileno()
        def readline(self, size=-1):
            offset = self.handle.tell()
            data = self.handle.readline(size)
            reads.append((offset, len(data), "scan"))
            return data
        def read(self, size=-1):
            reads.append((self.handle.tell(), size, "selected"))
            return self.handle.read(size)

    def spy_open(path, *args, **kwargs):
        handle = original_open(path, *args, **kwargs)
        return SpyHandle(handle) if path == ledger.log_path and "b" in (args[0] if args else kwargs.get("mode", "r")) else handle

    monkeypatch.setattr(Path, "open", spy_open)
    projected = ledger.list_runs(session_id=identity["sessionId"], limit=10)
    assert {row["event"] for row in projected["events"]} == {
        "runtime_turn_started", "runtime_turn_completed", "approval_applied"
    }
    assert all(row.get("approvalId") != "unrelated-0" for row in projected["events"])
    incremental_scan = [(position, size) for position, size, kind in reads if kind == "scan"]
    assert incremental_scan and incremental_scan[0][0] == read_start
    assert all(size > 0 for _, size in incremental_scan)
    assert sum(size for _, size in incremental_scan) == ledger.log_path.stat().st_size - read_start


def test_startup_index_skips_legacy_row_outside_json_decoder_limits(tmp_path: Path) -> None:
    ledger, _ = make_ledger(tmp_path)
    ledger.log_path.parent.mkdir(parents=True)
    ledger.log_path.write_text('{"legacyValue":' + '9' * 5000 + '}\n', encoding="utf-8")
    ledger.append({"event": "probe", "sessionId": "target"})

    assert ledger.recover_interrupted_runs() == 0
    assert [row["event"] for row in ledger.list_runs(session_id="target")["events"]] == ["probe"]


def test_large_scoped_refresh_reuses_index_and_resolves_paths_outside_ledger_lock(tmp_path, monkeypatch):
    ledger, _ = make_ledger(tmp_path)
    ledger.log_path.parent.mkdir()
    identity = {"sessionId": "scope", "projectRoot": "C:/PROJECT", "turnId": "turn", "clientTurnId": "client"}
    row = {**identity, "event": "runtime_turn_timeline_event", "status": "running"}
    noise = {**row, "projectRoot": "D:/other"}
    ledger.log_path.write_text((json.dumps(row) + "\n") * 35_000 + (json.dumps(noise) + "\n") * 100, encoding="utf-8")
    ledger.list_runs(session_id="scope")

    resolving = threading.Event()
    release = threading.Event()
    calls = []

    def normalize(path):
        calls.append(path)
        if path == identity["projectRoot"]:
            resolving.set()
            assert release.wait(5)
        return path.lower()

    ledger._ports = replace(ledger._ports, normalize_path=normalize)
    original_event_at = ledger_module._RunScopeIndex.event_at
    decoded = []

    def measure_decode(source, entry):
        decoded.append(entry.project_root)
        return original_event_at(source, entry)

    monkeypatch.setattr(ledger_module._RunScopeIndex, "event_at", staticmethod(measure_decode))
    with ThreadPoolExecutor(max_workers=2) as pool:
        refresh = pool.submit(ledger.list_runs, session_id="scope", project_root="c:/project", limit=10)
        try:
            assert resolving.wait(2)
            stopped = {**identity, "event": "runtime_turn_cancel_requested", "status": "cancel_requested"}
            pool.submit(ledger.append, stopped).result(timeout=1)
            ledger.append(row)
        finally:
            release.set()
        assert refresh.result(timeout=2)["runs"][0]["status"] == "cancel_requested"

    assert ledger.list_runs(session_id="scope", project_root="c:/project", limit=10)["runs"][0]["status"] == "cancel_requested"
    assert sorted(calls) == ["C:/PROJECT", "D:/other", "c:/project"]
    assert decoded == ["C:/PROJECT"] * 200


def test_startup_index_reads_scoped_rows_and_late_approval_links(tmp_path: Path, monkeypatch) -> None:
    ledger, _ = make_ledger(tmp_path)
    ledger.append({"event": "approval_applied", "approvalId": "approval-old", "status": "completed"})
    ledger.append({"event": "runtime_turn_started", "sessionId": "target", "clientTurnId": "c", "turnId": "t"})
    ledger.append({"event": "noise", "sessionId": "other", "payload": "x" * 300_000})
    ledger.recover_interrupted_runs()
    plain, _ = make_ledger(tmp_path)
    expected = plain.list_runs(session_id="target")
    opened_path = ledger.log_path
    original_open = Path.open
    bytes_read = 0

    class MeasuredFile:
        def __init__(self, file):
            self.file = file

        def __getattr__(self, name):
            return getattr(self.file, name)

        def __enter__(self):
            self.file.__enter__()
            return self

        def __exit__(self, *args):
            return self.file.__exit__(*args)

        def read(self, *args):
            nonlocal bytes_read
            data = self.file.read(*args)
            bytes_read += len(data)
            return data

    def measure_open(path, *args, **kwargs):
        file = original_open(path, *args, **kwargs)
        return MeasuredFile(file) if path == opened_path and args == ("rb",) else file

    monkeypatch.setattr(Path, "open", measure_open)
    assert ledger.list_runs(session_id="target") == expected
    assert bytes_read < 4_096

    ledger.append({"event": "approval_requested", "sessionId": "target", "approvalId": "approval-old"})
    assert ledger.list_runs(session_id="target") == plain.list_runs(session_id="target")
    assert any(event["event"] == "approval_applied" for event in ledger.list_runs(session_id="target")["events"])

    replacement = opened_path.with_suffix(".replacement")
    replacement.write_text('{"event":"replacement","sessionId":"target"}\n', encoding="utf-8")
    replacement.replace(opened_path)
    assert [event["event"] for event in ledger.list_runs(session_id="target")["events"]] == ["replacement"]


def test_restart_checkpoint_and_exact_history_read_only_selected_bytes(tmp_path: Path, monkeypatch) -> None:
    original, _ = make_ledger(tmp_path)
    original.append({"event": "noise", "sessionId": "unrelated", "payload": "x" * 300_000})
    identity = {"sessionId": "scope", "clientTurnId": "client", "turnId": "turn", "projectRoot": "project"}
    original.append({**identity, "event": "runtime_turn_started"})
    original.append({**identity, "event": "runtime_turn_completed", "status": "completed",
                     "continuationEvent": {**identity, "continuationSource": "foreground_completed"},
                     "steps": [{"actionId": "receipt", "tool": "shell"}]})
    original.append({**identity, "event": "noise", "clientTurnId": "other-client", "payload": "x" * 300_000})
    assert original.recover_interrupted_runs() == 0

    ledger_reads = []
    original_open = Path.open

    class MeasuredFile:
        def __init__(self, source):
            self.source = source

        def __getattr__(self, name):
            return getattr(self.source, name)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self.source.__exit__(*args)

        def __iter__(self):
            return self

        def __next__(self):
            return self.measure(self.source.__next__)

        def read(self, *args):
            return self.measure(lambda: self.source.read(*args))

        def readline(self, *args):
            return self.measure(lambda: self.source.readline(*args))

        def measure(self, read):
            offset = self.source.tell()
            value = read()
            ledger_reads.append((offset, len(value)))
            return value

    def measure_open(path, *args, **kwargs):
        source = original_open(path, *args, **kwargs)
        return MeasuredFile(source) if path == original.log_path else source

    monkeypatch.setattr(Path, "open", measure_open)
    restarted, _ = make_ledger(tmp_path)
    assert restarted.recover_interrupted_runs() == 0
    assert ledger_reads == [(original.log_path.stat().st_size - 64, 64)]

    ledger_reads.clear()
    assert restarted.read_terminal_continuation(session_id="scope", client_turn_id="client")["turnId"] == "turn"
    assert [row["event"] for row in restarted.read_events(session_id="scope", client_turn_id="client")] == [
        "runtime_turn_started", "runtime_turn_completed",
    ]
    assert ledger_reads and min(offset for offset, _ in ledger_reads) > 300_000
    assert sum(length for _, length in ledger_reads) < 4096

    ledger_reads.clear()
    assert [item["receiptId"] for item in restarted.iter_history_receipts(
        session_id="scope", project_root="project", receipt_id="receipt",
    )] == ["receipt"]
    assert ledger_reads and min(offset for offset, _ in ledger_reads) > 300_000


def test_startup_checkpoint_advances_only_suffix_and_recovers_crossing_turn(tmp_path: Path, monkeypatch) -> None:
    live, _ = make_ledger(tmp_path)
    live.append({"event": "noise", "sessionId": "other", "payload": "OLD_UNSCOPED_ROW" * 100})
    identity = {"sessionId": "target", "clientTurnId": "client", "turnId": "turn"}
    live.append({**identity, "event": "runtime_turn_started"})
    assert live.recover_interrupted_runs() == 0
    live.append({**identity, "event": "runtime_turn_timeline_event", "timelineEvent": {
        "kind": "skill", "tool": "vrcforge_ask_user", "status": "needs_user_action",
    }})
    load = ledger_module.json.loads

    def read_suffix(data, *args, **kwargs):
        assert "OLD_UNSCOPED_ROW" not in data
        return load(data, *args, **kwargs)

    monkeypatch.setattr(ledger_module.json, "loads", read_suffix)
    restarted, _ = make_ledger(tmp_path)
    assert restarted.recover_interrupted_runs() == 1
    continuation = restarted.list_runtime_continuations()[0]
    assert continuation["turnId"] == "turn"
    assert continuation["plan"]["reason"] == "question_pending"
    newest, _ = make_ledger(tmp_path)
    assert newest.recover_interrupted_runs() == 0


@pytest.mark.parametrize("mutation", ["same-size", "grow-with-rewritten-boundary"])
def test_startup_checkpoint_invalidates_after_ledger_rewrite(tmp_path: Path, mutation: str) -> None:
    original, _ = make_ledger(tmp_path)
    original.append({"event": "probe", "sessionId": "old"})
    original.recover_interrupted_runs()
    path = original.log_path
    old_stat = path.stat()
    replacement = path.read_bytes().replace(b'"sessionId": "old"', b'"sessionId": "new"')
    if mutation == "grow-with-rewritten-boundary":
        replacement += b'{"event": "extra", "sessionId": "new"}\n'
    path.write_bytes(replacement)
    os.utime(path, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns + 1_000_000_000))

    restarted, _ = make_ledger(tmp_path)
    restarted.recover_interrupted_runs()
    assert restarted.read_events(session_id="old") == []
    assert restarted.read_events(session_id="new")[0]["event"] == "probe"


def test_scoped_list_rebuilds_when_checkpoint_row_length_is_corrupt(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    identity = {"sessionId": "checkpoint-session", "turnId": "checkpoint-turn", "clientTurnId": "checkpoint-client"}
    ledger.append({**identity, "event": "runtime_turn_completed", "status": "completed",
                   "messageSummary": "complete row", "steps": [{"tool": "read", "result": {"text": "retained"}}]})
    assert ledger.recover_interrupted_runs() == 0

    checkpoint = ledger.log_path.with_name(f"{ledger.log_path.name}.index.json")
    payload = json.loads(checkpoint.read_text(encoding="utf-8"))
    assert payload[6] and payload[6][0][0][1] > 1
    payload[6][0][0][1] = 1
    checkpoint.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")

    restarted, _ = make_ledger(tmp_path)
    result = restarted.list_runs(session_id=identity["sessionId"], limit=10)
    assert [event["event"] for event in result["events"]] == ["runtime_turn_completed"]
    assert result["events"][0]["messageSummary"] == "complete row"
    assert restarted._run_scope_index is not None
    assert restarted._run_scope_index.entries[0].row.length > 1


def test_list_runs_keeps_session_wide_approval_ids_across_client_queries(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    ledger.append({"event": "runtime_turn_completed", "status": "completed",
                   "sessionId": "session-shared", "clientTurnId": "other-client",
                   "approvalIds": ["shared-approval"]})
    ledger.append({"event": "runtime_turn_started", "status": "running",
                   "sessionId": "session-shared", "clientTurnId": "target-client"})
    ledger.list_runs(session_id="session-shared", client_turn_id="target-client", limit=10)
    index = ledger._run_scope_index
    assert index is not None
    assert "shared-approval" in index.session_approvals["session-shared"]


def test_related_approvals_are_filtered_before_recent_window(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    ledger.append({"event": "runtime_turn_started", "status": "running",
                   "sessionId": "owner", "clientTurnId": "wanted", "projectRoot": "project-a"})
    ledger.append({"event": "runtime_turn_completed", "status": "completed",
                   "sessionId": "owner", "clientTurnId": "different", "approvalIds": ["shared"]})
    for index in range(150):
        ledger.append({"event": "approval_applied", "status": "completed", "approvalId": "shared",
                       "clientTurnId": "different", "projectRoot": "project-a"})
        ledger.append({"event": "approval_applied", "status": "completed", "approvalId": "shared",
                       "clientTurnId": "wanted", "projectRoot": "project-b"})
    result = ledger.list_runs(session_id="owner", client_turn_id="wanted", project_root="project-a", limit=10)
    assert len(result["runs"]) == 1
    assert result["runs"][0]["status"] == "running"
    assert len(result["events"]) == 1


def test_durable_runtime_continuations_replay_once_per_stable_client_turn(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    first = {
        "schema": "vrcforge.runtime_turn_event.v1",
        "continuationSource": "sub_agent_finished",
        "sessionId": "session-1",
        "turnId": "turn-first",
        "clientTurnId": "client-stable",
        "plan": {"reply": "first"},
    }
    replacement = {**first, "turnId": "turn-replayed", "plan": {"reply": "latest"}}
    ledger.append({"event": "runtime_turn_completed", "continuationEvent": first})
    ledger.append({"event": "runtime_turn_completed", "continuationEvent": replacement})

    assert ledger.list_runtime_continuations() == [replacement]


def test_shell_continuation_cas_is_durable_private_and_session_idempotent(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    seed = {
        "schema": "vrcforge.agent_task_loop.v2",
        "taskId": "task-shell-owner",
        "objective": "private task seed",
    }
    terminal = {
        "shellSessionId": "shell-stable-1",
        "runtimeSessionId": "runtime-owner",
        "turnId": "turn-owner",
        "clientTurnId": "client-owner",
        "status": "finished",
        "exitCode": 0,
        "result": {"stdoutSummary": "private-shell-output", "stderrSummary": ""},
    }

    assert ledger.stage_shell_continuation(
        shell_session_id="shell-stable-1",
        task_seed=seed,
        terminal_event=terminal,
    ) is True
    assert ledger.stage_shell_continuation(
        shell_session_id="shell-stable-1",
        task_seed={**seed, "taskId": "replacement-must-not-win"},
        terminal_event=terminal,
    ) is False
    assert ledger.shell_continuation_states(limit=0)[0]["shellContinuationState"] == "pending"

    public_projection = json.dumps(ledger.list_runs(limit=20), ensure_ascii=False)
    assert "continuationTaskSeed" not in public_projection
    assert "continuationTerminalEvent" not in public_projection
    assert "private task seed" not in public_projection
    assert "private-shell-output" not in public_projection

    claimed = ledger.claim_shell_continuation("shell-stable-1")
    assert claimed is not None
    assert claimed["taskSeed"]["taskId"] == "task-shell-owner"
    assert claimed["terminalEvent"]["result"]["stdoutSummary"] == "private-shell-output"
    assert ledger.shell_continuation_states(limit=0)[0]["shellContinuationState"] == "dispatching"
    assert ledger.claim_shell_continuation("shell-stable-1") is None

    assert ledger.deliver_shell_continuation("shell-stable-1") is True
    assert ledger.shell_continuation_states(limit=0)[0]["shellContinuationState"] == "delivered"
    assert ledger.deliver_shell_continuation("shell-stable-1") is False
    assert ledger.stage_shell_continuation(
        shell_session_id="shell-stable-1",
        task_seed=seed,
        terminal_event=terminal,
    ) is False


@pytest.mark.parametrize("failure", ["optional_read", "required_read", "write"])
def test_shell_resume_preserves_which_prior_failures_block_completion(tmp_path: Path, failure: str) -> None:
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    loop = AgentTaskLoop("connect the project", session_id="session", turn_id="turn",
                         client_turn_id="client", project_root=str(tmp_path))
    kind = "write" if failure == "write" else "skill"
    tool = "vrcforge_install_unity_core" if kind == "write" else "vrcforge_get_compile_errors"
    arguments = {"projectPath": str(tmp_path)}
    if failure == "required_read":
        loop.require_action(kind=kind, tool=tool, arguments=arguments)
    loop.record_action(
        kind=kind, tool=tool, arguments=arguments, raw_result={"ok": False},
        outcome={"status": "failed", "summary": "Core descriptor is not available yet."},
        native_read_observation=kind == "skill",
    )
    seed = loop.approval_seed(requested_tool="shell", requested_kind="shell", requested_arguments={"command": "wait"})
    assert gateway.runtime_runs.stage_shell_continuation(
        shell_session_id="shell-test", task_seed=seed,
        terminal_event={"shellSessionId": "shell-test", "status": "finished", "exitCode": 0},
    )
    restarted = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    claimed = restarted.runtime_runs.claim_shell_continuation("shell-test")
    prepared = prepare_shell_task_continuation(claimed["taskSeed"], claimed["terminalEvent"])["taskContinuation"]
    resumed = AgentTaskLoop.from_approval_context(
        prepared["context"], prepared["completion"], execution=prepared["execution"],
    )
    readback = resumed.record_action(
        kind="skill", tool="vrcforge_core_upgrade_status", arguments=arguments,
        raw_result={"ok": True, "ready": True}, outcome={"status": "ok", "summary": "Core is ready."},
        native_read_observation=True,
    )
    plan = resumed.gate_terminal({
        "planner": "llm", "nextStep": "done", "reply": "Core is ready.",
        "completionClaim": {"satisfied": True, "evidence_action_ids": [readback["actionId"]]},
    })
    assert plan["task"]["actions"][0]["status"] == "failed"
    assert "_nativeReadObservation" not in plan["task"]["actions"][0]
    assert "_nativeReadObservation" not in json.dumps(restarted.runtime_runs.list_runs(limit=20))
    if failure == "optional_read":
        assert plan["nextStep"] == "done"
        assert plan["completionClaim"]["evidence_action_ids"] == [readback["actionId"]]
        assert plan["task"]["actions"][-1]["actionId"] == readback["actionId"]
        assert plan["reply"] == "Core is ready."
    else:
        assert plan["nextStep"] == "tool_failed"


def test_recovery_reuses_shell_state_from_the_required_ledger_scan(tmp_path: Path, monkeypatch) -> None:
    ledger, _lock = make_ledger(tmp_path)
    ledger.append({
        "event": "runtime_shell_continuation_pending",
        "shellContinuationState": "pending",
        "shellSessionId": "shell-recovery",
        "continuationTaskSeed": {"taskId": "private-seed"},
    })
    ledger.append({
        "event": "runtime_shell_continuation_dispatching",
        "shellContinuationState": "dispatching",
        "shellSessionId": "shell-recovery",
        "continuationTaskSeed": {"taskId": "private-seed"},
    })

    ledger.recover_interrupted_runs()

    def unexpected_reread(_self, **_kwargs):
        raise AssertionError("shell reconciliation reread the runtime ledger after recovery")

    monkeypatch.setattr(AgentRuntimeRunLedger, "read_events", unexpected_reread)
    states = ledger.shell_continuation_states(limit=0)
    assert len(states) == 1
    assert states[0]["shellContinuationState"] == "dispatching"
    states[0]["continuationTaskSeed"]["taskId"] = "caller-mutated"
    assert ledger.shell_continuation_states(limit=0)[0]["continuationTaskSeed"]["taskId"] == "private-seed"
    appended = ledger.append({
        "event": "runtime_shell_continuation_delivered",
        "shellContinuationState": "delivered",
        "shellSessionId": "shell-recovery",
        "continuationTaskSeed": {"taskId": "private-seed"},
    })
    appended["continuationTaskSeed"]["taskId"] = "append-caller-mutated"
    assert ledger.shell_continuation_states(limit=0)[0]["continuationTaskSeed"]["taskId"] == "private-seed"
    assert ledger.shell_continuation_states(limit=0)[0]["shellContinuationState"] == "delivered"


def test_shell_continuation_states_use_latest_indexed_rows_and_ignore_nested_false_hits(tmp_path: Path, monkeypatch) -> None:
    ledger, _lock = make_ledger(tmp_path)
    ledger.append({"event": "noise", "nested": {"shellContinuationState": "pending", "shellSessionId": "fake"}, "text": "escaped \\\"shellSessionId\\\""})
    ledger.append({"event": "runtime_shell_continuation_pending", "shellContinuationState": "pending", "shellSessionId": "shell-a", "continuationTaskSeed": {"taskId": "a-1"}})
    ledger.append({"event": "runtime_shell_continuation_pending", "shellContinuationState": "pending", "shellSessionId": "shell-b", "continuationTaskSeed": {"taskId": "b-1"}})
    ledger.append({"event": "runtime_shell_continuation_delivered", "shellContinuationState": "delivered", "shellSessionId": "shell-a", "continuationTaskSeed": {"taskId": "a-2"}})
    monkeypatch.setattr(AgentRuntimeRunLedger, "read_events", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("full ledger read")))
    # A valid final object in a legacy file can lack the line terminator.
    ledger.log_path.write_bytes(ledger.log_path.read_bytes().rstrip(b"\r\n"))
    states = ledger.shell_continuation_states(limit=0)
    assert [(item["shellSessionId"], item["continuationTaskSeed"]["taskId"]) for item in states] == [
        ("shell-a", "a-2"), ("shell-b", "b-1")]


def test_shell_continuation_interrupted_is_terminal_and_never_reclaimed(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    terminal = {"shellSessionId": "shell-stable-2", "status": "finished", "exitCode": 0}
    assert ledger.stage_shell_continuation(
        shell_session_id="shell-stable-2",
        task_seed={"schema": "vrcforge.agent_task_loop.v2", "taskId": "task-2"},
        terminal_event=terminal,
    )
    assert ledger.claim_shell_continuation("shell-stable-2") is not None
    assert ledger.interrupt_shell_continuation(
        "shell-stable-2",
        reason="process_restart_after_dispatch_claim",
    ) is True
    state = ledger.shell_continuation_states(limit=0)[0]
    assert state["shellContinuationState"] == "interrupted"
    assert state["continuationInterruptedReason"] == "process_restart_after_dispatch_claim"
    assert ledger.claim_shell_continuation("shell-stable-2") is None


def test_shell_claim_respects_durable_stop_before_deferred_cleanup(tmp_path):
    ledger, _ = make_ledger(tmp_path)
    owner = {"sessionId": "s", "clientTurnId": "c", "turnId": "t"}
    assert ledger.stage_shell_continuation(
        shell_session_id="shell", task_seed={"taskId": "task"}, terminal_event={**owner, "runtimeSessionId": "s"},
    )
    ledger.append({**owner, "event": "runtime_turn_cancel_requested", "status": "cancel_requested"})
    ledger.append({**owner, "event": "runtime_turn_timeline_event", "status": "running"})
    restarted, _ = make_ledger(tmp_path)
    assert restarted.claim_shell_continuation("shell") is None
    state = restarted.read_shell_continuation_state("shell")
    assert state["shellContinuationState"] == "interrupted"
    assert state["continuationInterruptedReason"] == "user_stop"


def test_gateway_startup_reconcile_dispatches_pending_shell_once_and_marks_delivered(tmp_path: Path) -> None:
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    shell_session_id = "shell-durable-pending"
    assert gateway.runtime_runs.stage_shell_continuation(
        shell_session_id=shell_session_id,
        task_seed={"schema": "vrcforge.agent_task_loop.v2", "taskId": "task-durable"},
        terminal_event={
            "shellSessionId": shell_session_id,
            "runtimeSessionId": "session-durable",
            "turnId": "turn-durable",
            "clientTurnId": "client-durable",
            "status": "finished",
            "exitCode": 0,
        },
    )
    continuation = {
        "sessionId": "session-durable",
        "turnId": "turn-continuation",
        "clientTurnId": "client-durable:shell:shell-durable-pending",
        "continuationSource": "shell_process_finished",
        "plan": {"reply": "done"},
    }

    with patch.object(
        gateway.continuations, "resume_runtime_task_after_shell",
        return_value=continuation,
    ) as resume, patch.object(gateway.turns, "_runtime_turn_completed") as completed:
        reconciled = gateway.continuations.reconcile_runtime_shell_continuations()
        duplicate = gateway.continuations.reconcile_runtime_shell_continuations()

    assert reconciled["pendingDispatched"] == 1
    assert reconciled["delivered"] == 1
    assert reconciled["interrupted"] == 0
    assert duplicate["pendingDispatched"] == 0
    resume.assert_called_once()
    completed.assert_called_once_with(continuation)
    state = gateway.runtime_runs.shell_continuation_states(limit=0)[0]
    assert state["shellContinuationState"] == "delivered"


def test_gateway_live_shell_terminal_claims_before_callback_and_deduplicates_stable_id(tmp_path: Path) -> None:
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    shell_session_id = "shell-live-stable"
    continuation = {
        "sessionId": "session-live",
        "turnId": "turn-continuation",
        "clientTurnId": "client-live:shell:shell-live-stable",
        "continuationSource": "shell_process_finished",
        "plan": {"reply": "done"},
    }
    observed_states: list[str] = []

    def resume(event: dict[str, Any]) -> dict[str, Any]:
        observed_states.append(
            gateway.runtime_runs.shell_continuation_states(limit=0)[0]["shellContinuationState"]
        )
        assert "stdout" not in event["result"]
        assert event["result"]["stdoutSummary"] == "private-live-output"
        return continuation

    def completed(payload: dict[str, Any]) -> None:
        assert payload is continuation
        observed_states.append(
            gateway.runtime_runs.shell_continuation_states(limit=0)[0]["shellContinuationState"]
        )

    terminal = {
        "shellSessionId": shell_session_id,
        "runtimeSessionId": "session-live",
        "turnId": "turn-live",
        "clientTurnId": "client-live",
        "status": "finished",
        "exitCode": 0,
        "timedOut": False,
        "cancelled": False,
        "terminationFailed": False,
        "result": {"ok": True, "exitCode": 0, "stdout": "private-live-output", "stderr": ""},
        "taskSeed": {"schema": "vrcforge.agent_task_loop.v2", "taskId": "task-live"},
    }
    with patch.object(gateway.continuations, "resume_runtime_task_after_shell", side_effect=resume) as resume_mock, patch.object(
        gateway.turns,
        "_runtime_turn_completed",
        side_effect=completed,
    ) as completed_mock:
        gateway.shell._ports.session_finished(terminal)
        gateway.shell._ports.session_finished(terminal)

    assert observed_states == ["dispatching", "dispatching"]
    resume_mock.assert_called_once()
    completed_mock.assert_called_once_with(continuation)
    assert gateway.runtime_runs.shell_continuation_states(limit=0)[0]["shellContinuationState"] == "delivered"
    public_projection = json.dumps(gateway.runtime_runs.list_runs(limit=50), ensure_ascii=False)
    assert "private-live-output" not in public_projection
    assert "task-live" not in public_projection


def test_gateway_dispatch_failure_and_restart_owned_dispatching_never_replay_shell(tmp_path: Path) -> None:
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    failed_id = "shell-durable-failed"
    abandoned_id = "shell-durable-dispatching"
    expected_actions: dict[str, str] = {}
    for shell_session_id in (failed_id, abandoned_id):
        requested_action_id = f"action_{shell_session_id.replace('-', '_')}"
        expected_actions[shell_session_id] = requested_action_id
        assert gateway.runtime_runs.stage_shell_continuation(
            shell_session_id=shell_session_id,
            task_seed={
                "schema": "vrcforge.agent_task_loop.v2",
                "taskId": shell_session_id,
                "sessionId": "session-interrupted",
                "clientTurnId": f"client-{shell_session_id}",
                "requestedActionId": requested_action_id,
                "requestedKind": "shell",
                "requestedTool": "shell",
            },
            terminal_event={
                "shellSessionId": shell_session_id,
                "status": "finished",
                "exitCode": 0,
            },
        )
    assert gateway.runtime_runs.claim_shell_continuation(abandoned_id) is not None

    with patch.object(
        gateway.continuations, "resume_runtime_task_after_shell",
        side_effect=RuntimeError("planner failed after the dispatch claim"),
    ) as resume, patch.object(gateway.turns, "_runtime_turn_completed") as completed:
        first = gateway.continuations.reconcile_runtime_shell_continuations()
        second = gateway.continuations.reconcile_runtime_shell_continuations()

    assert first["pendingDispatched"] == 1
    assert first["delivered"] == 0
    assert first["interrupted"] == 2
    assert second["pendingDispatched"] == 0
    resume.assert_called_once()
    assert completed.call_count == 2
    interrupted_turns = [call.args[0] for call in completed.call_args_list]
    assert {
        turn["plan"]["nextStep"] for turn in interrupted_turns
    } == {"needs_user_action"}
    assert {
        turn["sessionId"] for turn in interrupted_turns
    } == {"session-interrupted"}
    assert {
        turn["plan"]["taskCompletion"]["actionId"] for turn in interrupted_turns
    } == set(expected_actions.values())
    assert {
        turn["plan"]["taskCompletion"]["kind"] for turn in interrupted_turns
    } == {"shell"}
    assert {
        turn["plan"]["taskCompletion"]["tool"] for turn in interrupted_turns
    } == {"shell"}
    assert len(gateway.runtime_runs.list_runtime_continuations(limit=64)) == 2
    states = {
        item["shellSessionId"]: item["shellContinuationState"]
        for item in gateway.runtime_runs.shell_continuation_states(limit=0)
    }
    assert states[failed_id] == "interrupted"
    assert states[abandoned_id] == "interrupted"


def test_gateway_shutdown_closes_continuation_admission_and_boundedly_drains_owner(tmp_path: Path) -> None:
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    shell_session_id = "shell-shutdown-inflight"
    assert gateway.runtime_runs.stage_shell_continuation(
        shell_session_id=shell_session_id,
        task_seed={"schema": "vrcforge.agent_task_loop.v2", "taskId": "task-shutdown"},
        terminal_event={
            "shellSessionId": shell_session_id,
            "runtimeSessionId": "session-shutdown",
            "status": "finished",
            "exitCode": 0,
        },
    )
    entered = threading.Event()
    release = threading.Event()

    def blocked_resume(_event: dict[str, Any]) -> dict[str, Any]:
        entered.set()
        assert release.wait(2)
        return {
            "sessionId": "session-shutdown",
            "turnId": "turn-shutdown",
            "continuationSource": "shell_process_finished",
            "plan": {"reply": "done"},
        }

    with patch.object(
        gateway.continuations, "resume_runtime_task_after_shell",
        side_effect=blocked_resume,
    ), patch.object(gateway.turns, "_runtime_turn_completed"):
        worker = threading.Thread(target=gateway.continuations.reconcile_runtime_shell_continuations)
        worker.start()
        assert entered.wait(1)
        shutdown = gateway.continuations.shutdown_runtime_continuations(0.01)
        assert shutdown["ok"] is False
        assert shutdown["timedOutShellSessionIds"] == [shell_session_id]
        with pytest.raises(RuntimeError, match="work is active"):
            gateway.continuations.start_runtime_continuations()
        release.set()
        worker.join(2)

    assert gateway.runtime_runs.shell_continuation_states(limit=0)[0]["shellContinuationState"] == "delivered"
    gateway.continuations.start_runtime_continuations()


def test_shutdown_during_continuation_planning_blocks_the_next_tool_and_interrupts(tmp_path: Path) -> None:
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    shell_session_id = "shell-shutdown-before-next-tool"
    shell_arguments = {"command": "python worker.py", "background": True}
    task_loop = AgentTaskLoop(
        "run the worker, then inspect health",
        session_id="session-shutdown-before-tool",
        client_turn_id="client-shutdown-before-tool",
        agent_name="desktop-agent",
    )
    task_loop.require_action(kind="shell", tool="shell", arguments=shell_arguments)
    assert gateway.runtime_runs.stage_shell_continuation(
        shell_session_id=shell_session_id,
        task_seed=task_loop.approval_seed(
            tool_calls_used=1,
            exposure_layer="planning",
            requested_kind="shell",
            requested_tool="shell",
            requested_arguments=shell_arguments,
            continue_after_approval=True,
        ),
        terminal_event={
            "shellSessionId": shell_session_id,
            "runtimeSessionId": "session-shutdown-before-tool",
            "clientTurnId": "client-shutdown-before-tool",
            "status": "finished",
            "exitCode": 0,
            "result": {"ok": True, "exitCode": 0, "stdoutSummary": "worker finished"},
        },
    )
    planner_entered = threading.Event()
    release_planner = threading.Event()
    tool_calls: list[str] = []
    reconcile_results: list[dict[str, Any]] = []

    def blocked_plan(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        planner_entered.set()
        assert release_planner.wait(2)
        return {
            "planner": "llm",
            "summary": "Inspect runtime health after the worker.",
            "skillNeeded": True,
            "skillTool": "vrcforge_health",
            "skillParams": {},
            "continueLoop": False,
            "nextStep": "call_skill",
        }

    planner = RuntimePlannerService(
        catalog=SimpleNamespace(
            read=lambda _layer, *, project_context_active=True: PlannerCatalogSnapshot()
        ),
        desktop=SimpleNamespace(summarize_action_result=lambda _value: ""),
        turn=SimpleNamespace(
            bind=lambda *_args, **_kwargs: nullcontext(
                PlannerTurnMetadata(verified_context_limit=None, planner_label="test")
            )
        ),
    )
    gateway.bind_runtime_planner(planner)

    def execute_skill(_owner: Any, tool: str, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        tool_calls.append(tool)
        return {"ok": True, "status": "executed"}

    with patch.object(
        planner,
        "plan_agent_turn",
        side_effect=blocked_plan,
    ), patch.object(
        type(gateway.runtime_skills),
        "execute",
        autospec=True,
        side_effect=execute_skill,
    ):
        worker = threading.Thread(
            target=lambda: reconcile_results.append(
                gateway.continuations.reconcile_runtime_shell_continuations()
            )
        )
        worker.start()
        assert planner_entered.wait(1)
        shutdown = gateway.continuations.shutdown_runtime_continuations(0.01)
        assert shutdown["ok"] is False
        assert shutdown["timedOutShellSessionIds"] == [shell_session_id]
        release_planner.set()
        worker.join(2)

    assert not worker.is_alive()
    assert tool_calls == []
    assert reconcile_results[0]["delivered"] == 0
    assert reconcile_results[0]["interrupted"] == 1
    state = gateway.runtime_runs.shell_continuation_states(limit=0)[0]
    assert state["shellContinuationState"] == "interrupted"
    continuations = gateway.runtime_runs.list_runtime_continuations(limit=64)
    assert len(continuations) == 1
    assert continuations[0]["plan"]["nextStep"] == "needs_user_action"


def test_run_builder_and_terminal_status_contract_are_preserved(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    record = ledger.build_run_from_turn(
        event="runtime_turn_completed",
        status="blocked",
        agent_name="desktop-agent",
        session_id="session",
        turn_id="turn",
        client_turn_id="client",
        message="  do   work ",
        attachments=[{"kind": "image"}],
        params={
            "goalDeliveryId": "goal",
            "provider": "provider",
            "providerLabel": "Provider",
            "model": "model",
            "projectRoot": "Project",
            "_computerUseRequested": True,
            "_computerUseVisualTheme": "dark",
            "_computerUseVisualAccent": "GREEN",
        },
        top_plan={"summary": "  waiting   approval ", "planner": "planner", "nextStep": "approval_required"},
        steps=[{"tool": "read"}],
        shell_payload=None,
        skill_payload={"status": "pending_approval", "approvalId": "approval-1"},
        write_payload={"status": "pending", "approval": {"id": "approval-2"}},
        approval_id="approval-0",
        continuation_event={
            "schema": "vrcforge.runtime_turn_event.v1",
            "sessionId": "session",
            "turnId": "turn",
        },
        context_usage={"totalTokens": 10},
        context_compaction={"applied": True},
    )

    assert record["messageSummary"] == "do work"
    assert record["planSummary"] == "waiting approval"
    assert record["computerUseVisualAccent"] == "green"
    assert record["approvalIds"] == ["approval-0", "approval-1", "approval-2"]
    assert record["contextUsage"] == {"totalTokens": 10}
    assert record["contextCompaction"] == {"applied": True}
    assert record["continuationEvent"]["turnId"] == "turn"


def test_foreground_completion_replay_is_idempotent_by_session_and_client_turn(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    completion = {
        "schema": "vrcforge.runtime_turn_event.v1",
        "continuationSource": "foreground_completed",
        "sessionId": "session-replay",
        "turnId": "turn-replay",
        "clientTurnId": "client-replay",
        "plan": {"reply": "complete answer", "summary": "done"},
    }
    for _ in range(2):
        ledger.append({
            "event": "runtime_turn_completed",
            "status": "completed",
            "sessionId": "session-replay",
            "turnId": "turn-replay",
            "clientTurnId": "client-replay",
            "continuationEvent": completion,
        })
    replay = ledger.list_runtime_continuations(limit=10)
    assert replay == [{**completion, "completedAt": "2026-08-09T00:00:00+00:00"}]

    assert ledger.turn_run_status(
        top_plan={"nextStep": "context_compaction_required"},
        shell_payload=None,
        skill_payload=None,
        write_payload=None,
        approval_id="",
    ) == "blocked"
    assert ledger.turn_run_status(
        top_plan={"nextStep": "planner_failed"},
        shell_payload=None,
        skill_payload={"ok": True, "status": "executed"},
        write_payload=None,
        approval_id="",
    ) == "failed"
    assert ledger.turn_run_status(
        top_plan={"nextStep": "done"},
        shell_payload=None,
        skill_payload={"ok": False, "status": "failed"},
        write_payload=None,
        approval_id="",
    ) == "failed"
    assert ledger.turn_run_status(
        top_plan={"nextStep": "done"},
        shell_payload=None,
        skill_payload={
            "ok": True,
            "status": "needs_user_action",
            "outcome": {
                "status": "needs_user_action",
                "verification": {"state": "needs_user_action"},
            },
        },
        write_payload=None,
        approval_id="",
    ) == "blocked"
    # A current ask-user boundary must remain resumable even when an earlier
    # write/diagnostic in this same turn failed (native-turn-007 shape).
    assert ledger.turn_run_status(
        top_plan={
            "nextStep": "needs_user_action",
            "completionGate": {"status": "needs_user_action", "reason": "question_pending"},
        },
        shell_payload=None,
        skill_payload={
            "tool": "vrcforge_ask_user",
            "ok": True,
            "status": "needs_user_action",
            "result": {"question": {"questionId": "question_20261012_215703_405097_478433"}},
        },
        write_payload={
            "tool": "vrcforge_import_outfit_package",
            "ok": False,
            "status": "failed",
        },
        approval_id="",
    ) == "blocked"
    assert ledger.turn_run_status(
        top_plan={"nextStep": "done"},
        shell_payload=None,
        skill_payload=None,
        write_payload=None,
        approval_id="",
    ) == "completed"


@pytest.mark.parametrize("reason,shell_status,expected", [
    ("action_not_terminal", "running", "parked"),
    ("", "running", "parked"),  # Older shell receipts omitted the reason.
    ("sub_agent_pending", "none", "parked"),
    ("tool_poll_timeout", "running", "blocked"),
    ("action_not_terminal", "none", "blocked"),
])
def test_waiting_receipt_status_in_live_history_and_notifications(tmp_path, reason, shell_status, expected):
    ledger, _lock = make_ledger(tmp_path)
    plan = {"nextStep": "waiting_for_tool", "reason": reason}
    shell = {"status": shell_status} if shell_status != "none" else None
    assert ledger.turn_run_status(top_plan=plan, shell_payload=shell,
                                  skill_payload=None, write_payload=None, approval_id="") == expected
    # RC4 stored automatic tool waits as blocked. A resumed desktop reads these rows.
    ledger.append({"event": "runtime_turn_completed", "status": "blocked", "sessionId": "s", "turnId": "t",
                   "clientTurnId": "c", "shellStatus": shell_status, **plan})
    for compact in (True, False):
        assert ledger.list_runs(session_id="s", notification_only=compact)["runs"][0]["status"] == expected


def test_shell_terminal_event_after_append_recovers_once_after_gateway_rebuild(tmp_path: Path) -> None:
    """A terminal event must retain a recoverable continuation across an interruption."""

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    shell_session_id = "shell-stage-interrupted-before-pending"
    terminal = {
        "shellSessionId": shell_session_id,
        "runtimeSessionId": "session-stage-interrupted",
        "turnId": "turn-stage-interrupted",
        "clientTurnId": "client-stage-interrupted",
        "status": "finished",
        "exitCode": 7,
        "timedOut": False,
        "cancelled": False,
        "terminationFailed": False,
        "result": {"ok": False, "exitCode": 7, "stdout": "bounded-output", "stderr": ""},
        "taskSeed": {
            "schema": "vrcforge.agent_task_loop.v2",
            "taskId": "task-stage-interrupted",
            "sessionId": "session-stage-interrupted",
            "clientTurnId": "client-stage-interrupted",
            "requestedKind": "shell",
            "requestedTool": "shell",
        },
    }

    ledger_type = type(gateway.runtime_runs)
    append = ledger_type.append

    def append_then_interrupt(ledger: AgentRuntimeRunLedger, record: dict[str, Any]) -> None:
        append(ledger, record)
        if record.get("event") == "runtime_shell_process_finished":
            raise BaseException("simulated process interruption after terminal append")

    with patch.object(ledger_type, "append", new=append_then_interrupt):
        with pytest.raises(BaseException, match="after terminal append"):
            gateway.shell._ports.session_finished(terminal)

    process_events = [
        event
        for event in gateway.runtime_runs.read_events(limit=0)
        if event.get("event") == "runtime_shell_process_finished"
        and event.get("shellSessionId") == shell_session_id
    ]
    assert len(process_events) == 1

    restarted = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    continuation = {
        "sessionId": "session-stage-interrupted",
        "turnId": "turn-stage-interrupted:shell",
        "clientTurnId": f"client-stage-interrupted:shell:{shell_session_id}",
        "continuationSource": "shell_process_finished",
        "plan": {"reply": "resumed once"},
    }
    with patch.object(
        restarted.continuations, "resume_runtime_task_after_shell",
        return_value=continuation,
    ) as resume, patch.object(restarted.turns, "_runtime_turn_completed") as completed, patch.object(
        type(restarted.shell), "execute", autospec=True
    ) as shell_execute:
        reconciled = restarted.continuations.reconcile_runtime_shell_continuations()
        duplicate = restarted.continuations.reconcile_runtime_shell_continuations()

    assert reconciled["pendingDispatched"] == 1
    assert reconciled["delivered"] == 1
    assert duplicate["pendingDispatched"] == 0
    assert duplicate["delivered"] == 0
    resume.assert_called_once()
    completed.assert_called_once_with(continuation)
    shell_execute.assert_not_called()
    resumed_event = resume.call_args.args[0]
    assert resumed_event["shellSessionId"] == shell_session_id
    assert resumed_event["exitCode"] == 7
    assert resumed_event["result"]["stdoutSummary"] == "bounded-output"
    assert resumed_event["taskSeed"]["taskId"] == "task-stage-interrupted"
    public_projection = json.dumps(
        restarted.runtime_runs.list_runs(session_id="session-stage-interrupted", limit=20),
        ensure_ascii=False,
    )
    assert "task-stage-interrupted" not in public_projection
    assert "bounded-output" not in public_projection
    assert sum(
        event.get("event") == "runtime_shell_process_finished"
        and event.get("shellSessionId") == shell_session_id
        for event in restarted.runtime_runs.read_events(limit=0)
    ) == 1


def test_latest_terminal_continuation_is_exact_to_latest_session_client_turn(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    old_identity = {"sessionId": "s-current", "clientTurnId": "cid-reused", "turnId": "old-turn"}
    old_continuation = {
        "schema": "vrcforge.runtime_turn_event.v1",
        "continuationSource": "foreground_completed",
        **old_identity,
        "plan": {"reply": "old reply", "taskCompletion": {"status": "completed"}},
    }
    ledger.append({**old_identity, "event": "runtime_turn_started", "status": "running"})
    ledger.append({**old_identity, "event": "runtime_turn_completed", "status": "completed",
                   "continuationEvent": old_continuation})
    new_identity = {**old_identity, "turnId": "new-turn"}
    ledger.append({**new_identity, "event": "runtime_turn_started", "status": "running"})

    # A newer invocation with the same CID must not resurrect its older reply.
    assert ledger.read_terminal_continuation(session_id="s-current", client_turn_id="cid-reused") is None

    new_continuation = {
        "schema": "vrcforge.runtime_turn_event.v1",
        "continuationSource": "foreground_completed",
        **new_identity,
        "plan": {"reply": "blocked at a user question", "taskCompletion": {"status": "blocked"}},
    }
    ledger.append({**new_identity, "event": "runtime_turn_completed", "status": "blocked",
                   "continuationEvent": new_continuation})
    recovered = ledger.read_terminal_continuation(session_id="s-current", client_turn_id="cid-reused")
    assert recovered["turnId"] == "new-turn"
    assert recovered["plan"]["reply"] == "blocked at a user question"
    assert recovered["plan"]["taskCompletion"]["status"] == "blocked"
    assert ledger.read_terminal_continuation(session_id="other-session", client_turn_id="cid-reused") is None


def test_latest_terminal_without_persisted_continuation_stays_missing(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    identity = {"sessionId": "s-old", "clientTurnId": "cid-old", "turnId": "turn-old"}
    ledger.append({**identity, "event": "runtime_turn_started", "status": "running"})
    # Historical blocked rows may have summary/timeline data but no exact public
    # continuation. Do not synthesize a response from those partial records.
    ledger.append({**identity, "event": "runtime_turn_completed", "status": "blocked",
                   "planSummary": "not an exact reply", "timeline": [{"kind": "assistant", "payload": {"summary": "partial"}}]})
    assert ledger.read_terminal_continuation(session_id="s-old", client_turn_id="cid-old") is None


def test_latest_terminal_continuation_recovers_completed_invocation(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    identity = {"sessionId": "s-complete", "clientTurnId": "cid-complete", "turnId": "turn-complete"}
    continuation = {
        "schema": "vrcforge.runtime_turn_event.v1",
        "continuationSource": "foreground_completed",
        **identity,
        "plan": {"reply": "Completed invocation reply", "taskCompletion": {"status": "completed"}},
    }
    ledger.append({**identity, "event": "runtime_turn_started", "status": "running"})
    ledger.append({**identity, "event": "runtime_turn_completed", "status": "completed",
                   "continuationEvent": continuation})
    recovered = ledger.read_terminal_continuation(session_id="s-complete", client_turn_id="cid-complete")
    assert recovered["turnId"] == "turn-complete"
    assert recovered["plan"]["reply"] == "Completed invocation reply"
    assert recovered["plan"]["taskCompletion"]["status"] == "completed"


def test_latest_terminal_continuation_accepts_authoritative_early_failure_without_start(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    identity = {"sessionId": "s-early", "clientTurnId": "cid-early", "turnId": "turn-early"}
    continuation = {
        "schema": "vrcforge.runtime_turn_event.v1",
        "continuationSource": "foreground_completed",
        **identity,
        "plan": {"reply": "Persisted failure response"},
    }
    # The gateway can persist an early failure terminal before a start event.
    ledger.append({**identity, "event": "runtime_turn_completed", "status": "failed",
                   "continuationEvent": continuation})
    recovered = ledger.read_terminal_continuation(session_id="s-early", client_turn_id="cid-early")
    assert recovered["turnId"] == "turn-early"
    assert recovered["plan"]["reply"] == "Persisted failure response"


def test_later_early_failure_supersedes_old_terminal_for_reused_client_id(tmp_path: Path) -> None:
    ledger, _lock = make_ledger(tmp_path)
    old_identity = {"sessionId": "s-reused", "clientTurnId": "cid-reused", "turnId": "turn-old"}
    old_continuation = {
        "schema": "vrcforge.runtime_turn_event.v1",
        "continuationSource": "foreground_completed",
        **old_identity,
        "plan": {"reply": "old terminal"},
    }
    ledger.append({**old_identity, "event": "runtime_turn_started", "status": "running"})
    ledger.append({**old_identity, "event": "runtime_turn_completed", "status": "completed",
                   "continuationEvent": old_continuation})
    new_identity = {**old_identity, "turnId": "turn-new-early-failure"}
    new_continuation = {
        "schema": "vrcforge.runtime_turn_event.v1",
        "continuationSource": "foreground_completed",
        **new_identity,
        "plan": {"reply": "new early failure"},
    }
    ledger.append({**new_identity, "event": "runtime_turn_completed", "status": "failed",
                   "continuationEvent": new_continuation})
    recovered = ledger.read_terminal_continuation(session_id="s-reused", client_turn_id="cid-reused")
    assert recovered["turnId"] == "turn-new-early-failure"
    assert recovered["plan"]["reply"] == "new early failure"
