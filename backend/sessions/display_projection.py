"""Shared display selection for live and archived chat timelines."""
from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from chat_resource_image import public_capture_previews


def timeline_preview_indices(timeline: list, limit: int, *, tail=False) -> list[int]:
    if len(timeline) <= limit:
        return list(range(len(timeline)))

    ordinary = deque(maxlen=limit)
    captures = deque(maxlen=limit)
    earlier_captures = deque(maxlen=8)
    issues = deque(maxlen=limit)
    last_final = None
    for index, item in enumerate(timeline):
        if not isinstance(item, Mapping):
            continue
        kind = item.get("kind")
        payload = item.get("payload") if isinstance(item.get("payload"), Mapping) else {}
        if kind == "assistant" and payload.get("phase") == "final_answer":
            last_final = index
        if kind == "tool_result" and (payload.get("status") in ("partial", "unknown", "rollback_failed", "blocked")
                                      or payload.get("correctionForActionId")):
            issues.append(index)
        elif kind == "tool_result" and (payload.get("captures") if tail else public_capture_previews(payload)):
            # Tail rows already contain public previews. Reserve some space for
            # older images without displacing the final answer or unresolved work.
            if tail and index < len(timeline) - limit:
                earlier_captures.append(index)
            else:
                captures.append(index)
        elif tail or len(ordinary) < limit:
            ordinary.append(index)
    # Keep the last answer and outstanding receipts ahead of screenshots and
    # normal activity. Both previews can be expanded from the original ledger.
    indices = {last_final} if last_final is not None else set()
    for group in (reversed(issues), reversed(captures), reversed(earlier_captures), reversed(ordinary) if tail else ordinary):
        for index in group:
            if len(indices) == limit:
                break
            indices.add(index)
    return sorted(indices)


def _timestamp(value: object) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip()).timestamp()
    except (ValueError, OSError, OverflowError):
        return None


def apply_timeline_span_metadata(events: list[dict[str, Any]], info: dict[str, Any], result: dict[str, Any]) -> None:
    """Recover the displayed duration before a long timeline is reduced to its preview."""
    start = _timestamp(info.get("startedAt"))
    end = _timestamp(info.get("completedAt"))
    for event in events:
        value = event.get("timestamp")
        moment = _timestamp(value)
        if moment is None:
            continue
        if start is None or moment < start:
            start = moment
            info["startedAt"] = value
        if end is None or moment > end:
            end = moment
            info["completedAt"] = value
    if start is not None and end is not None and end >= start:
        seconds = round(end - start)
        stored = result.get("elapsedSeconds")
        if type(stored) not in (int, float) or seconds > stored:
            result["elapsedSeconds"] = seconds
