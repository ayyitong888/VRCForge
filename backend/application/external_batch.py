"""Run the same flat CallBatch from a client-owned MCP request, outside chat."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from copy import deepcopy
from dataclasses import dataclass, field
import json
from secrets import token_urlsafe
from threading import Event, Lock
from time import monotonic

from backend.agent.batch_arguments import BatchError, is_compiled_group
from backend.agent.call_batch import CallBatch
from backend.agent.responses import classify_queued_call
from backend.application.external_tool_reads import observed_receipt
from backend.approval.transaction_dispatch import external_job_owner
from backend.common.paths import matches_saved_path
from backend.common.values import ensure_dict
from backend.context.selection import batch_dispatcher, single_dispatcher
from backend.external.gateway_catalog import batch_descriptor, batch_operations, normalize_external_mcp_tool_blocks
from backend.tools.contracts import AgentGatewayError, ToolEffect
from backend.tools.schemas import validate_planner_tool_arguments
from backend.unity.transaction_contract import NAME as TRANSACTION

NAME = "vrcforge_call_batch"


def _dispatchers(operations):
    single = single_dispatcher(operations, True, None)
    return single, batch_dispatcher(single, preview_refs=False)


def descriptor(catalog, entries):
    operations = list(batch_operations(catalog, (entry for entry in entries if entry[1])))
    _, batch = _dispatchers(operations)
    schema = _request_schema(batch)
    result = batch_descriptor(NAME, batch, schema)
    result["_meta"]["batchMode"] = {tool.name: tool.batch_mode for tool in operations}
    return result


def _request_schema(batch):
    return {"type": "object", "additionalProperties": False, "properties": {
        "steps": batch.input_schema["properties"]["steps"],
        "batchId": {"type": "string", "minLength": 1, "description": "A unique request ID for this client."},
        "projectPath": {"type": "string", "minLength": 1},
    }, "anyOf": [{"required": ["steps"]}, {"required": ["batchId"]}]}


def _tools(service, rows):
    names = {row["tool"] for row in rows if isinstance(row, dict) and isinstance(row.get("tool"), str)}
    names.add(TRANSACTION)
    catalog = service.external_catalog
    entries = catalog.selected_entries("execution", normalize_external_mcp_tool_blocks("*"),
                                      service.config.ensure_config())
    # An explicit transaction validates its nested operations against all
    # visible writers, including ones not named by the outer steps.
    if any(isinstance(row, dict) and row.get("tool") == TRANSACTION for row in rows):
        names = None
    operations = list(batch_operations(catalog, entries, names))
    return [*operations, *_dispatchers(operations)]


def compiled_group(batch, name, arguments):
    if not batch or name != TRANSACTION or "confirmation" in arguments:
        return None
    if is_compiled_group(batch, name, arguments) or batch.group and all(
            step["tool"] == TRANSACTION for step in batch.group):
        return batch.group
    return None


def _error(reason, *, issues=None):
    return {"ok": False, "status": "not_executed", "tool": NAME, "reason": reason,
            **({"issues": issues} if issues else {})}


def observe(service, handler, receipt, root, agent_name):
    """Read back the job returned by this writer. Never reacquire its write lane."""
    from backend.agent.tool_actions import observe_write_job

    def read(request):
        tool = request.get("tool")
        args = ensure_dict(request.get("arguments"))
        reader = service.find_tool(tool)
        if (not reader or not reader.polling or reader.effective_effect is not ToolEffect.READ
                or reader.advanced or reader.requires_user_activation or service.find_write_handler(tool)
                or not args.get("jobId", args.get("job_id")) or not root
                or not matches_saved_path(args.get("projectPath"), root)):
            return _error("Original job reader is unavailable in this project.")
        try:
            return service.call_external_mcp_tool(tool, args, agent_name=agent_name, bound_project=root)
        except AgentGatewayError as exc:
            return _error(str(exc))

    stop = service.approval_transactions.external_call_stop() or Event()

    def wait(delay):
        return not stop.wait(delay)

    initial = ensure_dict(receipt.get("result"))
    if not initial or not handler or not handler.await_observation:
        return receipt
    rows = list(receipt.get("observations", []))
    for route, payload, status in observe_write_job(handler, initial, read, wait):
        rows.append({**payload, "waitForActionId": receipt.get("operationId"), "waitStatus": status,
                     "tool": route.get("tool")})
    if stop.is_set() and (not rows or rows[-1]["waitStatus"] in {"reading", "pending", "cancelled", "unavailable"}):
        result = observed_receipt(receipt, rows, "cancelled")
        if initial.get("jobId") and root and service.resources.context.get():
            owner = external_job_owner(service.workspace_guard.execution_target_session_context(),
                                       receipt.get("executionId"), receipt.get("operationId"))
            if owner:
                from backend.unity.build import stop_build_test
                result.update(stop_build_test(str(root), session_id=owner["sessionId"],
                                              turn_id=owner["turnId"], client_turn_id=owner["clientTurnId"]))
        return result
    if rows:
        return observed_receipt(receipt, rows, rows[-1]["waitStatus"])
    return receipt


@dataclass
class _Request:
    batch: CallBatch
    rows: list
    created: float
    observations: list = field(default_factory=list)
    pending: dict | None = None
    last: dict | None = None
    lock: Lock = field(default_factory=Lock)
    finished: bool = False

    def receipt(self, *, error=None):
        batch = self.batch
        rows = list(self.observations)
        summary = batch.project(rows)
        result = {"tool": NAME, "batchId": batch.call_id, "observations": rows, "batch": summary}
        if self.pending and self.pending.get("waitStatus"):
            # Stopping the wait or losing the reader does not unsend the job.
            # plan() may already have discarded its group after a scope change.
            rows.append(dict(self.pending))
            summary["pendingStepIds"] = self.pending["stepIds"]
            summary["notExecuted"] = [s for s in summary["notExecuted"] if s not in self.pending["stepIds"]]
        if self.pending and not error and not batch.stop_reason:
            current = self.pending
            state = current.get("waitStatus") or current["status"]
            result.update(status=state, operationId=current.get("operationId"),
                          nextAction={"tool": NAME, "arguments": {"batchId": batch.call_id}})
            if state == "awaiting_approval":
                result.update({k: current[k] for k in ("confirmation", "preview", "riskLevel", "reason") if k in current})
                result["message"] = "Review the pending write in VRCForge, then continue with batchId only."
            return result
        self.finished = True
        if error:
            result.update(error)
            # Earlier commits stand even when a later input is invalid.
            if rows:
                result["status"] = "partial"
        elif batch.stop_reason in {"cancelled", "pending"}:
            result["status"] = batch.stop_reason
        elif batch.stop_reason:
            status = (rows[-1].get("waitStatus") or rows[-1].get("status")) if rows else None
            result["status"] = status if status not in {None, "ok", "done", "completed", "success"} else "partial"
        elif summary.get("pendingStepIds"):
            result["status"] = "pending"
        else:
            result["status"] = "partial" if batch.incomplete or batch.blocked_steps else "done"
        return result

    def public_receipt(self):
        # This is a sequence of already-normalized receipts. Treating the
        # container as one more asset write would demand a fictitious readback.
        result = deepcopy(self.last)
        rows = result.get("observations", [])
        writes = [row for row in rows if row.get("stepIds")]
        result["gatewayContext"] = {"requestId": self.batch.call_id}
        result["outcome"] = {"schema": "vrcforge.tool_result.v1", "status": result["status"],
                             "data": result["batch"], "summary": result.get("reason") or
                             f"{len(rows)} observation(s) for {len(self.batch.steps)} step(s)."}
        for field in ("mutationStarted", "mutationApplied", "committed"):
            if any(row.get(field) is True for row in writes):
                result[field] = True
            elif all(row.get(field) is False for row in writes):
                result[field] = False
        if not writes:
            result.update(persistenceState="not_applicable", cleanupState="not_applicable")
        else:
            for field in ("persistenceState", "cleanupState"):
                states = {row.get(field) for row in writes} - {"not_applicable"}
                if not states:
                    result[field] = "not_applicable"
                elif len(states) == 1 and None not in states:
                    result[field] = states.pop()
        return result

    def execute(self, service, tools, agent_name, provenance):
        batch = self.batch
        buffered = {}
        stop = service.approval_transactions.external_call_stop()

        def invoke(name, arguments):
            args = dict(arguments)
            if provenance:
                args["promptSkillProvenance"] = provenance
            return service.call_external_mcp_tool(
                name, args, agent_name=agent_name, batch=batch, bound_project=batch.project_root,
            )

        def run_read(name, args):
            if stop is not None and stop.is_set():
                return _error("cancelled")
            try:
                return invoke(name, args)
            except AgentGatewayError as exc:
                return _error(str(exc))

        while batch.index < len(batch.steps):
            if stop is not None and stop.is_set():
                batch.stop_reason = "cancelled"
                break
            step = batch.steps[batch.index]
            payload = batch.plan(tools, None, batch.project_root, classify_queued_call)
            if batch.group:
                name, args = payload["write_tool"], payload["write_params"]
                if self.pending and self.pending.get("confirmation"):
                    args = {"confirmation": self.pending["confirmation"]}
                if self.pending and self.pending.get("waitStatus"):
                    row = observe(service, service.find_write_handler(name), self.pending, batch.project_root, agent_name)
                else:
                    row = invoke(name, args)
                self.pending = None
                if row.get("status") == "awaiting_approval" or row.get("waitStatus") == "pending":
                    self.pending = {**row, **batch.active_label}
                    return self.receipt()
            elif step.index in buffered:
                row = buffered.pop(step.index)
            elif batch.prefetch:
                work = [(payload["skill_tool"], payload["skill_params"]),
                        *((tool, args) for _, _, tool, args in batch.prefetch)]
                with ThreadPoolExecutor(max_workers=len(work)) as pool:
                    futures = [pool.submit(copy_context().run, run_read, name, args) for name, args in work]
                    row = futures[0].result()
                    buffered = {step.index + offset: f.result() for offset, f in enumerate(futures[1:], 1)}
            else:
                row = run_read(payload["skill_tool"], payload["skill_params"])
            followups = row.pop("observations", []) if row.get("waitStatus") else []
            self.observations.append(row)
            self.observations.extend(followups)
            terminal = {"nextStep": "cancelled"} if stop is not None and stop.is_set() else None
            if not batch.advance(self.observations, terminal):
                break
        for index, row in buffered.items():
            batch.index = index + 1
            self.observations.append({**row, "stepId": batch.steps[index].id})
        return self.receipt()


class ExternalBatches:
    """Keep a request in its authenticated application scope during a disconnect."""

    def __init__(self):
        self._lock = Lock()
        self._requests = {}

    def call(self, service, arguments, agent_name, provenance):
        owner = service.workspace_guard.execution_target_session_context()
        request_id = arguments.get("batchId", token_urlsafe(18))
        rows = deepcopy(arguments.get("steps", []))
        _, entry = _dispatchers([])
        schema = _request_schema(entry)
        validation = validate_planner_tool_arguments(schema, arguments)
        if not validation.get("ok"):
            return _error(validation["summary"], issues=validation.get("issues"))
        key = (owner, request_id)
        ttl = service.config.ensure_config().approval_timeout_seconds
        now = monotonic()
        with self._lock:
            for identity, request in list(self._requests.items()):
                if now - request.created > ttl and not request.lock.locked():
                    del self._requests[identity]
            active = self._requests.get(key)
        tools = None
        if active is None:
            if not rows:
                return _error("No live request for this client and batchId. Check the original operation receipts.")
            try:
                tools = _tools(service, rows)
                root = service.guard_project_scope(NAME, arguments, schema=schema)
                batch = CallBatch(request_id, json.dumps({"steps": rows}), tools, None, project_root=root)
            except BatchError as error:
                return _error(str(error), issues=error.issues)
            with self._lock:
                active = self._requests.setdefault(key, _Request(batch, rows, now))
        if "steps" in arguments and active.rows != arguments["steps"]:
            return _error("This batchId already belongs to different steps.")
        if "projectPath" in arguments:
            service.guard_project_scope(NAME, arguments, schema=schema, prepared_project=active.batch.project_root)
        if not active.lock.acquire(blocking=False):
            return {"tool": NAME, "batchId": request_id, "status": "running"}
        try:
            if not active.finished:
                try:
                    active.last = active.execute(service, tools or _tools(service, active.rows), agent_name, provenance)
                except BatchError as error:
                    active.last = active.receipt(error=_error(str(error), issues=error.issues))
                except AgentGatewayError as error:
                    active.last = active.receipt(error=_error(str(error)))
                except Exception:
                    # A transport failure cannot establish that a write never reached Unity.
                    active.finished = True
                    active.last = active.receipt(error={"status": "unknown", "reason": "request_interrupted"})
                    raise
            return active.public_receipt()
        finally:
            active.created = monotonic()
            active.lock.release()
