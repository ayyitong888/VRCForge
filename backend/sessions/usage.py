"""Rebuildable daily usage projections. Nothing here runs on the chat append path."""
from __future__ import annotations

import gzip
import hashlib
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
from backend.common.atomic_io import atomic_write_text
from credential_redaction import redact_credential_text
from ledger_archive import iter_archived_jsonl_paths
from provider_request_ledger import safe_id, usage_row


def _stamp(path: Path):
    info = path.stat()
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def _boundary(stream, offset: int) -> str:
    # The last complete line can contain private text. Keep only a fingerprint
    # of the existing 128-byte append boundary when resuming after a restart.
    start = max(0, offset - 128)
    stream.seek(start)
    return hashlib.blake2s(stream.read(offset - start), digest_size=16).hexdigest()


class _Ledger:
    """Retain only aggregates and physical identities. Rebuild on generation changes."""

    def __init__(self, consume):
        self.consume = consume
        self.sources = None
        self.active = None
        self.offset = 0
        self.tail = None
        self.partial = False

    def position(self):
        return self.sources, self.active, self.offset, self.tail, self.partial

    def resume(self, position):
        self.sources, self.active, self.offset, self.tail, self.partial = position
        if self.active and not 0 <= self.offset <= self.active[2]:
            raise ValueError("Invalid usage ledger offset")

    def _read(self, stream, *, active_size: int | None = None):
        for raw in stream:
            if active_size is not None and (self.offset + len(raw) > active_size or not raw.endswith(b"\n")):
                break  # Appends beyond the recorded size belong to the next refresh.
            try:
                if raw.strip():
                    row = json.loads(raw)
                    if isinstance(row, dict):
                        self.consume(row)
                    else:
                        self.partial = True
            except (ValueError, RecursionError, OverflowError, OSError):
                self.partial = True
            if active_size is not None:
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
            sources = [path.name, [[p.name, stamp] for p, stamp in generations], unavailable]
            active = _stamp(path) if path.is_file() else None
            if sources == self.sources and active == self.active:
                return False
            append = (sources == self.sources and active and self.active
                      and active[:2] == self.active[:2] and active[2] > self.active[2])
            if append and self.tail:
                # Also detect truncate-and-regrow in place between two visits.
                with path.open("rb") as stream:
                    append = _boundary(stream, self.offset) == self.tail
            if not append:
                reset()
                self.partial = unavailable
                self.offset, self.tail = 0, None
                for previous, _ in generations:
                    try:
                        with (gzip.open(previous, "rb") if previous.suffix == ".gz" else previous.open("rb")) as stream:
                            self._read(stream)
                    except (OSError, EOFError, zlib.error):
                        self.partial = True
            if active:
                with path.open("rb") as stream:
                    stream.seek(self.offset)
                    self._read(stream, active_size=active[2])
                    self.tail = _boundary(stream, self.offset)
            self.sources, self.active = sources, active
            return True
        except OSError:
            self.sources = None
            self.partial = True
            return False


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
        self._scope = None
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

    def _restore(self, cache: Path, zone: list) -> None:
        try:
            state = json.loads(cache.read_text(encoding="utf-8"))
            if state["zone"] != zone:
                raise ValueError("Usage dates use a different local time zone")
            self._requests.resume(state["requests"])
            self._runs.resume(state["runs"])
            self._seen = set(state["seen"])
            self._pending = set(state["pending"])
            self._longest = state["longestMs"]
            self._buckets = {}
            for row in state["buckets"]:
                key = date.fromisoformat(row["date"]).isoformat(), _model(row["model"])
                counts = {k: n for k, n in usage_row(row).items() if n is not None}
                self._buckets[key] = dict(counts, date=key[0], model=key[1], requests=int(row["requests"]),
                                          missing=set(row["missing"]), cacheComplete=row["cacheComplete"])
        except (OSError, ValueError, TypeError, KeyError, IndexError, OverflowError, RecursionError):
            # Source ledgers remain authoritative even after a failed cache write.
            self._requests.sources = self._runs.sources = None
            self._reset_requests()
            self._reset_runs()

    def snapshot(self) -> dict:
        with self._lock:
            path = self._path()
            cache = path.with_name("usage-history.v1.json")
            zone = [*time.tzname, time.timezone, os.getenv("TZ")]
            if self._scope != (path, zone):
                self._restore(cache, zone)
                self._scope = path, zone
            changed = self._requests.update(path.with_name("provider-requests.jsonl"), self._reset_requests)
            changed |= self._runs.update(path, self._reset_runs)
            buckets = [{**item, "missing": sorted(item["missing"])} for item in self._buckets.values()]
            if changed and self._requests.sources and self._runs.sources and path.parent.is_dir():
                state = {
                    "zone": zone, "requests": self._requests.position(), "runs": self._runs.position(),
                    "seen": list(self._seen), "pending": list(self._pending),
                    "longestMs": self._longest, "buckets": buckets,
                }
                try:
                    atomic_write_text(cache, json.dumps(state, separators=(",", ":")))
                except OSError:
                    pass  # A read-only data directory still supports in-memory usage.
            return {
                "today": date.today().isoformat(),
                "partial": self._requests.partial or bool(self._pending),
                "timingPartial": self._runs.partial,
                "longestMs": self._longest,
                "buckets": buckets,
            }
