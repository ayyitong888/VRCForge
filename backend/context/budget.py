from __future__ import annotations

import json
import re
from typing import Any, Callable, Mapping

from backend.common.values import ensure_dict
from backend.context import attachments as context_attachments
from backend.context import instructions as context_instructions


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


def estimate_runtime_context_tokens(text: str) -> int:
    """Conservative dependency-free estimate for unsampled prompt deltas."""

    quarter_tokens = 0
    # Decode a layer of JSON string escapes that are carried by the wire but
    # are not separate characters in the provider's prompt.
    for character in re.sub(r'\\(["\\])', r'\1', str(text or "")):
        codepoint = ord(character)
        is_cjk = (
            0x3400 <= codepoint <= 0x4DBF
            or 0x4E00 <= codepoint <= 0x9FFF
            or 0xF900 <= codepoint <= 0xFAFF
            or 0x3040 <= codepoint <= 0x30FF
            or 0xAC00 <= codepoint <= 0xD7AF
        )
        # Count Unicode scalar values, not UTF-8 bytes.  The provider receives
        # the decoded JSON string (ensure_ascii=False), so byte length makes
        # emoji and other non-ASCII scalars look artificially expensive.
        quarter_tokens += 3 if is_cjk else 1
    return (quarter_tokens + 3) // 4


def _native_measurement_projection(value: object) -> object:
    """Keep native request shape while excluding inline image bytes from estimates."""
    if isinstance(value, str):
        if value.startswith("data:image/") and "," in value:
            return value.split(",", 1)[0] + ",<image-payload-omitted>"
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


def native_context_guard(
    metadata, work_budget,
    request: Mapping[str, object],
    *,
    context_usage: Mapping[str, object] | None = None,
    handoff_snapshot: dict[str, Any] | None = None,
    resume_read_projection: Callable[[list[dict[str, Any]]], None] | None = None,
    messages_projected: bool = False,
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
        projected_messages = context_instructions.project_provider_history(metadata, messages, handoff_snapshot=handoff_snapshot,
                                                            resume_read_projection=resume_read_projection)
        request = {**request, "messages": projected_messages}
    serialized = json.dumps(
        _native_measurement_projection(dict(request)),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    request_tokens = estimate_runtime_context_tokens(serialized)
    usage = context_usage or {}
    last_input_tokens = usage_int(usage.get("lastInputTokens"))
    previous_prompt_tokens = usage_int(usage.get("lastPromptEstimatedTokens"))
    usage_exact = bool(usage.get("lastUsageExact", usage.get("exact")))
    prior_guard = ensure_dict(usage.get("nativeContextGuard"))
    current_session = str(session_id or "").strip()
    prior_session = str(prior_guard.get("sessionId") or "").strip()
    changed_session = bool(current_session or prior_session) and current_session != prior_session
    prior_route = prior_guard.get("providerRoute") or ""
    changed_route = (
        prior_guard.get("observedProvider") and prior_guard["observedProvider"] != metadata.provider
        or prior_guard.get("observedModel") and prior_guard["observedModel"] != metadata.model
        or prior_route != (metadata.provider_route or "")
    )
    provider_overhead = (
        max(0, last_input_tokens - previous_prompt_tokens)
        if usage_exact and not changed_route and not changed_session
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
        and not changed_route and not changed_session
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
    return {
        "schema": RUNTIME_CONTEXT_COMPACTION_SCHEMA,
        "applied": False,
        "blocked": hard_limit_tokens is not None and projected_tokens >= hard_limit_tokens,
        "trigger": "native_guard",
        "target": "native_history",
        "phase": "mid_turn",
        "beforeTokens": projected_tokens,
        "contextLimit": context_limit,
        "workBudgetTokens": trigger_tokens if context_limit is None else None,
        "triggerTokens": trigger_tokens,
        "hardLimitTokens": hard_limit_tokens,
        "usageExact": usage_exact and last_input_tokens is not None and previous_prompt_tokens is not None,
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
