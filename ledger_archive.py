"""Lossless gzip archiving and on-demand reading for append-only JSONL ledgers.

Old settled records are streamed verbatim into timestamped ``.jsonl.gz`` files
under ``<ledger_dir>/archive/<stem>/`` and never deleted.  Active, pending,
unsettled, or recent records (within ``retention_days``) remain in the active
JSONL file so startup and hot reads stay bounded.
"""
from __future__ import annotations

import gzip
import json
import os
import tempfile
import time
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

from atomic_file_replace import replace_with_retry


LEDGER_ARCHIVE_RETENTION_DAYS = 30
LEDGER_ARCHIVE_MIN_ACTIVE_BYTES = 8 * 1024 * 1024
LEDGER_ARCHIVE_MIN_ARCHIVABLE_BYTES = 1 * 1024 * 1024
LEDGER_ARCHIVE_CHECK_INTERVAL_SECONDS = 24 * 3600

_TIMESTAMP_KEYS = (
    "updatedAt",
    "completedAt",
    "stoppedAt",
    "answeredAt",
    "createdAt",
    "timestamp",
    "at",
)


def parse_iso_timestamp(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a UTC-aware ``datetime``."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def record_timestamp(record: Mapping[str, Any], *keys: str) -> datetime | None:
    """Return the newest valid ISO-8601 timestamp across candidate keys."""
    search_keys = keys or _TIMESTAMP_KEYS
    newest: datetime | None = None
    for key in search_keys:
        parsed = parse_iso_timestamp(record.get(key))
        if parsed is not None and (newest is None or parsed > newest):
            newest = parsed
    return newest


def archive_dir_for_ledger(ledger_path: Path) -> Path:
    return ledger_path.parent / "archive" / ledger_path.stem


def _archive_marker_path(ledger_path: Path) -> Path:
    return archive_dir_for_ledger(ledger_path) / ".last-archive-check"


def _archive_check_due(ledger_path: Path, now_epoch: float, interval_seconds: float) -> bool:
    marker = _archive_marker_path(ledger_path)
    try:
        raw = marker.read_text(encoding="utf-8").strip()
        last_checked = float(raw)
    except (OSError, ValueError):
        return True
    return (now_epoch - last_checked) >= interval_seconds


def _write_archive_check_marker(ledger_path: Path, now_epoch: float) -> None:
    marker = _archive_marker_path(ledger_path)
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(f"{now_epoch:.3f}", encoding="utf-8")
    except OSError:
        pass


def _next_archive_path(archive_dir: Path, stem: str, now_utc: datetime) -> Path:
    stamp = now_utc.strftime("%Y%m%d-%H%M%S")
    candidate = archive_dir / f"{stem}.{stamp}.jsonl.gz"
    if not candidate.exists():
        return candidate
    for suffix in range(1, 1000):
        numbered = archive_dir / f"{stem}.{stamp}-{suffix:02d}.jsonl.gz"
        if not numbered.exists():
            return numbered
    return archive_dir / f"{stem}.{stamp}-{int(time.time() * 1000)}.jsonl.gz"


def iter_archived_jsonl_paths(ledger_path: os.PathLike[str] | Path, *, newest_first: bool = True) -> list[Path]:
    """Return existing ``.jsonl.gz`` archive files for ``ledger_path``."""
    path = Path(ledger_path)
    archive_dir = archive_dir_for_ledger(path)
    if not archive_dir.is_dir():
        return []
    prefix = f"{path.stem}."
    candidates = [
        item
        for item in archive_dir.iterdir()
        if item.is_file() and item.name.startswith(prefix) and item.name.endswith(".jsonl.gz")
    ]
    candidates.sort(key=lambda item: item.name, reverse=newest_first)
    return candidates


def iter_archived_jsonl_records(
    ledger_path: os.PathLike[str] | Path,
    *,
    newest_first: bool = True,
) -> Iterator[dict[str, Any]]:
    """Stream parsed JSON objects from ``.jsonl.gz`` archives without deleting or mutating them."""
    for archive_path in iter_archived_jsonl_paths(ledger_path, newest_first=newest_first):
        try:
            with gzip.open(archive_path, "rb") as stream:
                for raw_line in stream:
                    if not raw_line.strip():
                        continue
                    try:
                        payload = json.loads(raw_line.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
                        continue
                    if isinstance(payload, dict):
                        yield payload
        except (OSError, EOFError, zlib.error):
            continue


def _record_is_recent(
    record: Mapping[str, Any],
    cutoff: datetime,
    timestamp_extractor: Callable[[Mapping[str, Any]], datetime | None] | None,
) -> bool:
    parsed = timestamp_extractor(record) if timestamp_extractor is not None else record_timestamp(record)
    if parsed is None:
        return True
    return parsed >= cutoff


def archive_jsonl_ledger(
    ledger_path: os.PathLike[str] | Path,
    *,
    keep_predicate: Callable[[dict[str, Any]], bool],
    retention_days: int = LEDGER_ARCHIVE_RETENTION_DAYS,
    min_active_bytes: int = LEDGER_ARCHIVE_MIN_ACTIVE_BYTES,
    min_archivable_bytes: int = LEDGER_ARCHIVE_MIN_ARCHIVABLE_BYTES,
    check_interval_seconds: float = LEDGER_ARCHIVE_CHECK_INTERVAL_SECONDS,
    timestamp_extractor: Callable[[Mapping[str, Any]], datetime | None] | None = None,
    now: datetime | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Archive settled records older than ``retention_days`` into lossless ``.jsonl.gz``.

    The caller MUST own the ledger's lock.  The compressed archive is flushed,
    fsynced, and atomically moved into place BEFORE the active ledger is
    atomically replaced.  Existing archives are never deleted.
    """
    path = Path(ledger_path)
    if not path.is_file():
        return {"ok": True, "archived": False, "reason": "missing", "archivedCount": 0, "keptCount": 0}
    try:
        active_size = path.stat().st_size
    except OSError as exc:
        return {"ok": False, "archived": False, "reason": "stat_failed", "error": str(exc)}

    if not force and active_size < min_active_bytes:
        return {"ok": True, "archived": False, "reason": "below_min_active_bytes", "archivedCount": 0, "keptCount": 0}

    now_utc = (now.astimezone(timezone.utc) if now is not None and now.tzinfo else (now.replace(tzinfo=timezone.utc) if now is not None else datetime.now(timezone.utc)))
    now_epoch = now_utc.timestamp()
    if not force and not _archive_check_due(path, now_epoch, check_interval_seconds):
        return {"ok": True, "archived": False, "reason": "interval_not_elapsed", "archivedCount": 0, "keptCount": 0}

    cutoff = now_utc - timedelta(days=max(1, int(retention_days)))
    archive_dir = archive_dir_for_ledger(path)
    archive_dir.mkdir(parents=True, exist_ok=True)
    archive_tmp_path: Path | None = None
    kept_tmp_path: Path | None = None
    archived_count = 0
    archived_bytes = 0
    kept_count = 0

    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=archive_dir, prefix=f".{path.stem}.archive.", suffix=".tmp", delete=False
        ) as archive_raw:
            archive_tmp_path = Path(archive_raw.name)
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=f".{path.name}.active.", suffix=".tmp", delete=False
            ) as kept_raw:
                kept_tmp_path = Path(kept_raw.name)
                with gzip.GzipFile(fileobj=archive_raw, mode="wb", compresslevel=6) as gz_out:
                    with path.open("rb") as source:
                        for raw_line in source:
                            if not raw_line.endswith(b"\n"):
                                # Keep any incomplete trailing write verbatim in the active file.
                                kept_raw.write(raw_line)
                                kept_count += 1
                                continue
                            try:
                                parsed = json.loads(raw_line.decode("utf-8"))
                            except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
                                parsed = None
                            if not isinstance(parsed, dict):
                                kept_raw.write(raw_line)
                                kept_count += 1
                                continue
                            if _record_is_recent(parsed, cutoff, timestamp_extractor) or keep_predicate(parsed):
                                kept_raw.write(raw_line)
                                kept_count += 1
                            else:
                                gz_out.write(raw_line)
                                archived_count += 1
                                archived_bytes += len(raw_line)
                kept_raw.flush()
                os.fsync(kept_raw.fileno())
            archive_raw.flush()
            os.fsync(archive_raw.fileno())

        if archived_count == 0 or (not force and archived_bytes < min_archivable_bytes):
            archive_tmp_path.unlink(missing_ok=True)
            kept_tmp_path.unlink(missing_ok=True)
            _write_archive_check_marker(path, now_epoch)
            return {
                "ok": True,
                "archived": False,
                "reason": "below_min_archivable_bytes" if archived_count else "nothing_to_archive",
                "archivedCount": 0,
                "keptCount": kept_count,
            }

        final_archive = _next_archive_path(archive_dir, path.stem, now_utc)
        replace_with_retry(archive_tmp_path, final_archive)
        archive_tmp_path = None
        replace_with_retry(kept_tmp_path, path)
        kept_tmp_path = None
        _write_archive_check_marker(path, now_epoch)
        return {
            "ok": True,
            "archived": True,
            "archivePath": str(final_archive),
            "archivedCount": archived_count,
            "archivedBytes": archived_bytes,
            "keptCount": kept_count,
        }
    finally:
        for temp_path in (archive_tmp_path, kept_tmp_path):
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass
