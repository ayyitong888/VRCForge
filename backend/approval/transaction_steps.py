"""Bind batch source steps to the existing transaction permission and recovery owner."""
from copy import deepcopy
from pathlib import Path

from backend.approval.write_preparation import _write_policy, _write_rejection
from backend.external.catalog import external_mcp_typed_wrapper_allowed
from backend.skills.scope import tool_block_reason
from backend.tools.contracts import WRAPPER_ONLY_WRITE_TARGETS
from backend.unity.batch_writes import BatchWriteError, compile_writes, write_owners
from backend.unity.transaction_contract import NAME


def batch_write_step_ids(group):
    """Ordered source step IDs, before any nested transaction expansion."""
    return [step["id"] for step in group]


def native_write_receipt(context, observations):
    """Complete the same provider call on human resume and durable audit recovery."""
    group = context.get("_batchWrites")
    if not group:
        return {"observations": observations}
    ids = batch_write_step_ids(group)
    earlier = context.get("_batchReadReceipts", [])
    last = observations[-1] if observations else {}
    status = (last.get("outcome") or {}).get("status") or last.get("status") or "execution_unknown"
    unstarted = status in {"denied", "rejected", "not_executed", "blocked"}
    result = {"count": len(earlier) + len(ids), "notExecuted": ids if unstarted else []}
    if status not in {"ok", "done", "completed", "success"}:
        result["stopped"] = status
    return {"batch": result, "observations": [*earlier, *({**row, "stepIds": ids} for row in observations)]}


def authorize_steps(ports, arguments, config, *, external=False, context=None):
    from backend.unity.transaction import policies

    context = context or {}
    allowed = ports.transaction_step_allowed
    original = context.get("_batchWrites")
    flat = {}
    if "_batchWrites" in context:
        try:
            compiled = compile_writes(original, context.get("projectRoot"))
        except BatchWriteError as exc:
            raise _write_rejection(NAME, str(exc)) from exc
        if (compiled["steps"] != arguments.get("steps")
                or Path(compiled["projectPath"]) != Path(arguments.get("projectPath") or "")):
            raise _write_rejection(NAME, "The write group no longer matches its bound project or steps.", 409)
        if not config.auto_checkpoints_enabled:
            raise _write_rejection(NAME, "A batch transaction requires a checkpoint. No write was started.", 409)
        if (tool_block_reason(context.get("skillPolicy"), NAME)
                or (allowed and not allowed(NAME, context.get("sessionId")))):
            raise _write_rejection(NAME, "Transaction writer outside active tool scope.", 403)
        flat = {step["id"]: step["arguments"] for step in original if step["tool"] != NAME}
    steps = []
    for index, (name, values) in enumerate(policies(arguments.get("steps"))):
        step_id = arguments["steps"][index].get("id", index)
        if not external and (tool_block_reason(context.get("skillPolicy"), name)
                             or (allowed and not allowed(name, context.get("sessionId")))):
            raise _write_rejection(name, f"{step_id}.tool: Transaction step outside active tool scope: {name}", 403)
        handler = ports.state.write_handlers.get(name)
        if not handler or not ports.write_handler_visible(handler, config) or (
            external and name in WRAPPER_ONLY_WRITE_TARGETS and not external_mcp_typed_wrapper_allowed(handler)
        ):
            raise _write_rejection(name, f"{step_id}.tool: Transaction operation unavailable: {name}", 403)
        values = flat.get(step_id, values) if flat else values
        args = {**values, "projectPath": arguments.get("projectPath")}
        steps.append((handler, args, _write_policy(handler, args, None, external=external)))
    return steps


def _writer(row, policy, owners):
    handler, values, (reason, base, risk) = policy
    return {"id": row["id"], "sourceStepId": owners[row["id"]], "tool": handler.name,
            "arguments": values, "baseRisk": base,
            "risk": risk, "manualApprovalReason": reason, "effectDeclared": handler.effect_declared}


def check_current_group(approval, steps):
    if not (approval.get("taskContext") or {}).get("_batchWrites"):
        return
    owners = write_owners(approval["taskContext"]["_batchWrites"])
    reviewed = approval["preview"]["writeGroup"]["writers"]
    for row, policy, expected in zip(approval["arguments"]["steps"], steps, reviewed, strict=True):
        if _writer(row, policy, owners) != expected:
            raise _write_rejection(NAME, f"{row['id']}.tool: Writer or approval policy changed since review.", 409)


def bind_group(context, source, arguments, preview, steps):
    """Only called for an internal dispatch. Bind to the complete authoritative preview."""
    if not context:
        raise _write_rejection(NAME, "Missing task ownership for the write group.", 409)
    scope = preview["scope"] if isinstance(preview["scope"], dict) else {}
    diff = scope.get("diff")
    plan = arguments["steps"]
    if (not isinstance(scope.get("project"), str) or Path(scope["project"]) != Path(context["projectRoot"])
            or not (scope.get("existing") or scope.get("absent"))
            or not isinstance(diff, list) or len(diff) != len(plan)):
        raise _write_rejection(NAME, "Incomplete transaction preview or mismatched project.", 409)
    owners = write_owners(source["_batchWrites"])
    writers = []
    for row, actual, policy in zip(plan, diff, steps):
        if not isinstance(actual, dict) or (
            actual.get("id"), actual.get("op"), actual.get("after")
        ) != (row["id"], row["op"], row["args"]):
            raise _write_rejection(NAME, f"{row['id']}.arguments: Transaction preview does not match.", 409)
        writers.append(_writer(row, policy, owners))
    from backend.unity.transaction import validate_baseline
    validate_baseline(plan, scope, context["projectRoot"])
    context["_batchWrites"] = deepcopy(source["_batchWrites"])
    if source.get("_batchReadReceipts"):
        context["_batchReadReceipts"] = deepcopy(source["_batchReadReceipts"])
    preview["writeGroup"] = {
        "writers": writers,
        "reads": [{"stepId": row["stepId"], "runtimeTool": row["runtimeTool"]}
                  for row in context.get("_batchReadReceipts", [])
                  if isinstance(row, dict) and row.get("stepId") and row.get("runtimeTool")],
        "checkpoint": "full_project" if scope.get("saveCallbacksMayAffectOtherAssets") else "exact_files",
        "recovery": "One checkpoint for the group. Core attempts in-transaction undo on failure or Stop. "
                    "Partial changes may remain. Restoring the checkpoint requires separate approval.",
    }
