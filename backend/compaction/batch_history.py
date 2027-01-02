"""Match native receipts to requests without inferring batch ownership from output order."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import json

from backend.common.values import _unique_model_json_object, ensure_dict


def _id(value):
    return value if isinstance(value, str) and value.strip() else ""


def host_batch(receipt):
    """Recognize the host's child envelope even when the parent call is outside the history."""
    batch = ensure_dict(receipt.get("batch"))
    count, skipped = batch.get("count"), batch.get("notExecuted")
    observations = receipt.get("observations")
    if (type(count) is not int or count <= 0 or not isinstance(skipped, list)
            or not all(map(_id, skipped)) or not isinstance(observations, list)):
        return {}
    children = set(skipped)
    for _, single, group in _selectors(observations):
        children.update(group or ([single] if single else []))
    return batch if len(children) == count else {}


def history_key(call_id, step_id="", step_ids=()):
    """Keep a grouped write distinct from a single step, even with one writer."""
    group = tuple(step_ids) if isinstance(step_ids, (list, tuple)) and all(map(_id, step_ids)) else ()
    return call_id, _id(step_id), group


@dataclass(frozen=True)
class HistoryRow:
    call_id: str
    request_order: tuple[int, int, int]
    call: dict
    envelope: dict
    receipt: dict
    observation: dict
    step_id: str
    step_ids: tuple[str, ...]
    request_steps: tuple[dict, ...]
    tools: tuple[str, ...]
    arguments: dict | None
    pending: bool
    not_executed: bool
    batch: bool

    @property
    def assistant_index(self):
        return self.request_order[0]

    @property
    def key(self):
        return history_key(self.call_id, self.step_id, self.step_ids)

    @property
    def is_wait_read(self):
        """An automatic read belongs to its writer, not to a second model request."""
        if self.observation.get("kind") != "skill" or self.step_id or self.step_ids:
            return False
        if self.observation.get("waitForActionId"):
            return True
        # Old single-call receipts omitted the link. Only one writer can own the call.
        return not self.batch and any(row.get("kind") == "write" for row, _, _ in
                                      _selectors(self.receipt.get("observations")))

    def wait_reads(self):
        action = _id(self.observation.get("actionId"))
        rows = list(_selectors(self.receipt.get("observations")))
        writers = [row for row, _, _ in rows if row.get("kind") == "write"]
        if not action or sum(writer.get("actionId") == action for writer in writers) != 1:
            return []
        implicit = not self.batch and len(writers) == 1
        return [row for row, single, group in rows if not single and not group and row.get("kind") == "skill"
                and row.get("waitForActionId", action if implicit else None) == action]

    @property
    def tool(self):
        return self.tools[0] if not self.step_ids and self.tools else ""

    @property
    def correction_for_action_id(self):
        name = ensure_dict(self.call.get("function")).get("name")
        if _correction(name, self.envelope):
            return _id(self.envelope.get("correction_for_action_id")) or None
        return None

    @property
    def selector(self):
        if self.step_ids:
            return {"stepIds": list(self.step_ids)}
        return {"stepId": self.step_id} if self.step_id else {}


def history_object(value):
    if isinstance(value, str):
        try:
            value = json.loads(value, object_pairs_hook=_unique_model_json_object)
        except (ValueError, RecursionError):
            return None
    return value if isinstance(value, dict) else None


def _has_reference(value):
    if isinstance(value, dict):
        return "$from" in value or any(map(_has_reference, value.values()))
    return isinstance(value, list) and any(map(_has_reference, value))


def _step_index(envelope):
    steps = envelope.get("steps")
    index = {}
    for number, step in enumerate(steps if isinstance(steps, list) else (), 1):
        # Only the request defines default IDs. A receipt must name its step.
        if isinstance(step, dict) and (key := _id(step.get("id", str(number)))):
            index[key] = (number - 1, step) if key not in index else None
    return index


def _correction(name, envelope):
    return name in ("runtime_action", "vrcforge_runtime_action") and envelope.get("action") == "correct"


def _single(name, envelope):
    if name in ("call_tool", "vrcforge_call_tool") or _correction(name, envelope):
        args = envelope.get("arguments", envelope.get("parameters"))
        if "arguments" in envelope and "parameters" in envelope:
            return "", None
        return _id(envelope.get("tool")), args
    return name, envelope


def _selectors(observations):
    for row in observations if isinstance(observations, list) else ():
        if isinstance(row, dict):
            _, single, group = history_key("", row.get("stepId"), row.get("stepIds"))
            yield row, single, group


def _rows(call_id, owner, call, content, canonical):
    fn = ensure_dict(call.get("function"))
    name = _id(fn.get("name"))
    envelope = history_object(fn.get("arguments"))
    pending = content is None
    receipt = content or {}
    batch = name == "call_batch" or (not name and bool(host_batch(receipt)))
    steps = _step_index(envelope or {}) if name == "call_batch" else {}
    skipped = ensure_dict(receipt.get("batch")).get("notExecuted") if batch else None
    omitted = dict.fromkeys(item for item in skipped if _id(item)) if isinstance(skipped, list) else {}
    rows = list(_selectors(receipt.get("observations")))
    if not batch:
        rows = [(row, "", ()) for row, _, _ in rows]
    # A repeated ID, including overlap with a grouped write, has no unique receipt.
    counts = Counter(key for _, single, group in rows for key in (single, *group) if key)
    if pending:
        rows.extend(({}, key, ()) for key in steps)
    else:
        rows.extend(({}, key, ()) for key in omitted if key not in counts)
    if not rows:
        rows.append(({}, "", ()))

    for observation, single, group in rows:
        keys = group or ((single,) if single else ())
        position = -1
        matched = ()
        targets = ()
        arguments = None
        if batch:
            if keys and not (single and group) and all(counts[key] <= 1 and steps.get(key) for key in keys):
                position = min(steps[key][0] for key in keys)
                matched = tuple(steps[key][1] for key in keys)
                targets = tuple((_id(s.get("tool")), s.get("arguments")) for s in matched)
        elif name and envelope is not None:
            targets = (_single(name, envelope),)
        names = []
        for target, args in targets:
            if not target or not isinstance(args, dict) or not (resolved := canonical(target, args)):
                names.clear()
                break
            names.append(resolved)
            if not group and not (batch and _has_reference(args)):
                arguments = args
        not_executed = any(key in omitted for key in keys) or any(
            item.get("status") == "not_executed" or ensure_dict(item.get("outcome")).get("status") == "not_executed"
            for item in (receipt, observation))
        yield HistoryRow(
            call_id=call_id, request_order=(*owner, position), call=call, envelope=envelope or {},
            receipt=receipt, observation=observation, step_id=single, step_ids=group, request_steps=matched,
            tools=tuple(names), arguments=arguments, pending=pending, not_executed=not_executed,
            batch=batch,
        )


def iter_history(messages, tools=None, catalog=None, *, resolve=None):
    """Consume messages once. The dispatch owner supplies its model_operation resolver and directory."""
    def canonical(name, arguments):
        if tools is None:
            return name
        from backend.tools.modes import operation_target

        route = resolve(name, arguments, tools, catalog=catalog)
        if route is not None and operation_target(route, arguments)[0] is not None:
            return route.name
        return ""

    pending = {}
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        if message.get("role") == "assistant":
            for ordinal, call in enumerate(message.get("tool_calls") or ()):
                if isinstance(call, dict) and (identity := _id(call.get("id"))):
                    pending[identity] = ((index, ordinal), call) if identity not in pending else ((-1, -1), {})
        elif message.get("role") == "tool":
            identity = _id(message.get("tool_call_id"))
            owner, call = pending.pop(identity, ((-1, -1), {}))
            content = history_object(message.get("content")) or {}
            yield from _rows(identity, owner, call, content, canonical)
    for identity, (owner, call) in pending.items():
        yield from _rows(identity, owner, call, None, canonical)
