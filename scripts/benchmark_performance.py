"""Offline timing, request statistics and terminal evidence for a Benchmark session."""
from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timezone

if __package__:
    from .runtime_timing import measure
else:
    from runtime_timing import measure


def stamp(value):
    if isinstance(value, (int, float)):
        return value
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def at(row):
    return stamp(row["createdAt"] if "createdAt" in row else row["timestamp"])


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def _first_input(runs, provider):
    first = next((x for x in runs if x.get("event") == "runtime_turn_started"), None)
    if first:
        match = re.match(r"turn-(\d{13})-", first.get("clientTurnId") or "")
        if match:
            return int(match[1]) / 1000
        return at(first)
    return min(map(at, runs + provider))


def _waits(questions, approvals, runs, session_id, end):
    pending = {}
    for row in questions:
        key = row.get("questionId")
        if row.get("event") == "question_created" and row.get("blocking") is True:
            pending[key] = at(row)
        elif key in pending and row.get("event") in ("question_answered", "question_cancelled", "question_expired"):
            yield pending.pop(key), at(row)
    for t in pending.values():
        yield t, end

    # Use the audit publication edges. Nested approval.createdAt precedes independent review.
    owned = {key for row in runs for key in row.get("approvalIds", [])}
    owned.update(row["approvalId"] for row in runs if row.get("approvalId"))
    auto = {row.get("approvalId") for row in approvals if row.get("event") == "approval_auto_approved"}
    requested = {}
    for row in approvals:
        event = row.get("event")
        approval = row.get("approval") or {}
        key = approval.get("id") or row.get("approvalId")
        if not key or key in auto:
            continue
        if event == "approval_requested":
            args = approval.get("arguments") or {}
            owner = row.get("sessionId") or approval.get("sessionId") or args.get("session_id") or args.get("sessionId")
            if key in owned or owner == session_id:
                requested[key] = at(row)
        elif key in requested and event in ("approval_approved", "approval_rejected", "approval_cancelled", "approval_expired"):
            yield requested.pop(key), at(row)
    for t in requested.values():
        yield t, end


def _turn_intervals(runs, end):
    opened = {}
    for row in runs:
        key = row.get("turnId") or row.get("clientTurnId")
        if row.get("event") == "runtime_turn_started":
            opened[key] = at(row)
        elif row.get("event") == "runtime_turn_completed":
            start = opened.pop(key, None)
            if start is None and row.get("startedAt"):
                start = stamp(row["startedAt"])
            if start is not None:
                yield start, stamp(row.get("completedAt") or row["createdAt"])
    for start in opened.values():
        yield start, end


def _request_time(provider, runs, session_id, start, end):
    # Historical reports count all phases, including delegated work, on a shared clock.
    sessions = {session_id}
    for row in runs:
        for step in row.get("steps", []):
            if step.get("tool") == "vrcforge_delegate_subagent":
                task = (step.get("result") or {}).get("task") or {}
                if task.get("childSessionId"):
                    sessions.add(task["childSessionId"])
    spans = []
    for r in provider:
        if r.get("sessionId") in sessions and r.get("requestPhase") == "terminal" and r.get("latencyMs") is not None:
            t = at(r)
            spans.append([iso(t - r["latencyMs"] / 1000), iso(t)])
    return measure({"start": iso(start), "end": iso(end), "active": spans})["activeSeconds"], len(spans)


def _usage(row, name):
    value = (row.get("usage") or {}).get(name + "_tokens")
    if value is None:
        value = (row.get("tokenUsage") or {}).get(name + "Tokens")
    return value if type(value) in (int, float) else None


def _model_stats(provider):
    native = [r for r in provider if r.get("runtimePhase") == "native"]
    starts = [r for r in native if r.get("requestPhase") == "start"]
    terminals = [r for r in native if r.get("requestPhase") == "terminal"]
    latencies = [r["latencyMs"] for r in terminals if type(r.get("latencyMs")) in (int, float)]
    ttfts = [r["ttftMs"] for r in terminals if type(r.get("ttftMs")) in (int, float)]
    hashes = [digest for r in starts if (digest := (r.get("payloadMetrics") or {}).get("tools", {}).get("sha256"))]
    previous = {}
    growth = total_ms = output = decode_ms = decoded = samples = decode_samples = 0
    for row in terminals:
        turn = row.get("turnId")
        observed = _usage(row, "input")
        if observed is not None and turn:
            if turn in previous:
                growth = max(growth, observed - previous[turn])
            previous[turn] = observed
        tokens, ms = _usage(row, "output"), row.get("latencyMs")
        if row.get("status") != "completed" or tokens is None or type(ms) not in (int, float):
            continue
        samples += 1
        total_ms += ms
        output += tokens
        ttft = row.get("ttftMs")
        if type(ttft) in (int, float):
            duration = ms - (row.get("sendOffsetMs") or 0) - ttft
            if duration > 0:
                decode_ms += duration
                decoded += tokens
                decode_samples += 1
    return {
        "requestCount": len(terminals),
        "meanLatencySeconds": round(sum(latencies) / len(latencies) / 1000, 6) if latencies else None,
        "endToEndTokensPerSecond": round(output * 1000 / total_ms, 6) if total_ms else None,
        "throughputSampleCount": samples,
        "ttftMs": round(sum(ttfts) / len(ttfts), 3) if ttfts else None,
        "ttftSampleCount": len(ttfts),
        "decodeTokensPerSecond": round(decoded * 1000 / decode_ms, 6) if decode_ms else None,
        "decodeSampleCount": decode_samples,
        "maxObservedInputGrowthTokens": growth,
        "successfulCompactions": sum(r.get("runtimePhase") == "compaction" and r.get("requestPhase") == "terminal"
                                     and r.get("status") == "completed" for r in provider),
        "toolsSha256Changes": sum(a != b for a, b in zip(hashes, hashes[1:])),
    }


def _end_state(final, questions, progress):
    tasks = {}
    for row in progress:
        if row.get("event") == "progress_replaced":
            tasks = {item["progressId"]: item for item in row.get("items", [])}
        elif row.get("event") in ("progress_updated", "progress_created") and row.get("progressId"):
            tasks[row["progressId"]] = row
    cards = {q["questionId"]: q for q in questions if q.get("event") == "question_created"}
    answer = next((q for q in reversed(questions) if q.get("event") == "question_answered"), None)
    plan = (final.get("chatTurnFields") or {}).get("plan") or {}
    claim = plan.get("completionClaim") or {}
    gate = plan.get("completionGate") or {}
    return {
        "userConfirmation": {"questionId": answer["questionId"], "kind": cards.get(answer["questionId"], {}).get("kind"),
                             "answer": answer.get("answer"), "resolution": answer.get("resolution")} if answer else None,
        "modelClaim": {"satisfied": claim.get("satisfied"), "statement": plan.get("reply") or final.get("planSummary") or None},
        "todo": {"statusCounts": dict(Counter(t.get("status") for t in tasks.values())),
                 "items": [{"title": t.get("title"), "status": t.get("status")} for t in tasks.values()]} if tasks else None,
        "harness": {"status": final.get("status"), "nextStep": final.get("nextStep"), "reason": gate.get("reason"),
                    "writeStatus": final.get("writeStatus"), "gateStatus": gate.get("status")} if final else None,
    }


def performance(provider, runs, approvals, questions, session_id, *, started_at=None, progress=()):
    def selected(rows):
        return sorted((r for r in rows if (r.get("sessionId") or r.get("runtimeSessionId")) == session_id), key=at)

    main, runs, questions = selected(provider), selected(runs), selected(questions)
    start = stamp(started_at) if started_at is not None else _first_input(runs, main)
    final = next((r for r in reversed(runs) if r.get("event") == "runtime_turn_completed"), {})
    end = stamp(final.get("completedAt") or final["createdAt"]) if final else max(map(at, runs + main))
    waits = [[iso(a), iso(b)] for a, b in _waits(questions, approvals, runs, session_id, end)]
    active = [[iso(a), iso(b)] for a, b in _turn_intervals(runs, end)]
    timing = measure({"start": iso(start), "end": iso(end), "humanWait": waits, "active": active})
    request_seconds, requests = _request_time(provider, runs, session_id, start, end)
    return {
        "timing": {"startedAt": iso(start), "endedAt": iso(end), "wallSeconds": timing["wallSeconds"],
                   "modelRequestSeconds": request_seconds, "requestCount": requests,
                   "blockingHumanWaitSeconds": timing["humanWaitSeconds"], "netSeconds": timing["wallNetSeconds"],
                   "systemActiveSeconds": timing["activeNetSeconds"] if active else None},
        "model": _model_stats(main),
        "endState": _end_state(final, questions, selected(progress)),
    }
