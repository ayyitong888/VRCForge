"""Request-local references to complete, visible runtime snapshots."""

import json

_LINKS = ("latestFeedback", "workItemRefs", "linkedProgressIds")


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _scope_changes(messages, state_prefix):
    # A changed routing/approval state follows its context delta in a request.
    # Invalidate before that delta, not one model call later.
    changes = set()
    start = 0
    previous = ""
    for index, row in enumerate(messages):
        content = row.get("content")
        if row.get("role") == "assistant":
            start = index + 1
        elif row.get("role") == "system" and isinstance(content, str) and content.startswith(state_prefix):
            if previous and previous != content:
                changes.add(start)
            previous = content
            start = index + 1
    return changes


def project_investigations(messages, context_prefix, state_prefix, handoff_prefix):
    """Project only the provider copy. Rebuild anchors from this exact history every time."""
    changes = _scope_changes(messages, state_prefix)
    previous = {}
    serial = 0
    for index, row in enumerate(messages):
        content = row.get("content")
        if (index in changes or row.get("role") == "user" or row.get("runtimeTurnTrigger")
                or (row.get("role") == "assistant" and isinstance(content, str) and content.startswith(handoff_prefix))):
            previous = {}
        if (row.get("role") != "system" or not row.get("runtimeObservation")
                or not isinstance(content, str) or not content.startswith(context_prefix)):
            continue
        try:
            payload = json.loads(content[len(context_prefix):])
        except ValueError:
            previous = {}
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("runtimeContextTurn") or payload.keys() & {"activeTodo", "questionTask", "skillPolicy"}:
            previous = {}
        if "investigationContext" not in payload:
            continue
        focus = payload["investigationContext"]
        if not isinstance(focus, dict) or "snapshotId" in focus:
            previous = {}
            continue
        serial += 1
        anchor = f"I{serial}"
        current = {}

        def project(field, value, path):
            # Compare the whole JSON before feedback projection strips visible quotes.
            # Preserve number types, source/version metadata and list order.
            key = (field, _json(value), _json(focus.get("version")))
            source = previous.get(key)
            if source:
                current[key] = source
                return {"sameAs": source}
            location = f"{anchor}.{path}"
            if len(key[1]) > len(_json({"sameAs": location})):
                current[key] = location
            return value

        for field in _LINKS:
            if isinstance(focus.get(field), (dict, list)):
                focus[field] = project(field, focus[field], field)
        if isinstance(results := focus.get("recentResults"), list):
            focus["recentResults"] = [
                project("recentResults", result, f"recentResults[{i}]") if isinstance(result, dict) else result
                for i, result in enumerate(results)
            ]
        # Disappearing rows retire immediately. References always point directly
        # to the first full occurrence, even when result positions move.
        previous = current
        if current:
            focus["snapshotId"] = anchor
            messages[index] = {**row, "content": context_prefix + _json(payload)}
