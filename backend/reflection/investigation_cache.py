"""Stat-and-boundary-verified incremental cache for investigation journal scans."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from atomic_file_replace import iter_jsonl_generations

_SMALL_FILE_HASH_LIMIT = 8192
_BOUNDARY_BYTES = 64
_MAX_CACHED_PROJECTS = 8


@dataclass(frozen=True, slots=True)
class FileFingerprint:
    path: str
    dev: int
    ino: int
    size: int
    mtime_ns: int
    head: bytes
    tail: bytes


def fingerprint_generations(path: Path) -> tuple[FileFingerprint, ...]:
    """Capture an exact fingerprint for every existing generation of a JSONL journal."""
    fingerprints: list[FileFingerprint] = []
    for part in reversed(iter_jsonl_generations(path)):
        try:
            with part.open("rb") as stream:
                stat = os.fstat(stream.fileno())
                if stat.st_size <= _SMALL_FILE_HASH_LIMIT:
                    head = hashlib.sha256(stream.read()).digest()
                    tail = b""
                else:
                    head = stream.read(_BOUNDARY_BYTES)
                    stream.seek(stat.st_size - _BOUNDARY_BYTES)
                    tail = stream.read(_BOUNDARY_BYTES)
        except FileNotFoundError:
            continue
        fingerprints.append(
            FileFingerprint(
                path=str(part),
                dev=stat.st_dev,
                ino=stat.st_ino,
                size=stat.st_size,
                mtime_ns=stat.st_mtime_ns,
                head=head,
                tail=tail,
            )
        )
    return tuple(fingerprints)


def append_only_resume_offset(
    previous_fps: tuple[FileFingerprint, ...],
    previous_boundary: tuple[int, bytes],
    current_fps: tuple[FileFingerprint, ...],
) -> int | None:
    """Return the byte offset to resume reading the active generation, or None for full scan."""
    if not current_fps:
        return 0 if not previous_fps else None
    if previous_fps == current_fps:
        return current_fps[-1].size
    if not previous_fps or len(previous_fps) != len(current_fps):
        return None
    if previous_fps[:-1] != current_fps[:-1]:
        return None
    prev_active, curr_active = previous_fps[-1], current_fps[-1]
    prev_offset, prev_tail = previous_boundary
    if (
        prev_offset < 0
        or prev_active.path != curr_active.path
        or prev_active.dev != curr_active.dev
        or prev_active.ino != curr_active.ino
        or curr_active.size < prev_offset
    ):
        return None
    if prev_offset == 0:
        return 0
    try:
        with Path(curr_active.path).open("rb") as stream:
            length = min(prev_offset, _BOUNDARY_BYTES)
            stream.seek(prev_offset - length)
            if stream.read(length) != prev_tail:
                return None
    except OSError:
        return None
    return prev_offset


def iter_jsonl_rows(
    path: Path,
    *,
    yield_check: Callable[[], None],
    resume_offset: int | None = None,
    boundary_out: dict[str, tuple[int, bytes]] | None = None,
) -> Iterator[dict[str, Any]]:
    """Yield parsed JSON dict rows oldest-first, optionally resuming the active generation."""
    parts = [part for part in reversed(iter_jsonl_generations(path)) if part.exists()]
    if not parts:
        if boundary_out is not None:
            boundary_out["value"] = (0, b"")
        return
    if resume_offset is not None:
        parts = [parts[-1]]
    last_index = len(parts) - 1
    for index, part in enumerate(parts):
        start = resume_offset if (resume_offset is not None and index == last_index) else 0
        with part.open("rb") as stream:
            stream.seek(start)
            offset = start
            ended_newline = True
            for raw in stream:
                yield_check()
                ended_newline = raw.endswith((b"\n", b"\r"))
                offset += len(raw)
                text = raw.decode("utf-8")
                if text.strip():
                    row = json.loads(text)
                    if isinstance(row, dict):
                        yield row
            if index == last_index and boundary_out is not None:
                if offset == 0:
                    boundary_out["value"] = (0, b"")
                elif ended_newline:
                    length = min(offset, _BOUNDARY_BYTES)
                    stream.seek(offset - length)
                    boundary_out["value"] = (offset, stream.read(length))
                else:
                    boundary_out["value"] = (-1, b"")


@dataclass(slots=True)
class CachedInternalInvestigations:
    progress_fps: tuple[FileFingerprint, ...]
    questions_fps: tuple[FileFingerprint, ...]
    questions_boundary: tuple[int, bytes]
    runs_fps: tuple[FileFingerprint, ...]
    runs_boundary: tuple[int, bytes]
    by_session: dict[str, list[dict[str, Any]]]
    questions: dict[str, dict[str, Any]]
    consumed_inputs: dict[str, set[str]]


class InvestigationJournalCache:
    """Process-local LRU cache for per-project investigation journal state."""

    def __init__(self, max_entries: int = _MAX_CACHED_PROJECTS) -> None:
        self._lock = threading.Lock()
        self._max_entries = max_entries
        self._entries: OrderedDict[tuple[str, str, str, str], CachedInternalInvestigations] = OrderedDict()

    def get(self, key: tuple[str, str, str, str]) -> CachedInternalInvestigations | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                self._entries.move_to_end(key)
            return entry

    def put(self, key: tuple[str, str, str, str], entry: CachedInternalInvestigations) -> None:
        with self._lock:
            self._entries[key] = entry
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def load_or_scan(
        self,
        *,
        project_key: str,
        progress_path: Path,
        questions_path: Path,
        runs_path: Path,
        yield_check: Callable[[], None],
        load_progress: Callable[[Iterator[dict[str, Any]]], dict[str, list[dict[str, Any]]]],
        apply_question: Callable[[dict[str, Any], dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]], bool],
        apply_run: Callable[[dict[str, Any], dict[str, list[dict[str, Any]]], dict[str, set[str]], dict[str, set[str]]], None],
    ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, set[str]]]:
        """Return fresh per-project journal work state using exact-match or append-only reuse."""
        cache_key = (project_key, str(progress_path), str(questions_path), str(runs_path))
        progress_fps = fingerprint_generations(progress_path)
        cached = self.get(cache_key)
        if cached is not None and cached.progress_fps == progress_fps and not cached.by_session:
            return {}, {}

        if cached is not None and cached.progress_fps == progress_fps:
            questions_fps = fingerprint_generations(questions_path)
            runs_fps = fingerprint_generations(runs_path)
            if cached.questions_fps == questions_fps and cached.runs_fps == runs_fps:
                return copy.deepcopy(cached.by_session), copy.deepcopy(cached.consumed_inputs)
            q_offset = append_only_resume_offset(cached.questions_fps, cached.questions_boundary, questions_fps)
            r_offset = append_only_resume_offset(cached.runs_fps, cached.runs_boundary, runs_fps)
            if q_offset is not None and r_offset is not None:
                by_session = copy.deepcopy(cached.by_session)
                questions = copy.deepcopy(cached.questions)
                consumed_inputs = copy.deepcopy(cached.consumed_inputs)
                q_boundary: dict[str, tuple[int, bytes]] = {"value": cached.questions_boundary}
                added_links = False
                if cached.questions_fps != questions_fps:
                    for row in iter_jsonl_rows(
                        questions_path, yield_check=yield_check, resume_offset=q_offset, boundary_out=q_boundary,
                    ):
                        added_links |= apply_question(row, by_session, questions)
                if not added_links:
                    r_boundary: dict[str, tuple[int, bytes]] = {"value": cached.runs_boundary}
                    if cached.runs_fps != runs_fps:
                        linked_inputs = {
                            session: set().union(*(work["feedbackRefs"] for work in works))
                            for session, works in by_session.items()
                        }
                        for event in iter_jsonl_rows(
                            runs_path, yield_check=yield_check, resume_offset=r_offset, boundary_out=r_boundary,
                        ):
                            apply_run(event, by_session, consumed_inputs, linked_inputs)
                    self.put(
                        cache_key,
                        CachedInternalInvestigations(
                            progress_fps=progress_fps,
                            questions_fps=questions_fps,
                            questions_boundary=q_boundary["value"],
                            runs_fps=runs_fps,
                            runs_boundary=r_boundary["value"],
                            by_session=copy.deepcopy(by_session),
                            questions=copy.deepcopy(questions),
                            consumed_inputs=copy.deepcopy(consumed_inputs),
                        ),
                    )
                    return by_session, consumed_inputs

        by_session = load_progress(iter_jsonl_rows(progress_path, yield_check=yield_check))
        if not by_session:
            self.put(
                cache_key,
                CachedInternalInvestigations(
                    progress_fps=progress_fps,
                    questions_fps=(),
                    questions_boundary=(0, b""),
                    runs_fps=(),
                    runs_boundary=(0, b""),
                    by_session={},
                    questions={},
                    consumed_inputs={},
                ),
            )
            return {}, {}

        questions_fps = fingerprint_generations(questions_path)
        runs_fps = fingerprint_generations(runs_path)
        questions = {}
        q_boundary = {"value": (0, b"")}
        for row in iter_jsonl_rows(questions_path, yield_check=yield_check, boundary_out=q_boundary):
            apply_question(row, by_session, questions)
        consumed_inputs: dict[str, set[str]] = {session: set() for session in by_session}
        linked_inputs = {
            session: set().union(*(work["feedbackRefs"] for work in works))
            for session, works in by_session.items()
        }
        r_boundary = {"value": (0, b"")}
        for event in iter_jsonl_rows(runs_path, yield_check=yield_check, boundary_out=r_boundary):
            apply_run(event, by_session, consumed_inputs, linked_inputs)
        self.put(
            cache_key,
            CachedInternalInvestigations(
                progress_fps=progress_fps,
                questions_fps=questions_fps,
                questions_boundary=q_boundary["value"],
                runs_fps=runs_fps,
                runs_boundary=r_boundary["value"],
                by_session=copy.deepcopy(by_session),
                questions=copy.deepcopy(questions),
                consumed_inputs=copy.deepcopy(consumed_inputs),
            ),
        )
        return by_session, consumed_inputs
