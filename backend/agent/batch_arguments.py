"""Validate flat provider batches against the same live contracts as individual calls."""
from __future__ import annotations

import json
from dataclasses import dataclass

from agent_tool_result_reader import select_result_field
from backend.common.values import _unique_model_json_object
from backend.context.observations import sanitize_planner_observation_text
from backend.context.selection import model_operation, model_tool_payload
from backend.tools.contracts import resolve_catalog_tool
from backend.tools.modes import operation_target
from backend.tools.schemas import validate_planner_tool_arguments
from backend.unity.batch_writes import BatchWriteError, compile_writes
from backend.unity.transaction_contract import NAME as TRANSACTION
from planner_structured_tool_evidence import project_structured_tool_evidence
from tool_effect import ToolEffect


class BatchError(ValueError):
    def __init__(self, path, code, message, *, issues=None, schema=None):
        super().__init__(f"{path} ({code}): {message}")
        self.issues = issues or [{"path": path, "code": code}]
        self.schema = schema

    def rejection(self, raw):
        return {"kind": "skill", "tool": "call_batch", "arguments": raw, "summary": str(self),
                "issues": self.issues, **({"inputSchema": self.schema} if self.schema else {})}


def _raise_invalid(error, prefix):
    issues = []
    for item in error.get("issues") or [{}]:
        field = item.get("path", "")
        if item.get("code") == "tool_not_visible" and field == "arguments":
            path = prefix + ".tool"
        else:
            path = prefix + (".arguments" if prefix else "")
            if field and field != "$" and not (prefix and field == "arguments"):
                path += ("." if path and not field.startswith("[") else "") + field
        issues.append({**item, "path": path or "arguments"})
    raise BatchError(issues[0]["path"], issues[0].get("code", "invalid_arguments"),
                     error.get("summary", "Check the registered tool inputs."),
                     issues=issues, schema=error.get("inputSchema"))


def _map_fields(value, path, reference):
    if isinstance(value, list):
        return [_map_fields(item, f"{path}[{i}]", reference) for i, item in enumerate(value)]
    if not isinstance(value, dict):
        return value
    if "$from" in value:
        if set(value) != {"$from", "pointer"} or not isinstance(value["$from"], str) or not (
                isinstance(value["pointer"], str) and value["pointer"].startswith("/")):
            raise BatchError(path, "invalid_reference", 'Use {"$from":"earlier-id","pointer":"/field"}.')
        return reference(value, path)
    return {key: _map_fields(item, path + "." + key, reference) for key, item in value.items()}


def _contains_reference(value):
    if isinstance(value, list):
        return any(_contains_reference(item) for item in value)
    if isinstance(value, dict):
        return "$from" in value or "$ref" in value or any(_contains_reference(item) for item in value.values())
    return False


def _field(source, pointer, field, *, for_write):
    """The original public value, never a clipped display string or a hidden field."""
    sanitize = sanitize_planner_observation_text
    try:
        value = select_result_field(source, pointer, sanitize)
    except (ValueError, PermissionError, TypeError, IndexError) as exc:
        raise BatchError(field, "field_unavailable", "The referenced result field is missing or private.") from exc
    # A pointer into a partial enumeration does not prove the chosen scope.
    node = source
    for segment in pointer.split("/")[1:]:
        if isinstance(node, dict):
            if (node.get("truncated") or node.get("sourceTruncated") or node.get("hasMore")
                    or node.get("enumerationComplete") is False or node.get("ambiguous")):
                raise BatchError(field, "incomplete_source", "The source is partial or ambiguous. Inspect its original.")
            node = node[segment.replace("~1", "/").replace("~0", "~")]
        else:
            if for_write and len(node) != 1:
                raise BatchError(field, "selection_required", "A write needs an explicit choice from the returned items.")
            node = node[int(segment)]
    projected = project_structured_tool_evidence([value], sanitize_text=sanitize, mode="runtimecomplete")
    if (projected["truncated"] or projected["sourceTruncated"] or projected["redactedFields"]
            or projected["data"] != [value] or (for_write and _contains_reference(value))):
        raise BatchError(field, "field_unavailable", "The full field cannot be forwarded as public evidence.")
    return projected["data"][0]


@dataclass(frozen=True)
class Step:
    index: int
    id: str
    tool: str
    arguments: dict
    target: object
    dependencies: dict[str, list[str]]

    @property
    def path(self):
        return f"steps[{self.index}]"

    def payload(self, tools, catalog, results, write_ids=()):
        def resolve(ref, field):
            name = ref["$from"]
            if name in write_ids:
                return ref
            if name not in results:
                raise BatchError(field, "dependency_unavailable", "No verified result for this step.")
            return _field(results[name], ref["pointer"], field, for_write=self.target.write)

        args = _map_fields(self.arguments, self.path + ".arguments", resolve)
        current = _target(tools, catalog, self.tool, args, self.path)
        if current != self.target:
            raise BatchError(self.path + ".tool", "scope_changed", "The selected tool or its authority changed.")
        # Only explicit transaction args accept deferred Core handles. Run the
        # same schema and endpoint checks as a direct call before compiling.
        payload, error = model_tool_payload("call_tool", {"tool": self.tool, "arguments": args}, tools, catalog=catalog)
        if error:
            _raise_invalid(error, self.path)
        if payload.get("progressDelta") or payload.get("checkpointChoice"):
            raise BatchError(self.path, "step_control", "Use progressDelta on the batch. A batch requires protection.")
        return payload


def _target(tools, catalog, name, args, path):
    if name == "call_batch":
        raise BatchError(path + ".tool", "nested_batch",
                         "Use call_batch only at the top level; its write group must use an explicit vrcforge_execute_transaction call.")
    op = model_operation(name, args, tools, catalog=catalog)
    if not op:
        _, error = model_tool_payload("call_tool", {"tool": name, "arguments": args}, tools, catalog=catalog)
        if error:
            _raise_invalid(error, path)
        raise BatchError(path + ".tool", "tool_not_visible", "Choose a unique live tool name.")
    target, _ = operation_target(op, args)
    if target is None:
        raise BatchError(path + ".arguments.mode", "mode", "Choose an advertised operation mode.")
    if target.effective_effect is ToolEffect.SESSION or target.category.startswith("runtime/"):
        raise BatchError(path + ".tool", "separate_action",
                         "Session and control operations are top-level calls, not batch steps. Independent top-level calls in one response are dispatched serially.")
    if target.effective_effect is ToolEffect.WRITE and not target.write:
        raise BatchError(path + ".tool", "unsupported_write",
                         "This write has no supervised transaction writer; use its separate top-level call if available.")
    return target


def parse_batch(raw, tools, catalog):
    dispatcher = next((t for t in tools if t.name == "call_batch" and t.category == "runtime/dispatch"), None)
    if dispatcher is None:
        raise BatchError("call_batch", "tool_not_visible", "This batch entry is not currently available.")
    try:
        data = json.loads(raw, object_pairs_hook=_unique_model_json_object)
    except (ValueError, TypeError, RecursionError) as exc:
        raise BatchError("arguments", "invalid_json", "Expected one JSON object with unique keys.") from exc
    validation = validate_planner_tool_arguments(dispatcher.input_schema, data)
    if not validation.get("ok"):
        _raise_invalid(validation, "")
    steps, prior = [], set()
    writing = False
    for i, item in enumerate(data["steps"]):
        path = f"steps[{i}]"
        step_id = item.get("id", str(i + 1))
        if not step_id.strip() or step_id in prior:
            raise BatchError(path + ".id", "duplicate_step", "Supply a unique, nonempty step ID.")
        dependencies = {}

        def dependency(ref, field):
            if ref["$from"] not in prior:
                raise BatchError(field, "invalid_dependency", "A reference must name an earlier step.")
            dependencies.setdefault(ref["$from"], []).append(field)

        _map_fields(item["arguments"], path + ".arguments", dependency)
        target = _target(tools, catalog, item["tool"], item["arguments"], path)
        if writing and not target.write:
            raise BatchError(path + ".tool", "transaction_boundary",
                             "Place batch reads before an explicit transaction write. The transaction returns its persisted readback; a later read is a separate top-level call.")
        writing = target.write
        step = Step(i, step_id, item["tool"], item["arguments"], target, dependencies)
        if not dependencies:
            step.payload(tools, catalog, {})
        steps.append(step)
        prior.add(step_id)
    return steps, data.get("progressDelta")


def write_group(steps, tools, catalog, results, project_root):
    group, write_ids = [], set()
    for step in steps:
        payload = step.payload(tools, catalog, results, write_ids)
        group.append({"id": step.id, "tool": step.target.runtime_name, "arguments": payload["write_params"]})
        write_ids.add(step.id)
    transaction = resolve_catalog_tool(tools, TRANSACTION)
    if transaction is None:
        raise BatchError(steps[0].path + ".tool", "transaction_unavailable",
                         "The current scope cannot authorize an atomic transaction. Nothing was written.")
    try:
        params = compile_writes(group, project_root)
    except BatchWriteError as exc:
        failed = next((s for s in steps if s.id == exc.step_id), steps[0])
        raise BatchError(failed.path + "." + exc.field, "unsupported_transaction",
                         f"{exc} High-level composite writes must be separate top-level calls; only explicit vrcforge_execute_transaction calls form a batch write group.") from exc
    if transaction.mode_targets:
        params = {**params, "mode": "apply"}
    payload, error = model_tool_payload("call_tool", {"tool": transaction.name, "arguments": params}, tools, catalog=catalog)
    if error:
        _raise_invalid(error, steps[0].path)
    if payload.get("action") != "write":
        raise BatchError(steps[0].path, "transaction_unavailable", "The authorized transaction writer is unavailable.")
    return payload, group
