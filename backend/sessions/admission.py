"""Idle queries over the runtime owner’s shared state condition."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from threading import Condition

from backend.tools.contracts import AgentGatewayError


@contextmanager
def runtime_session_idle_guard(
    condition: Condition,
    session_busy: Callable[[str], bool],
    session_id: str,
    timeout_seconds: float | None = None,
) -> Iterator[None]:
    """Wait without holding the shared lock, then reserve idle state for local cleanup."""
    deadline = None if timeout_seconds is None else time.monotonic() + max(0.0, timeout_seconds)
    with condition:
        while session_busy(session_id):
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                raise AgentGatewayError("The runtime session is still stopping.", status_code=409)
            condition.wait(remaining)
        yield


def wait_runtime_session_idle(
    condition: Condition,
    session_busy: Callable[[str], bool],
    accepting: Callable[[], bool],
    session_id: str,
    *,
    cancelled: Callable[[], bool] | None = None,
) -> bool:
    """Existing continuation workers wait before claiming durable parent delivery."""
    with condition:
        while session_busy(session_id):
            if not accepting() or (cancelled and cancelled()):
                return False
            condition.wait(0.1 if cancelled else None)
        return accepting() and not (cancelled and cancelled())
