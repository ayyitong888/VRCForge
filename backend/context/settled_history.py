"""Bound old, consumed tool exchanges without changing the stored conversation."""
from __future__ import annotations

import json

from backend.common.values import ensure_dict
from backend.compaction.batch_history import host_batch
from backend.context.observations import OPEN_OBSERVATION_STATUSES
from backend.context.tool_history import shorten_receipt


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _unsettled(row):
    """Keep failed or open work, interaction and recovery controls in full."""
    for status in (row.get("status", ""), row.get("resultStatus", "")):
        if not isinstance(status, str) or status.strip().casefold() in OPEN_OBSERVATION_STATUSES:
            return True
    return (row.get("ok") is False or row.get("success") is False or row.get("completionKnown") is False
            or any(row.get(key) for key in ("isError", "error", "errorCode", "nextAction", "interrupted",
                                            "pending", "pendingInteraction", "ownsInteraction", "completionPending",
                                            "checkpointRecoveryRequired", "temporaryCleanupRequired")))


def _summary(item):
    """Return a receipt index only for fully settled actions with an original to read."""
    receipt = ensure_dict(item.get("handoffReceipt"))
    outcome = ensure_dict(item.get("outcome"))
    if (not item.get("actionId") or not item.get("runtimeTool") or not item.get("summary")
            or not isinstance(item.get("observation"), str) or not (item.get("status") or outcome.get("status"))
            or item.get("skillReadLoads") or item.get("installedSkillRead") or item.get("skillActivationSource")
            or item.get("runtimeTool") in {
                "vrcforge_ask_user", "vrcforge_call_user", "vrcforge_read_installed_skill"}
            # A delivered page can be complete while its source has more data.
            or (outcome.get("status") == "truncated" and not (receipt.get("resultRef") or item.get("observationRead")))
            or (item.get("observationTruncated") and not item.get("observationRead"))
            or any(map(_unsettled, (item, outcome, receipt, ensure_dict(receipt.get("jobStatusReceipt")))))):
        return None
    # Execution identifiers stay local to each result even when facts are shared.
    summary = {k: item[k] for k in ("runtimeTool", "actionId", "stepId", "stepIds", "summary",
                                    "outcome", "readback", "readbackEvidence") if k in item}
    if receipt.get("checkpointId"):
        summary["checkpointId"] = receipt["checkpointId"]
    return summary


def _events(calls, rows):
    if len(rows) != len(calls):
        return None
    events = []
    already_shortened = 0
    for call, row in zip(calls, rows):
        if (row.get("role") != "tool" or row.get("tool_call_id") != call.get("id")
                or not call.get("id") or row.get("runtimeTurnMedia")):
            return None
        try:
            result = ensure_dict(json.loads(row["content"]))
        except (ValueError, TypeError, KeyError):
            return None
        observations = result.get("observations")
        batch = host_batch(result)
        if (not isinstance(observations, list) or not observations or _unsettled(result)
                or batch.get("notExecuted") or batch.get("stopped") or batch.get("blockedInputs")
                or (not batch and (len(observations) > 1 or ensure_dict(call.get("function")).get("name") == "call_batch"))
                or result.get("terminal")):
            return None
        summaries = []
        for item in observations:
            if (not isinstance(item, dict) or (batch and not (item.get("stepId") or item.get("stepIds")))
                    or (summary := _summary(item)) is None):
                return None
            summaries.append(summary)
        already_shortened += any(item.get("observationRead") for item in observations)
        events.append({"observations": summaries})
    return events, already_shortened


def _buckets(messages, positions, work_budget, measure):
    # Initial pressure counts the native exchange. Then bound the open tail
    # to 16 Ki tokens of logical calls and receipts (plus one whole group).
    # Small work budgets retain the same quarter-budget cap as tool history.
    bucket_tokens = min(16 * 1024, max(1, work_budget // 4))
    size = 0
    start = 0
    for index, i in enumerate(positions[:-2]):
        assistant = messages[i]
        end = i + 1 + len(assistant["tool_calls"])
        if end > positions[index + 1]:
            continue
        for row in messages[i:end]:
            if row.get("runtimeTurnMedia"):
                continue
            if row.get("role") == "tool":
                # Charge potential page savings even before the lighter pass
                # seals its own batch, so it cannot undo an earlier closure.
                row = shorten_receipt(row) or row
            elif start:
                # Do not count signed provider copies of the same call again.
                row = {k: row[k] for k in ("role", "content", "tool_calls") if k in row}
            size += measure(_json(row))
        # Once under pressure, freeze whole exchanges in fixed-size batches.
        # Never use the growing tail, a mutable page or a previous projection as
        # the anchor for the next batch.
        if size >= (bucket_tokens if start else work_budget):
            yield positions[start:index + 1]
            start = index + 1
            size = 0


def _share_evidence(events, sources):
    """Index only complete, identical facts in earlier successes of this request."""
    for event in events:
        for item in event["observations"]:
            facts = {k: item[k] for k in ("summary", "readback", "readbackEvidence") if k in item}
            encoded = _json(facts)
            tool = item.pop("runtimeTool")
            if (not isinstance(tool, str)
                    or len(encoded) <= len(_json({"sameFactsAs": len(sources) + 1}))):
                continue
            # Never retrofit a label onto a previous message when a repeat arrives.
            key = (tool, encoded)
            if key in sources:
                for field in facts:
                    del item[field]
                item["sameFactsAs"] = sources[key]
            else:
                item["factsId"] = sources[key] = len(sources) + 1


def project_settled_history(messages, work_budget, measure):
    """Shorten only tool results in sealed buckets. Always leave two native groups and the open bucket intact."""
    positions = [i for i, row in enumerate(messages) if row.get("role") == "assistant" and row.get("tool_calls")]
    if len(positions) < 3:
        return messages, 0
    out = messages.copy()
    retired = 0
    sources = {}
    first = True
    for bucket in _buckets(messages, positions, work_budget, measure):
        for i in bucket:
            assistant = messages[i]
            calls = assistant["tool_calls"]
            if assistant.get("runtimeTurnMedia") or assistant.get("server_tool_calls"):
                continue
            group = _events(calls, messages[i + 1:i + 1 + len(calls)])
            if not group:
                continue
            events, already_shortened = group
            _share_evidence(events, sources)
            if first:
                events[0]["recovery"] = (
                    "For any shortened result use read_tool_result(executionId=callId) with its original "
                    "tool call ID and optional stepId. sameFactsAs refers to the summary and readback "
                    "evidence of the earlier factsId."
                )
                first = False
            for index, event in enumerate(events, i + 1):
                out[index] = {**messages[index], "content": _json(event)}
            retired += len(calls) - already_shortened
    return out, retired
