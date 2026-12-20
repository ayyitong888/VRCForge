"""One private, non-interactive AST reader per shell service."""

import os
import subprocess
import threading
import time
from base64 import b64encode
from concurrent.futures import Future
from typing import Callable
from weakref import finalize

from backend.desktop.agent_shell_process_supervisor import build_shell_environment


def _dispose(child):
    if child.poll() is None:
        child.kill()
    child.wait()
    child.stdin.close()
    child.stdout.close()


class ParserWorker:
    def __init__(self):
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._child = None

    def _stop(self):
        if self._child is not None:
            self._dispose()
            self._child = None

    def close(self):
        self._closed.set()
        with self._lock:
            self._stop()

    def request(self, executable: str, script: str, command: str, resolve_paths: bool,
                cancelled: Callable[[], bool]) -> bytes:
        deadline = time.monotonic() + 10

        def check():
            if self._closed.is_set() or cancelled():
                raise subprocess.SubprocessError("PowerShell syntax inspection cancelled")
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(executable, 10)

        while not self._lock.acquire(timeout=0.05):
            check()
        try:
            check()
            if self._child is not None and self._child.poll() is not None:
                self._stop()
            if self._child is None:
                # Only inherited anonymous pipe endpoints can submit input.
                # Never pin a user workspace as the resident process directory.
                self._child = subprocess.Popen(
                    [executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    env=build_shell_environment(dict(os.environ), {}),
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                self._dispose = finalize(self, _dispose, self._child)
            child = self._child
            response = Future()
            frame = (b"1" if resolve_paths else b"0") + b64encode(command.encode()) + b"\n"

            def exchange():
                try:
                    child.stdin.write(frame)
                    child.stdin.flush()
                    response.set_result(child.stdout.readline())
                except Exception as exc:
                    response.set_exception(exc)

            # A large write can block as well as a read. Kill the child before
            # joining on cancellation so no late reply reaches another caller.
            reader = threading.Thread(target=exchange, daemon=True)
            reader.start()
            try:
                while not response.done():
                    reader.join(0.05)
                    check()
                line = response.result()
                if not line:
                    raise subprocess.SubprocessError("PowerShell parser closed its output")
                return line
            except BaseException:
                self._stop()
                raise
            finally:
                reader.join()
        finally:
            self._lock.release()
