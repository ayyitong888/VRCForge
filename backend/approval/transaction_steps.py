"""Bind batch source steps to the existing transaction permission and recovery owner."""
from copy import deepcopy
from pathlib import Path

from backend.approval.write_preparation import _write_policy, _write_rejection
from backend.external.catalog import external_mcp_typed_wrapper_allowed
from backend.skills.scope import tool_block_reason
from backend.tools.contracts import WRAPPER_ONLY_WRITE_TARGETS
from backend.unity.batch_writes import BatchWriteError, compile_writes, member_arguments, supervised_group, write_owners
from backend.unity.transaction_contract import NAME


def batch_write_step_ids(group):
    """Ordered source step IDs, before any nested transaction expansion."""
    return [step["id"] for step in group]


def batch_write_failure(group, result):
    """Summarize the owning transaction's per-step readback without forwarding private results."""
    if not group or not isinstance(result, dict) or "arguments" not in group[0]:
        return {}
    if isinstance(result.get("result"), dict) and not result.get("stepResults"):
        result = result["result"]
    rows = {row["id"]: row for row in result.get("stepResults") or () if isinstance(row, dict) and "id" in row}
    ids = batch_write_step_ids(group)
    if not any(key in rows for key in ids):
        return {}
    summary = {}
    for key in ids:
        row = rows.get(key, {})
        if row.get("recoveryVerified"):
            field = "restoredStepIds"
        elif row.get("dispatched") is False:
            field = "notExecuted"
        elif row.get("readbackVerified"):
            field = "verifiedStepIds"
        elif row.get("status") == "failed":
            field = "failedStepIds"
        else:
            field = "unknownStepIds"
        summary.setdefault(field, []).append(key)
        if row.get("recoveryRequired"):
            summary["recoveryRequired"] = True
    return summary


def inspect_invocation(status, result):
    # Invoking an editor command is the entire dispatch. Its effects remain unverified.
    if status != "pending":
        return False
    result = result if isinstance(result, dict) else {}
    data = result.get("result") if isinstance(result.get("result"), dict) else result
    return (data.get("triggered") is True and data.get("state") == "invoked"
            and data.get("resultVerification") == "pending" and data.get("checkpointRecoveryRequired") is False)


def pending_write(status, observation):
    if status in {"pending", "running", "queued"}:
        return True
    if status == "cancelled" and observation.get("status") == "pending":
        return True
    result = observation.get("result") or {}
    return status in {"cancelled", "unavailable"} and isinstance(result, dict) and (
        result.get("pending") is True or result.get("status") in {"pending", "running", "queued"}
    )


def incomplete_observation(observation):
    """A missing or partial job page establishes neither a failed nor a committed write."""
    return observation.get("waitStatus") in {"incomplete", "unavailable"}


def native_write_receipt(context, observations, *, raw_observations=()):
    """Complete the same provider call on human resume and durable audit recovery."""
    group = context.get("_batchWrites")
    if not group:
        return {"observations": observations}
    ids = batch_write_step_ids(group)
    earlier = context.get("_batchReadReceipts", [])
    last = observations[-1] if observations else {}
    status = (last.get("outcome") or {}).get("status") or last.get("status") or "execution_unknown"
    if raw_observations and raw_observations[-1].get("waitStatus"):
        status = raw_observations[-1]["waitStatus"]
    unstarted = status in {"denied", "rejected", "not_executed", "blocked"}
    resume = context.get("_batchResume") or {}
    remaining = resume.get("steps", [])[resume.get("nextIndex", 0):]
    tail = [row["id"] for row in remaining]
    committed = [key for row in earlier for key in row.get("stepIds", [])]
    count = len(committed) + sum(1 for row in earlier if row.get("stepId")) + len(ids) + len(tail)
    result = {"count": count, "notExecuted": list(ids) if unstarted else []}
    incomplete = [row["stepId"] for row in earlier if row.get("stepId")
                  and ((row.get("outcome") or {}).get("status") or row.get("status")) == "truncated"]
    if incomplete:
        result["incompleteStepIds"] = incomplete
    if status in {"ok", "done", "completed", "success"}:
        committed.extend(ids)
    elif remaining and raw_observations and inspect_invocation(status, raw_observations[0].get("result")):
        result["pendingStepIds"] = ids
        # A blocked first read has no dispatch or argument failure to resume.
        dependencies = resume.get("nextDependencies", {})
        source = next((key for key in dependencies if key in ids), None)
        if source or remaining[0]["write"]:
            result.update(stopped=status, notExecuted=tail)
        if source:
            result.update(blockedInputs=dependencies[source],
                          sourceReceipt={"executionId": resume["callId"], "stepId": source})
    else:
        result["stopped"] = status
        raw = raw_observations[0].get("result") if raw_observations else None
        result.update(context.get("_batchFailure") or batch_write_failure(group, raw))
        terminal = raw_observations[-1] if raw_observations else last
        if pending_write(status, terminal):
            result["pendingStepIds"] = ids
        elif incomplete_observation(terminal):
            result.update(incompleteStepIds=[*incomplete, *ids], observationComplete=False, failureKind="observation")
        result["notExecuted"].extend(tail)
    if committed:
        result["committedStepIds"] = committed
    rows = []
    for index, row in enumerate(observations):
        source = raw_observations[index] if raw_observations else row
        label = {"waitForActionId": source["waitForActionId"]} if source.get("waitForActionId") else {"stepIds": ids}
        rows.append({**row, **label})
    return {"batch": result, "observations": [*earlier, *rows]}


def authorize_steps(ports, arguments, config, *, external=False, context=None):
    from backend.unity.transaction import policies

    context = context or {}
    allowed = ports.transaction_step_allowed
    original = context.get("_batchWrites")
    composed = supervised_group(original)
    field = "members" if composed else "steps"
    if "_batchWrites" in context:
        try:
            compile_group = member_arguments if composed else compile_writes
            compiled = compile_group(original, context.get("projectRoot"))
        except BatchWriteError as exc:
            raise _write_rejection(NAME, str(exc)) from exc
        if (compiled[field] != arguments.get(field)
                or Path(compiled["projectPath"]) != Path(arguments.get("projectPath") or "")):
            raise _write_rejection(NAME, "The write group no longer matches its bound project or steps.", 409)
        if not config.auto_checkpoints_enabled:
            raise _write_rejection(NAME, "A batch transaction requires a checkpoint. No write was started.", 409)
        if (tool_block_reason(context.get("skillPolicy"), NAME, is_write=True)
                or (not external and allowed and not allowed(NAME, context.get("sessionId")))):
            raise _write_rejection(NAME, "Transaction writer outside active tool scope.", 403)
    steps = []
    rows = arguments.get(field)
    operations = ((row["tool"], row["arguments"]) for row in rows) if composed else policies(rows)
    for index, (name, values) in enumerate(operations):
        step_id = rows[index].get("id", index)
        if (tool_block_reason(context.get("skillPolicy"), name, is_write=True)
                or (not external and allowed and not allowed(name, context.get("sessionId")))):
            raise _write_rejection(name, f"{step_id}.tool: Transaction step outside active tool scope: {name}", 403)
        handler = ports.state.write_handlers.get(name)
        if not handler or not ports.write_handler_visible(handler, config) or (
            external and name in WRAPPER_ONLY_WRITE_TARGETS and not external_mcp_typed_wrapper_allowed(handler)
        ):
            raise _write_rejection(name, f"{step_id}.tool: Transaction operation unavailable: {name}", 403)
        args = {**values, "projectPath": arguments.get("projectPath")}
        if composed:
            if (handler.batch_boundary or not handler.batch_member or not handler.batch_verify
                    or not handler.requires_approved_execution_context or not handler.approved_execution_plan_builder):
                reason = handler.batch_boundary or "No verified shared rollback boundary. Submit separately."
                raise _write_rejection(name, f"{step_id}.tool: {reason}", 409)
            stored = arguments.get("_authoring", {}).get("members")
            if stored:
                member = stored[index]
                args = member["arguments"]
                steps.append((handler, args, _write_policy(handler, args, member["preview"], external=external)))
            else:
                steps.append((handler, args, None))  # Resolve risk from the handler's actual preview.
        else:
            steps.append((handler, args, _write_policy(handler, args, None, external=external)))
    return steps


def _owners(group):
    return {row["id"]: row["id"] for row in group} if supervised_group(group) else write_owners(group)


def _writer(row, policy, owners):
    handler, values, (reason, base, risk) = policy
    return {"id": row["id"], "sourceStepId": owners[row["id"]], "tool": handler.name,
            "arguments": row.get("arguments", values), "baseRisk": base,
            "risk": risk, "manualApprovalReason": reason, "effectDeclared": handler.effect_declared}


def check_current_group(approval, steps):
    if not (approval.get("taskContext") or {}).get("_batchWrites"):
        return
    owners = _owners(approval["taskContext"]["_batchWrites"])
    reviewed = approval["preview"]["writeGroup"]["writers"]
    arguments = approval["arguments"]
    for row, policy, expected in zip(arguments.get("members") or arguments["steps"], steps, reviewed, strict=True):
        if _writer(row, policy, owners) != expected:
            raise _write_rejection(NAME, f"{row['id']}.tool: Writer or approval policy changed since review.", 409)


def bind_group(context, source, arguments, preview, steps):
    """Bind the server-compiled group to its complete authoritative preview."""
    if not context:
        raise _write_rejection(NAME, "Missing task ownership for the write group.", 409)
    scope = preview["scope"] if isinstance(preview["scope"], dict) else {}
    diff = scope.get("diff")
    composed = supervised_group(source["_batchWrites"])
    plan = arguments["members" if composed else "steps"]
    if (not isinstance(scope.get("project"), str) or Path(scope["project"]) != Path(context["projectRoot"])
            or not (scope.get("existing") or scope.get("absent"))
            or not isinstance(diff, list) or len(diff) != len(plan)):
        raise _write_rejection(NAME, "Incomplete transaction preview or mismatched project.", 409)
    owners = _owners(source["_batchWrites"])
    writers = []
    for row, actual, policy in zip(plan, diff, steps):
        if composed:
            writers.append(_writer(row, policy, owners))
            continue
        if not isinstance(actual, dict) or (
            actual.get("id"), actual.get("op"), actual.get("after")
        ) != (row["id"], row["op"], row["args"]):
            raise _write_rejection(NAME, f"{row['id']}.arguments: Transaction preview does not match.", 409)
        writers.append(_writer(row, policy, owners))
    from backend.unity.transaction import validate_baseline
    if not composed:
        validate_baseline(plan, scope, context["projectRoot"])
    context["_batchWrites"] = deepcopy(source["_batchWrites"])
    for key in ("_batchReadReceipts", "_batchResume"):
        if source.get(key):
            context[key] = deepcopy(source[key])
    preview["writeGroup"] = {
        "writers": writers,
        "reads": [{"stepId": row["stepId"], "runtimeTool": row["runtimeTool"]}
                  for row in context.get("_batchReadReceipts", [])
                  if isinstance(row, dict) and row.get("stepId") and row.get("runtimeTool")],
        "checkpoint": "full_project" if scope.get("saveCallbacksMayAffectOtherAssets") else "exact_files",
        "recovery": ("One parent checkpoint. Memory-only edits remain unsaved. An incomplete group freezes "
                     "conflicting writes until recovery is verified. Restoring requires separate approval."
                     if composed else "One checkpoint for the group. Core attempts in-transaction undo on failure or Stop. "
                     "Partial changes may remain. Restoring the checkpoint requires separate approval."),
    }
