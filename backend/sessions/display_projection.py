"""Shared display selection for live and archived chat timelines."""
from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Mapping
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from backend.agent.completion_feedback import public_issues, public_summary
from backend.common.redaction import redact_credential_text
from background_goal_runtime import classify_runtime_step_failure
from chat_resource_image import public_capture_previews
from external_tool_result_contract import is_mcp_error_status


def pick(value, keys):
    return {key: value[key] for key in keys.split() if isinstance(value, dict) and key in value}


def compact_approval(approval, fields):
    result = pick(approval, fields)
    reason = approval.get("explicitApprovalReason")
    if approval.get("status") == "pending" and isinstance(reason, str) and reason:
        result["explicitApprovalReason"] = redact_credential_text(reason)
    return result


def assistant_summary(message_id, text):
    """Only the host's receipt notice is diagnostic prose. Preserve authored answers verbatim."""
    if isinstance(message_id, str) and message_id.endswith(":unconfirmed-actions"):
        return public_summary(text)
    return text


def display_plan(plan):
    """Project the same host notice in message, copy text and bounded history summary."""
    messages = plan.get("publicMessages")
    if not isinstance(messages, list):
        return plan
    for index, message in enumerate(messages):
        if not isinstance(message, Mapping) or not isinstance(text := message.get("text"), str):
            continue
        visible = assistant_summary(message.get("id"), text)
        if visible == text:
            continue
        messages = list(messages)
        messages[index] = {**message, "text": visible}
        plan = {**plan, "publicMessages": messages}
        reply, summary = plan.get("reply"), plan.get("summary")
        for field in ("reply", "summary"):
            value = plan.get(field)
            if isinstance(value, str) and value.endswith(text):
                plan[field] = value.removesuffix(text) + visible
        if isinstance(reply, str) and isinstance(summary, str) and reply.startswith(summary):
            plan["summary"] = plan["reply"][:len(summary)]
    return plan


def batch_event_owners(events):
    """Bind read pairs to their settlement within one turn and model reply."""
    pending = defaultdict(list)
    owners = {}
    for event in events:
        if not isinstance(event, Mapping) or event.get("kind") != "tool_result":
            continue
        part = event.get("payload")
        if not isinstance(part, Mapping):
            continue
        identity = part.get("toolCallId")
        if not isinstance(identity, str) or not identity:
            continue
        scope = event.get("turnId"), part.get("modelReplyOrdinal")
        if part.get("tool") == "call_batch" and part.get("dispatchStarted") is False:
            for key in pending.pop((scope, identity), ()):
                owners[key] = event
        elif part.get("callEventId"):
            # CallBatch.child_id appends exactly one read ordinal to an opaque ID.
            parent, _, ordinal = identity.rpartition("/read/")
            if parent and ordinal.isdecimal():
                pending[scope, parent].extend((part["callEventId"], event.get("id")))
    return owners


def timeline_fields(kind, original, batch_owner=None):
    extra = activity_fields(kind, original)
    if kind == "reasoning":
        return extra
    if kind == "tool_call" and original.get("startedAt"):
        extra["startedAt"] = original["startedAt"]
    if batch_owner:
        extra["batchActionId"] = batch_owner["payload"].get("actionId") or batch_owner["id"]
    if kind == "assistant" and "summary" in original:
        extra["summary"] = assistant_summary(original.get("messageId"), original["summary"])
    return {**pick(original, "label summary status tool phase messageId authorRole actionId callEventId batchActionId correctionForActionId targetLabel projectLabel subagentStatus dispatchBatchId subagentRole subagentProvider subagentModel subagentThinkingLevel subagentReportedModel pagination"), **extra}


def activity_fields(kind, payload):
    if kind == "reasoning":
        if payload.get("regime") not in ("raw", "summary") or not payload.get("itemId"):
            return None
        text = payload.get("summary")
        if not isinstance(text, str) or not text.strip():
            return None
        return {**pick(payload, "itemId regime durationMs providerRequestIndex status"), "summary": text[:16384]}
    search = payload.get("webSearch")
    trusted = payload.get("webSearchTrusted") == "provider_receipt_v1"
    legacy = (payload.get("tool") == "vrcforge_web_search" and "webSearchTrusted" not in payload
              and not payload.get("callEventId"))
    if (kind == "tool_result" and (trusted or legacy) and isinstance(search, Mapping)
            and isinstance(search.get("provider"), str) and isinstance(search.get("sources"), list)):
        sources = []
        for row in search["sources"][:20]:
            if not isinstance(row, Mapping) or not isinstance(row.get("title"), str) or not isinstance(row.get("url"), str):
                continue
            url = row["url"]
            if len(url) > 2048:
                continue
            try:
                parsed = urlsplit(url)
                if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
                    continue
            except ValueError:
                continue
            sources.append({"title": row["title"][:300], "url": url})
        count = search.get("count")
        return {"webSearch": {"provider": search["provider"][:80], "sources": sources,
                              **({"count": count} if type(count) is int and 0 <= count <= 1_000_000 else {})},
                **({"webSearchTrusted": "provider_receipt_v1"} if trusted else {})}
    count = payload.get("targetCount")
    return {"targetCount": count} if type(count) is int and 0 < count <= 1_000_000 else {}


def project_tool_summary(source: Mapping[str, Any], displayed: dict[str, Any]) -> None:
    """Use original receipt facts before dropping raw fields from the displayed copy."""
    if is_mcp_error_status(source.get("status")) or classify_runtime_step_failure(source) not in ("", "needs_user_action"):
        for field in ("summary", "error"):
            if isinstance(displayed.get(field), str):
                displayed[field] = public_summary(source.get(field, displayed[field]))


def project_business_failure(source: Mapping[str, Any], displayed: dict[str, Any]) -> None:
    if source.get("code") == "native_incomplete_reply_limit":
        # Older receipts stored the private correction prompt here.
        displayed.pop("message", None)
        if completed := public_summary(source.get("completedWork")):
            displayed["completedWork"] = completed
    elif source.get("code") in ("tool_failed", "verification_failed") and "message" in displayed:
        displayed["message"] = public_summary(source.get("message"))
    if issues := public_issues(source.get("issues")):
        displayed["issues"] = issues


def history_business_status(notice: dict[str, Any]) -> dict[str, Any]:
    summary = pick(notice, "code message questionId blockerReason")
    if notice.get("code") == "task_blocked" and isinstance(notice.get("detail"), str):
        summary["detail"] = notice["detail"]
    project_business_failure(notice, summary)
    if isinstance(notice.get("userActionSummary"), dict):
        summary["userActionSummary"] = pick(notice["userActionSummary"], "completedWork userAction afterUserAction")
    for key in ("next", "pollTarget"):
        target = notice.get(key)
        if isinstance(target, dict):
            summary[key] = pick(target, "action tool instruction")
            if isinstance(target.get("arguments"), dict):
                summary[key]["arguments"] = pick(target["arguments"], "jobId resultRef messageId jsonPointer avatarPath")
        elif isinstance(target, str):
            summary[key] = target
    return summary


def paired_tool_calls(events, *, explicit_only=False):
    """Resolve explicit links first. Truncated archives may lack a matching call."""
    calls = {e["id"]: e for e in events if e.get("id") and e.get("kind") in ("tool_call", "command", "file_edit")}
    links = {e["id"]: (e.get("payload") or {}).get("callEventId") for e in events if e.get("id") and e.get("kind") == "tool_result"}
    pairs = {key: calls[call] for key, call in links.items() if call in calls}
    if explicit_only:
        return pairs
    pending = defaultdict(deque)
    linked = set(links.values())
    for event in events:
        action = (event.get("payload") or {}).get("actionId")
        if not action or not event.get("id"):
            continue
        if event["id"] in calls and event["id"] not in linked:
            pending[action].append(event)
        elif event.get("kind") == "tool_result" and not links[event["id"]] and pending[action]:
            pairs[event["id"]] = pending[action].popleft()
    return pairs


def timeline_preview_indices(timeline: list, limit: int, *, tail=False) -> list[int]:
    if len(timeline) <= limit:
        return list(range(len(timeline)))

    ordinary = deque(maxlen=limit)
    captures = deque(maxlen=limit)
    earlier_captures = deque(maxlen=8)
    issues = deque(maxlen=limit)
    public_messages = deque(maxlen=limit)
    last_final = None
    for index, item in enumerate(timeline):
        if not isinstance(item, Mapping):
            continue
        kind = item.get("kind")
        payload = item.get("payload") if isinstance(item.get("payload"), Mapping) else {}
        if kind == "assistant" and payload.get("phase") == "final_answer":
            last_final = index
        if kind == "assistant" and payload.get("authorRole") == "model" and payload.get("phase") in ("commentary", "final_answer"):
            public_messages.append(index)
        if kind == "assistant" and payload.get("authorRole") == "runtime" and payload.get("status") == "notice":
            issues.append(index)
        elif kind == "tool_result" and (payload.get("status") in ("partial", "unknown", "rollback_failed", "blocked")
                                      or payload.get("correctionForActionId")):
            issues.append(index)
        elif kind == "tool_result" and (payload.get("captures") if tail else public_capture_previews(payload)):
            # Tail rows already contain public previews. Reserve some space for
            # older images without displacing the final answer or unresolved work.
            if tail and index < len(timeline) - limit:
                earlier_captures.append(index)
            else:
                captures.append(index)
        # Visible reasoning shares ordinary activity priority, below dialogue and captures.
        elif tail or len(ordinary) < limit:
            ordinary.append(index)
    # Preserve unresolved work and the most recent public dialogue before tool
    # activity. A tail preview must always end on the latest editable message.
    indices = {last_final} if last_final is not None else set()
    for group in (reversed(issues), reversed(public_messages), reversed(captures), reversed(earlier_captures),
                  reversed(ordinary) if tail else ordinary):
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


def timeline_failure_count(events: list[dict[str, Any]]) -> int:
    recovered = {
        str(payload.get("correctionForActionId") or "").strip()
        for event in events
        if isinstance(event, Mapping) and isinstance(payload := event.get("payload"), Mapping)
        and payload.get("correctionForActionId")
    }
    count = 0
    for event in events:
        if not isinstance(event, Mapping) or event.get("kind") != "tool_result":
            continue
        payload = event.get("payload") if isinstance(event.get("payload"), Mapping) else {}
        status = str(payload.get("status") or "").strip().lower()
        if status not in ("failed", "error", "denied", "rollback_failed", "not_executed"):
            continue
        action_id = str(payload.get("actionId") or "").strip()
        if action_id and action_id in recovered:
            continue
        count += 1
    return count


def apply_timeline_span_metadata(events: list[dict[str, Any]], info: dict[str, Any], result: dict[str, Any]) -> None:
    """Recover the displayed duration and failure count before a long timeline is reduced to its preview."""
    existing = info.get("timelineFailureCount")
    failure_count = max(existing if type(existing) is int else 0, timeline_failure_count(events))
    if failure_count > 0:
        info["timelineFailureCount"] = failure_count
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
