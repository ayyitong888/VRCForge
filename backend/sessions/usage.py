"""Read-only daily usage projections. Nothing here runs on the chat append path."""
from __future__ import annotations

import gzip
import json
import os
import re
import threading
import time
import zlib
from datetime import date, datetime
from pathlib import Path
from typing import Callable

from atomic_file_replace import iter_jsonl_generations
from credential_redaction import redact_credential_text
from ledger_archive import iter_archived_jsonl_paths
from provider_request_ledger import safe_id, usage_row


def _stamp(path: Path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


class _Ledger:
    """Retain only aggregates and physical identities. Rebuild on generation changes."""

    def __init__(self, consume):
        self.consume = consume
        self.sources = None
        self.active = None
        self.offset = 0
        self.tail = b""
        self.partial = False

    def _read(self, stream, *, active=False):
        for raw in stream:
            if active and not raw.endswith(b"\n"):
                break  # An in-flight line belongs to the next refresh.
            try:
                if raw.strip():
                    row = json.loads(raw)
                    if isinstance(row, dict):
                        self.consume(row)
                    else:
                        self.partial = True
            except (ValueError, RecursionError, OverflowError, OSError):
                self.partial = True
            if active:
                self.offset += len(raw)

    def update(self, path: Path, reset: Callable):
        try:
            archives = iter_archived_jsonl_paths(path, newest_first=False)
            older = [p for p in reversed(iter_jsonl_generations(path)[1:]) if p.is_file()]
            generations = []
            unavailable = False
            for previous in archives + older:
                try:
                    generations.append((previous, _stamp(previous)))
                except OSError:
                    unavailable = True
            sources = (path, generations, unavailable)
            active = _stamp(path) if path.is_file() else None
            if sources == self.sources and active == self.active:
                return
            append = (sources == self.sources and active and self.active
                      and active[:2] == self.active[:2] and active[2] > self.active[2])
            if append and self.tail:
                # Also detect truncate-and-regrow in place between two visits.
                with path.open("rb") as stream:
                    stream.seek(self.offset - len(self.tail))
                    append = stream.read(len(self.tail)) == self.tail
            if not append:
                reset()
                self.partial = unavailable
                self.offset, self.tail = 0, b""
                for previous, _ in generations:
                    try:
                        with (gzip.open(previous, "rb") if previous.suffix == ".gz" else previous.open("rb")) as stream:
                            self._read(stream)
                    except (OSError, EOFError, zlib.error):
                        self.partial = True
            if active:
                with path.open("rb") as stream:
                    stream.seek(self.offset)
                    self._read(stream, active=True)
                    stream.seek(max(0, self.offset - 128))
                    self.tail = stream.read(min(128, self.offset))
            self.sources, self.active = sources, active
        except OSError:
            self.sources = None
            self.partial = True


def _model(value):
    # Only model identifiers, never arbitrary text, URLs or filesystem paths.
    name = safe_id(value)
    if not re.fullmatch(r"[\w-][\w.-]*(?:/[\w-][\w.-]*)?(?::[\w.-]+)?", name):
        return None
    return name if redact_credential_text(name) == name else None


class UsageHistory:
    def __init__(self, run_path: Callable[[], Path]):
        self._path = run_path
        self._lock = threading.Lock()
        self._requests = _Ledger(self._request)
        self._runs = _Ledger(self._run)
        self._timezone = None
        self._reset_requests()
        self._reset_runs()

    def _reset_requests(self):
        self._seen = set()
        self._pending = set()
        self._buckets = {}

    def _reset_runs(self):
        self._longest = None

    def _run(self, row):
        if row.get("event") != "runtime_turn_completed" or row.get("status") != "completed":
            return
        start, end = row.get("startedAt"), row.get("completedAt")
        if not isinstance(start, str) or not isinstance(end, str):
            self._runs.partial = True
            return
        start, end = datetime.fromisoformat(start), datetime.fromisoformat(end)
        if start.tzinfo is None or end.tzinfo is None or end < start:
            self._runs.partial = True
            return
        self._longest = max(self._longest or 0, round((end - start).total_seconds() * 1000))

    def _request(self, row):
        identity = safe_id(row.get("rowId"))
        phase = row.get("requestPhase")
        if not identity or not safe_id(row.get("eventId"), 220) or phase not in ("start", "terminal"):
            self._requests.partial = True
            return
        if identity in self._seen:
            return
        if phase == "start":
            self._pending.add(identity)
            return
        timestamp = row.get("createdAt")
        if type(timestamp) not in (int, float):
            self._requests.partial = True
            return
        day = date.fromtimestamp(timestamp).isoformat()
        self._seen.add(identity)
        self._pending.discard(identity)
        values = usage_row(row.get("tokenUsage") or row.get("usage"))
        inputs, outputs = values["inputTokens"], values["outputTokens"]
        if values["totalTokens"] is None and inputs is not None and outputs is not None:
            values["totalTokens"] = inputs + outputs
        model = _model(row.get("model"))
        bucket = self._buckets.setdefault((day, model), {
            "date": day, "model": model, "requests": 0, "missing": set(), "cacheComplete": True,
        })
        bucket["requests"] += 1
        read = values["cacheReadTokens"]
        if inputs is None or read is None or read > inputs:
            bucket["cacheComplete"] = False
        for field, number in values.items():
            if number is None:
                bucket["missing"].add(field)
            else:
                bucket[field] = bucket.get(field, 0) + number

    def snapshot(self) -> dict:
        with self._lock:
            path = self._path()
            zone = (time.tzname, time.timezone, os.getenv("TZ"))
            if zone != self._timezone:
                self._requests.sources = None
                self._timezone = zone
            self._requests.update(path.with_name("provider-requests.jsonl"), self._reset_requests)
            self._runs.update(path, self._reset_runs)
            return {
                "today": date.today().isoformat(),
                "partial": self._requests.partial or bool(self._pending),
                "timingPartial": self._runs.partial,
                "longestMs": self._longest,
                "buckets": [{**item, "missing": sorted(item["missing"])} for item in self._buckets.values()],
            }
