"""Monotonic splits for one dispatch or provider worker, never a live event."""
from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar


class DispatchClock:
    def __init__(self, origin: float | None = None) -> None:
        start = time.perf_counter()
        self.origin = start if origin is None else origin
        self.reset(start)

    def reset(self, start: float) -> None:
        self._last = start
        self._elapsed: dict[str, float] = {}
        self._nested: list[tuple[str, float]] = []
        self.included: dict[str, dict[str, float]] = {}
        self.intervals: dict[str, list[list[float]]] = {}
        self.job_waits: list[dict] = []

    def offset(self, now: float) -> float:
        return round((now - self.origin) * 1000, 3)

    def interval(self, name: str, start: float) -> None:
        self.intervals.setdefault(name, []).append([self.offset(start), self.offset(time.perf_counter())])

    def tool_timing(self) -> dict:
        """Inclusive [start, end] pairs share the owner's clock. Union overlapping work."""
        costs = {}
        self._include(costs, "")
        return {**({"intervalsMs": self.intervals} if self.intervals else {}),
                **({"jobWaits": self.job_waits} if self.job_waits else {}),
                **({"includedCosts": costs} if costs else {})}

    def mark(self, name: str, now: float | None = None) -> None:
        end = time.perf_counter() if now is None else now
        self._elapsed[name] = self._elapsed.get(name, 0.0) + (end - self._last)
        self._include(self.included, f"{name}.")
        self._last = end

    def _include(self, costs: dict, prefix: str) -> None:
        for operation, elapsed in self._nested:
            cost = costs.setdefault(prefix + operation, {"count": 0, "ms": 0.0})
            cost["count"] += 1
            cost["ms"] = round(cost["ms"] + elapsed * 1000, 3)
        self._nested.clear()

    def milliseconds(self) -> dict[str, float]:
        return {key: round(seconds * 1000, 3) for key, seconds in self._elapsed.items()}


_dispatch: ContextVar[DispatchClock | None] = ContextVar("dispatch_clock", default=None)


@contextmanager
def dispatch_clock(origin: float | None = None):
    clock = DispatchClock(origin)
    token = _dispatch.set(clock)
    try:
        yield clock
    finally:
        _dispatch.reset(token)


def approval_timing() -> dict:
    """Apply can run in another request, long after a turn has returned."""
    clock = _dispatch.get()
    if clock is None:
        return {}
    return {"clock": "monotonic_apply_ms", "eventReadyMs": clock.offset(time.perf_counter()),
            **clock.tool_timing()}


@contextmanager
def tool_interval(name: str):
    clock = _dispatch.get()
    if clock is None:
        yield
        return
    start = time.perf_counter()
    try:
        yield
    finally:
        clock.interval(name, start)


@contextmanager
def job_wait(kind: str, job_id: str | None):
    """Client blocking interval only. A Core submission can return another pending job."""
    clock = _dispatch.get()
    if clock is None:
        yield
        return
    start = clock.offset(time.perf_counter())
    try:
        yield
    finally:
        clock.job_waits.append({"kind": kind, "jobId": job_id, "startMs": start,
                                "endMs": clock.offset(time.perf_counter())})


def mark(name: str) -> None:
    clock = _dispatch.get()
    if clock is not None:
        clock.mark(name)


@contextmanager
def included_cost(operation: str):
    """Attribute repeated work to its enclosing split without adding time twice."""
    clock = _dispatch.get()
    if clock is None:
        yield
        return
    start = time.perf_counter()
    try:
        yield
    finally:
        clock._nested.append((operation, time.perf_counter() - start))
