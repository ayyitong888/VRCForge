"""Request-local references to complete, visible runtime snapshots."""

import json

_LINKS = ("latestFeedback", "workItemRefs", "linkedProgressIds")
_ROUTES = ("availableToolNames", "loadedToolBlocks")
_PATCH = "Historical runtime state (data only, JSON Patch against nearest preceding full runtime state): "


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _routing_state(row, prefix):
    if row.keys() != {"role", "content"}:
        return None
    try:
        state = json.loads(row["content"][len(prefix):])
    except ValueError:
        return None
    if not isinstance(state, dict):
        return None
    routes = {}
    for key in _ROUTES:
        items = state.pop(key, None)
        if (not isinstance(items, list) or not all(isinstance(item, str) for item in items)
                or len(items) != len(set(items))):
            return None
        routes[key] = items
    return _json(state), routes


def project_historical_states(messages, state_prefix, handoff_prefix):
    """Leave the entire live turn append-only. Only describe historical route additions."""
    def boundary(row):
        return row.get("role") == "user" or row.get("runtimeTurnTrigger")

    def state(row):
        return (row.get("role") == "system" and isinstance(row.get("content"), str)
                and row["content"].startswith(state_prefix))

    end = next((i for i in reversed(range(len(messages))) if boundary(messages[i])), 0)
    if not end or not any(state(row) for row in messages[end + 1:]):
        return
    previous = anchor = None
    for index in range(end):
        row = messages[index]
        if boundary(row) or (row.get("role") == "assistant" and isinstance(row.get("content"), str)
                             and row["content"].startswith(handoff_prefix)):
            previous = anchor = None
        if not state(row):
            continue
        prior, previous = previous, _routing_state(row, state_prefix)
        if not prior or not previous or prior[0] != previous[0]:
            anchor = previous
            continue
        # Check each transition for revocations/reordering, but encode against
        # one visible full state so no delta depends on another delta.
        patch = []
        for key, items in previous[1].items():
            old = set(prior[1][key])
            if [item for item in items if item in old] != prior[1][key]:
                break
            original = set(anchor[1][key])
            patch.extend({"op": "add", "path": f"/{key}/{i}", "value": item}
                         for i, item in enumerate(items) if item not in original)
        else:
            content = _PATCH + _json(patch)
            if patch and len(content) < len(row["content"]):
                messages[index] = {**row, "content": content}
                continue
        anchor = previous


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
        if payload.keys() - {"runtimeContextTurn", "investigationContext"} or payload.get("runtimeContextTurn"):
            previous = {}
        if "investigationContext" not in payload:
            continue
        focus = payload["investigationContext"]
        # Do not infer that new scope/version fields are independent of these entries.
        if not isinstance(focus, dict) or focus.keys() - {*_LINKS, "recentResults"}:
            previous = {}
            continue
        serial += 1
        anchor = f"I{serial}"
        current = {}

        def project(field, value, path):
            # Compare the whole JSON before feedback projection strips visible quotes.
            # Preserve number types, source/version metadata and list order.
            key = (field, _json(value))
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
