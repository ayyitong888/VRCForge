"""Compact new native receipts only. The owner's evidence and pages stay intact."""
from __future__ import annotations

import json

from backend.common.values import ensure_dict
from planner_structured_tool_evidence import project_structured_tool_evidence


def _json(value, *, sort=False):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=sort)


def _same(left, right):
    # JSON equality distinguishes false, 0 and 0.0. Field ordering is immaterial.
    return _json(left, sort=True) == _json(right, sort=True)


def _section(text, name, transform):
    """Edit only an unambiguous complete host JSON field, never a page fragment."""
    marker = "; " + name + "="
    if text.count(marker) != 1:
        return text
    prefix, body = text.split(marker, 1)
    try:
        field, end = json.JSONDecoder().raw_decode(body)
    except (ValueError, RecursionError):
        return text
    if not isinstance(field, dict) or (end < len(body) and not body.startswith("; ", end)):
        return text
    transform(field)
    return prefix + marker + _json(field) + body[end:]


def _remove_copies(target, source):
    for key in target.keys() & source.keys():
        if _same(target[key], source[key]):
            del target[key]


def _progress_page(step, sanitize):
    result = ensure_dict(step.get("result"))
    descriptor = ensure_dict(step.get("resultRead"))
    request = ensure_dict(descriptor.get("nextRequest"))
    items = result.get("items")
    if (result.get("schema") != "vrcforge.agent_progress.v1" or result.get("ok") is not True
            or not isinstance(items, list)
            or not all(isinstance(row, dict) for row in items) or not request
            or not descriptor.get("resultRef")):
        return None

    # Retain the entire returned list, pending reasons and detached trial facts.
    # Historical journal metadata and completed narratives remain in the reader.
    todos = []
    omitted = set()
    for item in items:
        metadata = {"schema", "event", "owner", "sessionId", "projectRoot", "createdAt", "updatedAt", "order"}
        if item.get("status") == "completed":
            metadata.update(("summary", "investigation", "milestones"))
        if item.get("progressId") and item.get("id") == item["progressId"]:
            metadata.add("id")
        omitted.update(item.keys() & metadata)
        todos.append({k: v for k, v in item.items() if k not in metadata})
    if not omitted:
        return None
    public = project_structured_tool_evidence(
        {**result, "items": todos}, sanitize_text=sanitize, mode="runtimecomplete")
    data = public["data"]
    if public["truncated"] or len(data.get("items", [])) != len(items):
        return None
    data["todos"] = data.pop("items")
    if public["redactedFields"]:
        data["redactedFields"] = public["redactedFields"]
    return _json({**data, "authority": public["authority"], "truncated": True,
                  "omittedItemFields": sorted(omitted), "scope": descriptor["scope"], "nextRequest": request})


def compact_native_receipt(observation, step=None, *, sanitize=None):
    """Project one native observation at emission, never change a retained transaction."""
    outcome = ensure_dict(observation.get("outcome"))
    text = observation.get("observation")
    if (not isinstance(text, str) or outcome.get("status") not in ("ok", "done", "empty")
            or observation.get("status") not in ("executed", "done") or observation.get("isError")):
        return observation
    if step and sanitize and step.get("tool") == "vrcforge_progress_list":
        page = _progress_page(step, sanitize)
        if page and (len(page) < len(text) or ensure_dict(
                ensure_dict(step.get("modelInformationRead")).get("page")).get("hasMore")):
            return {**observation, "observation": page}

    projected = dict(observation)
    readback = observation.get("readback")
    evidence = ensure_dict(observation.get("readbackEvidence"))
    if readback is not None and "readback" in evidence and _same(evidence["readback"], readback):
        rest = {key: value for key, value in evidence.items() if key != "readback"}
        if rest:
            projected["readbackEvidence"] = rest
        else:
            projected.pop("readbackEvidence")

    control = {}

    def canonical(field):
        # The outer receipt and handoff already carry these exact owner facts.
        _remove_copies(field, observation)
        _remove_copies(field, ensure_dict(observation.get("handoffReceipt")))
        control.update(field)

    def structured(field):
        if field.get("authority") != "untrusted_tool_output":
            return
        data = ensure_dict(field.get("data"))
        if readback is not None and "readback" in data and _same(data["readback"], readback):
            del data["readback"]
            # Some owners also mirror the exact readback at result root.
            _remove_copies(data, ensure_dict(readback))
        # Only the same operation's verification/commit facts are redundant.
        for key in ("mutationStarted", "committed", "checkpointRecoveryRequired", "temporaryCleanupRequired"):
            if key in data and key in control and _same(data[key], control[key]):
                del data[key]
        if "summary" in data and "summary" in observation and _same(data["summary"], observation["summary"]):
            del data["summary"]
        # Keep both completeness flags. Nonzero omission and privacy counts are evidence.
        for key in ("omittedFields", "omittedItems", "omittedChars", "redactedFields"):
            if field.get(key) == 0:
                del field[key]
        if field.get("continuation") == "":
            del field["continuation"]

    def continuation(field):
        if field.get("scope") == "current_turn" and field.get("nextRequest") and field.get("instructions"):
            field["instructions"] = ("Use nextRequest or collection jsonPointer with offset 0 or exact "
                                     "matchNameOrPath. Do not rerun. Expires at turn end.")

    # Paged text offsets address the unmodified owner payload. Only edit
    # outer controls; never substitute inside a quoted page or source text.
    head, marker, page = text.partition("; modelInformationPage=")
    head = _section(head, "canonicalOutcome", canonical)
    if isinstance(observation.get("summary"), str):
        # These are renderer-owned adjacent fields, not a search in quoted data.
        prefix, boundary, suffix = head.partition("; structuredEvidence=")
        if boundary:
            prefix = prefix.removesuffix("; outcomeSummary=" + observation["summary"])
            head = prefix + boundary + suffix
    head = _section(head, "structuredEvidence", structured)
    head = _section(head, "resultContinuation", continuation)
    projected["observation"] = head + marker + page
    return projected
