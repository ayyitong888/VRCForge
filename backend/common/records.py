from __future__ import annotations

import json
import math
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any

from atomic_file_replace import rotate_jsonl_if_large
from backend.common.atomic_io import flush_and_fsync
from backend.common.values import utc_now_iso


def _split_lf_jsonl_lines(data: bytes, *, keepends: bool = False) -> list[bytes]:
    """Split JSONL only on its LF record delimiter, never on VT/FF."""

    if not data:
        return []
    chunks = data.split(b"\n")
    lines = [chunk + b"\n" if keepends else chunk for chunk in chunks[:-1]]
    if chunks[-1]:
        lines.append(chunks[-1])
    return lines


def _load_strict_json(text: str) -> Any:
    def reject_constant(value: str) -> None:
        raise ValueError(f"non-finite JSON constant is not supported: {value}")

    def parse_finite_float(value: str) -> float:
        parsed = float(value)
        if not math.isfinite(parsed):
            raise ValueError(f"non-finite JSON number is not supported: {value}")
        return parsed

    try:
        return json.loads(text, parse_constant=reject_constant, parse_float=parse_finite_float)
    except RecursionError as exc:
        raise ValueError("JSON nesting exceeds the supported limit") from exc


class EventJournal:
    """Append and replay state events under the owning service's shared lock."""

    def __init__(self, lock: RLock) -> None:
        self._lock = lock

    def append(self, path: Path, schema: str, entry: dict[str, Any]) -> dict[str, Any]:
        safe_entry = (
            {
                "schema": schema,
                "id": f"evt_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{secrets.token_hex(3)}",
                "createdAt": utc_now_iso(),
                "updatedAt": utc_now_iso(),
                **entry,
            }
        )
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            rotate_jsonl_if_large(path)
            self.ensure_append_boundary(path)
            with path.open("a", encoding="utf-8") as log_file:
                log_file.write(json.dumps(safe_entry, ensure_ascii=False, sort_keys=True) + "\n")
                flush_and_fsync(log_file)
        return safe_entry

    @staticmethod
    def ensure_append_boundary(path: Path) -> None:
        """Keep a crash-truncated tail from consuming the next valid event."""

        try:
            if not path.exists() or path.stat().st_size == 0:
                return
            with path.open("r+b") as handle:
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) not in {b"\n", b"\r"}:
                    handle.seek(0, os.SEEK_END)
                    handle.write(b"\n")
                    flush_and_fsync(handle)
        except OSError:
            # The following append remains authoritative and will surface its
            # own I/O failure.  This helper must not hide it.
            return

    def read(self, path: Path, *, limit: int = 500) -> list[dict[str, Any]]:
        with self._lock:
            if not path.exists():
                return []
            try:
                lines = path.read_bytes().splitlines()
            except OSError:
                return []
        if limit <= 0:
            selected_lines = lines
        else:
            selected_lines = lines[-max(1, min(limit, 5000)) :]
        events: list[dict[str, Any]] = []
        for raw_line in selected_lines:
            try:
                line = raw_line.decode("utf-8")
                payload = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(payload, dict):
                events.append(payload)
        return events
