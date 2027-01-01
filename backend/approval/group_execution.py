"""Run one journaled, supervised group in the existing project write lane."""
from copy import deepcopy

from backend.approval import group_plan, transaction_dispatch, transaction_recovery
from backend.approval.transaction_results import member_outcome, step_results
from backend.approval.write_preparation import _write_policy
from backend.common.values import ensure_dict
from backend.unity.transaction_contract import NAME


def _journal(ports, recovery, operation):
    """No child may be submitted until its exact execution identity is durable."""
    recovery.update(ports.checkpoint.append_apply_recovery_entry(
        {**recovery, "transactionOperation": deepcopy(operation)}
    ))


def _bind(member, handler, policies, receipts, preceding, freeze, scope):
    if not member.get("deferred"):
        return member
    current = group_plan.rebind_member(member, handler, receipts, preceding, scope)
    if current.get("deferred") or _write_policy(handler, current["arguments"], current["preview"]) != policies:
        raise ValueError("Staged evidence changed the reviewed effects or permissions.")
    current.update(id=member["id"], tool=member["tool"])
    group_plan.freeze_member(handler, current, freeze)
    return current


def _verified(member, handler, result, execution, receipt):
    raw = ensure_dict(result)
    domain = ensure_dict(receipt(raw))
    if (not execution.consumed or not raw or any(
            view.get("ok") is False or view.get("isError") or view.get("pending")
            or view.get("verified") is False or view.get("readbackVerified") is False
            or view.get("checkpointRecoveryRequired")
            or (view.get("committed") is False and view.get("commitState") != "no_change"
                and not view.get("cleanNoChange"))
            or view.get("status") in {"failed", "unknown", "partial", "pending", "cancelled", "not_executed"}
            for view in (raw, domain))):
        raise ValueError(str(raw.get("error") or domain.get("error") or "No terminal successful write receipt."))
    verified = handler.batch_verify(member, raw if "ok" in raw else domain)
    if not isinstance(verified, dict) or not verified:
        raise ValueError("The writer returned no matching deterministic readback.")
    return verified


def _call(ports, approval, recovery, operation, member, handler, call, receipt, validate, create):
    args = member["arguments"]
    task = approval["taskContext"]
    context = (transaction_dispatch.external_context(handler.name, approval["id"], args)
               if approval.get("approvalChannel") == "external_mcp" else
               transaction_dispatch.approved_context(handler.name, approval["id"], recovery["checkpoint"], True, args, task))
    context.update(transaction_recovery.core_binding(NAME, context["projectRoot"]))
    if (context.get("instanceId") != operation["coreInstanceId"] or context.get("projectId") != operation["projectId"]):
        raise ValueError("The approved Unity instance or project changed.")
    execution = transaction_dispatch.execution_plan(context, member["executionPlan"], validate, create)
    verify = handler.verification_prepare_handler
    baseline = transaction_dispatch.verify_before_write(verify, args) if verify else {}
    binding = execution.diagnostic_context()
    child = {"id": member["id"], "tool": handler.name, "executionId": binding["executionId"],
             "unityToolName": binding["unityToolName"]}
    _journal(ports, recovery, {**operation, "current": child})
    operation["current"] = child
    try:
        raw = call(handler, handler.name, approval["id"], recovery["checkpoint"], args, "",
                   member["executionPlan"], baseline, task, approval=approval, execution_plan=execution)
    finally:
        if not execution.may_have_dispatched:
            child.update(dispatched=False, notExecuted=True, mutationStarted=False, changed=False)
        elif execution.consumed:
            child["dispatched"] = True
    facts = ensure_dict(raw)
    if (execution.consumed and not facts.get("pending")
            and facts.get("status") not in {"pending", "running", "queued", "unknown"}):
        child.update(returned=True, **member_outcome(facts))
        if transaction_dispatch._confirmed_no_write_failure(facts):
            child["notExecuted"] = True
    if handler.verification_finalize_handler:
        raw = handler.verification_finalize_handler(dict(args), baseline, raw)
    verified = _verified(member, handler, raw, execution, receipt)
    outputs = {**member["outputs"], **verified.pop("outputs", {})}
    unchanged = facts.get("cleanNoChange") or facts.get("commitState") == "no_change" or facts.get("changed") is False
    return {**child, "readback": verified, "outputs": outputs, "persistence": member.get("persistence", "disk"),
            "changed": not unchanged}


def _committed(ports, recovery, operation):
    rows = operation["receipts"]
    files = {key: value for row in rows for key, value in row["readback"].get("persistedFiles", {}).items()}
    operation["terminal"] = True
    recovery["transactionOperation"] = operation
    recovery["checkpoint"] = transaction_recovery.commit_supervised(ports.checkpoint, recovery, files)
    recovery["transactionOperation"] = recovery["checkpoint"]["transactionOperation"]
    results = step_results(operation, committed=True)
    memory = any(row["persistenceState"] == "in_memory" for row in results)
    changed = any(row["changed"] for row in rows)
    return {
        "ok": True, "verified": True, "readbackVerified": True, "committed": changed, "changed": changed,
        "commitState": "committed" if changed else "no_change", "mutationStarted": changed,
        "checkpointRecoveryRequired": False, "executionId": operation["executionId"],
        "stepResults": results, "checkpointId": recovery["checkpointId"],
        "stepsCompleted": len(rows), "verifiedSteps": [row["id"] for row in rows],
        "outputs": {row["id"]: row["outputs"] for row in rows},
        "persistenceState": "in_memory" if memory else "persisted",
        "inMemoryReadback": memory, "persistedReadback": not memory,
        "sceneSaved": any(row["readback"].get("sceneSaved") is True for row in rows),
        "readback": {"members": rows, "persisted": not memory},
    }


def dispatch(ports, approval, recovery, call, receipt, freeze, validate, create):
    """Do not resume a partially applied group or turn a post-write exception into success."""
    operation = deepcopy(recovery["transactionOperation"])
    members = approval["arguments"]["_authoring"]["members"]
    receipts = operation["receipts"]
    key = None
    try:
        for index, proposed in enumerate(members):
            key = proposed["id"]
            handler, _, policies = group_plan.check_live(ports, approval)[index]
            member = _bind(proposed, handler, policies, receipts, members[:index], freeze, operation["scope"])
            if proposed.get("deferred") and group_plan.check_live(ports, approval)[index][0] != handler:
                raise ValueError("The registered writer changed during dependent preparation.")
            row = _call(ports, approval, recovery, operation, member, handler, call, receipt, validate, create)
            receipts.append(row)
            del operation["current"]
            _journal(ports, recovery, operation)
        key = None
        return _committed(ports, recovery, operation)
    except Exception as exc:
        current = operation.get("current")
        operation["terminal"] = not current or current.get("returned") is True or current.get("dispatched") is False
        operation["failure"] = {"failedStep": key, "error": str(exc)}
        recovery["transactionOperation"] = operation
        results = step_results(operation)
        started = any(row["recoveryRequired"] for row in results)
        mutated = any(row["mutationStarted"] is True for row in results)
        return {
            "ok": False, "status": "unknown" if started else "not_executed", "error": str(exc),
            "stepResults": results, "checkpointId": recovery["checkpointId"],
            "failedStep": key, "verifiedSteps": [r["id"] for r in results if r["readbackVerified"]],
            "notExecuted": [row["id"] for row in results if row["dispatched"] is False],
            "readback": {"members": receipts}, "executionId": operation["executionId"],
            "mutationStarted": True if mutated else None if started else False,
            "committed": None if started else False, "commitState": "unknown" if started else "not_started",
            "checkpointRecoveryRequired": started, "recoveryRequired": started, "recoveryVerified": False,
            "transactionReadback": {"terminal": operation["terminal"], "executionId": operation["executionId"]},
        }
