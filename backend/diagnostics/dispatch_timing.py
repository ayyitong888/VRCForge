"""Monotonic splits for one dispatch or provider worker, never a live event."""
from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar


class DispatchClock:
    def __init__(self) -> None:
        self.reset(time.perf_counter())

    def reset(self, start: float) -> None:
        self._last = start
        self._elapsed: dict[str, float] = {}
        self._nested: list[tuple[str, float]] = []
        self.included: dict[str, dict[str, float]] = {}

    def mark(self, name: str, now: float | None = None) -> None:
        end = time.perf_counter() if now is None else now
        self._elapsed[name] = self._elapsed.get(name, 0.0) + (end - self._last)
        for operation, elapsed in self._nested:
            cost = self.included.setdefault(f"{name}.{operation}", {"count": 0, "ms": 0.0})
            cost["count"] += 1
            cost["ms"] = round(cost["ms"] + elapsed * 1000, 3)
        self._nested.clear()
        self._last = end

    def milliseconds(self) -> dict[str, float]:
        return {key: round(seconds * 1000, 3) for key, seconds in self._elapsed.items()}


_dispatch: ContextVar[DispatchClock | None] = ContextVar("dispatch_clock", default=None)


@contextmanager
def dispatch_clock():
    clock = DispatchClock()
    token = _dispatch.set(clock)
    try:
        yield clock
    finally:
        _dispatch.reset(token)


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
