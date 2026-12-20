"""Bounded desktop projection for asynchronous runtime task continuations."""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Mapping
import re
from typing import Any

from agent_question_service import project_user_action_summary
from backend.providers.errors import upstream_detail
from chat_resource_image import public_capture_previews
from runtime_error_schema import PROVIDER_HARD_ERROR_CODES


_TIMELINE_EVENT_LIMIT = 256
RUNTIME_TURN_EVENT_SCHEMA = "vrcforge.runtime_turn_event.v1"
RUNTIME_CONTINUATION_SOURCES = frozenset(
    {"approval_finished", "approval_revision_requested", "shell_process_finished", "sub_agent_finished",
     "question_answered", "foreground_completed", "foreground_interrupted", "sub_agent_waiting"}
)

_CONTEXT_USAGE_FIELDS = (
    "schema", "source", "scope", "taskTotalAvailable", "exact",
    "provider", "providerLabel", "model", "inputTokens", "outputTokens",
    "totalTokens", "cumulativeInputTokens", "cumulativeOutputTokens",
    "cumulativeTotalTokens", "lastInputTokens", "lastOutputTokens",
    "lastTotalTokens", "peakInputTokens", "peakTotalTokens", "cacheReadTokens",
    "cacheWriteTokens", "cacheUsageComplete", "cacheUsageRequestCount",
    "cacheWriteUsageComplete", "cacheWriteUsageRequestCount",
    "requestCount", "priorRequestCount", "partial", "sentHistoryEntryCount",
    "sentHistoryCharacterCount", "promptCharacterCount", "lastPromptCharacterCount",
    "unavailableReason",
)
_CONTEXT_USAGE_INTEGER_FIELDS = frozenset(
    {
        "inputTokens", "outputTokens", "totalTokens", "cumulativeInputTokens",
        "cumulativeOutputTokens", "cumulativeTotalTokens", "lastInputTokens",
        "lastOutputTokens", "lastTotalTokens", "peakInputTokens", "peakTotalTokens",
        "cacheReadTokens", "cacheWriteTokens", "cacheUsageRequestCount",
        "cacheWriteUsageRequestCount",
        "requestCount", "priorRequestCount", "sentHistoryEntryCount", "sentHistoryCharacterCount",
        "promptCharacterCount", "lastPromptCharacterCount",
    }
)
_CONTEXT_USAGE_BOOLEAN_FIELDS = frozenset({"taskTotalAvailable", "exact", "cacheUsageComplete", "cacheWriteUsageComplete", "partial"})
_CONTEXT_USAGE_TEXT_FIELDS = frozenset({"schema", "source", "scope", "provider", "providerLabel", "model", "unavailableReason"})
_CONTEXT_USAGE_COVERAGE_FIELDS = ("requestCount", "reportedRequestCount", "complete")
_PLANNER_FAILURE_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
_PLANNER_FAILURE_RETRY_DECISIONS = frozenset({"NO_MORE_RETRY", "CANCELLED"})


def _usage_integer(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return max(0, min(value, 10**15))
    if isinstance(value, float) and value.is_integer():
        return max(0, min(int(value), 10**15))
    if isinstance(value, str) and value.strip().isdigit():
        return max(0, min(int(value.strip()), 10**15))
    return None


def _project_coverage_bucket(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    projected: dict[str, Any] = {}
    for key in _CONTEXT_USAGE_COVERAGE_FIELDS:
        raw = value.get(key)
        if key == "complete":
            if isinstance(raw, bool):
                projected[key] = raw
        else:
            number = _usage_integer(raw)
            if number is not None:
                projected[key] = number
    return projected or None


def _project_context_usage(value: Any) -> dict[str, Any] | None:
    """Keep the bounded usage counters needed by the continuation UI."""

    if not isinstance(value, Mapping):
        return None
    projected: dict[str, Any] = {}
    for key in _CONTEXT_USAGE_FIELDS:
        if key not in value:
            continue
        raw = value[key]
        if key in _CONTEXT_USAGE_INTEGER_FIELDS:
            bounded = _usage_integer(raw)
            if bounded is not None:
                projected[key] = bounded
        elif key in _CONTEXT_USAGE_BOOLEAN_FIELDS:
            if isinstance(raw, bool):
                projected[key] = raw
        elif key in _CONTEXT_USAGE_TEXT_FIELDS and isinstance(raw, str):
            projected[key] = raw.strip()[:160]
    stats = value.get("cacheStats")
    if (isinstance(stats, Mapping) and isinstance(stats.get("requests"), list)
            and all(isinstance(stats.get(name), Mapping) for name in ("steady", "recent"))):
        counters = ("requestCount", "coveredRequestCount", "inputTokens", "cacheReadTokens")
        projected["cacheStats"] = {
            **{name: {key: _usage_integer(stats[name].get(key)) for key in counters}
               for name in ("steady", "recent")},
            "requests": [{key: _usage_integer(row.get(key))
                          for key in ("ordinal", "inputTokens", "cacheReadTokens")}
                         for row in stats["requests"] if isinstance(row, Mapping)],
        }
    for key in ("coverage", "cacheCoverage"):
        raw = value.get(key)
        if not isinstance(raw, Mapping):
            continue
        if key == "coverage":
            coverage = {
                str(name)[:80]: bounded
                for name, bucket in list(raw.items())[:16]
                if (bounded := _project_coverage_bucket(bucket)) is not None
            }
            if coverage:
                projected[key] = coverage
        else:
            cache_coverage: dict[str, Any] = {}
            root_count = _usage_integer(raw.get("requestCount"))
            if root_count is not None:
                cache_coverage["requestCount"] = root_count
            for side in ("read", "write"):
                bounded = _project_coverage_bucket(raw.get(side))
                if bounded is not None:
                    cache_coverage[side] = bounded
            if cache_coverage:
                projected[key] = cache_coverage
    return projected or None


def _planner_failure_identifier(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    return candidate if _PLANNER_FAILURE_IDENTIFIER.fullmatch(candidate) else None


def _planner_failure_attempts(value: Any) -> int | None:
    if type(value) is not int or value < 0 or value > 100:
        return None
    return value


def _project_planner_failure(value: Any) -> dict[str, Any] | None:
    """Keep only bounded, non-secret terminal planner failure facts."""

    if not isinstance(value, Mapping):
        return None
    projected: dict[str, Any] = {}
    for key in ("code", "phase", "transportPhase"):
        identifier = _planner_failure_identifier(value.get(key))
        if identifier is not None:
            projected[key] = identifier
    if isinstance(value.get("retryable"), bool):
        projected["retryable"] = value["retryable"]
    attempts = _planner_failure_attempts(value.get("retryAttempts"))
    if attempts is not None:
        projected["retryAttempts"] = attempts
    decision = value.get("retryDecision")
    if isinstance(decision, str) and decision in _PLANNER_FAILURE_RETRY_DECISIONS:
        projected["retryDecision"] = decision

    provider_error = value.get("providerError")
    if isinstance(provider_error, Mapping):
        projected_provider_error: dict[str, Any] = {}
        status_code = provider_error.get("statusCode")
        if type(status_code) is int and 100 <= status_code <= 599:
            projected_provider_error["statusCode"] = status_code
        for key in ("type", "code"):
            identifier = _planner_failure_identifier(provider_error.get(key))
            if identifier is not None:
                projected_provider_error[key] = identifier
        if isinstance(provider_error.get("streamStarted"), bool):
            projected_provider_error["streamStarted"] = provider_error["streamStarted"]
        if projected_provider_error:
            projected["providerError"] = projected_provider_error
    return projected or None


def project_provider_failure(source: Mapping[str, Any], displayed: dict[str, Any]) -> None:
    """Use the same public error facts on delivery and when reopening older records."""
    failure = source.get("plannerFailure")
    if not isinstance(failure, Mapping) or not isinstance(error := failure.get("providerError"), Mapping):
        return
    if displayed.get("plannerFailure") is failure:
        projected = _project_planner_failure(failure) or {}
        displayed["plannerFailure"] = {**displayed["plannerFailure"], "providerError": projected.get("providerError", {})}
    channel = "hardError" if source.get("hardError") else "businessStatus"
    notice = displayed.get(channel)
    if not isinstance(notice, dict):
        return
    # Older records may only have the message inside the private SDK body.
    saved = source[channel].get("detail")
    detail = upstream_detail(error)
    if isinstance(saved, Mapping):
        for key in ("statusCode", "providerCode", "providerMessage", "streamStatusCode", "retryAfter", "responseFormat"):
            if key in saved:
                detail[key] = saved[key]
    if detail:
        original = notice.get("detail")
        notice["detail"] = {**(original if isinstance(original, Mapping) else {}), **detail}


def _text(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _sequence(value: Any, fallback: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def capture_timeline_from_steps(timeline: list, steps: list) -> list:
    """Project capture metadata at its original result occurrence, never full results."""
    # Action IDs can repeat. An event window with gaps cannot be aligned with
    # the legacy step list by occurrence. These events already carry their captures.
    if timeline:
        first = _sequence(timeline[0].get("sequence"), 0) if isinstance(timeline[0], Mapping) else 0
        if first > 1 or any(
            isinstance(item, Mapping) and _sequence(item.get("sequence"), first + index) != first + index
            for index, item in enumerate(timeline)
        ):
            return timeline

    results = defaultdict(deque)
    for step in steps:
        if isinstance(step, Mapping) and isinstance(step.get("actionId"), str) and step["actionId"]:
            results[step["actionId"]].append(public_capture_previews(step.get("result")))
    output = []
    for item in timeline:
        if not isinstance(item, Mapping) or item.get("kind") != "tool_result":
            output.append(item)
            continue
        payload = item.get("payload")
        payload = payload if isinstance(payload, Mapping) else {}
        queue = results.get(payload.get("actionId"))
        captures = queue.popleft() if queue else []
        # An existing result owns its metadata. Only repair absent projection.
        if captures and not payload.get("captures"):
            item = {**item, "payload": {**payload, "captures": captures}}
        output.append(item)
    return output


def timeline_preview_indices(timeline: list, limit: int = _TIMELINE_EVENT_LIMIT, *, tail=False) -> list[int]:
    if len(timeline) <= limit:
        return list(range(len(timeline)))

    ordinary = deque(maxlen=limit)
    captures = deque(maxlen=limit)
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
        elif not tail and kind == "tool_result" and public_capture_previews(payload):
            captures.append(index)
        elif tail or len(ordinary) < limit:
            ordinary.append(index)
    # Keep the last answer and outstanding receipts ahead of screenshots and
    # normal activity. Both previews can be expanded from the original ledger.
    indices = {last_final} if last_final is not None else set()
    for group in (reversed(issues), reversed(captures), reversed(ordinary) if tail else ordinary):
        for index in group:
            if len(indices) == limit:
                break
            indices.add(index)
    return sorted(indices)


def is_sub_agent_wait(plan: Mapping[str, Any]) -> bool:
    notice = plan.get("businessStatus")
    return plan.get("nextStep") == "waiting_for_tool" and (
        plan.get("reason") == "sub_agent_pending"
        or isinstance(notice, Mapping) and notice.get("code") == "sub_agent_pending"
    )


def is_stopped_runtime_interruption(response: Mapping[str, Any] | None) -> bool:
    return bool(response and response.get("dispatchStopped") is True
                and response.get("status") == "interrupted")


def runtime_user_action_summary(plan: Mapping[str, Any]) -> dict[str, str]:
    notice = plan.get("businessStatus")
    if (
        plan.get("nextStep") == "needs_user_action" and isinstance(notice, Mapping)
        and notice.get("code") == "question_pending" and _planner_failure_identifier(notice.get("questionId"))
    ):
        return project_user_action_summary(notice.get("userActionSummary"))
    return {}


def project_runtime_turn_event(payload: Mapping[str, Any] | None, *, bound_timeline: bool = True) -> dict[str, Any] | None:
    """Expose only the chat-owned fields for a parked turn or terminal receipt."""

    if not isinstance(payload, Mapping):
        return None
    source = _text(payload.get("continuationSource"), 80)
    if source not in RUNTIME_CONTINUATION_SOURCES:
        return None
    session_id = _text(payload.get("sessionId") or payload.get("session_id"), 180)
    turn_id = _text(payload.get("turnId") or payload.get("turn_id"), 180)
    if not session_id or not turn_id:
        return None
    plan = payload.get("plan")
    plan = plan if isinstance(plan, Mapping) else {}
    delegated_wait = is_sub_agent_wait(plan)
    user_action_summary = runtime_user_action_summary(plan)
    waiting = bool(delegated_wait or user_action_summary)
    if delegated_wait:
        source = "sub_agent_waiting"
    elif source == "sub_agent_waiting":
        return None
    completion = plan.get("taskCompletion")
    completion = completion if isinstance(completion, Mapping) else {}
    evidence = completion.get("evidenceActionIds")
    evidence = evidence if isinstance(evidence, list) else []
    result = {
        "schema": RUNTIME_TURN_EVENT_SCHEMA,
        "continuationSource": source,
        "sessionId": session_id,
        "turnId": turn_id,
        "clientTurnId": _text(payload.get("clientTurnId"), 240),
        **{key: bounded for key, limit in (("parentTurnId", 180), ("parentClientTurnId", 240))
           if isinstance(payload.get(key), str) and (bounded := _text(payload[key], limit))},
        **{key: payload[key] for key in ("dispatchStopped", "unityWriteMayHaveExecuted")
           if isinstance(payload.get(key), bool)},
        "plan": {
            "summary": _text(plan.get("summary"), 1200),
            "reply": plan["reply"] if isinstance(plan.get("reply"), str) else "",
            "planner": _text(plan.get("planner"), 80),
            "nextStep": _text(plan.get("nextStep"), 80),
            "taskCompletion": {
                "status": _text(completion.get("status"), 40),
                "taskId": _text(completion.get("taskId"), 80),
                "evidenceActionIds": [
                    bounded
                    for item in evidence[:3]
                    if (bounded := _text(item, 80))
                ],
            },
        },
    }
    # This is the owning ledger's terminal time, never a message timestamp or
    # projection/reconnect time. Waiting boundaries do not supply this field.
    for field in ("completedAt", "startedAt"):
        timestamp = payload.get(field)
        if isinstance(timestamp, str) and timestamp.strip() and not (waiting and field == "completedAt"):
            result[field] = timestamp.strip()[:80]
    for key in ("provider", "providerLabel", "model", "projectRoot"):
        bounded = _text(payload.get(key), 1000 if key == "projectRoot" else 160)
        if bounded:
            result[key] = bounded
    planner_failure = _project_planner_failure(plan.get("plannerFailure"))
    consumed = payload.get("consumedSteerInputIds")
    if isinstance(consumed, list):
        confirmed_ids = [item for item in consumed[:256] if isinstance(item, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,240}", item)]
        if confirmed_ids:
            result["consumedSteerInputIds"] = confirmed_ids
    public_messages = plan.get("publicMessages")
    if isinstance(public_messages, list):
        result["plan"]["publicMessages"] = [
            {"id": _text(item.get("id"), 180), "text": item["text"],
             **({"phase": item["phase"]} if item.get("phase") in {"commentary", "final_answer"} else {})}
            for item in public_messages
            if isinstance(item, Mapping) and isinstance(item.get("text"), str)
            and (not waiting or item.get("phase") == "commentary")
        ]
    for field in ("businessStatus", "hardError"):
        notice = plan.get(field)
        if not isinstance(notice, Mapping) or not isinstance(notice.get("code"), str):
            continue
        if field == "hardError" and notice["code"] not in PROVIDER_HARD_ERROR_CODES:
            continue
        result["plan"][field] = {key: notice[key] for key in (
            "schema", "code", "message", "detail", "retryable", "next", "pollTarget", "questionId", "blockerReason",
        ) if key in notice}
        if field == "businessStatus" and user_action_summary:
            result["plan"][field]["userActionSummary"] = user_action_summary
    pause = plan.get("pauseStatus")
    if (plan.get("nextStep") == "paused" and isinstance(pause, Mapping)
            and pause.get("reason") == "model_turn_budget_exhausted"
            and type(pause.get("limit")) is int and pause["limit"] > 0
            and isinstance(pause.get("canResume"), bool)):
        result["plan"]["pauseStatus"] = {key: pause[key] for key in ("reason", "limit", "canResume")}
        result["plan"]["reason"] = pause["reason"]
    truncation = plan.get("outputTruncation")
    if (isinstance(truncation, Mapping) and truncation.get("reason") == "output_limit_exhausted"
            and type(truncation.get("extensions")) is int and truncation["extensions"] > 0):
        result["plan"]["outputTruncation"] = {
            "reason": "output_limit_exhausted", "extensions": truncation["extensions"],
        }
    if (plan.get("reason") in ("native_final_answer_missing", "sub_agent_pending")
            or plan.get("nextStep") == "loop_suppressed" and plan.get("reason") in (
                "tool_loop_repeated", "tool_loop_no_progress", "tool_loop_write_unverified")):
        result["plan"]["reason"] = plan["reason"]
    if delegated_wait:
        result["status"] = "parked"
        result["plan"].update(reply="", summary="", reason="sub_agent_pending",
                              businessStatus={"code": "sub_agent_pending"})
    if source == "foreground_interrupted":
        result["status"] = "blocked" if completion.get("status") == "waiting_user" else "interrupted"
        if reason := _planner_failure_identifier(plan.get("reason")):
            result["plan"]["reason"] = reason
    if user_action_summary:
        result["status"] = "blocked"
    if planner_failure is not None:
        result["plan"]["plannerFailure"] = planner_failure
        project_provider_failure(plan, result["plan"])
    rejected_action = plan.get("unresolvedArgumentValidation")
    if isinstance(rejected_action, Mapping) and (
        action_id := _planner_failure_identifier(rejected_action.get("actionId"))
    ):
        result["plan"]["unresolvedArgumentValidation"] = {"actionId": action_id}
    completion_gate = plan.get("completionGate")
    if isinstance(completion_gate, Mapping):
        gate = {
            key: value for key in ("status", "reason", "questionId")
            if (value := _planner_failure_identifier(completion_gate.get(key))) is not None
        }
        if gate:
            result["plan"]["completionGate"] = gate
    context_usage = _project_context_usage(payload.get("contextUsage"))
    if context_usage is not None:
        result["contextUsage"] = context_usage
    compaction = payload.get("contextCompaction")
    if (isinstance(compaction, Mapping) and compaction.get("pressure") is True
            and type(compaction.get("contextLimit")) is int and compaction["contextLimit"] > 0
            and type(compaction.get("afterTokens")) is int and compaction["afterTokens"] >= 0):
        result["contextCompaction"] = {
            "schema": "vrcforge.runtime_context_compaction.v1",
            "applied": compaction.get("applied") is True,
            "pressure": True,
            "afterTokens": compaction["afterTokens"],
            "contextLimit": compaction["contextLimit"],
        }
    memory_usage = payload.get("memoryUsage")
    if isinstance(memory_usage, list):
        references = [
            {"id": item["id"], "text": item["text"]}
            for item in memory_usage
            if isinstance(item, Mapping) and isinstance(item.get("id"), str) and isinstance(item.get("text"), str)
        ]
        if references:
            result["memoryUsage"] = references
    timeline = payload.get("timeline")
    if payload.get("timelineTruncated") is True or bound_timeline and isinstance(timeline, list) and len(timeline) > _TIMELINE_EVENT_LIMIT:
        result["timelineTruncated"] = True
    if isinstance(timeline, list):
        projected_timeline = []
        for index in timeline_preview_indices(timeline) if bound_timeline else range(len(timeline)):
            raw = timeline[index]
            if not isinstance(raw, Mapping):
                continue
            raw_payload = raw.get("payload")
            if (waiting and raw.get("kind") == "assistant" and isinstance(raw_payload, Mapping)
                    and raw_payload.get("phase") == "final_answer"):
                continue
            item = {
                "id": _text(raw.get("id"), 180) or f"runtime-event-{index}",
                "sequence": _sequence(raw.get("sequence"), index),
                "timestamp": _text(raw.get("timestamp"), 80),
                "kind": _text(raw.get("kind"), 40),
            }
            if isinstance(raw_payload, Mapping):
                item["payload"] = {
                    key: _text(raw_payload.get(key), 1000)
                    for key in ("label", "summary", "status", "tool", "phase", "actionId", "callEventId", "correctionForActionId", "targetLabel", "messageId", "subagentStatus", "authorRole")
                    if raw_payload.get(key) is not None
                }
                if item["kind"] == "assistant" and isinstance(raw_payload.get("summary"), str):
                    item["payload"]["summary"] = raw_payload["summary"]
            if item["kind"] == "tool_result":
                captures = public_capture_previews(raw.get("payload"))
                if captures:
                    item["payload"]["captures"] = captures
                pagination = raw_payload.get("pagination") if isinstance(raw_payload, Mapping) else None
                if isinstance(pagination, Mapping) and isinstance(pagination.get("hasMore"), bool):
                    page = {"hasMore": pagination["hasMore"]}
                    for key in ("offset", "returnedItems", "totalItems", "textLength", "totalChars", "remainingPages"):
                        value = pagination.get(key)
                        if type(value) is int and value >= 0:
                            page[key] = value
                    if source_key := _planner_failure_identifier(pagination.get("sourceKey")):
                        page["sourceKey"] = source_key
                    item["payload"]["pagination"] = page
            projected_timeline.append(item)
        if projected_timeline:
            result["timeline"] = projected_timeline
    projected_completion = result["plan"]["taskCompletion"]
    for key, limit in (("actionId", 80), ("kind", 32), ("tool", 160)):
        bounded = _text(completion.get(key), limit)
        if bounded:
            projected_completion[key] = bounded
    receipt = payload.get("harnessJourneyReceipt")
    if isinstance(receipt, Mapping) and not delegated_wait:
        # Receipts contain only the already-bounded safe journey projection and
        # a process-local authentication envelope; raw results never enter it.
        result["harnessJourneyReceipt"] = dict(receipt)
    return result
