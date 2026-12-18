"""Segmented timing helpers for archive/shell checkpoints and stat-cached recovery reads."""
from __future__ import annotations

import hashlib
import json
import threading
import time
import zipfile
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any, BinaryIO


_DEFAULT_ZIPFILE_WRITE = zipfile.ZipFile.write


def ms(seconds: float) -> float:
    """Convert elapsed seconds to rounded non-negative milliseconds."""
    return round(max(0.0, seconds) * 1000.0, 3)


def stream_file_to_zip(
    archive: zipfile.ZipFile,
    source: Path,
    relative: str,
    *,
    compress_type: int,
    compresslevel: int = 1,
    chunk_size: int = 1024 * 1024,
) -> tuple[int, float, float]:
    """Stream one regular file into an open ZipFile and return (bytes, read_s, compress_s)."""
    t0 = time.perf_counter()
    zinfo = zipfile.ZipInfo.from_file(source, relative, strict_timestamps=False)
    zinfo.compress_type = compress_type
    if hasattr(zinfo, "compress_level"):
        zinfo.compress_level = compresslevel
    else:
        zinfo._compresslevel = compresslevel  # type: ignore[attr-defined]
    force_zip64 = zinfo.file_size > zipfile.ZIP64_LIMIT
    read_s = time.perf_counter() - t0
    compress_s = 0.0
    total_bytes = 0

    t_open_src = time.perf_counter()
    with source.open("rb") as src:
        read_s += time.perf_counter() - t_open_src
        t_open_dst = time.perf_counter()
        dest = archive.open(zinfo, "w", force_zip64=force_zip64)
        compress_s += time.perf_counter() - t_open_dst
        try:
            while True:
                t_read = time.perf_counter()
                chunk = src.read(chunk_size)
                read_s += time.perf_counter() - t_read
                if not chunk:
                    break
                total_bytes += len(chunk)
                t_write = time.perf_counter()
                dest.write(chunk)
                compress_s += time.perf_counter() - t_write
        finally:
            t_close = time.perf_counter()
            dest.close()
            compress_s += time.perf_counter() - t_close

    return total_bytes, read_s, compress_s


def archive_sources_to_zip(
    archive: zipfile.ZipFile,
    sources: Iterable[tuple[Path, str]],
    *,
    originals: Mapping[str, tuple[Any, ...]],
    stored_suffixes: frozenset[str] | set[str],
    compresslevel: int = 1,
) -> tuple[int, int, dict[str, Any], float, float, float]:
    """Iterate and stream archive sources while timing generator walk, read, and compress phases."""
    file_count = total_bytes = 0
    walk_s = read_s = compress_s = 0.0
    references: dict[str, Any] = {}
    iterator = iter(sources)
    while True:
        t_walk = time.perf_counter()
        try:
            source, relative = next(iterator)
        except StopIteration:
            walk_s += time.perf_counter() - t_walk
            break
        walk_s += time.perf_counter() - t_walk
        if relative in originals:
            references[relative] = originals[relative][0]
            file_count += 1
            continue
        compress_type = (
            zipfile.ZIP_STORED
            if source.suffix.casefold() in stored_suffixes
            else zipfile.ZIP_DEFLATED
        )
        if type(archive).write is not _DEFAULT_ZIPFILE_WRITE:
            t_write = time.perf_counter()
            archive.write(source, relative, compress_type=compress_type, compresslevel=compresslevel)
            compress_s += time.perf_counter() - t_write
            file_count += 1
            total_bytes += source.stat().st_size
            continue
        written, r_s, c_s = stream_file_to_zip(
            archive,
            source,
            relative,
            compress_type=compress_type,
            compresslevel=compresslevel,
        )
        read_s += r_s
        compress_s += c_s
        file_count += 1
        total_bytes += written
    return file_count, total_bytes, references, walk_s, read_s, compress_s


def read_and_hash_file_timed(
    path: Path,
    stat_key_fn: Callable[[Path], tuple[int, int, int, int]],
    out: BinaryIO | None = None,
    *,
    chunk_size: int = 1024 * 1024,
) -> tuple[str, int, tuple[int, int, int, int], float, float, float, float]:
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


def read_shell_stat_before(archive: zipfile.ZipFile, before: Mapping[str, str]) -> dict[str, tuple[int, int, int, int]]:
    if SHELL_STAT_BEFORE not in archive.NameToInfo:
        return {}
    raw = json.loads(archive.read(SHELL_STAT_BEFORE))
    if not isinstance(raw, dict) or any(
        name not in before or not isinstance(row, list) or len(row) != 4
        or any(type(value) is not int for value in row)
        for name, row in raw.items()
    ):
        raise ValueError("Shell checkpoint contains an invalid file stat manifest.")
    return {name: (row[0], row[1], row[2], row[3]) for name, row in raw.items()}


def collect_shell_after_state(
    entries: Iterable[tuple[str, Path, bool]],
    before: Mapping[str, str],
    step_before: Mapping[str, str | None],
    stat_before: Mapping[str, tuple[int, int, int, int]],
    *,
    stat_key_fn: Callable[[Path], tuple[int, int, int, int]],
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
        unchanged = expected_digest is not None and expected_stat is not None and stat_key_fn(path) == expected_stat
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


class StatCachedApplyRecoveryReader:
    """Stat-keyed cache for reading apply-recoveries.jsonl without redundant reparsing."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cached_key: tuple[str, int, int, int, int] | None = None
        self._cached_entries: tuple[dict[str, Any], ...] = ()
        self._cached_bad_lines: int = 0

    def iter_entries(
        self,
        path: Path,
        *,
        schema: str,
        on_bad_line: Callable[[], None] | None = None,
    ) -> Iterator[dict[str, Any]]:
        try:
            st = path.stat()
        except FileNotFoundError:
            return
        key = (str(path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
        with self._lock:
            if self._cached_key == key:
                entries = self._cached_entries
                bad_lines = self._cached_bad_lines
                cached = True
            else:
                entries = ()
                bad_lines = 0
                cached = False
        if cached:
            if on_bad_line is not None:
                for _ in range(bad_lines):
                    on_bad_line()
            for entry in entries:
                yield dict(entry)
            return

        parsed: list[dict[str, Any]] = []
        bad_count = 0
        try:
            handle = path.open("rb")
        except FileNotFoundError:
            return
        with handle:
            for index, line in enumerate(handle):
                if not line.strip():
                    continue
                try:
                    payload = json.loads(line.decode("utf-8-sig" if index == 0 else "utf-8"))
                    if not isinstance(payload, dict) or payload.get("schema") != schema:
                        raise ValueError("Invalid recovery record")
                    if "status" in payload and not isinstance(payload["status"], str):
                        raise ValueError("Recovery status must be text")
                except (ValueError, RecursionError):
                    bad_count += 1
                    continue
                parsed.append(payload)
        try:
            after_st = path.stat()
            after_key = (str(path), after_st.st_dev, after_st.st_ino, after_st.st_size, after_st.st_mtime_ns)
        except FileNotFoundError:
            after_key = None
        if after_key == key:
            with self._lock:
                self._cached_key = key
                self._cached_entries = tuple(parsed)
                self._cached_bad_lines = bad_count
        if on_bad_line is not None:
            for _ in range(bad_count):
                on_bad_line()
        for entry in parsed:
            yield dict(entry)
