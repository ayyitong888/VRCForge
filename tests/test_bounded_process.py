from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from bounded_process import run_bounded_process


def test_bounded_process_caps_each_output_stream(tmp_path: Path) -> None:
    result = run_bounded_process(
        [sys.executable, "-c", "import sys;sys.stdout.write('A'*5000);sys.stderr.write('B'*4000)"],
        cwd=str(tmp_path),
        env={"SystemRoot": os.environ.get("SystemRoot", "")},
        timeout_seconds=10,
        max_output_bytes=1024,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0
    assert result.stdout == "A" * 1024
    assert result.stderr == "B" * 1024
    assert result.stdout_truncated is True
    assert result.stderr_truncated is True


def test_bounded_process_kills_owned_child_on_timeout(tmp_path: Path) -> None:
    with pytest.raises(subprocess.TimeoutExpired):
        run_bounded_process(
            [sys.executable, "-c", "import time;time.sleep(10)"],
            cwd=str(tmp_path),
            env={"SystemRoot": os.environ.get("SystemRoot", "")},
            timeout_seconds=1,
            max_output_bytes=1024,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )


def test_bounded_process_stops_a_running_child_on_cancellation(tmp_path):
    ready = tmp_path / "ready"
    with pytest.raises(InterruptedError):
        _run(tmp_path, "import pathlib,time; pathlib.Path('ready').touch(); time.sleep(30)",
             timeout_seconds=5, cancelled=ready.exists)


def _run(tmp_path, script, **options):
    return run_bounded_process(
        [sys.executable, "-c", script], cwd=str(tmp_path),
        env={"SystemRoot": os.environ.get("SystemRoot", "")},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **options,
    )


def test_callbacks_release_child_before_exit_and_preserve_split_lines(tmp_path):
    script = r"""
import os, pathlib, time
os.write(1, b'opening\r')
while not pathlib.Path('stdout-ready').exists():
    time.sleep(0.01)
os.write(1, b'\n\xe7')
os.write(2, b'ready\n')
while not pathlib.Path('stderr-ready').exists():
    time.sleep(0.01)
os.write(1, b'\x8c\xab\n\nlast')
os.write(2, b'caf\xe9')
"""
    lines = {"stdout": [], "stderr": []}

    def receive(stream, line):
        lines[stream].append(line)
        if line in ("opening", "ready"):
            (tmp_path / f"{stream}-ready").touch()
            raise RuntimeError("observer failed")

    stdout = "opening\r\n猫\n\nlast"
    result = _run(tmp_path, script, timeout_seconds=8, max_output_bytes=len(stdout.encode()),
                  fallback_encoding="cp1252", on_line=receive)
    assert result.returncode == 0
    assert lines == {"stdout": ["opening", "猫", "", "last"], "stderr": ["ready", "café"]}
    assert result.stdout == stdout and result.stderr == "ready\ncafé"
    assert result.stdout_truncated and not result.stderr_truncated


def test_line_limit_discards_whole_overlong_lines_and_preserves_capture(tmp_path):
    script = r"import os; os.write(1, b'a'*65536 + b'\n' + b'b'*200000 + b'\nnext\n' + b'x'*200000)"
    lines = []
    result = _run(tmp_path, script, timeout_seconds=8, max_output_bytes=32,
                  on_line=lambda stream, line: lines.append((stream, line)))
    assert lines == [("stdout", "a" * 65536), ("stdout", "next")]
    assert result.stdout == "x" * 32 and result.stdout_truncated
    assert result == _run(tmp_path, script, timeout_seconds=8, max_output_bytes=32)


def test_subscribed_timeout_preserves_byte_tails_and_delivers_final_line(tmp_path):
    lines = []
    script = r"import os,time; os.write(1, b'running\n'); os.write(2, b'partial'); time.sleep(20)"
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        _run(tmp_path, script, timeout_seconds=1, max_output_bytes=4,
             on_line=lambda stream, line: lines.append((stream, line)))
    assert caught.value.output == b"ing\n" and caught.value.stderr == b"tial"
    assert sorted(lines) == [("stderr", "partial"), ("stdout", "running")]


def test_wait_thread_ticks_during_silent_child_and_ignores_observer_errors(tmp_path):
    script = "import pathlib,time\nwhile not pathlib.Path('release').exists(): time.sleep(0.01)\nprint('done')"
    caller = threading.get_ident()
    ticks = []

    def observe():
        ticks.append(threading.get_ident())
        if len(ticks) == 2:
            (tmp_path / "release").touch()
        raise RuntimeError("display unavailable")

    result = _run(tmp_path, script, timeout_seconds=5, on_tick=observe)
    assert result.returncode == 0 and result.stdout.strip() == "done"
    assert len(ticks) >= 2 and set(ticks) == {caller}


def test_tick_failure_keeps_original_timeout_and_captured_output(tmp_path):
    ticks = []

    def observe():
        ticks.append(time.monotonic())
        time.sleep(0.3)
        raise RuntimeError("observation failed")

    script = "import os,time; os.write(2,b'waiting'); time.sleep(3)"
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        _run(tmp_path, script, timeout_seconds=1, on_tick=observe)
    assert len(ticks) == 1
    assert caught.value.timeout == 1 and caught.value.stderr == b"waiting"
