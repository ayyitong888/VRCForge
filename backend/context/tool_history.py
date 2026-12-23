"""Project settled native read results in stable batches, keeping session receipts intact."""

import json

from agent_tool_result_reader import TOOL_NAME
from backend.common.values import ensure_dict


def _shorten(row):
    content = row.get("content")
    if not isinstance(content, str) or len(content) < 1024:
        return None
    try:
        result = json.loads(content)
    except ValueError:
        return None
    items = ensure_dict(result).get("observations")
    if not isinstance(items, list) or len(items) != 1:
        return None
    item = ensure_dict(items[0])
    receipt = ensure_dict(item.get("handoffReceipt"))
    body = item.get("observation")
    # The session reader resolves a single observation by native call ID.
    # A repeated action ID or a turn-scoped resultRef cannot identify it.
    if (item.get("kind") != "skill" or item.get("status") != "executed"
            or ensure_dict(item.get("outcome")).get("status") != "ok"
            or item.get("changed") or item.get("observationTruncated")
            or any(receipt.get(key) for key in ("approvalId", "checkpointId", "executionId", "errorCode", "nextAction"))
            or not isinstance(body, str) or len(body) < 1024):
        return None
    item["observation"] = body[:256]
    item["observationTruncated"] = True
    item["observationRead"] = {"tool": TOOL_NAME, "arguments": {"executionId": row["tool_call_id"]}}
    return {**row, "content": json.dumps(result, ensure_ascii=False, separators=(",", ":"))}


def project_tool_history(messages, budget, measure):
    """Retire old reads in batches, retaining the newest batch and at least two groups."""
    # Savings count only removable bodies, not the entire request. With the
    # default budget each prefix change must recover at least 32k tokens.
    batch_tokens = max(1, budget // 4)
    if sum(len(row["content"]) for row in messages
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
            if short := _shorten(row):
                batch[i] = short
                saved += measure(row["content"]) - measure(short["content"])
        if saved >= batch_tokens:
            batches.append((end, batch))
            batch, saved = {}, 0
    # Derive boundaries from the start, so appending a few messages never
    # advances a rolling cutoff through the cached prefix.
    projected = messages.copy()
    count = 0
    for end, batch in batches[:-1]:
        if end > calls[-2]:
            break
        for i, row in batch.items():
            projected[i] = row
        count += len(batch)
    return projected, count
