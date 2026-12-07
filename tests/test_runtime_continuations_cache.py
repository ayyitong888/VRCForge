"""Verify indexed continuation deduplication and cold sidecar caching."""
from __future__ import annotations

import json
import threading
from pathlib import Path

from agent_runtime_run_ledger import AgentRuntimeRunLedger, AgentRuntimeRunLedgerPorts


def _make_ledger(log_path: Path) -> AgentRuntimeRunLedger:
    lock = threading.RLock()
    return AgentRuntimeRunLedger(
        AgentRuntimeRunLedgerPorts(
            log_path=lambda: log_path,
            shared_state_lock=lock,
            now=lambda: "2026-12-07T00:00:00+00:00",
            normalize_path=lambda value: value,
            normalize_visual_accent=lambda value: str(value or ""),
            summarize_text=lambda text, limit: text[:limit],
            redact=lambda value: value,
            ensure_append_boundary=lambda _path: None,
            flush_and_fsync=lambda handle: handle.flush(),
            error_factory=lambda detail, status: RuntimeError(f"{status}: {detail}"),
        )
    )


def _write_rows(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def test_continuations_cold_sidecar_cache_matches_uncached_and_invalidates_on_append(tmp_path: Path):
    log_path = tmp_path / "runtime-runs.jsonl"
    rows = []
    for idx in range(75):
        session_id = f"chat-{idx % 10}"
        turn_id = f"turn-{idx}"
        client_turn_id = f"client-{idx}"
        rows.append({
            "schema": "vrcforge.runtime_run.v1",
            "event": "runtime_turn_started",
            "sessionId": session_id,
            "turnId": turn_id,
            "clientTurnId": client_turn_id,
            "createdAt": f"2026-12-07T00:{idx // 60:02d}:{idx % 60:02d}+00:00",
        })
        rows.append({
            "schema": "vrcforge.runtime_run.v1",
            "event": "runtime_turn_completed",
            "status": "completed",
            "createdAt": f"2026-12-07T00:{idx // 60:02d}:{idx % 60:02d}+00:00",
            "sessionId": session_id,
            "turnId": turn_id,
            "clientTurnId": client_turn_id,
            "completedAt": f"2026-12-07T00:{idx // 60:02d}:{idx % 60:02d}+00:00",
            "continuationEvent": {
                "schema": "vrcforge.runtime_turn_event.v1",
                "sessionId": session_id,
                "turnId": turn_id,
                "clientTurnId": client_turn_id,
                "status": "completed",
                "completedAt": f"2026-12-07T00:{idx // 60:02d}:{idx % 60:02d}+00:00",
                "plan": {"nextStep": "done", "reply": f"done {idx}"},
            },
        })
        if idx == 74:
            rows.append({
                "schema": "vrcforge.runtime_run.v1",
                "event": "runtime_turn_journey_receipt_issued",
                "sessionId": session_id,
                "turnId": turn_id,
                "clientTurnId": client_turn_id,
                "continuationEvent": {
                    "schema": "vrcforge.runtime_turn_event.v1",
                    "sessionId": session_id,
                    "turnId": turn_id,
                    "clientTurnId": client_turn_id,
                    "status": "completed",
                    "plan": {"nextStep": "done", "reply": "receipt"},
                },
            })
    _write_rows(log_path, rows)

    ledger1 = _make_ledger(log_path)
    first = ledger1.list_runtime_continuations(limit=64)
    assert len(first) == 64
    assert first[-1]["clientTurnId"] == "client-74"
    # Receipt row must preserve completedAt from the prior terminal row.
    assert first[-1]["completedAt"] == "2026-12-07T00:01:14+00:00"
    assert ledger1._continuations_cache_path().is_file()

    # Mutating returned dicts must not corrupt memory cache.
    first[0]["status"] = "corrupted"
    second = ledger1.list_runtime_continuations(limit=64)
    assert second[0]["status"] == "completed"

    # Fresh ledger instance (cold start) hits disk sidecar without reading JSONL rows.
    ledger2 = _make_ledger(log_path)
    cold = ledger2.list_runtime_continuations(limit=64)
    assert cold == second

    # Appending a new row invalidates both memory and disk caches immediately.
    ledger2.append({
        "event": "runtime_turn_completed",
        "sessionId": "chat-new",
        "turnId": "turn-75",
        "clientTurnId": "client-75",
        "status": "completed",
        "continuationEvent": {
            "schema": "vrcforge.runtime_turn_event.v1",
            "sessionId": "chat-new",
            "turnId": "turn-75",
            "clientTurnId": "client-75",
            "status": "completed",
            "plan": {"nextStep": "done", "reply": "fresh"},
        },
    })
    after_append = ledger2.list_runtime_continuations(limit=64)
    assert len(after_append) == 64
    assert after_append[-1]["clientTurnId"] == "client-75"

    # Truncating/replacing the ledger invalidates the disk sidecar cleanly.
    _write_rows(log_path, rows[:2])
    ledger3 = _make_ledger(log_path)
    after_truncate = ledger3.list_runtime_continuations(limit=64)
    assert len(after_truncate) == 1
    assert after_truncate[0]["clientTurnId"] == "client-0"
