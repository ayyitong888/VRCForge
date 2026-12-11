"""Content-free cache statistics for the active model in each chat."""
from __future__ import annotations

from collections import deque
from typing import Any, Mapping


def _empty():
    return dict(requestCount=0, coveredRequestCount=0, inputTokens=0, cacheReadTokens=0)


def _add(totals, sample):
    totals["requestCount"] += 1
    size, hit = sample["inputTokens"], sample["cacheReadTokens"]
    if size is not None and hit is not None and 0 <= hit <= size:
        totals["coveredRequestCount"] += 1
        totals["inputTokens"] += size
        totals["cacheReadTokens"] += hit


class CacheUsage:
    def __init__(self):
        self._active = {}
        self._stats = {}

    def record(self, row: Mapping[str, Any], usage: dict) -> None:
        session, phase = row.get("sessionId"), row.get("runtimePhase")
        if not isinstance(session, str) or not session:
            return
        if phase == "compaction":
            if row.get("status") != "failed":
                self._active.pop(session, None)
            return
        if phase not in ("planner", "native"):
            return
        key = (session, str(row.get("provider", "")), str(row.get("model", "")))
        if key not in self._stats:
            self._stats[key] = (_empty(), deque(maxlen=10), [])
        steady, recent, requests = self._stats[key]
        turn = row.get("turnId")
        if requests and turn != requests[-1][0]:
            requests.clear()
        ordinal = row.get("requestOrdinal")
        sample = {"ordinal": ordinal if type(ordinal) is int else len(requests) + 1,
                  "inputTokens": usage["inputTokens"], "cacheReadTokens": usage["cacheReadTokens"]}
        requests.append((turn, sample))
        if self._active.get(session) == key:
            _add(steady, sample)
            recent.append(sample)
        if row.get("status") != "failed":
            self._active[session] = key

    def snapshot(self, context: Mapping[str, Any]) -> dict | None:
        key = tuple(context.get(name, "") for name in ("sessionId", "provider", "model"))
        if key not in self._stats:
            return None
        steady, recent, requests = self._stats[key]
        if not requests or requests[-1][0] != context.get("turnId"):
            return None
        if context.get("requestOrdinal") and requests[-1][1]["ordinal"] != context["requestOrdinal"]:
            return None
        window = _empty()
        for sample in recent:
            _add(window, sample)
        return {"steady": steady.copy(), "recent": window,
                "requests": [sample.copy() for _, sample in requests]}
