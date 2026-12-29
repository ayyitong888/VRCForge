from __future__ import annotations

import json
import re
from typing import Any, Callable, Mapping

from backend.common.values import ensure_dict
from backend.context import attachments as context_attachments
from backend.context import instructions as context_instructions
from backend.context.settled_history import project_settled_history
from backend.context.tool_history import project_tool_history


def usage_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float) and value.is_integer():
        return max(0, int(value))
    if isinstance(value, str) and value.strip().isdigit():
        return max(0, int(value.strip()))
    return None


def nonnegative_usage_int(value: object) -> int | None:
    """Accept cache-write counts only as genuine non-negative integers."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    return None


_JSON_ESCAPE_PAIR = re.compile(r'\\["\\]')
_CJK_RUN = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff]+")


def estimate_runtime_context_tokens(text: str) -> int:
    """Conservative dependency-free estimate for unsampled prompt deltas."""
    text = str(text or "")
    # Each escaped quote or backslash decodes to one character instead of two.
    quarter_tokens = len(text) - sum(1 for _ in _JSON_ESCAPE_PAIR.finditer(text))
    if not text.isascii():
        # len already counted every code point once; CJK characters weigh three.
        quarter_tokens += 2 * sum(run.end() - run.start() for run in _CJK_RUN.finditer(text))
    return (quarter_tokens + 3) // 4


def native_request_projection(request):
    # The dispatch registry never travels to the provider, even when every
    # directory entry has a local permission and receipt attribution.
    return _native_measurement_projection({k: v for k, v in request.items() if k != "_requestMetadata"})


def _native_measurement_projection(value: object) -> object:
    """Keep native request shape while excluding inline image bytes from estimates."""
    if isinstance(value, str):
        if value.startswith("data:image/") and "," in value:
            return value.split(",", 1)[0] + ",<image-payload-omitted>"
        if value.startswith("data:") and ";base64," in value:
            return value.split(",", 1)[0] + ",<file-payload-omitted>"
        return value
    if isinstance(value, list):
        return [_native_measurement_projection(item) for item in value]
    if isinstance(value, Mapping):
        return {
            key: _native_measurement_projection(item)
            for key, item in value.items()
        }
    return value


RUNTIME_CONTEXT_COMPACTION_SCHEMA = "vrcforge.runtime_context_compaction.v1"
RUNTIME_CONTEXT_COMPACTION_TRIGGER_RATIO = 0.85
RUNTIME_CONTEXT_COMPACTION_HARD_RATIO = 0.95
DEFAULT_RUNTIME_WORK_BUDGET_TOKENS = 128_000


def _native_work_limit(work_budget, window_trigger, session_id):
    # Allow one budget for recent results and another for the rest of the
    # request. Smaller windows already compact before that point.
    return 2 * work_budget if session_id and 0 < 2 * work_budget < window_trigger else None


def project_native_history(metadata, work_budget, messages, *, session_id, **options):
    """Use the same recoverable history for preflight and the provider request."""
    # A scoped receipt can be recovered even when the window itself is
    # smaller than the separate large-window working limit.
    shortened = 0
    if session_id:
        messages, shortened = project_tool_history(messages, work_budget, estimate_runtime_context_tokens)
    projected = context_instructions.project_provider_history(metadata, messages, **options)
    if session_id:
        settled, retired = project_settled_history(projected, work_budget, estimate_runtime_context_tokens)
        if settled is not projected and metadata.provider == "deepseek" and metadata.thinking_level != "none":
            settled = context_instructions.quote_tool_history_without_reasoning(settled)
        projected = settled
        shortened += retired
    return projected, shortened


def native_context_guard(
    metadata, work_budget,
    request: Mapping[str, object],
    *,
    context_usage: Mapping[str, object] | None = None,
    prior_measurement: Mapping[str, object] | None = None,
    handoff_snapshot: dict[str, Any] | None = None,
    resume_read_projection: Callable[..., dict[str, Any]] | None = None,
    related_context: Mapping[str, Any] | None = None,
    messages_projected: bool = False,
    shortened_tool_results: int = 0,
    session_id: str | None = None,
) -> dict[str, object]:
    """Measure one serialized native request against the active input budget.

    The limit is deliberately read only from ``bind_turn`` metadata. A
    client-supplied ``_contextCompactionLimit`` is never accepted here.
    This guard does not compact or mutate native messages.
    """
    context_limit = usage_int(metadata.verified_context_limit) or None
    trigger_tokens, hard_limit_tokens = budget_limits(work_budget, context_limit)
    messages = request.get("messages")
    if isinstance(messages, list) and not messages_projected:
        projected_messages, shortened_tool_results = project_native_history(
            metadata, work_budget, messages, session_id=session_id, handoff_snapshot=handoff_snapshot,
            resume_read_projection=resume_read_projection, related_context=related_context,
            todo_items=ensure_dict(request.get("_diagnosticOrigin")).get("handoffTodoItems"))
        request = {**request, "messages": projected_messages}
    serialized = json.dumps(
        native_request_projection(request),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    request_tokens = estimate_runtime_context_tokens(serialized)
    usage = context_usage or {}
    last_input_tokens = usage_int(usage.get("lastInputTokens"))
    previous_prompt_tokens = usage_int(usage.get("lastPromptEstimatedTokens"))
    usage_exact = bool(usage.get("lastUsageExact", usage.get("exact")))
    prior_guard = ensure_dict(usage.get("nativeContextGuard"))
    # A saved receipt calibrates the next request only. It is never a usage accumulator.
    restored = not prior_guard and bool(prior_measurement)
    if restored:
        prior_guard = prior_measurement
        last_input_tokens = usage_int(prior_guard.get("observedInputTokens"))
        previous_prompt_tokens = usage_int(prior_guard.get("requestTokens"))
        usage_exact = bool(last_input_tokens and previous_prompt_tokens and prior_guard.get("providerRoute"))
    current_session = str(session_id or "").strip()
    prior_session = str(prior_guard.get("sessionId") or "").strip()
    changed_session = bool(current_session or prior_session) and current_session != prior_session
    prior_route = prior_guard.get("providerRoute") or ""
    changed_route = (
        prior_guard.get("observedProvider") and prior_guard["observedProvider"] != metadata.provider
        or prior_guard.get("observedModel") and prior_guard["observedModel"] != metadata.model
        or prior_route != (metadata.provider_route or "")
    )
    # Receipt deltas only model growth. Rebase when a batch of bodies leaves
    # the request, including the first request after a restored session.
    same_projection = prior_guard.get("shortenedToolResults", 0) == shortened_tool_results
    provider_overhead = (
        max(0, last_input_tokens - previous_prompt_tokens)
        if not restored and usage_exact and same_projection and not changed_route and not changed_session
        and last_input_tokens is not None and previous_prompt_tokens is not None
        else 0
    )
    image_count = context_attachments._native_image_count(request)
    visual_block_tokens = context_attachments._native_visual_block_tokens(request)
    prior_input = usage_int(prior_guard.get("observedInputTokens"))
    prior_visual = usage_int(prior_guard.get("visualBlockTokens")) or 0
    message_count = len(request.get("messages") or [])
    prior_messages = usage_int(prior_guard.get("messageCount"))
    comparable = (
        usage_exact and prior_input is not None and last_input_tokens == prior_input
        and previous_prompt_tokens is not None and prior_guard.get("requestTokens") == previous_prompt_tokens
        and prior_guard.get("contextLimit") == context_limit
        and same_projection and not changed_route and not changed_session
        and metadata.provider and prior_guard.get("observedProvider") == metadata.provider
        and metadata.model and prior_guard.get("observedModel") == metadata.model
        and prior_messages is not None and message_count >= prior_messages
    )
    same_scope = (
        comparable and metadata.provider_route and current_session
    )
    raw_budget = request_tokens + visual_block_tokens
    effective_request_tokens = raw_budget
    calibration_source = "none"
    soft_projection = {}
    if comparable:
        projected_delta = prior_input + max(0, request_tokens - previous_prompt_tokens) + max(0, visual_block_tokens - prior_visual)
        soft_projection["softProjectedTokens"] = projected_delta
    if same_scope:
        effective_request_tokens = projected_delta
        provider_overhead = 0
        calibration_source = "provider_receipt_delta"
    projected_tokens = provider_overhead + effective_request_tokens
    working_limit = trigger_tokens if context_limit is None else _native_work_limit(work_budget, trigger_tokens, session_id)
    return {
        "schema": RUNTIME_CONTEXT_COMPACTION_SCHEMA,
        "applied": False,
        "blocked": hard_limit_tokens is not None and projected_tokens >= hard_limit_tokens,
        "trigger": "native_guard",
        "target": "native_history",
        "phase": "mid_turn",
        "beforeTokens": projected_tokens,
        "contextLimit": context_limit,
        "workBudgetTokens": working_limit,
        **({"shortenedToolResults": shortened_tool_results} if shortened_tool_results else {}),
        "triggerTokens": trigger_tokens,
        "hardLimitTokens": hard_limit_tokens,
        "usageExact": bool(same_scope) if restored else usage_exact and last_input_tokens is not None and previous_prompt_tokens is not None,
        "providerOverheadTokens": provider_overhead,
        "requestTokens": request_tokens,
        "effectiveRequestTokens": effective_request_tokens,
        "calibrationMultiplier": (effective_request_tokens / max(1, raw_budget)
                                   if same_scope else 1.0),
        "calibrationSource": calibration_source,
        "visualBlockTokens": visual_block_tokens,
        "providerRoute": metadata.provider_route,
        "sessionId": current_session,
        "messageCount": message_count,
        "measurement": "text_only_with_images" if image_count else "native_serialized_request_estimate",
        **soft_projection,
        **({
            "imageCount": image_count,
            "imageTokenEstimateAvailable": True,
        } if image_count else {}),
    }


def budget_limits(work_budget, context_limit: int | None) -> tuple[int, int | None]:
    if context_limit is None:
        return work_budget, None
    trigger_percent = round(RUNTIME_CONTEXT_COMPACTION_TRIGGER_RATIO * 100)
    hard_percent = round(RUNTIME_CONTEXT_COMPACTION_HARD_RATIO * 100)
    return ((context_limit * trigger_percent + 99) // 100, (context_limit * hard_percent + 99) // 100)


def fit_limit(trigger_tokens: int, context_limit: int | None) -> int:
    # Leave room for the next turn when the trigger is only a work budget.
    if context_limit is None:
        return trigger_tokens * round(RUNTIME_CONTEXT_COMPACTION_TRIGGER_RATIO * 100) // 100
    return trigger_tokens - 1


CONTEXT_USAGE_SCHEMA = "vrcforge.context_usage.v1"


def record_context_usage(
    current: dict[str, object],
    prompt: str,
    history: list[dict[str, object]],
    provider_usage: dict[str, object] | None,
    *, update_window: bool = True, phase: str = "planner", estimated_prompt_tokens: int | None = None,
) -> None:
    usage = ensure_dict(provider_usage)
    if not update_window and "lastInputTokens" in current and "lastUsageExact" not in current:
        current["lastUsageExact"] = bool(current.get("exact"))
    # Guard metadata may precede the first provider receipt. Only usage
    # counters identify an accumulator that has already been started.
    if not any(key in current for key in (
        "requestCount", "inputTokens", "outputTokens", "totalTokens",
        "cumulativeInputTokens", "cumulativeOutputTokens", "cumulativeTotalTokens",
    )):
        current.update(
            {
                "schema": CONTEXT_USAGE_SCHEMA,
                "source": "provider_usage",
                "exact": True,
                "requestCount": 0,
                "inputTokens": 0,
                "outputTokens": 0,
                "totalTokens": 0,
                "cumulativeInputTokens": 0,
                "cumulativeOutputTokens": 0,
                "cumulativeTotalTokens": 0,
                "cacheUsageComplete": True,
                "cacheUsageRequestCount": 0,
                "cacheWriteUsageComplete": True,
                "cacheWriteUsageRequestCount": 0,
                "promptCharacterCount": 0,
                "usageByPhase": {},
            }
        )

    phase_name = str(phase or "planner").strip().casefold()
    if phase_name not in {"planner", "compaction"}:
        phase_name = "planner"
    if phase_name == "planner":
        if isinstance(usage.get("cacheStats"), dict):
            current["cacheStats"] = usage["cacheStats"]
        else:
            current.pop("cacheStats", None)
    usage_by_phase = current.setdefault("usageByPhase", {})
    if not isinstance(usage_by_phase, dict):
        usage_by_phase = {}
        current["usageByPhase"] = usage_by_phase
    phase_usage = usage_by_phase.setdefault(phase_name, {
        "requestCount": 0, "inputTokens": 0, "outputTokens": 0,
        "totalTokens": 0,
        "exact": True, "cacheUsageComplete": True,
        "cacheUsageRequestCount": 0,
    })
    if not isinstance(phase_usage, dict):
        phase_usage = {"requestCount": 0, "inputTokens": 0,
                       "outputTokens": 0, "totalTokens": 0,
                       "exact": True, "cacheUsageComplete": True,
                       "cacheUsageRequestCount": 0}
        usage_by_phase[phase_name] = phase_usage
    if "cacheWriteUsageComplete" not in current:
        current["cacheWriteUsageComplete"] = int(current.get("requestCount") or 0) == 0
        current["cacheWriteUsageRequestCount"] = 0
    if "cacheWriteUsageComplete" not in phase_usage:
        phase_usage["cacheWriteUsageComplete"] = int(phase_usage.get("requestCount") or 0) == 0
        phase_usage["cacheWriteUsageRequestCount"] = 0
    phase_usage["requestCount"] = int(phase_usage.get("requestCount") or 0) + 1

    # Keep the original cumulative field names as compatibility aliases.
    # This also upgrades an in-memory usage projection created by an older
    # build without discarding any measurements it already contains.
    for legacy_key, cumulative_key in (
        ("inputTokens", "cumulativeInputTokens"),
        ("outputTokens", "cumulativeOutputTokens"),
        ("totalTokens", "cumulativeTotalTokens"),
    ):
        if cumulative_key not in current:
            current[cumulative_key] = int(current.get(legacy_key) or 0)
        if legacy_key not in current:
            current[legacy_key] = int(current.get(cumulative_key) or 0)

    current["requestCount"] = int(current.get("requestCount") or 0) + 1
    covered_phase_requests = sum(
        int(bucket.get("requestCount") or 0)
        for bucket in usage_by_phase.values()
        if isinstance(bucket, dict)
    )
    current["usageByPhaseCoveredRequestCount"] = covered_phase_requests
    current["usageByPhaseComplete"] = covered_phase_requests == current["requestCount"]
    current["promptCharacterCount"] = int(current.get("promptCharacterCount") or 0) + len(prompt)
    if update_window:
        current["lastPromptCharacterCount"] = len(prompt)
        current["lastPromptEstimatedTokens"] = (
            estimate_runtime_context_tokens(prompt) if estimated_prompt_tokens is None else estimated_prompt_tokens
        )
        current["sentHistoryEntryCount"] = sum(
            1 for entry in history if isinstance(entry, dict) and str(entry.get("text") or "").strip()
        )
        current["sentHistoryCharacterCount"] = sum(
            len(str(entry.get("text") or ""))
            for entry in history
            if isinstance(entry, dict) and str(entry.get("text") or "").strip()
        )

    for key in ("provider", "providerLabel", "model"):
        value = str(usage.get(key) or "").strip()
        if value:
            current[key] = value

    exact = bool(usage.get("exact"))
    input_tokens = usage_int(usage.get("inputTokens"))
    if update_window:
        current["lastUsageExact"] = exact and input_tokens is not None
    output_tokens = usage_int(usage.get("outputTokens"))
    total_tokens = usage_int(usage.get("totalTokens"))
    cache_read_tokens = usage_int(usage.get("cacheReadTokens"))
    cache_write_tokens = nonnegative_usage_int(usage.get("cacheWriteTokens"))
    cache_reported = exact and input_tokens is not None and cache_read_tokens is not None
    cache_write_reported = exact and input_tokens is not None and cache_write_tokens is not None
    current["cacheUsageRequestCount"] = int(current.get("cacheUsageRequestCount") or 0) + int(cache_reported)
    current["cacheUsageComplete"] = current.get("cacheUsageComplete") is True and cache_reported
    phase_usage["cacheUsageRequestCount"] = int(phase_usage.get("cacheUsageRequestCount") or 0) + int(cache_reported)
    phase_usage["cacheUsageComplete"] = phase_usage.get("cacheUsageComplete") is True and cache_reported
    current["cacheWriteUsageRequestCount"] = int(current.get("cacheWriteUsageRequestCount") or 0) + int(cache_write_reported)
    current["cacheWriteUsageComplete"] = current.get("cacheWriteUsageComplete") is True and cache_write_reported
    phase_usage["cacheWriteUsageRequestCount"] = int(phase_usage.get("cacheWriteUsageRequestCount") or 0) + int(cache_write_reported)
    phase_usage["cacheWriteUsageComplete"] = phase_usage.get("cacheWriteUsageComplete") is True and cache_write_reported
    if total_tokens is None and input_tokens is not None and output_tokens is not None:
        total_tokens = input_tokens + output_tokens

    if exact and (
        input_tokens is not None
        or output_tokens is not None
        or total_tokens is not None
        or cache_read_tokens is not None
        or cache_write_tokens is not None
    ):
        if input_tokens is not None:
            cumulative_input_tokens = int(current.get("cumulativeInputTokens") or 0) + input_tokens
            current["inputTokens"] = cumulative_input_tokens
            current["cumulativeInputTokens"] = cumulative_input_tokens
            if update_window:
                current["lastInputTokens"] = input_tokens
                current["peakInputTokens"] = max(int(current.get("peakInputTokens") or 0), input_tokens)
        if output_tokens is not None:
            cumulative_output_tokens = int(current.get("cumulativeOutputTokens") or 0) + output_tokens
            current["outputTokens"] = cumulative_output_tokens
            current["cumulativeOutputTokens"] = cumulative_output_tokens
            if update_window:
                current["lastOutputTokens"] = output_tokens
        if total_tokens is not None:
            cumulative_total_tokens = int(current.get("cumulativeTotalTokens") or 0) + total_tokens
            current["totalTokens"] = cumulative_total_tokens
            current["cumulativeTotalTokens"] = cumulative_total_tokens
            if update_window:
                current["lastTotalTokens"] = total_tokens
                current["peakTotalTokens"] = max(int(current.get("peakTotalTokens") or 0), total_tokens)
        if cache_read_tokens is not None:
            current["cacheReadTokens"] = int(current.get("cacheReadTokens") or 0) + cache_read_tokens
        if cache_write_tokens is not None:
            current["cacheWriteTokens"] = int(current.get("cacheWriteTokens") or 0) + cache_write_tokens
        for key, value in (("inputTokens", input_tokens), ("outputTokens", output_tokens),
                           ("totalTokens", total_tokens), ("cacheReadTokens", cache_read_tokens),
                           ("cacheWriteTokens", cache_write_tokens)):
            if value is not None:
                phase_usage[key] = int(phase_usage.get(key) or 0) + value
    else:
        current["exact"] = False
        current["unavailableReason"] = str(usage.get("unavailableReason") or "provider_usage_missing")
        phase_usage["exact"] = False
        phase_usage["unavailableReason"] = str(usage.get("unavailableReason") or "provider_usage_missing")
