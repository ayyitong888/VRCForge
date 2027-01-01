"""Run a registered external read using its authenticated identity and audit context."""
from __future__ import annotations
import contextvars
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from backend.memory.instructions import UserInstructions, inject_user_constraints
from know_yourself_skill import bind_know_yourself_caller
from backend.common.redaction import redact_sensitive, summarize_params
from backend.common.values import ensure_dict
from backend.tools.contracts import _gateway_tool_admission_error, AgentTool
from agent_question_service import AgentQuestionService
from agent_tool_result_contract import job_poll_state, normalize_agent_tool_result
from external_tool_result_contract import (
    build_external_tool_error, canonical_result_facts, external_exception_details, external_exception_raw_result,
    is_mcp_error_status, PAGE_PROGRESS_FIELDS, strip_deleted_status_fields,
)
from backend.common.paths import authorized_path
from tool_effect import ToolEffect
from backend.external.catalog import external_mcp_visible_value
from unity_mcp_core_client import capture_unity_mcp_core_call_audits
from execution_target import validate_execution_target
from backend.workspace.guard import WorkspaceGuard
from operation_context import bind_operation_context
from backend.approval.audit import AuditService
from backend.agent.tool_actions import GENERAL_READ_TOOLS as _EXTERNAL_GENERAL_READ_TOOLS
from backend.tools.audit import tool_params_audit
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from backend.approval.transactions import AgentApprovalTransactionService


@dataclass
class ExternalToolReader:
    _tool_agent_context: contextvars.ContextVar
    _tool_owner_context: contextvars.ContextVar
    workspace_guard: WorkspaceGuard
    instructions: UserInstructions
    questions: AgentQuestionService
    approval_transactions: AgentApprovalTransactionService
    audit: AuditService

    def execute(
        self,
        tool: AgentTool,
        params: dict[str, Any],
        *,
        agent_name: str,
    ) -> dict[str, Any]:
        """Call an external direct tool through its registered domain authority."""

        write = tool.effective_effect is ToolEffect.WRITE
        request_id = (
            f"mcpread_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_"
            f"{secrets.token_hex(4)}"
        )
        started_at = time.perf_counter()
        params_summary = tool_params_audit(tool.name, params)
        user_constraints = self.instructions.read()
        tool_params = inject_user_constraints(params, tool, user_constraints)
        if tool.name == "vrcforge_call_user":
            question_project_bound = bool(tool_params.pop("_externalQuestionProjectBound", False))
            verified_question_target = None
            if params.get("executionTarget") is not None:
                try:
                    verified_question_target = validate_execution_target(
                        params["executionTarget"],
                        project_root=params.get("projectRoot") or params.get("projectPath"),
                    )
                except ValueError as exc:
                    raise _gateway_tool_admission_error(
                        tool.name, f"Unity MCP project validation rejected this call: {exc}", status_code=409,
                        cause_code="execution_target_invalid", failure_phase="argument_validation",
                    ) from exc
            elif not question_project_bound:
                raise _gateway_tool_admission_error(
                    tool.name, "External call_user requires an authenticated project binding.", status_code=409,
                    cause_code="external_project_binding_missing", failure_phase="argument_validation",
                )
            tool_params["_externalQuestionAuthority"] = {
                "sessionId": self.workspace_guard.execution_target_session_context(),
                "projectRoot": str((verified_question_target or {}).get("projectRoot") or params.get("projectRoot") or params.get("projectPath") or ""),
            }
        if tool.name in _EXTERNAL_GENERAL_READ_TOOLS:
            # The external argument schema excludes the private authorization
            # list. Mint it only after checking the selected source root.
            project_path = str(params.get("projectPath") or "").strip()
            if not project_path or not Path(project_path).is_absolute():
                raise _gateway_tool_admission_error(
                    tool.name, "External general file reads require an absolute projectPath root.",
                    status_code=400, cause_code="external_tool_arguments_invalid", failure_phase="argument_validation",
                )
            relative_path = str(params.get("path") or "").strip()
            if not relative_path or Path(relative_path).is_absolute():
                raise _gateway_tool_admission_error(
                    tool.name, "External general file reads require a non-empty relative path.",
                    status_code=400, cause_code="external_tool_arguments_invalid", failure_phase="argument_validation",
                )
            try:
                authorized_root = authorized_path(project_path, [project_path])
                if not authorized_root.is_dir():
                    raise NotADirectoryError(project_path)
            except (OSError, PermissionError, ValueError) as exc:
                raise _gateway_tool_admission_error(
                    tool.name, "projectPath is not an existing authorized directory.",
                    status_code=400, cause_code="external_tool_arguments_invalid", failure_phase="argument_validation",
                ) from exc
            tool_params["_generalAllowedRoots"] = [str(authorized_root)]
        core_call_audits: list[dict[str, Any]] = []
        try:
            with capture_unity_mcp_core_call_audits() as core_call_audits:
                agent_token = self._tool_agent_context.set(agent_name)
                owner_token = self._tool_owner_context.set(f"agent:{agent_name}")
                try:
                    with bind_operation_context(request_id, params.get("executionTarget")):
                        # The external caller context is process-bound and cannot be
                        # forged through MCP arguments; Know Yourself uses it only to
                        # omit the VRCForge-owned provider gate.
                        with bind_know_yourself_caller("external_mcp"):
                            raw_result = tool.invoke(tool_params)
                finally:
                    self._tool_owner_context.reset(owner_token)
                    self._tool_agent_context.reset(agent_token)
            duration_ms = round((time.perf_counter() - started_at) * 1000, 3)
            request_trace = (
                {"gatewayRequestId": request_id, "unityCoreCallAudits": core_call_audits}
                if core_call_audits
                else None
            )
            question = ensure_dict(ensure_dict(raw_result).get("question"))
            pending_question = False
            if tool.effective_effect is ToolEffect.SESSION and question.get("questionId"):
                authority = ensure_dict(tool_params.get("_externalQuestionAuthority"))
                if authority:
                    owned = self.questions.get_scoped(str(question["questionId"]), session_id=authority["sessionId"],
                                                      project_root=authority["projectRoot"])
                    pending_question = owned.get("status") == "pending" and owned.get("blocking", True)
            outcome = normalize_agent_tool_result(
                {**raw_result, "status": "awaiting_approval"} if pending_question else raw_result,
                fallback_summary=str(question.get("question") or "") if pending_question else "",
                tool_name=tool.name,
                write=write or pending_question,
            )
            if tool.name == "vrcforge_gesture_manager_status" and isinstance(raw_result, Mapping):
                self.approval_transactions.reconcile_gesture_manager_pending_recovery(
                    params,
                    raw_result,
                )
            outcome_status = str(outcome.get("status") or ("unknown" if write else "failed"))
            explicit_failure = is_mcp_error_status(outcome_status)
            status = outcome_status
            result_summary = summarize_params(
                raw_result if isinstance(raw_result, dict) else {"result": raw_result}
            )
            audit_error = self.audit.append_tool_call(
                {
                    "event": "external_mcp_tool_call",
                    "requestId": request_id,
                    "tool": tool.name,
                    "agent": agent_name,
                    "paramsSummary": params_summary,
                    "resultSummary": result_summary,
                    "durationMs": duration_ms,
                    "status": status,
                    **({"requestTrace": request_trace} if request_trace is not None else {}),
                }
            )
            payload: dict[str, Any] = {
                "status": status,
                "operationId": request_id,
                "mutationStarted": outcome.get("mutationStarted") if write else False,
                "mutationApplied": outcome.get("mutationApplied") if write else False,
                "persistenceState": outcome.get("persistenceState", "not_applicable") if write else "not_applicable",
                "cleanupState": "not_applicable",
                "retryable": False,
                "nextAction": external_mcp_visible_value(outcome.get("nextAction")),
                **({"auditError": audit_error} if audit_error else {}),
                **{key: external_mcp_visible_value(outcome[key]) for key in (
                    "completionKnown", "jobId", "jobStatus", "changed", "reason", "readback",
                    "readbackEvidence", "consoleErrors", "affectedFiles", "committed", "toolRoutingStarted",
                    *PAGE_PROGRESS_FIELDS,
                ) if key in outcome},
                "tool": tool.name,
                "result": external_mcp_visible_value(raw_result),
                "outcome": external_mcp_visible_value(outcome),
                "gatewayContext": {
                    "requestId": request_id,
                    "durationMs": duration_ms,
                    "redactionPolicy": "sensitive_fields_only",
                    **({"requestTrace": request_trace} if request_trace is not None else {}),
                },
            }
            if explicit_failure and isinstance(raw_result, Mapping):
                error_value: Any = ""
                for key in ("error", "message", "reason"):
                    if key in raw_result:
                        error_value = raw_result[key]
                        break
                error_object = build_external_tool_error(
                    error=error_value,
                    failure_layer="external_mcp_direct_write_handler" if write else "external_mcp_read_handler",
                    failure_phase="tool_returned_rejection",
                    operation_kind="write" if write else "read",
                    tool=tool.name,
                    tool_routing_started=outcome.get("toolRoutingStarted", True),
                    retryable=False,
                    raw_result=raw_result,
                    **({} if write else {"mutation_started": False, "committed": False,
                                         "checkpoint_recovery_required": False, "temporary_cleanup_required": False}),
                )
                payload["error"] = external_mcp_visible_value(error_object["error"])
                payload["errorDetails"] = external_mcp_visible_value(error_object)
                for key in ("toolRoutingStarted", "mutationStarted", "committed"):
                    if isinstance(error_object.get(key), bool):
                        payload[key] = error_object[key]
            strip_deleted_status_fields(payload)
            if status == "rollback_failed":
                ordered_payload: dict[str, Any] = {"status": "rollback_failed"}
                if "affectedFiles" in payload:
                    ordered_payload["affectedFiles"] = payload["affectedFiles"]
                ordered_payload.update(payload)
                payload = ordered_payload
            return redact_sensitive(payload)
        except Exception as exc:  # noqa: BLE001 - preserve the complete external error contract.
            duration_ms = round((time.perf_counter() - started_at) * 1000, 3)
            request_trace = (
                {"gatewayRequestId": request_id, "unityCoreCallAudits": core_call_audits}
                if core_call_audits
                else None
            )
            legacy_details = external_exception_details(exc)
            raw_result = external_exception_raw_result(legacy_details)
            error_object = build_external_tool_error(
                exception=exc,
                raw_result=raw_result,
                failure_layer="external_mcp_direct_write_handler" if write else "external_mcp_read_handler",
                failure_phase="tool_handler_exception",
                operation_kind="write" if write else "read",
                tool=tool.name,
                **({} if write else {"mutation_started": False, "committed": False,
                                     "checkpoint_recovery_required": False, "temporary_cleanup_required": False}),
            )
            audit_error = self.audit.append_tool_call(
                {
                    "event": "external_mcp_tool_call",
                    "requestId": request_id,
                    "tool": tool.name,
                    "agent": agent_name,
                    "paramsSummary": params_summary,
                    "resultSummary": {"status": "error"},
                    "durationMs": duration_ms,
                    "status": "error",
                    "error": str(exc),
                    **({"requestTrace": request_trace} if request_trace is not None else {}),
                }
            )
            payload = {
                "status": str(error_object.get("status") or ("unknown" if write else "failed")),
                "operationId": request_id,
                "toolRoutingStarted": error_object["toolRoutingStarted"],
                "mutationStarted": error_object["mutationStarted"],
                "committed": error_object["committed"],
                "persistenceState": error_object.get("persistenceState", "unknown") if write else "not_applicable",
                "cleanupState": "not_applicable",
                "retryable": False,
                "nextAction": None,
                **({"auditError": audit_error} if audit_error else {}),
                "tool": tool.name,
                "result": external_mcp_visible_value(raw_result),
                "error": external_mcp_visible_value(error_object["error"]),
                "errorDetails": external_mcp_visible_value(error_object),
                "gatewayContext": {
                    "requestId": request_id,
                    "durationMs": duration_ms,
                    "redactionPolicy": "sensitive_fields_only",
                    **({"requestTrace": request_trace} if request_trace is not None else {}),
                },
            }
            payload["outcome"] = external_mcp_visible_value(
                normalize_agent_tool_result(
                    payload,
                    tool_name=tool.name,
                    write=write,
                )
            )
            payload["status"] = str(payload["outcome"].get("status") or payload["status"])
            strip_deleted_status_fields(payload)
            return redact_sensitive(payload)


def observed_receipt(receipt, rows, state):
    """Keep the original dispatch and the reader's job facts separate from the wait outcome."""
    result = {**receipt, "observations": rows, "waitStatus": state}
    if state == "pending":
        return result
    initial = receipt["result"]
    job = ensure_dict(ensure_dict(initial.get("nextAction")).get("arguments")).get("jobId")
    # Only the submitted job owns this write. Later pages and sibling tasks can add
    # evidence but a failed detail request cannot undo an earlier terminal readback.
    terminal = next((data for row in rows if row["waitStatus"] != "unavailable"
                     and (data := ensure_dict(row.get("result"))) and not data.get("pending")
                     and job_poll_state(data, job) == "terminal"), None)
    if not terminal:
        return result
    # Some registered readers confirm a background job only. Its commit does
    # not establish that the enclosing write (including verification) succeeded.
    status = "done" if state == "completed" else "partial"
    source = initial if state == "partial" else terminal
    facts = canonical_result_facts([source], success=status == "done", status=status, write=True,
                                   persistent=source.get("persistent", initial.get("persistent")) is not False)
    for key in ("mutationStarted", "mutationApplied", "committed", "persistenceState", "checkpointRecoveryRequired"):
        if key in facts:
            result[key] = facts[key]
    if result.get("persistenceState") == "pending":
        result["persistenceState"] = "unknown"
    if source.get("cleanupState"):
        result["cleanupState"] = source["cleanupState"]
    for key in ("nextAction", "what", "why", "next"):
        result.pop(key, None)
    result.update(status=status, jobId=job, jobStatus=terminal["status"], completionKnown=True)
    result.setdefault("gatewayContext", {"requestId": receipt.get("operationId")})
    result["outcome"] = {
        "schema": "vrcforge.tool_result.v1", "summary": f"Job {job}: {terminal['status']}. Observation: {state}.",
        **{key: result[key] for key in ("status", "jobId", "jobStatus", "completionKnown", "waitStatus",
           "operationId", "mutationStarted", "mutationApplied", "committed", "persistenceState", "cleanupState",
           "checkpointRecoveryRequired", "retryable", "safeToRetry") if key in result},
    }
    return result
