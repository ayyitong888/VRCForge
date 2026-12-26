"""Lossless two-pass disk compaction for checkpoints.jsonl and apply-recoveries.jsonl.

Superseded historical rows for multi-version IDs are streamed verbatim into
timestamped ``.jsonl.gz`` archives under ``<ledger_dir>/archive/<stem>/``
before replacing the active file with one folded final state per compacted ID
at its first valid appearance position.  Single-row IDs, blank lines,
malformed rows, unknown schemas, and incomplete trailing lines stay verbatim
in place; both passes share the exact same line-validity classifier.
"""
from __future__ import annotations

import gzip
import json
import os
import tempfile
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from atomic_file_replace import replace_with_retry
from backend.approval.checkpoint_timing import merge_apply_recovery_entry
from backend.approval.checkpoints import checkpoint_record_state
from backend.approval.recovery_values import APPLY_RECOVERY_SCHEMA
from backend.common.records import _load_strict_json
from ledger_archive import (
    LEDGER_ARCHIVE_CHECK_INTERVAL_SECONDS,
    LEDGER_ARCHIVE_MIN_ACTIVE_BYTES,
    LEDGER_ARCHIVE_MIN_ARCHIVABLE_BYTES,
    _archive_check_due,
    _next_archive_path,
    _write_archive_check_marker,
    archive_dir_for_ledger,
)

_CANCEL_POLL_MASK = 0x3FF


def _classify_checkpoint_line(raw_line: bytes, at_start: bool) -> tuple[str, dict[str, Any]] | None:
    if not raw_line.endswith(b"\n"):
        return None
    candidate = raw_line.rstrip(b"\r\n")
    if not candidate.strip():
        return None
    try:
        text = candidate.decode("utf-8-sig" if at_start else "utf-8")
        payload = _load_strict_json(text)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
        return None
    if checkpoint_record_state(payload) != "valid":
        return None
    cid = str(payload.get("id") or "").strip()
    return (cid, payload) if cid else None


def _classify_apply_recovery_line(
    raw_line: bytes, at_start: bool, *, schema: str = APPLY_RECOVERY_SCHEMA,
) -> tuple[str, dict[str, Any]] | None:
    if not raw_line.endswith(b"\n"):
        return None
    if not raw_line.strip():
        return None
    try:
        payload = json.loads(raw_line.decode("utf-8-sig" if at_start else "utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(payload, dict) or payload.get("schema") != schema:
        return None
    if "status" in payload and not isinstance(payload["status"], str):
        return None
    rid = str(payload.get("id") or "").strip()
    return (rid, payload) if rid else None


def _compact_versioned_jsonl(
    ledger_path: os.PathLike[str] | Path,
    *,
    classify_line: Callable[[bytes, bool], tuple[str, dict[str, Any]] | None],
    fold_entry: Callable[[dict[str, Any] | None, dict[str, Any]], dict[str, Any]],
    serialize_entry: Callable[[dict[str, Any]], bytes],
    on_replaced: Callable[[], None] | None = None,
    min_active_bytes: int = LEDGER_ARCHIVE_MIN_ACTIVE_BYTES,
    min_archivable_bytes: int = LEDGER_ARCHIVE_MIN_ARCHIVABLE_BYTES,
    check_interval_seconds: float = LEDGER_ARCHIVE_CHECK_INTERVAL_SECONDS,
    now: datetime | None = None,
    force: bool = False,
    cancel_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Compact superseded versions of multi-row IDs under the caller's ledger write lock."""
    path = Path(ledger_path)
    if not path.is_file():
        return {"ok": True, "archived": False, "reason": "missing", "archivedCount": 0, "keptCount": 0}
    try:
        active_size = path.stat().st_size
    except OSError as exc:
        return {"ok": False, "archived": False, "reason": "stat_failed", "error": str(exc)}

    if not force and active_size < min_active_bytes:
        return {"ok": True, "archived": False, "reason": "below_min_active_bytes", "archivedCount": 0, "keptCount": 0}

    now_utc = (
        now.astimezone(timezone.utc)
        if now is not None and now.tzinfo
        else (now.replace(tzinfo=timezone.utc) if now is not None else datetime.now(timezone.utc))
    )
    now_epoch = now_utc.timestamp()
    if not force and not _archive_check_due(path, now_epoch, check_interval_seconds):
        return {"ok": True, "archived": False, "reason": "interval_not_elapsed", "archivedCount": 0, "keptCount": 0}

    def cancelled() -> bool:
        return bool(cancel_check is not None and cancel_check())

    # Pass 1: derive per-ID counts, first valid line index, folded final state, and superseded raw bytes.
    counts: dict[str, int] = {}
    first_index: dict[str, int] = {}
    final_states: dict[str, dict[str, Any]] = {}
    total_bytes_by_id: dict[str, int] = {}
    last_bytes_by_id: dict[str, int] = {}
    total_lines = 0

    try:
        with path.open("rb") as source:
            for line_index, raw_line in enumerate(source):
                total_lines += 1
                if (line_index & _CANCEL_POLL_MASK) == 0 and cancelled():
                    return {"ok": True, "archived": False, "reason": "cancelled", "archivedCount": 0, "keptCount": 0}
                classified = classify_line(raw_line, line_index == 0)
                if classified is None:
                    continue
                record_id, payload = classified
                prev_count = counts.get(record_id, 0)
                counts[record_id] = prev_count + 1
                if prev_count == 0:
                    first_index[record_id] = line_index
                final_states[record_id] = fold_entry(final_states.get(record_id), payload)
                line_len = len(raw_line)
                total_bytes_by_id[record_id] = total_bytes_by_id.get(record_id, 0) + line_len
                last_bytes_by_id[record_id] = line_len
    except OSError as exc:
        return {"ok": False, "archived": False, "reason": "read_failed", "error": str(exc)}

    if cancelled():
        return {"ok": True, "archived": False, "reason": "cancelled", "archivedCount": 0, "keptCount": 0}

    compacted_ids = {rid for rid, count in counts.items() if count > 1}
    superseded_bytes = sum(total_bytes_by_id[rid] - last_bytes_by_id[rid] for rid in compacted_ids)
    if not compacted_ids or (not force and superseded_bytes < min_archivable_bytes):
        _write_archive_check_marker(path, now_epoch)
        return {
            "ok": True,
            "archived": False,
            "reason": "below_min_archivable_bytes" if compacted_ids else "nothing_to_archive",
            "archivedCount": 0,
            "keptCount": total_lines,
            "supersededBytes": superseded_bytes,
        }

    # Pass 2: stream every compacted ID's full raw history to gzip and emit one folded row at first occurrence.
    archive_dir = archive_dir_for_ledger(path)
    archive_dir.mkdir(parents=True, exist_ok=True)
    archive_tmp_path: Path | None = None
    kept_tmp_path: Path | None = None
    archived_count = 0
    archived_bytes = 0
    kept_count = 0

    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=archive_dir, prefix=f".{path.stem}.archive.", suffix=".tmp", delete=False,
        ) as archive_raw:
            archive_tmp_path = Path(archive_raw.name)
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=f".{path.name}.active.", suffix=".tmp", delete=False,
            ) as kept_raw:
                kept_tmp_path = Path(kept_raw.name)
                with gzip.GzipFile(fileobj=archive_raw, mode="wb", compresslevel=6) as gz_out:
                    with path.open("rb") as source:
                        for line_index, raw_line in enumerate(source):
                            if (line_index & _CANCEL_POLL_MASK) == 0 and cancelled():
                                return {
                                    "ok": True,
                                    "archived": False,
                                    "reason": "cancelled",
                                    "archivedCount": 0,
                                    "keptCount": 0,
                                }
                            classified = classify_line(raw_line, line_index == 0)
                            if classified is None:
                                kept_raw.write(raw_line)
                                kept_count += 1
                                continue
                            record_id, _ = classified
                            if record_id not in compacted_ids:
                                kept_raw.write(raw_line)
                                kept_count += 1
                                continue
                            gz_out.write(raw_line)
                            archived_count += 1
                            archived_bytes += len(raw_line)
                            if line_index == first_index[record_id]:
                                kept_raw.write(serialize_entry(final_states[record_id]))
                                kept_count += 1
                kept_raw.flush()
                os.fsync(kept_raw.fileno())
            archive_raw.flush()
            os.fsync(archive_raw.fileno())

        if cancelled():
            return {"ok": True, "archived": False, "reason": "cancelled", "archivedCount": 0, "keptCount": 0}

        final_archive = _next_archive_path(archive_dir, path.stem, now_utc)
        replace_with_retry(archive_tmp_path, final_archive)
        archive_tmp_path = None
        try:
            replace_with_retry(kept_tmp_path, path)
            kept_tmp_path = None
        except OSError as exc:
            return {
                "ok": False,
                "archived": False,
                "reason": "replace_failed",
                "error": str(exc),
                "archivePath": str(final_archive),
                "archivedCount": 0,
                "keptCount": kept_count,
            }

        if on_replaced is not None:
            on_replaced()
        _write_archive_check_marker(path, now_epoch)
        return {
            "ok": True,
            "archived": True,
            "archivePath": str(final_archive),
            "archivedCount": archived_count,
            "archivedBytes": archived_bytes,
            "supersededBytes": superseded_bytes,
            "keptCount": kept_count,
            "compactedIds": len(compacted_ids),
        }
    except OSError as exc:
        return {"ok": False, "archived": False, "reason": "compaction_io_failed", "error": str(exc)}
    finally:
        for temp_path in (archive_tmp_path, kept_tmp_path):
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass


def compact_checkpoint_jsonl(
    ledger_path: os.PathLike[str] | Path,
    *,
    on_replaced: Callable[[], None] | None = None,
    min_active_bytes: int = LEDGER_ARCHIVE_MIN_ACTIVE_BYTES,
    min_archivable_bytes: int = LEDGER_ARCHIVE_MIN_ARCHIVABLE_BYTES,
    check_interval_seconds: float = LEDGER_ARCHIVE_CHECK_INTERVAL_SECONDS,
    now: datetime | None = None,
    force: bool = False,
    cancel_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Compact superseded versions in checkpoints.jsonl without discarding any ID's final state."""
    return _compact_versioned_jsonl(
        ledger_path,
        classify_line=_classify_checkpoint_line,
        fold_entry=lambda _prev, entry: entry,
        serialize_entry=lambda entry: (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8"),
        on_replaced=on_replaced,
        min_active_bytes=min_active_bytes,
        min_archivable_bytes=min_archivable_bytes,
        check_interval_seconds=check_interval_seconds,
        now=now,
        force=force,
        cancel_check=cancel_check,
    )


def compact_apply_recovery_jsonl(
    ledger_path: os.PathLike[str] | Path,
    *,
    schema: str = APPLY_RECOVERY_SCHEMA,
    on_replaced: Callable[[], None] | None = None,
    min_active_bytes: int = LEDGER_ARCHIVE_MIN_ACTIVE_BYTES,
    min_archivable_bytes: int = LEDGER_ARCHIVE_MIN_ARCHIVABLE_BYTES,
    check_interval_seconds: float = LEDGER_ARCHIVE_CHECK_INTERVAL_SECONDS,
    now: datetime | None = None,
    force: bool = False,
    cancel_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Compact superseded incremental rows in apply-recoveries.jsonl using the shared fold rule."""
    return _compact_versioned_jsonl(
        ledger_path,
        classify_line=lambda raw, at_start: _classify_apply_recovery_line(raw, at_start, schema=schema),
        fold_entry=lambda prev, entry: merge_apply_recovery_entry(prev, entry),
        serialize_entry=lambda entry: (json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8"),
        on_replaced=on_replaced,
        min_active_bytes=min_active_bytes,
        min_archivable_bytes=min_archivable_bytes,
        check_interval_seconds=check_interval_seconds,
        now=now,
        force=force,
        cancel_check=cancel_check,
    )
