from __future__ import annotations

from backend.providers.turn_model import PlannerTurnMetadata
import hashlib
import math
import time
from backend.context import budget as context_budget
from context_compaction import compaction_provider_error_kind
from runtime_error_schema import runtime_failure_channel


def classify_runtime_compaction_failure(exc: Exception) -> str:
    message = str(exc or "").casefold()
    if message == "insufficient_summary_budget":
        return "insufficient_summary_budget"
    if message == "no_compactable_history":
        return "no_compactable_history"
    if "incomplete_summarizer_input" in message:
        return "incomplete_input"
    if "empty_summary" in message or "schema" in message or "privacy" in message:
        return "schema_privacy"
    if any(marker in message for marker in ("no_reduction", "insufficient_reduction", "still_over_threshold")):
        return "insufficient_reduction"
    provider_class, _ = compaction_provider_error_kind(exc)
    if provider_class != "provider_error":
        return provider_class
    if any(marker in message for marker in ("context", "token", "too large", "oversize")):
        return "size"
    return "unknown"


def bounded_runtime_compaction_integer(value: object, maximum: int) -> int | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return min(maximum, round(number))


def compaction_pause_plan(code: str, message: str) -> dict[str, object]:
    return {
        "planner": "runtime",
        "shellNeeded": False,
        "nextStep": "paused",
        "reason": code,
        **runtime_failure_channel(code, message=message, retryable=False),
    }


def context_pressure_pause_plan() -> dict[str, object]:
    return compaction_pause_plan("context_pressure", "压缩后上下文仍达到自动续跑阈值，本轮已暂停。可手动发送消息继续。")


def _clear_context_window_usage(usage: dict[str, object]) -> None:
    for key in ("lastInputTokens", "lastOutputTokens", "lastTotalTokens", "peakInputTokens",
                "peakTotalTokens", "lastPromptCharacterCount", "lastPromptEstimatedTokens", "lastUsageExact", "windowId"):
        usage.pop(key, None)


def _reset_compacted_context_usage(usage: dict[str, object], summary_digest: str) -> None:
    peak = context_budget.usage_int(usage.get("peakInputTokens"))
    if peak is not None:
        usage["preCompactionPeakInputTokens"] = peak
    _clear_context_window_usage(usage)
    usage["compactionCount"] = int(usage.get("compactionCount") or 0) + 1
    usage["windowId"] = hashlib.sha256(f"{summary_digest}:{time.time_ns()}".encode()).hexdigest()[:16]


def update_context_usage_scope(last_usage_route, work_budget: int, usage: dict[str, object], metadata: PlannerTurnMetadata,
                                context_limit: int | None) -> None:
    previous_route = last_usage_route.get()
    if previous_route and previous_route != metadata.provider_route:
        _clear_context_window_usage(usage)
        usage.pop("nativeContextGuard", None)
        usage.update(provider=metadata.provider, model=metadata.model)
    elif metadata.provider and "provider" not in usage:
        usage.update(provider=metadata.provider, model=metadata.model)
    last_usage_route.set(metadata.provider_route)
    if context_limit is None:
        usage.pop("contextLimit", None)
        usage["workBudgetTokens"] = work_budget
    else:
        usage["contextLimit"] = context_limit
        usage.pop("workBudgetTokens", None)
