"""Project settled native results in stable batches, keeping session receipts intact."""

import json

from agent_tool_result_reader import TOOL_NAME
from backend.common.values import ensure_dict
from backend.compaction.batch_history import host_batch


def shorten_receipt(row):
    content = row.get("content")
    if not isinstance(content, str) or len(content) < 1024:
        return None
    try:
        result = json.loads(content)
    except ValueError:
        return None
    items = ensure_dict(result).get("observations")
    if not isinstance(items, list) or not items:
        return None
    batch = host_batch(result)
    if batch.get("stopped") or batch.get("notExecuted") or (len(items) > 1 and not batch):
        return None
    changed = False
    for item in items:
        item = ensure_dict(item)
        if batch and not item.get("stepId") and not item.get("stepIds"):
            continue
        changed |= bool(_shorten_item(item, row.get("tool_call_id")))
    if not changed:
        return None
    projected = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    return {**row, "content": projected} if len(projected) < len(content) else None


def _without_turn_hint(body, receipt):
    """A historical call selector supersedes a turn-local hint, never a validated snapshot."""
    control, marker, tail = body.rpartition("; resultContinuation=")
    if not marker:
        return body
    try:
        descriptor = json.loads(tail)
    except ValueError:
        return body
    if (ensure_dict(descriptor).get("scope") != "current_turn" or not receipt.get("resultRef")
            or descriptor.get("resultRef") != receipt["resultRef"]):
        return body
    return control


def _retire_page(body):
    control, marker, tail = body.partition("; modelInformationPage=")
    if not marker:
        return body
    try:
        page, end = json.JSONDecoder().raw_decode(tail)
    except ValueError:
        return body
    if (ensure_dict(page).get("source") != "owner_model" or not page.get("hasMore")
            or not tail.startswith("; modelInformationContinuation=", end)):
        return body
    return control


def _shorten_item(item, call_id):
    receipt = ensure_dict(item.get("handoffReceipt"))
    body = item.get("observation")
    # The owner resolves call ID plus step ID, never a repeated action ID.
    if (not call_id or item.get("observationTruncated") or item.get("isError")
            or receipt.get("errorCode") or receipt.get("nextAction") or receipt.get("interrupted")
            or not isinstance(body, str) or len(body) < 1024):
        return False
    state = (item.get("kind"), item.get("status"), ensure_dict(item.get("outcome")).get("status"))
    if state == ("write", "done", "done"):
        # Preserve the whole control plane, including verification, effects,
        # differing readbacks and any checkpoint or approval references.
        if not receipt.get("executionId") or "readback" not in item:
            return False
        short = _without_turn_hint(_retire_page(body), receipt)
    elif state == ("shell", "done", "done") and receipt.get("executionId"):
        # Keep the executed input, exit/side-effect controls and stderr. The
        # complete stdout is recoverable from the exact execution receipt.
        control, marker, tail = body.rpartition("; readEvidence=")
        if not marker:
            return False
        try:
            evidence = json.loads(tail)
        except ValueError:
            return False
        output = ensure_dict(evidence).get("stdout")
        if not isinstance(output, str) or not output or evidence.get("truncated") or evidence.get("sourceTruncated"):
            return False
        evidence["stdoutCharsInOriginal"] = len(evidence.pop("stdout"))
        short = control + marker + json.dumps(evidence, ensure_ascii=False, separators=(",", ":"))
    elif state == ("skill", "executed", "ok"):
        if (item.get("changed") or receipt.get("approvalId") or item.get("skillReadLoads")
                or item.get("installedSkillSource") or item.get("installedSkillRead")
                or item.get("skillActivationSource") or item.get("loadedToolDefinitions")):
            return False
        if any(field in body for field in ("userAnswer=", "installedSkillRead=")):
            return False
        short = _without_turn_hint(_retire_page(body), receipt)
        # Keep scan coverage, visual evidence, recovery state and original
        # decisions intact. Ordinary settled reads can retire supporting data.
        if not any(receipt.get(key) for key in ("checkpointId", "executionId", "inspectionScope", "resultStatus")):
            control, marker, _ = short.partition("; structuredEvidence=")
            if marker:
                short = control
            elif "; " not in short and not short.lstrip().startswith(("{", "[")):
                short = short[:256]
    else:
        return False
    if len(short) >= len(body):
        return False
    item["observation"] = short
    item["observationTruncated"] = True
    args = {"executionId": call_id}
    if item.get("stepId"):
        args["stepId"] = item["stepId"]
    elif item.get("stepIds"):
        args["stepId"] = item["stepIds"][0]
    item["observationRead"] = {"tool": TOOL_NAME, "arguments": args}
    return True


def project_tool_history(messages, budget, measure):
    """Retire old supporting evidence in batches, retaining at least the two latest groups."""
    # Savings count only removable bodies, not the entire request. With the
    # default budget each prefix change must recover at least 32k tokens.
    batch_tokens = max(1, budget // 4)
    if sum(measure(row["content"]) for row in messages
           if row.get("role") == "tool" and isinstance(row.get("content"), str)) < 2 * batch_tokens:
        return messages, 0
    calls = [i for i, row in enumerate(messages) if row.get("role") == "assistant" and row.get("tool_calls")]
    if len(calls) < 3:
        return messages, 0
    batches, batch = [], {}
    saved = 0
    for start in calls:
        group = messages[start]["tool_calls"]
        end = start + 1 + len(group)
        results = messages[start + 1:end]
        # Session admission owns ID uniqueness. An in-flight parallel group
        # may have only some results, in which case retain the entire group.
        if {row.get("tool_call_id") for row in results if row.get("role") == "tool"} != {call["id"] for call in group}:
            continue
        for i, row in enumerate(results, start + 1):
            if short := shorten_receipt(row):
                batch[i] = short
                saved += measure(row["content"]) - measure(short["content"])
        if saved >= batch_tokens:
            batches.append((end, batch))
            batch, saved = {}, 0
    # Derive boundaries from the start, so appending a few messages never
    # advances a rolling cutoff through the cached prefix.
    projected = messages.copy()
    count = 0
    for end, batch in batches:
        if end > calls[-2]:
            break
        for i, row in batch.items():
            projected[i] = row
        count += len(batch)
    return projected, count
