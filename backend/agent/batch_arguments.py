"""Validate flat provider batches against the same live contracts as individual calls."""
from __future__ import annotations

import json
from dataclasses import dataclass, replace

from agent_tool_result_reader import PAGE_SCHEMA, select_result_field
from backend.agent.child_results import reference_facts
from backend.common.paths import matches_saved_path
from backend.common.values import _unique_model_json_object
from backend.context.observations import sanitize_planner_observation_text
from backend.context.page_progress import published_coordinates
from backend.context.selection import model_operation, model_tool_payload
from backend.tools.contracts import resolve_catalog_tool
from backend.tools.modes import operation_target
from backend.tools.schemas import validate_planner_tool_arguments
from backend.unity.batch_writes import BatchWriteError, compile_writes, member_arguments, supervised_group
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
    facts = reference_facts(source, for_write=for_write)
    if isinstance(source, dict) and source.get("schema") == PAGE_SCHEMA and source.get("verified") is False:
        facts = {} if for_write else published_coordinates(source)
    # The producer publishes its next page even when the enumeration itself is incomplete.
    if not for_write and facts is source and isinstance(source, dict) and source.get("hasMore") is True:
        coordinates = published_coordinates(source)
        if pointer[1:] in coordinates:
            facts = coordinates
    try:
        value = select_result_field(facts, pointer, sanitize)
        if facts is not source and isinstance(value, (dict, list)):
            raise ValueError("A control field cannot supply the entire report.")
    except (ValueError, PermissionError, TypeError, IndexError) as exc:
        raise BatchError(field, "field_unavailable", "The referenced result field is missing or private.") from exc
    # A pointer into a partial enumeration does not prove the chosen scope.
    node = source
    for segment in (pointer.split("/")[1:] if facts is source else ()):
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
    group: str | None = None
    witness: dict | None = None
    independent: bool = False

    @property
    def path(self):
        return f"steps[{self.index}]"

    def resolve_arguments(self, results, write_ids=()):
        def resolve(ref, field):
            name = ref["$from"]
            if name in write_ids:
                return ref
            if name not in results:
                raise BatchError(field, "dependency_unavailable", "No verified result for this step.")
            return _field(results[name], ref["pointer"], field, for_write=self.target.write)

        return _map_fields(self.arguments, self.path + ".arguments", resolve)

    def check_project(self, args, project_root):
        if not isinstance(args, dict):
            raise BatchError(self.path + ".arguments", "invalid_arguments", "Expected one argument object.")
        if (project_root and isinstance(args.get("projectPath"), str)
                and not matches_saved_path(args["projectPath"], project_root)):
            raise BatchError(self.path + ".arguments.projectPath", "project_changed",
                             "All groups must use the bound project. Submit a separate request for another project.")

    def payload(self, tools, catalog, results, write_ids=(), *, project_root=None, resolved=None):
        args = self.resolve_arguments(results, write_ids) if resolved is None else resolved
        self.check_project(args, project_root)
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
                         "Use call_batch only at the top level.")
    op = model_operation(name, args, tools, catalog=catalog)
    if not op:
        _, error = model_tool_payload("call_tool", {"tool": name, "arguments": args}, tools, catalog=catalog)
        if error:
            _raise_invalid(error, path)
        raise BatchError(path + ".tool", "tool_not_visible", "Choose a unique live tool name.")
    target, _ = operation_target(op, args)
    if target is None:
        raise BatchError(path + ".arguments.mode", "mode", "Choose an advertised operation mode.")
    if target.effective_effect is ToolEffect.SESSION:
        raise BatchError(path + ".tool", "separate_action",
                         f"Session and control operations are top-level calls. Send {op.name} with its arguments "
                         "as a separate call_tool outside call_batch.steps. Independent calls may share a response.")
    if target.effective_effect is ToolEffect.WRITE and not target.write:
        raise BatchError(path + ".tool", "unsupported_write",
                         "This write has no supervised transaction writer; use its separate top-level call if available.")
    return target


def parse_batch(raw, tools, catalog, *, plans=None, project_root=None):
    dispatcher = next((t for t in tools if t.name == "call_batch" and t.category == "runtime/dispatch"), None)
    if dispatcher is None:
        raise BatchError("call_batch", "tool_not_visible", "This batch entry is not currently available.")
    try:
        data = json.loads(raw, object_pairs_hook=_unique_model_json_object)
    except (ValueError, TypeError, RecursionError) as exc:
        raise BatchError("arguments", "invalid_json", "Expected one JSON object with unique keys.") from exc
    validation = validate_planner_tool_arguments(dispatcher.input_schema, data)
    if not validation.get("ok"):
        rows = data.get("steps") if isinstance(data, dict) else None
        for index, row in enumerate(rows if isinstance(rows, list) else ()):
            if isinstance(row, dict) and "planRef" in row:
                extra = next((k for k in row if k not in {"id", "planRef", "atomicityGroup"}), None)
                if extra is not None:
                    raise BatchError(f"steps[{index}].{extra}", "plan_override",
                                     "A planRef cannot be overridden. Submit a separate full proposal.")
        _raise_invalid(validation, "")
    steps, prior = [], set()
    closed, group_writes = set(), set()
    for i, item in enumerate(data["steps"]):
        path = f"steps[{i}]"
        step_id = item.get("id", str(i + 1))
        if not step_id.strip() or step_id in prior:
            raise BatchError(path + ".id", "duplicate_step", "Supply a unique, nonempty step ID.")
        witness = None
        if "planRef" in item:
            if plans is None:
                raise BatchError(path + ".planRef", "invalid_plan", "Preview expired. Preview this operation again.")
            try:
                name, arguments, witness = plans.resolve(item["planRef"], project_root)
            except ValueError as exc:
                raise BatchError(path + ".planRef", "invalid_plan", str(exc)) from exc
            item = {**item, "tool": name, "arguments": arguments}
        dependencies = {}

        def dependency(ref, field):
            if ref["$from"] not in prior:
                raise BatchError(field, "invalid_dependency", "A reference must name an earlier step.")
            dependencies.setdefault(ref["$from"], []).append(field)

        _map_fields(item["arguments"], path + ".arguments", dependency)
        target = _target(tools, catalog, item["tool"], item["arguments"], path)
        group = item.get("atomicityGroup")
        if group is not None and (not group.strip() or not target.write):
            raise BatchError(path + ".atomicityGroup", "invalid_group", "Only writes take a nonempty atomicityGroup.")
        previous = steps[-1] if steps and steps[-1].target.write else None
        same_run = previous and target.write and previous.group == group
        if same_run and (previous.independent or target.batch_independent and target.batch_boundary):
            if group is not None:
                boundary = (previous.target if previous.independent else target).batch_boundary
                raise BatchError(path + ".atomicityGroup", "invalid_group",
                                 f"This step cannot share a recovery group. {boundary}")
            same_run = False
        if previous and not same_run:
            if previous.group is not None:
                closed.add(previous.group)
            group_writes.clear()
        if target.write:
            if group in closed or (previous and (group is None) != (previous.group is None)):
                raise BatchError(path + ".atomicityGroup", "invalid_group",
                                 "Label adjacent independent groups consistently and keep each group contiguous.")
            if same_run and ((previous.target.runtime_name == TRANSACTION) != (target.runtime_name == TRANSACTION)):
                raise BatchError(path + ".tool", "transaction_boundary",
                                 "Core handles and supervised handlers need independent, explicitly labelled groups.")
            if target.runtime_name != TRANSACTION:
                for source, fields in dependencies.items():
                    if source in group_writes:
                        raise BatchError(fields[0], "unstaged_dependency",
                                         "This output cannot be staged for one shared preview. "
                                         "Use an explicit independent group after its verified result.")
            group_writes.add(step_id)
        if witness and not target.write:
            raise BatchError(path + ".planRef", "invalid_plan", "The preview's writer is unavailable.")
        independent = bool(target.write and target.batch_independent and target.batch_boundary)
        if independent and witness:
            raise BatchError(path + ".planRef", "invalid_plan", "This writer cannot verify a saved group preview.")
        step = Step(i, step_id, item["tool"], item["arguments"], target, dependencies, group, witness, independent)
        if dependencies:
            step.check_project(step.arguments, project_root)
        else:
            step.payload(tools, catalog, {}, project_root=project_root)
        steps.append(step)
        prior.add(step_id)
    # Keep the shared writer for contiguous operations or a saved preview.
    for i, step in enumerate(steps):
        if not step.target.batch_independent or step.independent or step.witness:
            continue
        if not any(other.target.write and not other.independent and other.group == step.group
                   for other in steps[i - 1:i] + steps[i + 1:i + 2]):
            steps[i] = replace(step, independent=True)
    writes = [step for step in steps if step.target.write and not step.independent]
    for step in writes:
        if step.target.runtime_name != TRANSACTION and step.target.batch_boundary:
            raise BatchError(step.path + ".tool", "separate_action", step.target.batch_boundary)
    if writes:
        _transaction_tool(tools, writes[0])
    return steps, data.get("progressDelta")


def _transaction_tool(tools, first):
    transaction = resolve_catalog_tool(tools, TRANSACTION)
    if not transaction or not transaction.write or transaction.runtime_name != TRANSACTION:
        raise BatchError(first.path + ".tool", "transaction_unavailable",
                         "The current scope cannot authorize a protected write group.")
    return transaction


def is_compiled_group(batch, name, arguments):
    """Only the exact private request that the live batch compiled uses the member schemas."""
    return (name == TRANSACTION and batch is not None and supervised_group(batch.group)
            and arguments == member_arguments(batch.group, batch.project_root))


def write_group(steps, tools, catalog, results, project_root):
    group, write_ids = [], set()
    for step in steps:
        payload = step.payload(tools, catalog, results, write_ids, project_root=project_root)
        group.append({"id": step.id, "tool": step.target.runtime_name, "arguments": payload["write_params"],
                      **({"dependsOn": list(step.dependencies)} if step.dependencies else {}),
                      **({"planWitness": step.witness} if step.witness else {}),
                      **({"atomicityGroup": step.group} if step.group else {})})
        write_ids.add(step.id)
    transaction = _transaction_tool(tools, steps[0])
    try:
        if supervised_group(group):
            return {"action": "write", "write_tool": transaction.name,
                    "write_params": member_arguments(group, project_root), "reply": ""}, group
        params = compile_writes(group, project_root)
    except BatchWriteError as exc:
        failed = next((s for s in steps if s.id == exc.step_id), steps[0])
        raise BatchError(failed.path + "." + exc.field, "unsupported_transaction",
                         str(exc)) from exc
    if transaction.mode_targets:
        params = {**params, "mode": "apply"}
    payload, error = model_tool_payload("call_tool", {"tool": transaction.name, "arguments": params}, tools, catalog=catalog)
    if error:
        _raise_invalid(error, steps[0].path)
    if payload.get("action") != "write":
        raise BatchError(steps[0].path, "transaction_unavailable", "The authorized transaction writer is unavailable.")
    return payload, group
