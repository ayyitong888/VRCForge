"""Resolve historical receipt selectors within the caller's session snapshot."""
from collections.abc import Mapping
import json


def batch_for_call(messages, call_id):
    """Prefer an original batch. A mixed copy still has individually readable members."""
    seen = False
    partial = None
    for message in reversed(messages):
        if (not isinstance(message, Mapping) or message.get("role") != "tool"
                or message.get("tool_call_id") != call_id):
            continue
        try:
            result = json.loads(message["content"])
        except (KeyError, TypeError, ValueError):
            continue
        rows = result.get("observations") if isinstance(result, dict) else None
        if not isinstance(rows, list):
            continue
        members = [row for row in rows if isinstance(row, dict) and (row.get("stepId") or row.get("stepIds"))]
        if not members:
            continue
        seen = True
        if not all(isinstance(row, dict) for row in rows):
            continue
        if not any(row.get("observationTruncated") for row in rows):
            return True, {**result, "callId": call_id}
        if partial is None and any(not row.get("observationTruncated") for row in members):
            partial = {**result, "callId": call_id}
    return seen, partial


def child_selector(params):
    if "stepId" not in params:
        return {}
    if (not isinstance(params["stepId"], str) or not params["stepId"].strip() or "executionId" not in params
            or set(params) - {"executionId", "stepId", "textOffset"}):
        raise ValueError("Use stepId with its exact parent executionId and an optional textOffset")
    return {"stepId": params["stepId"]}


def batch_member(record, call_id, step_id):
    matches = [item for item in record.get("observations", []) if isinstance(item, Mapping)
               and (item.get("stepId") == step_id or (
                   isinstance(item.get("stepIds"), list) and step_id in item["stepIds"]))]
    if record.get("callId") != call_id or len(matches) != 1 or matches[0].get("observationTruncated"):
        raise ValueError("The stepId has no unique original receipt in this batch")
    return matches[0]


def archive_record(context, identity):
    """Resolve an already validated sourceDigest:recordIndex in the bound recovery archive."""
    digest, index_text = identity.split(":")
    index = int(index_text)
    archive = (context.archive_lookup(digest) if context.archive_lookup else
               next((item for item in context.archives() if item["sourceDigest"] == digest), None))
    if archive is None:
        raise ValueError("The archive is unavailable in this session and project. Use historyQuery to find a retained source.")
    if index >= len(archive["sourceEntries"]):
        raise ValueError("This record index is unavailable in the specified archive. Copy an archiveId from a historyQuery match.")
    return archive["sourceEntries"][index]
