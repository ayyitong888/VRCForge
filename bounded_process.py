"""Single-owner subprocess execution with bounded captured output.

The caller supplies the exact executable, argv, cwd, environment, timeout and
Windows creation flags.  This module owns the child and both pipe handles until
exit; on timeout or cancellation it kills the child before returning control.
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
from io import BufferedReader
import subprocess
import time
from threading import Event, Thread
from typing import Callable, Iterator, Mapping, Sequence


@dataclass(frozen=True)
class BoundedProcessResult:
    returncode: int
    stdout: str
    stderr: str
    stdout_truncated: bool
    stderr_truncated: bool


def _observed_chunks(stream: BufferedReader, key: str, on_line: Callable[[str, str], None],
                     fallback_encoding: str) -> Iterator[bytes]:
    def emit(line: bytearray) -> None:
        with suppress(Exception):
            on_line(key, _decode_output(line, fallback_encoding))

    pending = bytearray()
    overlong = previous_cr = False
    while chunk := stream.read1(65536):
        yield chunk
        if previous_cr and chunk.startswith(b"\n"):
            chunk = chunk[1:]
        previous_cr = chunk.endswith(b"\r")
        parts = chunk.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n")
        for index, part in enumerate(parts):
            if len(pending) + len(part) > 65536:
                overlong = True
                pending.clear()
            if not overlong:
                pending.extend(part)
            if index < len(parts) - 1:
                if not overlong:
                    emit(pending)
                pending.clear()
                overlong = False
    if pending:
        emit(pending)


def _drain_tail(stream: BufferedReader, limit: int, output: dict[str, object], key: str,
                on_line: Callable[[str, str], None] | None, fallback_encoding: str) -> None:
    tail = bytearray()
    truncated = False
    try:
        chunks = (iter(lambda: stream.read(65536), b"") if on_line is None
                  else _observed_chunks(stream, key, on_line, fallback_encoding))
        for chunk in chunks:
            if len(chunk) >= limit:
                tail[:] = chunk[-limit:]
                truncated = True
            else:
                overflow = len(tail) + len(chunk) - limit
                if overflow > 0:
                    del tail[:overflow]
                    truncated = True
                tail.extend(chunk)
    finally:
        stream.close()
    output[key] = bytes(tail)
    # A blocking read marks an exact-limit chunk truncated. read1 may split that chunk.
    output[f"{key}_truncated"] = truncated or (on_line is not None and len(tail) == limit <= 65536)


def _decode_output(data: bytes | bytearray, fallback_encoding: str) -> str:
    if fallback_encoding:
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return data.decode(fallback_encoding, errors="replace")
    return data.decode("utf-8", errors="replace")


def run_bounded_process(
    argv: Sequence[str],
    *,
    cwd: str,
    env: Mapping[str, str],
    timeout_seconds: int,
    max_output_bytes: int = 2 * 1024 * 1024,
    creationflags: int = 0,
    fallback_encoding: str = "",
    started: Event | None = None,
    on_line: Callable[[str, str], None] | None = None,
    on_tick: Callable[[], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> BoundedProcessResult:
    """Notify synchronously from each stream's reader. Lines over 64 KiB are omitted from notifications."""
    if not argv or not all(isinstance(item, str) and item for item in argv):
        raise ValueError("Bounded process argv is invalid.")
    if timeout_seconds <= 0 or max_output_bytes <= 0:
        raise ValueError("Bounded process limits are invalid.")
    process = subprocess.Popen(
        list(argv),
        cwd=cwd,
        env=dict(env),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
        creationflags=creationflags,
    )
    if started is not None:
        started.set()
    assert process.stdout is not None and process.stderr is not None
    captured: dict[str, object] = {}
    readers = [
        Thread(target=_drain_tail, name=f"vrcforge-bounded-{key}", daemon=True,
               args=(stream, max_output_bytes, captured, key, on_line, fallback_encoding))
        for key, stream in (("stdout", process.stdout), ("stderr", process.stderr))
    ]
    for reader in readers:
        reader.start()
    try:
        if on_tick is None and cancelled is None:
            returncode = process.wait(timeout=timeout_seconds)
        else:
            deadline = time.monotonic() + timeout_seconds
            while (remaining := deadline - time.monotonic()) > 0:
                if cancelled is not None and cancelled():
                    raise InterruptedError("Process cancelled.")
                try:
                    returncode = process.wait(timeout=min(0.5, remaining))
                    break
                except subprocess.TimeoutExpired:
                    if time.monotonic() >= deadline:
                        raise
                    if on_tick is not None:
                        with suppress(Exception):
                            on_tick()
            else:
                raise subprocess.TimeoutExpired(argv, timeout_seconds)
    except BaseException as exc:
        process.kill()
        process.wait()
        for reader in readers:
            reader.join()
        if isinstance(exc, subprocess.TimeoutExpired):
            raise subprocess.TimeoutExpired(
                list(argv), timeout_seconds, output=captured.get("stdout", b""), stderr=captured.get("stderr", b""),
            ) from exc
        raise
    for reader in readers:
        reader.join()
    return BoundedProcessResult(
        returncode=returncode,
        stdout=_decode_output(bytes(captured.get("stdout", b"")), fallback_encoding),
        stderr=_decode_output(bytes(captured.get("stderr", b"")), fallback_encoding),
        stdout_truncated=bool(captured.get("stdout_truncated")),
        stderr_truncated=bool(captured.get("stderr_truncated")),
    )
