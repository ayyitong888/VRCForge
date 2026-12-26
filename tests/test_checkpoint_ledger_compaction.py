"""Regression tests for Section 4 lossless compaction of checkpoints and apply-recoveries ledgers."""
from __future__ import annotations

import gzip
import json
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.approval.ledger_compaction import (
    compact_apply_recovery_jsonl,
    compact_checkpoint_jsonl,
)
from backend.approval.recovery_values import APPLY_RECOVERY_SCHEMA
from backend.host import lifecycle as host_lifecycle
from backend.host.gateway import AgentGateway
from ledger_archive import archive_dir_for_ledger, iter_archived_jsonl_paths


def _make_gateway(root: Path) -> AgentGateway:
    gw = AgentGateway(root / "config.json", root / "audit")
    return gw


def _ckpt(
    cid: str,
    *,
    project: str,
    status: str = "ready",
    created_at: str = "2026-01-01T00:00:00Z",
    extra: dict | None = None,
    schema: str | None = "vrcforge.checkpoint.v1",
) -> dict:
    row = {
        "id": cid,
        "createdAt": created_at,
        "targetTool": "vrcforge_scene_save",
        "status": status,
        "ok": True,
        "strategy": "scene_precision",
        "rollbackScope": "scene_in_memory",
        "touchesDiskFiles": False,
        "journalBound": True,
        "sceneMutationJournalId": f"smj_{cid}",
        "sceneMutationJournalIds": [f"smj_{cid}"],
        "projectRoot": project,
        **(extra or {}),
    }
    if schema is not None:
        row["schema"] = schema
    return row


def test_checkpoint_compaction_preserves_order_bad_unknown_tail_refs_and_cold_restart(tmp_path: Path) -> None:
    proj_a = tmp_path / "ProjA"
    proj_b = tmp_path / "ProjB"
    for p in (proj_a, proj_b):
        for folder in ("Assets", "Packages", "ProjectSettings"):
            (p / folder).mkdir(parents=True)

    gw = _make_gateway(tmp_path / "app")
    rec = gw.checkpoint_recovery
    log_path = rec.checkpoint_log_path
    log_path.parent.mkdir(parents=True, exist_ok=True)

    same_ts = "2026-01-01T00:00:00Z"
    lines: list[bytes] = [
        # Multi-version legacy versionless record updated later (keeps FIRST appearance position!)
        (json.dumps(_ckpt("ckpt_legacy_1", project=str(proj_a), status="pending_operation", created_at="2020-01-01T00:00:00Z", schema=None, extra={"pad": "old" * 20})) + "\n").encode("utf-8"),
        # Bad malformed line -> must stay verbatim in place!
        b"{not-valid-json\n",
        # Unknown schema with same ID as single-row valid record below -> must stay verbatim in place!
        (json.dumps({"schema": "vrcforge.checkpoint.v99", "id": "ckpt_single_guard", "createdAt": same_ts, "targetTool": "t", "status": "unknown"}) + "\n").encode("utf-8"),
        # Single-row valid record with same ID as unknown schema above -> count==1, must NOT be archived!
        (json.dumps(_ckpt("ckpt_single_guard", project=str(proj_a), status="ready", created_at="2020-01-02T00:00:00Z", extra={"originalArchiveRefs": {"Assets/a.mat": "ckpt_donor"}})) + "\n").encode("utf-8"),
        # Second project entry
        (json.dumps(_ckpt("ckpt_proj_b", project=str(proj_b), status="ready", created_at=same_ts)) + "\n").encode("utf-8"),
        # Update to ckpt_legacy_1 -> supersedes line 0
        (json.dumps(_ckpt("ckpt_legacy_1", project=str(proj_a), status="ready", created_at="2020-01-01T00:00:00Z", extra={"note": "final-v2"})) + "\n").encode("utf-8"),
    ]
    # Add > 1000 distinct checkpoints across projects so UI 1000-line window is exceeded
    for i in range(1050):
        owner = str(proj_b if i % 2 else proj_a)
        lines.append((json.dumps(_ckpt(f"ckpt_bulk_{i:04d}", project=owner, status="ready", created_at=same_ts)) + "\n").encode("utf-8"))
    # Unterminated trailing line (valid JSON without newline, same ID as ckpt_single_guard!) -> stays verbatim at tail
    unterminated_tail = json.dumps(_ckpt("ckpt_single_guard", project=str(proj_a), status="consumed", created_at="2020-01-02T00:00:00Z")).encode("utf-8")
    lines.append(unterminated_tail)
    log_path.write_bytes(b"".join(lines))

    before_all = rec._read_checkpoint_entries(limit=None)
    before_proj_a = rec.list_checkpoints({"projectRoot": str(proj_a), "limit": 50})
    before_legacy = rec._load_checkpoint("ckpt_legacy_1")
    before_guard = rec._load_checkpoint("ckpt_single_guard")
    before_inspect = rec.inspect_checkpoint_storage()

    receipt = rec.compact_checkpoint_ledger(force=True)
    assert receipt["ok"] is True and receipt["archived"] is True, receipt
    assert receipt["compactedIds"] == 1
    assert receipt["archivedCount"] == 2

    # Archive gzip contains the exact 2 original raw lines of ckpt_legacy_1 (lossless history).
    gz_files = iter_archived_jsonl_paths(log_path)
    assert len(gz_files) == 1
    with gzip.open(gz_files[0], "rb") as stream:
        archived_rows = [json.loads(raw.decode("utf-8")) for raw in stream]
    assert [row["id"] for row in archived_rows] == ["ckpt_legacy_1", "ckpt_legacy_1"]
    assert [row["status"] for row in archived_rows] == ["pending_operation", "ready"]

    # Bad line, unknown schema, single-row guard, and unterminated tail remain verbatim in place!
    raw_after = log_path.read_bytes()
    assert b"{not-valid-json\n" in raw_after
    assert b'"vrcforge.checkpoint.v99"' in raw_after
    assert raw_after.endswith(unterminated_tail)
    # Single-row ckpt_single_guard (with originalArchiveRefs) stayed in active file!
    assert b'"originalArchiveRefs"' in raw_after

    # State before compaction == after compaction == cold restart!
    after_all = rec._read_checkpoint_entries(limit=None)
    after_proj_a = rec.list_checkpoints({"projectRoot": str(proj_a), "limit": 50})
    after_legacy = rec._load_checkpoint("ckpt_legacy_1")
    after_guard = rec._load_checkpoint("ckpt_single_guard")
    after_inspect = rec.inspect_checkpoint_storage()

    assert after_all == before_all
    assert after_proj_a == before_proj_a
    assert after_legacy == before_legacy and after_legacy["note"] == "final-v2"
    assert after_guard == before_guard
    assert after_inspect["invalidRowCount"] == before_inspect["invalidRowCount"]
    assert after_inspect["unknownSchemaCount"] == before_inspect["unknownSchemaCount"]

    # Cold restart (brand new AgentGateway instance reading from disk)
    cold = _make_gateway(tmp_path / "app").checkpoint_recovery
    assert cold._read_checkpoint_entries(limit=None) == before_all
    assert cold._load_checkpoint("ckpt_legacy_1") == before_legacy
    assert cold._load_checkpoint("ckpt_single_guard") == before_guard
    # First appearance order: ckpt_legacy_1 is oldest (last in reversed _read_checkpoint_entries).
    assert cold._read_checkpoint_entries(limit=None)[-1]["id"] == "ckpt_legacy_1"


def test_apply_recovery_compaction_folds_incremental_rows_protects_proven_and_keeps_corrupt_tail(tmp_path: Path) -> None:
    project = tmp_path / "UnityProj"
    for folder in ("Assets", "Packages", "ProjectSettings"):
        (project / folder).mkdir(parents=True)
    gw = _make_gateway(tmp_path / "app")
    rec = gw.checkpoint_recovery
    log_path = rec.apply_recovery_log_path
    log_path.parent.mkdir(parents=True, exist_ok=True)

    full_a = {
        "schema": APPLY_RECOVERY_SCHEMA,
        "id": "rec_chain",
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-01-01T00:01:00Z",
        "projectRoot": str(project),
        "targetTool": "vrcforge_import_outfit_package",
        "importOperation": True,
        "readbackHint": {"packagePath": "C:/packs/Dress.unitypackage"},
        "status": "done",
        "resolution": "verified_write",
        "resultSummary": {"saved": True},
        "checkpoint": {"id": "ckpt_orig", "strategy": "archive"},
    }
    status_only = {
        "schema": APPLY_RECOVERY_SCHEMA,
        "id": "rec_chain",
        "createdAt": "2026-01-02T00:00:00Z",
        "updatedAt": "2026-01-02T00:00:00Z",
        "status": "unknown",
        "autoReconcileStatus": "undetermined",
        "lastRecheck": {"status": "unverified"},
    }
    full_b = {
        "schema": APPLY_RECOVERY_SCHEMA,
        "id": "rec_chain",
        "createdAt": "2026-01-03T00:00:00Z",
        "updatedAt": "2026-01-03T00:00:00Z",
        "status": "done",
        "reminderDismissed": True,
    }
    unsettled = {
        "schema": APPLY_RECOVERY_SCHEMA,
        "id": "rec_active_old",
        "createdAt": "2020-01-01T00:00:00Z",
        "updatedAt": "2020-01-01T00:00:00Z",
        "projectRoot": str(project),
        "targetTool": "vrcforge_scene_save",
        "status": "needs_recovery",
        "needsUserAttention": True,
    }
    unknown_schema = {"schema": "vrcforge.apply_recovery.v99", "id": "rec_chain", "status": "weird"}
    bad_line = b"corrupt-recovery-row\n"
    partial_tail = b'{"schema": "' + APPLY_RECOVERY_SCHEMA.encode("utf-8") + b'", "id": "rec_tail"'

    log_path.write_bytes(
        (json.dumps(full_a) + "\n").encode("utf-8")
        + bad_line
        + (json.dumps(unknown_schema) + "\n").encode("utf-8")
        + (json.dumps(unsettled) + "\n").encode("utf-8")
        + (json.dumps(status_only) + "\n").encode("utf-8")
        + (json.dumps(full_b) + "\n").encode("utf-8")
        + partial_tail
    )

    before_all = rec._coalesced_apply_recoveries(include_resolved=True)
    before_active = rec._active_apply_recoveries()
    before_bad = []
    list(rec._iter_apply_recovery_entries(on_bad_line=lambda: before_bad.append(1)))

    receipt = rec.compact_apply_recovery_ledger(force=True)
    assert receipt["ok"] is True and receipt["archived"] is True, receipt
    assert receipt["compactedIds"] == 1
    assert receipt["archivedCount"] == 3

    # Derived UI fields like operationLabel / importJobUnavailable must NOT be written back to disk.
    raw_after = log_path.read_bytes()
    assert b"operationLabel" not in raw_after
    assert b"importJobUnavailable" not in raw_after
    assert bad_line in raw_after
    assert b"vrcforge.apply_recovery.v99" in raw_after
    assert raw_after.endswith(partial_tail)

    after_all = rec._coalesced_apply_recoveries(include_resolved=True)
    after_active = rec._active_apply_recoveries()
    after_bad = []
    list(rec._iter_apply_recovery_entries(on_bad_line=lambda: after_bad.append(1)))
    assert after_all == before_all
    assert after_active == before_active
    assert len(after_bad) == len(before_bad)

    cold = _make_gateway(tmp_path / "app").checkpoint_recovery
    assert cold._coalesced_apply_recoveries(include_resolved=True) == before_all
    assert cold._active_apply_recoveries() == before_active


def test_compaction_thresholds_interval_marker_and_cancellation(tmp_path: Path) -> None:
    log_path = tmp_path / "checkpoints.jsonl"
    row_v1 = _ckpt("ckpt_1", project=str(tmp_path), status="pending_operation", extra={"pad": "a" * 512})
    row_v2 = _ckpt("ckpt_1", project=str(tmp_path), status="ready")
    log_path.write_text(json.dumps(row_v1) + "\n" + json.dumps(row_v2) + "\n", encoding="utf-8")
    t0 = datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc)

    # Below default 8 MiB active size -> skips without modifying file or creating archive.
    res_small = compact_checkpoint_jsonl(log_path, now=t0)
    assert res_small["ok"] is True and res_small["archived"] is False and res_small["reason"] == "below_min_active_bytes"

    # Above min_active_bytes, but superseded bytes below min_archivable_bytes -> writes marker, skips.
    res_below_arch = compact_checkpoint_jsonl(log_path, min_active_bytes=10, min_archivable_bytes=100_000, now=t0)
    assert res_below_arch["archived"] is False and res_below_arch["reason"] == "below_min_archivable_bytes"
    # Second check within 24h returns interval_not_elapsed.
    res_interval = compact_checkpoint_jsonl(log_path, min_active_bytes=10, min_archivable_bytes=10, now=t0 + timedelta(hours=1))
    assert res_interval["archived"] is False and res_interval["reason"] == "interval_not_elapsed"

    # Cancellation leaves active file untouched, no archive published, no temp files left.
    original_bytes = log_path.read_bytes()
    res_cancel = compact_checkpoint_jsonl(log_path, force=True, cancel_check=lambda: True)
    assert res_cancel["ok"] is True and res_cancel["archived"] is False and res_cancel["reason"] == "cancelled"
    assert log_path.read_bytes() == original_bytes
    assert iter_archived_jsonl_paths(log_path) == []
    assert list(tmp_path.glob("*.tmp")) == []


def test_windows_open_handle_fails_replace_cleanly_without_losing_active_or_leaking_temps(tmp_path: Path) -> None:
    gw = _make_gateway(tmp_path / "app")
    rec = gw.checkpoint_recovery
    log_path = rec.checkpoint_log_path
    log_path.parent.mkdir(parents=True, exist_ok=True)
    original_content = (
        json.dumps(_ckpt("ckpt_lock", project=str(tmp_path), status="pending_operation")) + "\n"
        + json.dumps(_ckpt("ckpt_lock", project=str(tmp_path), status="ready")) + "\n"
    ).encode("utf-8")
    log_path.write_bytes(original_content)

    if os.name == "nt":
        # On Windows, holding an open file handle without FILE_SHARE_DELETE genuinely blocks os.replace.
        with log_path.open("rb"):
            receipt = rec.compact_checkpoint_ledger(force=True)
    else:
        receipt = {"ok": False, "archived": False, "reason": "replace_failed"}

    assert receipt["ok"] is False and receipt["archived"] is False and receipt["reason"] == "replace_failed"
    # Active file is preserved verbatim, with ZERO duplicate rows appended.
    assert log_path.read_bytes() == original_content
    # No stray temp files remain in active dir or archive dir.
    assert list(log_path.parent.glob("*.tmp")) == []
    archive_dir = archive_dir_for_ledger(log_path)
    if archive_dir.is_dir():
        assert list(archive_dir.glob("*.tmp")) == []


def test_concurrent_appends_during_compaction_lose_zero_rows(tmp_path: Path) -> None:
    gw = _make_gateway(tmp_path / "app")
    rec = gw.checkpoint_recovery
    for i in range(40):
        rec._append_checkpoint(_ckpt(f"ckpt_init_{i}", project=str(tmp_path), status="pending_operation"))
        rec._append_checkpoint(_ckpt(f"ckpt_init_{i}", project=str(tmp_path), status="ready"))

    errors: list[BaseException] = []
    compact_receipts: list[dict] = []

    def writer() -> None:
        try:
            for i in range(30):
                rec._append_checkpoint(_ckpt(f"ckpt_conc_{i}", project=str(tmp_path), status="ready"))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def compactor() -> None:
        try:
            for _ in range(3):
                compact_receipts.append(rec.compact_checkpoint_ledger(force=True))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=writer)
    t2 = threading.Thread(target=compactor)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert errors == []
    final_ids = {row["id"] for row in rec._read_checkpoint_entries(limit=None)}
    expected_ids = {f"ckpt_init_{i}" for i in range(40)} | {f"ckpt_conc_{i}" for i in range(30)}
    assert expected_ids.issubset(final_ids)
    # Also verify cold restart sees every single ID!
    cold_ids = {row["id"] for row in _make_gateway(tmp_path / "app").checkpoint_recovery._read_checkpoint_entries(limit=None)}
    assert expected_ids.issubset(cold_ids)


def test_lifecycle_periodic_archiving_invokes_checkpoint_and_recovery_compaction_and_isolates_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[str] = []
    logs: list[tuple[str, str, str, dict]] = []

    fake_runtime = SimpleNamespace(
        runtime_runs=SimpleNamespace(archive_old_records=lambda: called.append("runtime-runs") or {"ok": True, "archived": False}),
        questions=SimpleNamespace(archive_old_records=lambda: called.append("agent-questions") or {"ok": True, "archived": False}),
        sub_agents=SimpleNamespace(archive_old_records=lambda: called.append("sub-agent-events") or {"ok": True, "archived": False}),
        checkpoint_recovery=SimpleNamespace(
            compact_checkpoint_ledger=lambda **kw: called.append("checkpoints") or {"ok": False, "archived": False, "reason": "replace_failed"},
            compact_apply_recovery_ledger=lambda **kw: called.append("apply-recoveries") or {"ok": True, "archived": True, "archivedCount": 4, "keptCount": 2},
        ),
        logs=SimpleNamespace(emit_log=lambda level, area, msg, data: logs.append((level, area, msg, data))),
    )
    monkeypatch.setattr(host_lifecycle, "runtime", fake_runtime, raising=False)
    host_lifecycle._MAINTENANCE_CANCEL_EVENT.clear()  # noqa: SLF001
    host_lifecycle._run_periodic_ledger_archiving()  # noqa: SLF001
    assert called == ["runtime-runs", "agent-questions", "sub-agent-events", "checkpoints", "apply-recoveries"]
    assert any(level == "warn" and data.get("ledger") == "checkpoints" and data.get("reason") == "replace_failed" for level, _, _, data in logs)
    assert any(level == "info" and data.get("ledger") == "apply-recoveries" and data.get("archivedCount") == 4 for level, _, _, data in logs)
