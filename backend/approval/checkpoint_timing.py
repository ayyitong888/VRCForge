"""Segmented timing helpers for archive/shell checkpoints and stat-cached recovery reads."""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any, BinaryIO


def ms(seconds: float) -> float:
    """Convert elapsed seconds to rounded non-negative milliseconds."""
    return round(max(0.0, seconds) * 1000.0, 3)


def read_and_hash_file_timed(
    path: Path,
    stat_key_fn: Callable[[Path], tuple[int, ...]],
    out: BinaryIO | None = None,
    *,
    chunk_size: int = 1024 * 1024,
    cancel_check: Callable[[], None] | None = None,
) -> tuple[str, int, tuple[int, ...], float, float, float, float]:
    """Read, SHA-256 hash, and optionally stream a file with per-phase timings."""
    t0 = time.perf_counter()
    before_key = stat_key_fn(path)
    walk_stat_s = time.perf_counter() - t0
    digest = hashlib.sha256()
    count = 0
    read_s = 0.0
    hash_s = 0.0
    compress_s = 0.0

    t_open = time.perf_counter()
    with path.open("rb") as source:
        read_s += time.perf_counter() - t_open
        while True:
            if cancel_check:
                cancel_check()
            t_read = time.perf_counter()
            chunk = source.read(chunk_size)
            read_s += time.perf_counter() - t_read
            if not chunk:
                break
            count += len(chunk)
            t_hash = time.perf_counter()
            digest.update(chunk)
            hash_s += time.perf_counter() - t_hash
            if out is not None:
                t_comp = time.perf_counter()
                out.write(chunk)
                compress_s += time.perf_counter() - t_comp

    t_after = time.perf_counter()
    after_key = stat_key_fn(path)
    walk_stat_s += time.perf_counter() - t_after
    if before_key != after_key or count != before_key[2]:
        raise ValueError(f"File changed during checkpoint capture: {path.name}")
    t_hex = time.perf_counter()
    hexdigest = digest.hexdigest()
    hash_s += time.perf_counter() - t_hex
    return hexdigest, count, before_key, walk_stat_s, read_s, hash_s, compress_s


SHELL_STAT_BEFORE = "stat-before.json"


def collect_shell_after_state(
    entries: Iterable[tuple[str, Path, bool]],
    before: Mapping[str, str],
    step_before: Mapping[str, str | None],
    stat_before: Mapping[str, tuple[int, ...] | None],
    *,
    stat_key_fn: Callable[[Path], tuple[int, int, int, int]],
    stable_key: Callable[[Path], tuple[int, ...] | None],
    read_content_fn: Callable[[Path], tuple[str, int]],
    is_default_reader: bool,
    timings: dict[str, Any] | None = None,
) -> tuple[set[str], dict[str, str]]:
    """Walk post-shell tree, skip stat-unchanged files, and record segmented timings."""
    after_directories: set[str] = set()
    after: dict[str, str] = {}
    t_loop = time.perf_counter()
    walk_s = read_s = hash_s = 0.0
    skipped_unchanged = hashed_files = 0
    for name, path, is_directory in entries:
        if is_directory:
            after_directories.add(name)
            continue
        expected_digest = step_before.get(name, before.get(name))
        expected_stat = stat_before.get(name)
        t_stat = time.perf_counter()
        unchanged = expected_digest is not None and expected_stat is not None and stable_key(path) == expected_stat
        walk_s += time.perf_counter() - t_stat
        if unchanged:
            after[name] = expected_digest
            skipped_unchanged += 1
        elif timings is not None and is_default_reader:
            digest, _, _, w_s, r_s, h_s, _ = read_and_hash_file_timed(path, stat_key_fn)
            walk_s += w_s
            read_s += r_s
            hash_s += h_s
            after[name] = digest
            hashed_files += 1
        else:
            t_read = time.perf_counter()
            after[name] = read_content_fn(path)[0]
            read_s += time.perf_counter() - t_read
            hashed_files += 1
    walk_s += max(0.0, (time.perf_counter() - t_loop) - (walk_s + read_s + hash_s))
    if timings is not None:
        timings.update(
            {
                "walkSeconds": walk_s,
                "readSeconds": read_s,
                "hashSeconds": hash_s,
                "walkMs": ms(walk_s),
                "readMs": ms(read_s),
                "hashMs": ms(hash_s),
                "skippedUnchangedCount": skipped_unchanged,
                "hashedFileCount": hashed_files,
            }
        )
    return after_directories, after


def finalize_archive_timing(
    *,
    walk_s: float,
    read_s: float,
    compress_s: float,
    flush_s: float,
    total_s: float,
) -> dict[str, float]:
    """Build structured millisecond timings for a project archive checkpoint."""
    return {
        "walkMs": ms(walk_s),
        "readMs": ms(read_s),
        "compressMs": ms(compress_s),
        "flushMs": ms(flush_s),
        "totalMs": ms(total_s),
    }


def merge_shell_settle_timing(
    prior_timing: Mapping[str, Any] | None,
    *,
    execute_ms: float | None,
    walk_s: float,
    read_s: float,
    hash_s: float,
    refresh_s: float,
    git_s: float,
    total_s: float,
    passes: int,
    skipped_unchanged: int,
    hashed_files: int,
) -> dict[str, Any]:
    """Merge shell execution and post-check timings onto baseline shellTiming."""
    merged = dict(prior_timing or {})
    if execute_ms is not None:
        merged["executeMs"] = round(max(0.0, float(execute_ms)), 3)
    merged.update(
        {
            "postCheckWalkMs": ms(walk_s),
            "postCheckReadMs": ms(read_s),
            "postCheckHashMs": ms(hash_s),
            "unityRefreshMs": ms(refresh_s),
            "postCheckGitMs": ms(git_s),
            "postCheckTotalMs": ms(total_s),
            "postCheckPasses": int(passes),
            "postCheckSkippedUnchangedCount": int(skipped_unchanged),
            "postCheckHashedFileCount": int(hashed_files),
        }
    )
    return merged


class ShellSettleTimer:
    """Accumulate multi-pass post-shell file check timings."""

    def __init__(self) -> None:
        self.started = time.perf_counter()
        self.walk_s = 0.0
        self.read_s = 0.0
        self.hash_s = 0.0
        self.refresh_s = 0.0
        self.git_s = 0.0
        self.passes = 0
        self.skipped_unchanged = 0
        self.hashed_files = 0

    def add_pass(self, pass_timings: Mapping[str, Any]) -> None:
        self.passes += 1
        self.walk_s += float(pass_timings.get("walkSeconds", 0.0))
        self.read_s += float(pass_timings.get("readSeconds", 0.0))
        self.hash_s += float(pass_timings.get("hashSeconds", 0.0))
        self.skipped_unchanged += int(pass_timings.get("skippedUnchangedCount", 0))
        self.hashed_files += int(pass_timings.get("hashedFileCount", 0))

    def finish(self, prior_timing: Mapping[str, Any] | None, *, execute_ms: float | None) -> dict[str, Any]:
        return merge_shell_settle_timing(
            prior_timing, execute_ms=execute_ms, walk_s=self.walk_s, read_s=self.read_s,
            hash_s=self.hash_s, refresh_s=self.refresh_s, git_s=self.git_s,
            total_s=time.perf_counter() - self.started, passes=self.passes,
            skipped_unchanged=self.skipped_unchanged, hashed_files=self.hashed_files,
        )


_BOUNDARY_BYTES = 64


def _boundary_matches(handle: BinaryIO, offset: int, expected_head: bytes, expected_boundary: bytes) -> bool:
    if offset == 0:
        return True
    length = min(offset, _BOUNDARY_BYTES)
    handle.seek(0)
    if handle.read(length) != expected_head:
        return False
    handle.seek(offset - length)
    return handle.read(length) == expected_boundary


def _capture_boundary(handle: BinaryIO, offset: int, prev_offset: int, prev_head: bytes) -> tuple[bytes, bytes]:
    if offset == 0:
        return b"", b""
    length = min(offset, _BOUNDARY_BYTES)
    if prev_offset >= _BOUNDARY_BYTES and len(prev_head) == _BOUNDARY_BYTES:
        head = prev_head
    else:
        handle.seek(0)
        head = handle.read(length)
    handle.seek(offset - length)
    return head, handle.read(length)


def merge_apply_recovery_entry(
    previous: Mapping[str, Any] | None,
    entry: Mapping[str, Any],
) -> dict[str, Any]:
    """Fold one apply-recovery record onto its prior state while preserving proven fields."""
    prev = previous if isinstance(previous, Mapping) else {}
    merged = {**prev, **entry}
    if prev.get("createdAt"):
        merged["createdAt"] = prev["createdAt"]
    if (
        prev.get("status") in {"done", "partial"}
        and entry.get("status") == "unknown"
        and entry.get("autoReconcileStatus") == "undetermined"
    ):
        # Older builds wrote inconclusive readbacks over a proven receipt.
        for key in ("status", "resolution", "resultSummary", "writeFailure", "error"):
            if key in prev:
                merged[key] = prev[key]
    return merged


def append_recovery_line(handle: BinaryIO, line: str) -> None:
    """Preserve any interrupted tail as its own line under the recovery ledger lock."""
    if handle.seek(0, os.SEEK_END):
        handle.seek(-1, os.SEEK_END)
        if handle.read(1) != b"\n":
            handle.write(b"\n")
    handle.write(line.encode("utf-8"))


def _iter_jsonl_incremental(
    handle: BinaryIO,
    *,
    start_offset: int,
) -> Iterator[tuple[bytes, bool, bool, int]]:
    """Stream LF-delimited records from start_offset without buffering the whole file."""
    handle.seek(start_offset)
    pos = start_offset
    committed_offset = start_offset
    while True:
        raw = handle.readline()
        if not raw:
            break
        is_complete = raw.endswith(b"\n")
        at_start = pos == 0
        pos += len(raw)
        if is_complete:
            committed_offset = pos
        yield raw, is_complete, at_start, committed_offset


def read_incremental_checkpoint_entries(
    cache: dict[str, Any],
    lock: threading.Lock,
    log_path: Path,
    parse_line: Callable[[bytes, bool], dict[str, Any] | None],
) -> list[dict[str, Any]]:
    """Incrementally fold append-only checkpoint JSONL records to latest valid state per ID."""
    try:
        cache_key = os.path.normcase(str(log_path.resolve()))
        st = log_path.stat()
    except OSError:
        with lock:
            cache.clear()
        return []
    with lock:
        state = cache.get(cache_key)
        if (
            isinstance(state, tuple)
            and len(state) == 8
            and state[0] == st.st_dev
            and state[1] == st.st_ino
            and state[2] == st.st_size
            and state[3] == st.st_mtime_ns
            and state[4] == st.st_size
            and isinstance(state[7], dict)
        ):
            return [dict(entry) for entry in state[7].values()]

    try:
        handle = log_path.open("rb")
    except OSError:
        return []
    with handle:
        open_st = os.fstat(handle.fileno())
        resumable = (
            isinstance(state, tuple)
            and len(state) == 8
            and isinstance(state[7], dict)
            and state[0] == open_st.st_dev
            and state[1] == open_st.st_ino
            and open_st.st_size >= state[4]
            and _boundary_matches(handle, state[4], state[5], state[6])
        )
        if resumable:
            committed_by_id: dict[str, dict[str, Any]] = dict(state[7])
            prev_offset, prev_head = state[4], state[5]
        else:
            committed_by_id = {}
            prev_offset, prev_head = 0, b""
        committed_offset = prev_offset
        tail_entries: list[tuple[str, dict[str, Any]]] = []
        for raw, is_complete, at_start, next_committed in _iter_jsonl_incremental(handle, start_offset=prev_offset):
            committed_offset = next_committed
            candidate = raw.rstrip(b"\r\n")
            if not candidate.strip():
                continue
            payload = parse_line(candidate, at_start)
            if payload is None:
                continue
            cid = str(payload.get("id") or "").strip()
            if not cid:
                continue
            if is_complete:
                committed_by_id[cid] = payload
            else:
                tail_entries.append((cid, payload))
        head, boundary = _capture_boundary(handle, committed_offset, prev_offset, prev_head)

    try:
        after_st = log_path.stat()
    except OSError:
        after_st = None
    if after_st is not None and (after_st.st_dev, after_st.st_ino) == (open_st.st_dev, open_st.st_ino):
        if (after_st.st_size, after_st.st_mtime_ns) == (open_st.st_size, open_st.st_mtime_ns):
            cached_size, cached_mtime = open_st.st_size, open_st.st_mtime_ns
        elif after_st.st_size >= committed_offset:
            cached_size, cached_mtime = -1, 0
        else:
            cached_size = None
        if cached_size is not None:
            with lock:
                cache[cache_key] = (
                    open_st.st_dev,
                    open_st.st_ino,
                    cached_size,
                    cached_mtime,
                    committed_offset,
                    head,
                    boundary,
                    committed_by_id,
                )
                while len(cache) > 4:
                    cache.pop(next(iter(cache)))
    if not tail_entries:
        return [dict(entry) for entry in committed_by_id.values()]
    visible = dict(committed_by_id)
    for cid, payload in tail_entries:
        visible[cid] = payload
    return [dict(entry) for entry in visible.values()]


class StatCachedApplyRecoveryReader:
    """Byte-offset incremental cache folding apply-recoveries.jsonl to latest state per ID."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cached_path: str = ""
        self._cached_schema: str = ""
        self._cached_dev: int = 0
        self._cached_ino: int = 0
        self._cached_size: int = -1
        self._cached_mtime_ns: int = 0
        self._cached_offset: int = 0
        self._cached_head: bytes = b""
        self._cached_boundary: bytes = b""
        self._cached_entries: dict[str, dict[str, Any]] = {}
        self._cached_bad_lines: int = 0

    def invalidate(self) -> None:
        with self._lock:
            self._cached_path = ""
            self._cached_schema = ""
            self._cached_dev = 0
            self._cached_ino = 0
            self._cached_size = -1
            self._cached_mtime_ns = 0
            self._cached_offset = 0
            self._cached_head = b""
            self._cached_boundary = b""
            self._cached_entries = {}
            self._cached_bad_lines = 0

    def iter_entries(
        self,
        path: Path,
        *,
        schema: str,
        on_bad_line: Callable[[], None] | None = None,
    ) -> Iterator[dict[str, Any]]:
        path_key = str(path)
        try:
            st = path.stat()
        except FileNotFoundError:
            with self._lock:
                if self._cached_path == path_key:
                    self._cached_path = ""
                    self._cached_size = -1
                    self._cached_offset = 0
                    self._cached_head = b""
                    self._cached_boundary = b""
                    self._cached_entries = {}
                    self._cached_bad_lines = 0
            return
        with self._lock:
            cached = (
                self._cached_path == path_key
                and self._cached_schema == schema
                and self._cached_dev == st.st_dev
                and self._cached_ino == st.st_ino
                and self._cached_size == st.st_size
                and self._cached_mtime_ns == st.st_mtime_ns
                and self._cached_offset == st.st_size
            )
            snap_entries = self._cached_entries
            snap_bad = self._cached_bad_lines
            snap_path = self._cached_path
            snap_schema = self._cached_schema
            snap_dev = self._cached_dev
            snap_ino = self._cached_ino
            snap_offset = self._cached_offset
            snap_head = self._cached_head
            snap_boundary = self._cached_boundary
        if cached:
            if on_bad_line is not None:
                for _ in range(snap_bad):
                    on_bad_line()
            for entry in snap_entries.values():
                yield dict(entry)
            return

        try:
            handle = path.open("rb")
        except FileNotFoundError:
            return
        with handle:
            open_st = os.fstat(handle.fileno())
            resumable = (
                snap_path == path_key
                and snap_schema == schema
                and snap_dev == open_st.st_dev
                and snap_ino == open_st.st_ino
                and open_st.st_size >= snap_offset
                and _boundary_matches(handle, snap_offset, snap_head, snap_boundary)
            )
            if resumable:
                committed_by_id: dict[str, dict[str, Any]] = dict(snap_entries)
                committed_bad = snap_bad
                prev_offset, prev_head = snap_offset, snap_head
            else:
                committed_by_id = {}
                committed_bad = 0
                prev_offset, prev_head = 0, b""
            committed_offset = prev_offset
            tail_entries: list[tuple[str, dict[str, Any]]] = []
            tail_bad = 0
            for raw, is_complete, at_start, next_committed in _iter_jsonl_incremental(handle, start_offset=prev_offset):
                committed_offset = next_committed
                if not raw.strip():
                    continue
                try:
                    payload = json.loads(raw.decode("utf-8-sig" if at_start else "utf-8"))
                    if not isinstance(payload, dict) or payload.get("schema") != schema:
                        raise ValueError("Invalid recovery record")
                    if "status" in payload and not isinstance(payload["status"], str):
                        raise ValueError("Recovery status must be text")
                except (ValueError, RecursionError):
                    if is_complete:
                        committed_bad += 1
                    else:
                        tail_bad += 1
                    continue
                recovery_id = str(payload.get("id") or "").strip()
                if not recovery_id:
                    continue
                if is_complete:
                    committed_by_id[recovery_id] = merge_apply_recovery_entry(
                        committed_by_id.get(recovery_id), payload,
                    )
                else:
                    tail_entries.append((recovery_id, payload))
            head, boundary = _capture_boundary(handle, committed_offset, prev_offset, prev_head)

        try:
            after_st = path.stat()
        except FileNotFoundError:
            after_st = None
        if after_st is not None and (after_st.st_dev, after_st.st_ino) == (open_st.st_dev, open_st.st_ino):
            if (after_st.st_size, after_st.st_mtime_ns) == (open_st.st_size, open_st.st_mtime_ns):
                cached_size, cached_mtime = open_st.st_size, open_st.st_mtime_ns
            elif after_st.st_size >= committed_offset:
                cached_size, cached_mtime = -1, 0
            else:
                cached_size = None
            if cached_size is not None:
                with self._lock:
                    self._cached_path = path_key
                    self._cached_schema = schema
                    self._cached_dev = open_st.st_dev
                    self._cached_ino = open_st.st_ino
                    self._cached_size = cached_size
                    self._cached_mtime_ns = cached_mtime
                    self._cached_offset = committed_offset
                    self._cached_head = head
                    self._cached_boundary = boundary
                    self._cached_entries = committed_by_id
                    self._cached_bad_lines = committed_bad
        if on_bad_line is not None:
            for _ in range(committed_bad + tail_bad):
                on_bad_line()
        if not tail_entries:
            for entry in committed_by_id.values():
                yield dict(entry)
            return
        visible = dict(committed_by_id)
        for recovery_id, payload in tail_entries:
            visible[recovery_id] = merge_apply_recovery_entry(visible.get(recovery_id), payload)
        for entry in visible.values():
            yield dict(entry)
