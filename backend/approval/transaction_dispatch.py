"""Prepare a one-use Unity plan and register its recovery before dispatch."""
from collections.abc import Mapping
from typing import Any
from pathlib import Path

from backend.approval import transaction_recovery as groups
from backend.approval.snapshot_store import SnapshotArchive
from backend.unity.footprint import created_asset_hashes
from backend.approval.write_preparation import _write_rejection, check_import_scope
from backend.common.values import ensure_dict, utc_now_iso
from backend.diagnostics.dispatch_timing import included_cost
from backend.tools.contracts import AgentGatewayError, AgentWriteHandler
from backend.unity import transaction
from backend.unity.batch_writes import write_owners
from backend.unity.transaction_contract import CORE, NAME
from backend.workspace.projects import extract_project_root


def _confirmed_no_write_failure(facts: Mapping) -> bool:
    return bool(
        facts.get("mutationStarted") is False
        and (
            facts.get("status") in {"not_executed", "denied"}
            or (
                facts.get("committed") is False
                and facts.get("commitState") == "not_started"
            )
        )
        and facts.get("checkpointRecoveryRequired") is False
    )


def approved_context(tool, approval_id, checkpoint, required, arguments, task):
    checkpoint_id = str((checkpoint or {}).get("id") or "").strip()
    if required and (not checkpoint or checkpoint.get("ok") is not True or not checkpoint_id):
        raise AgentGatewayError(
            "The Unity write cannot start without a successful bound checkpoint.",
            status_code=409, operation_kind="write", failure_layer="checkpoint", failure_phase="before_write_handler",
            tool_routing_started=False, mutation_started=False, committed=False,
        )
    root = str((checkpoint.get("projectRoot") if required else extract_project_root(arguments)) or "").strip()
    if not root:
        raise AgentGatewayError(
            "The Unity write checkpoint is missing its exact project binding.",
            status_code=409, operation_kind="write", failure_layer="checkpoint", failure_phase="before_write_handler",
            tool_routing_started=False, mutation_started=False, committed=False,
        )
    context = {
        "lane": "approved_write", "approvalId": str(approval_id), "checkpointId": checkpoint_id,
        "checkpointRequired": required, "targetTool": tool, "projectRoot": root,
    }
    for key, value in {
        "chatId": task.get("parentChatId"),
        "turnId": task.get("usageParentTurnId") or task.get("turnId"),
        "clientTurnId": task.get("clientTurnId"),
    }.items():
        if value:
            context[key] = str(value)
    for key in ("taskId", "sessionId", "actionId"):
        value = str(task.get(key) or "").strip()
        if value:
            context["requestedActionId" if key == "actionId" else key] = value
    return context


def external_planned_calls(
    write_handler: AgentWriteHandler,
    arguments: Mapping[str, Any],
) -> list[tuple[str, dict[str, Any]]]:
    """Build the exact Core calls for the external handler invocation.

    Internal approved-write builders intentionally canonicalize their plan
    to the apply form (``preview=false``). External MCP may legitimately
    invoke the same atomic tool with ``preview=true``. Preserve that
    caller-selected no-write form without widening any other Core argument.
    """

    if write_handler.approved_execution_plan_builder is None:
        raise AgentGatewayError(
            f"Unity write target is not yet bound to an exact Core execution plan: {write_handler.name}",
            status_code=409,
            cause_code="external_mcp_execution_plan_missing",
            failure_layer="external_mcp_write_preparation",
            failure_phase="execution_plan_binding",
            operation_kind="write",
            tool=write_handler.name,
            tool_routing_started=False,
            mutation_started=False,
            committed=False,
            commit_state="not_started",
        )
    plan_arguments = dict(arguments)
    plan_arguments.pop("executionTarget", None)
    planned_calls = list(
        write_handler.approved_execution_plan_builder(plan_arguments)
    )
    if arguments.get("preview") is True:
        adjusted_calls: list[tuple[str, dict[str, Any]]] = []
        for tool_name, core_arguments in planned_calls:
            adjusted_arguments = dict(core_arguments)
            if "preview" in adjusted_arguments:
                adjusted_arguments["preview"] = True
            adjusted_calls.append((tool_name, adjusted_arguments))
        planned_calls = adjusted_calls
    return planned_calls

def external_job_owner(session_id, execution_id, operation_id):
    """Use the authenticated client, this dispatch and its original operation as the Core owner."""
    if not (session_id and execution_id and operation_id):
        return {}
    return {"sessionId": session_id, "turnId": execution_id, "clientTurnId": operation_id}


def external_context(tool, operation_id, arguments):
    root = extract_project_root(arguments)
    if root is None or not root.is_dir():
        raise AgentGatewayError(
            "The external Unity write is missing its exact project binding. Pass the exact existing Unity project root as arguments.projectPath on this tool call.",
            status_code=409, cause_code="external_mcp_project_binding_missing",
            failure_layer="external_mcp_project_binding", failure_phase="before_unity_core_call",
            operation_kind="write", tool=tool, tool_routing_started=False, mutation_started=False,
            committed=False, commit_state="not_started",
            details={
                "requiredArgument": "projectPath",
                "acceptedAliases": ["projectPath", "projectRoot", "project_path", "project_root"],
                "selectedProjectIsNotAuthority": True,
            },
        )
    target = arguments.get("executionTarget")
    return {"lane": "external_mcp_write", "operationId": operation_id, "targetTool": tool,
            "projectRoot": str(root), "executionTarget": target if isinstance(target, Mapping) else None}


def execution_plan(context, frozen, validate, create, *, start_index=0):
    """Both lanes consume the persisted calls, never a rebuilt plan."""
    tool = context["targetTool"]
    try:
        calls = validate(frozen)
    except Exception as exc:
        if context["lane"] == "external_mcp_write":
            if isinstance(exc, AgentGatewayError):
                raise
            raise AgentGatewayError(
                "The external Unity execution plan is unavailable or invalid.",
                status_code=409, cause_code="external_mcp_execution_plan_invalid",
                failure_layer="external_mcp_execution_plan", failure_phase="before_unity_core_call",
                operation_kind="write", tool=tool, tool_routing_started=False, mutation_started=False,
                committed=False, commit_state="not_started",
            ) from exc
        raise AgentGatewayError(
            "The approved Unity execution plan is unavailable or invalid.",
            status_code=409, operation_kind="write", failure_layer="approved_execution_plan",
            failure_phase="before_write_handler", tool_routing_started=False, mutation_started=False, committed=False,
        ) from exc
    check_import_scope(tool, frozen)
    context.update(groups.core_binding(tool, context["projectRoot"]))
    return create(context, calls, start_index=start_index)


def verify_before_write(handler, arguments):
    verification_arguments = dict(arguments)
    verification_arguments.pop("_vrcforge_approved_execution", None)
    return ensure_dict(handler(verification_arguments))


@included_cost("transactionBind")
def prepare_operation(approval, checkpoint, execution, arguments):
    """Bind the exact submitted Core identity without writing any ledger entry."""
    task = approval.get("taskContext") or {}
    group = len(arguments["steps"]) > 1 or task.get("_batchWrites")
    plan = arguments["_authoring"]
    scope = plan["scope"]
    root = execution.project_root
    checkpoint_only = not group and "memory" not in scope
    if not checkpoint_only:
        transaction.validate_baseline(plan["steps"], scope, root)
    if (execution.call_count != 1 or execution.calls[0].tool_name != CORE or execution.calls[0].arguments != plan
            or plan["steps"] != arguments["steps"] or plan.get("preview") is not False
            or Path(checkpoint["projectRoot"]) != root
            or (checkpoint_only and Path(scope.get("project", root)) != root)
            or checkpoint.get("strategy") != "archive" or not checkpoint.get("id")
            or checkpoint["executionId"] != approval["executionId"] or checkpoint["approvalId"] != approval["id"]):
        raise _write_rejection(NAME, "Transaction execution, approval and checkpoint do not agree.", 409)
    binding = execution.diagnostic_context()
    if not binding.get("instanceId") or not binding.get("projectId"):
        raise _write_rejection(NAME, "The Unity Core instance and project could not be bound to this transaction.", 409)
    operation = {"executionId": binding["executionId"], "terminal": False,
                 "coreInstanceId": binding["instanceId"], "projectId": binding["projectId"],
                 "steps": plan["steps"], "scope": scope}
    if checkpoint_only:
        operation["baselineMode"] = "checkpoint_only"
    if task.get("_batchWrites"):
        operation["sourceStepIds"] = write_owners(task["_batchWrites"])
    return operation


def _supervised_operation(approval, arguments, checkpoint):
    root = Path(arguments["projectPath"])
    plan = arguments["_authoring"]
    binding = groups.core_binding(NAME, root)
    if (Path(checkpoint["projectRoot"]) != root or Path(plan["scope"]["project"]) != root
            or checkpoint.get("strategy") != "archive" or not checkpoint.get("id")
            or checkpoint["executionId"] != approval["executionId"] or checkpoint["approvalId"] != approval["id"]
            or not binding.get("instanceId") or not binding.get("projectId")):
        raise _write_rejection(NAME, "Cannot bind a durable parent checkpoint and editor to this group.", 409)
    # Compare the actual first-touch archive, not a second pre-archive scan.
    scope = plan["scope"]
    with SnapshotArchive(Path(checkpoint["archivePath"])) as archive:
        captured = {path: archive.digest(path) for path in scope["existing"]}
    captured.update(created_asset_hashes(root, scope["readFiles"]))
    if captured != scope["versions"]:
        raise _write_rejection(NAME, "A reviewed source or target version drifted. Preview again.", 409)
    return {"kind": "supervised", "executionId": approval["executionId"], "terminal": False,
            "coreInstanceId": binding["instanceId"], "projectId": binding["projectId"],
            "steps": arguments["members"], "scope": plan["scope"], "receipts": []}


def register(approval, arguments, checkpoint, frozen, validate, create, start, release, *,
             start_index=0, external=False, verify=None):
    """Prepare under the project lane. Return the very plan whose ID was synced."""
    try:
        context = (external_context(NAME, approval["id"], arguments) if external else
                   approved_context(NAME, approval["id"], checkpoint, True, arguments, approval.get("taskContext") or {}))
        if "members" in arguments["_authoring"]:
            execution, baseline = None, {}
            operation = _supervised_operation(approval, arguments, checkpoint)
        else:
            execution = execution_plan(context, frozen, validate, create, start_index=start_index)
            baseline = verify_before_write(verify, arguments) if verify is not None else {}
            operation = prepare_operation(approval, checkpoint, execution, arguments)
        recovery = start(approval, arguments, checkpoint, transaction_operation=operation)
    except Exception:
        # A complete row can survive a failed fsync. Its archive remains protected by the ledger.
        if checkpoint.get("status") == "pending_operation":
            release(checkpoint["id"])
        raise
    return execution, recovery, baseline


def dispatch(tool, handler, arguments, execution, recovery, ports, journal_writer):
    if tool == NAME and not recovery and len(arguments["steps"]) > 1:
        raise _write_rejection(NAME, "A write group requires a single bound checkpoint.", 409)
    result = handler(arguments)
    if tool == NAME:
        result = groups.observe(ports, recovery, result, execution.consumed)
    if journal_writer is not None and isinstance(result, dict) and result.get("ok") is False:
        journal_writer({"handlerResult": result, "handlerFinishedAt": utc_now_iso()})
    return result
