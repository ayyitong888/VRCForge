"""External MCP write confirmation, receipt projection, and Gateway binding."""
from __future__ import annotations

import asyncio
import hmac
import secrets
from copy import deepcopy
from datetime import datetime, timezone
from threading import Event
from typing import Any, Callable, Mapping

import agent_command_safety as command_safety
from agent_mcp_2026 import CLIENT_CAPABILITIES_META_KEY, Mcp2026Error, Mcp2026Router
from backend.tools.results import capture_tool_receipt_resources
from backend.unity.transaction_contract import public_transaction_receipt
from backend.workspace.projects import extract_project_root
from agent_tool_result_contract import normalize_agent_tool_result
from credential_redaction import redact_credential_text
from dashboard_foundation import read_vrcforge_version
from external_mcp_http import create_agent_mcp_2026_asgi_app
from external_tool_result_contract import (
    WRITE_STATUS_SET, build_external_tool_error, external_write_failure_view,
    is_mcp_error_status, strip_deleted_status_fields,
)
from mcp_tool_descriptor import execution_target_recovery
from operation_context import public_tool_receipt
from backend.tools.contracts import EXPOSURE_LAYER_EXECUTION, before_write_facts
from backend.external.catalog import external_mcp_visible_value
from backend.common.values import ensure_dict

class ExternalMcpApproval:
    """Approval state and receipt projection owned by the Gateway."""

    def read_confirmation_context(self, operation_id: str, target: str) -> tuple[str, dict[str, Any]] | None:
        with self._lock:
            record = self._external_mcp_write_confirmations.get(operation_id)
            if record is None or record.get("targetTool") != target:
                return None
            prepared = ensure_dict(record.get("prepared"))
            return record.get("knowledgeContextId") or "", dict(ensure_dict(prepared.get("arguments")))

    def remember_confirmation_context(self, operation_id: str, context_id: str) -> None:
        with self._lock:
            record = self._external_mcp_write_confirmations.get(operation_id)
            if record is not None:
                record.setdefault("knowledgeContextId", context_id)

    def _propose_external_mcp_write(
        self,
        prepared: Mapping[str, Any],
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        operation_id = prepared.get("_externalOperationId") or f"mcpop_{now.strftime('%Y%m%d_%H%M%S_%f')}_{secrets.token_hex(8)}"
        record = {
            "operationId": operation_id,
            "targetTool": str(prepared.get("targetTool") or ""),
            "createdAt": now.isoformat(),
            "createdEpoch": now.timestamp(),
            "prepared": dict(prepared),
        }
        with self._lock:
            self._external_mcp_write_confirmations[operation_id] = record
        response = self._external_mcp_confirmation_response(record)
        self.audit.append({
            "event": "external_mcp_confirmation_proposed",
            "operation": response["confirmation"],
            "riskLevel": str(prepared.get("riskLevel") or ""),
        })
        return response

    def _external_mcp_confirmation_response(self, record: Mapping[str, Any]) -> dict[str, Any]:
        from backend.common.redaction import redact_sensitive

        prepared = ensure_dict(record.get("prepared"))
        checkpoint_policy = ensure_dict(prepared.get("checkpointUserPolicy"))
        checkpoint_warning = (
            "No restore point for this write. User instruction: " + str(checkpoint_policy["sourceQuote"])
            if checkpoint_policy else ""
        )
        confirmation = {
            "schema": "vrcforge.external_write_confirmation.v1",
            "operationId": record["operationId"],
            "targetTool": record["targetTool"],
            "decisionSurface": "vrcforge_app",
        }
        return public_tool_receipt({
            "status": "awaiting_approval",
            "operationId": record["operationId"],
            "tool": record["targetTool"],
            "riskLevel": str(prepared.get("riskLevel") or ""),
            "reason": str(prepared.get("confirmationReason") or ""),
            "preview": public_transaction_receipt(redact_sensitive(prepared.get("preview"))),
            **({
                "checkpointWarning": checkpoint_warning,
                "rollbackAvailable": False,
                "sourceQuote": checkpoint_policy["sourceQuote"],
                "taskContext": {"checkpointUserPolicy": checkpoint_policy},
            } if checkpoint_policy else {}),
            "confirmation": confirmation,
            "resubmit": {
                "placement": "arguments.confirmation",
            },
            "mutationStarted": False,
            "committed": False,
            "persistenceState": "not_started",
            "cleanupState": "not_applicable",
            "nextAction": "Wait for the user's decision in the VRCForge App. Then resubmit with arguments.confirmation to execute the stored call.",
            "message": (
                (checkpoint_warning + " " if checkpoint_warning else "")
                + "No write has started. Ask the user to review this request under Needs Your Confirmation "
                "in the VRCForge App. After they decide there, repeat this tool call with "
                "arguments.confirmation to execute the stored request. "
                "A decision sent by the MCP client cannot authorize the write."
            ),
        }, write=True, tool=str(record["targetTool"]))

    def _confirm_external_mcp_write(
        self,
        target_tool: str,
        confirmation: Mapping[str, Any],
        *,
        agent_name: str,
        batch_id: str | None = None,
    ) -> dict[str, Any]:
        from backend.tools.contracts import AgentGatewayError

        operation_id = str(confirmation.get("operationId") or "").strip()
        with self._lock:
            record = self._external_mcp_write_confirmations.get(operation_id)
            if record is None:
                return self._invalid_external_mcp_confirmation(
                    target_tool,
                    "The confirmation operation is missing or already consumed.",
                )
            expected_target = str(record.get("targetTool") or "")
            prepared = ensure_dict(record.get("prepared"))
            if prepared.get("_externalBatchId") != batch_id or (
                    batch_id and prepared.get("_externalBatchOwner") != self.workspace_guard.execution_target_session_context()):
                return self._invalid_external_mcp_confirmation(target_tool, "Continue the original batch in its MCP client.")
            checkpoint_policy = ensure_dict(ensure_dict(record.get("prepared")).get("checkpointUserPolicy"))
            if checkpoint_policy and checkpoint_policy.get("sessionId") != self.workspace_guard.execution_target_session_context():
                return self._invalid_external_mcp_confirmation(
                    target_tool, "Checkpoint choice belongs to another MCP session.",
                )
            if checkpoint_policy:
                current_choice = self._runtime_session_state.checkpoint_choice(self.workspace_guard.execution_target_session_context())
                if not current_choice or current_choice.get("mode") != "skip":
                    return self._invalid_external_mcp_confirmation(
                        target_tool, "Checkpoints were re-enabled. Prepare this write again with the current session setting.",
                    )
            actual_target = str(target_tool or "")
            if (
                actual_target != expected_target
                or str(confirmation.get("targetTool") or expected_target) != expected_target
            ):
                return self._invalid_external_mcp_confirmation(
                    actual_target,
                    "The confirmation does not match the prepared tool.",
                )
            decision = str(record.get("desktopDecision") or "")
            if not decision:
                return self._external_mcp_confirmation_response(record)
            self._external_mcp_write_confirmations.pop(operation_id, None)

        if decision == "reject":
            self.audit.append(
                {
                    "event": "external_mcp_confirmation_rejected",
                    "operationId": operation_id,
                    "targetTool": expected_target,
                }
            )
            return {
                "status": "denied",
                "reason": "user_rejected",
                "tool": expected_target,
                "operationId": operation_id,
                "mutationStarted": False,
                "committed": False,
                "persistenceState": "not_saved",
                "message": "The user rejected the external MCP write. No mutation occurred.",
                "what": f"External write '{expected_target}' was rejected by the user before execution.",
                "why": "User selected reject on the pending external MCP confirmation.",
                "next": {
                    "action": "follow_instruction",
                    "instruction": "Respect the user's rejection and do not re-propose the identical write unless requested.",
                },
            }

        stored_prepared = ensure_dict(record.get("prepared"))
        stored_prepared["_externalOperationId"] = operation_id
        stored_prepared["_desktopDecision"] = decision
        self.audit.append(
            {
                "event": "external_mcp_confirmation_accepted",
                "operationId": operation_id,
                "targetTool": str(stored_prepared.get("targetTool") or ""),
            }
        )
        try:
            applied = self.approval_transactions.execute_prepared_external_mcp_write(
                stored_prepared,
                agent_name=agent_name,
                **({"external_session_id": self.workspace_guard.execution_target_session_context()}
                   if stored_prepared.get("checkpointUserPolicy") is not None or self.resources.context.get() else {}),
            )
        except AgentGatewayError as exc:
            result = self._external_mcp_no_write_error(
                str(stored_prepared.get("targetTool") or ""),
                "transaction_start",
                exc,
            )
            result["operationId"] = operation_id
            return result
        result = self._external_mcp_write_result(
            str(stored_prepared.get("targetTool") or ""),
            applied,
        )
        result["operationId"] = operation_id
        if stored_prepared.get("_waitForResult"):
            result["_waitForResult"] = True
        return result

    @staticmethod
    def _external_mcp_approval_view(record: Mapping[str, Any]) -> dict[str, Any]:
        from backend.common.redaction import redact_sensitive

        prepared = ensure_dict(record.get("prepared"))
        arguments = ensure_dict(prepared.get("arguments"))
        root = extract_project_root(arguments)
        checkpoint_policy = prepared.get("checkpointUserPolicy")
        return public_transaction_receipt(redact_sensitive({
            "id": record["operationId"],
            "status": {"approve": "approved", "reject": "rejected"}.get(record.get("desktopDecision"), "pending"),
            "approvalChannel": "external_mcp_confirmation",
            "targetTool": record["targetTool"],
            "projectRoot": str(root) if root else "",
            "riskLevel": prepared.get("riskLevel"),
            "reason": prepared.get("confirmationReason"),
            "arguments": arguments,
            "preview": prepared.get("preview"),
            **({"taskContext": {"checkpointUserPolicy": checkpoint_policy}} if checkpoint_policy else {}),
            "createdAt": record["createdAt"],
        }))

    def _retire_external_mcp_confirmations_locked(self) -> None:
        # Permission changes hold the same gateway lock as desktop decisions and consumption.
        for operation_id, record in tuple(self._external_mcp_write_confirmations.items()):
            if record.get("desktopDecision") != "reject":
                del self._external_mcp_write_confirmations[operation_id]

    def list_external_mcp_pending_confirmations(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                self._external_mcp_approval_view(record)
                for record in self._external_mcp_write_confirmations.values()
                if not record.get("desktopDecision")
            ] + self.approval_transactions.queued_external_approvals()

    def owns_external_mcp_confirmation(self, operation_id: str) -> bool:
        with self._lock:
            return operation_id in self._external_mcp_write_confirmations or any(
                row["id"] == operation_id for row in self.approval_transactions.queued_external_approvals()
            )

    def decide_external_mcp_confirmation(
        self, operation_id: str, decision: str, *, expected_project_root: str = "", global_only: bool = True,
    ) -> dict[str, Any]:
        from backend.tools.contracts import AgentGatewayError

        if decision not in {"approve", "reject"}:
            raise AgentGatewayError("An external request can only be approved or rejected.", status_code=400)
        with self._lock:
            record = self._external_mcp_write_confirmations.get(operation_id)
            waiting = next((item for item in self.approval_transactions.queued_external_approvals()
                            if item["id"] == operation_id), None)
            if not (waiting and decision == "reject") and (record is None or record.get("desktopDecision")):
                raise AgentGatewayError("This external request was not found or was already reviewed.", status_code=409)
            approval = waiting or self._external_mcp_approval_view(record)
            actual_project_root = approval["projectRoot"]
            normalize = command_safety.normalize_filesystem_path
            actual_key = normalize(actual_project_root) if actual_project_root else ""
            expected_key = normalize(expected_project_root) if expected_project_root else ""
            if (actual_key and global_only) or actual_key != expected_key:
                raise AgentGatewayError("This approval belongs to a different project.", status_code=409)
            if waiting:
                self.approval_transactions.reject_queued_external(operation_id)
                approval = {**waiting, "status": "rejected"}
            else:
                record["desktopDecision"] = decision
                approval = self._external_mcp_approval_view(record)
        self.audit.append({"event": "external_mcp_desktop_decision", "operationId": operation_id, "decision": decision})
        return {"ok": True, "approval": approval}

    def _invalid_external_mcp_confirmation(self, tool: str, error: str) -> dict[str, Any]:
        error_object = build_external_tool_error(
            error=error,
            error_code="external_confirmation_invalid",
            failure_layer="external_mcp_confirmation",
            failure_phase="confirmation_validation",
            operation_kind="write",
            tool=tool,
            tool_routing_started=False,
            mutation_started=False,
            committed=False,
            commit_state="not_started",
            retryable=False,
            checkpoint_recovery_required=False,
            temporary_cleanup_required=False,
        )
        payload = {
            "status": "denied",
            "reason": "invalid_confirmation",
            "tool": tool,
            "mutationStarted": False,
            "committed": False,
            "error": error_object["error"],
            "errorDetails": error_object,
            "writeFailure": external_write_failure_view(error_object),
        }
        payload["outcome"] = normalize_agent_tool_result(
            payload,
            fallback_summary="External confirmation validation failed.",
            write=True,
        )
        strip_deleted_status_fields(payload)
        return payload

    def _external_mcp_no_write_error(
        self,
        tool: str,
        failure_layer: str,
        error: str | BaseException,
        *,
        error_code_override: str | None = None,
        target_arguments: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        exception = error if isinstance(error, BaseException) else None
        error_text = str(error)
        exception_code = ""
        if exception is not None:
            for attribute in ("cause_code", "error_code", "code"):
                value = getattr(exception, attribute, None)
                normalized_value = str(value or "").strip()
                if normalized_value and normalized_value not in {
                    "agent_gateway_rejected",
                    "external_tool_rejected",
                }:
                    exception_code = normalized_value
                    break
        if error_code_override:
            exception_code = error_code_override
        error_object = build_external_tool_error(
            error=error_text,
            error_code=exception_code or f"external_{failure_layer}_rejected",
            failure_layer=failure_layer,
            failure_phase=(
                "before_unity_core_call"
                if failure_layer in {"external_mcp_project_binding", "execution_target"}
                else "before_write_handler"
            ),
            operation_kind="write",
            tool=tool,
            **before_write_facts(exception),
            retryable=False,
            exception=None if error_code_override else exception,
            details=(
                {
                    "requiredArgument": "projectPath",
                    "acceptedAliases": ["projectPath", "projectRoot", "project_path", "project_root"],
                    "selectedProjectIsNotAuthority": True,
                }
                if failure_layer == "external_mcp_project_binding"
                else None
            ),
        )
        guidance = execution_target_recovery(error_object, tool, target_arguments or {}, write=True)
        error_object.update(guidance)
        payload = {
            "status": str(error_object.get("status") or "not_executed"),
            "operationId": (
                f"mcpreject_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_"
                f"{secrets.token_hex(4)}"
            ),
            "tool": tool,
            "result": None,
            "error": error_object["error"],
            "errorDetails": error_object,
            "writeFailure": external_write_failure_view(error_object),
            **guidance,
        }
        payload["outcome"] = normalize_agent_tool_result(
            payload,
            fallback_summary="External write preparation failed.",
            write=True,
        )
        payload["status"] = str(payload["outcome"].get("status") or payload["status"])
        if payload["status"] in {"not_executed", "denied", "awaiting_approval"} and not payload.get("reason"):
            payload["reason"] = str(payload["outcome"].get("reason") or error_object.get("errorCode") or payload["status"])
        strip_deleted_status_fields(payload)
        return payload

    def _external_mcp_write_result(
        self,
        tool: str,
        applied: Mapping[str, Any],
    ) -> dict[str, Any]:
        # Re-normalize the complete transaction envelope even when the
        # approval layer supplied an ``outcome`` projection.  That projection
        # can contain only the generic gateway rejection while ``result`` (or
        # ``rawResult``) carries the exact post-mutation Unity diagnosis.
        # ``normalize_agent_tool_result`` ranks those nested domain sources
        # ahead of wrapper summaries and therefore keeps internal call_tool
        # and external MCP on the same causal result.
        from backend.common.redaction import redact_sensitive

        outcome = normalize_agent_tool_result(
            applied,
            fallback_summary=f"{tool} completed.",
            write=True,
        )
        outcome_status = str(outcome.get("status") or "unknown").strip().casefold()
        applied_status = str(applied.get("status") or "").strip().casefold()
        if applied_status in WRITE_STATUS_SET and applied_status != "unknown" and not (
            applied_status in {"done", "pending"} and is_mcp_error_status(outcome_status)
        ):
            status = applied_status
        elif outcome_status in WRITE_STATUS_SET:
            status = outcome_status
        else:
            status = "unknown"
        payload: dict[str, Any] = {
            "status": status,
            "tool": tool,
            "result": None,
            "outcome": external_mcp_visible_value(outcome),
        }
        for key in (
            "operationId",
            "executionId",
            "waitStatus",
            "executionTargetDigest",
            "toolRoutingStarted",
            "committed",
            "mutationStarted",
            "mutationApplied",
            "persistenceState",
            "readback",
            "readbackEvidence",
            "changed",
            "reason",
            "affectedFiles",
            "consoleErrors",
            "approvalId",
            "what",
            "why",
            "next",
            "saved",
            "sceneSaved",
            "inMemoryReadback",
            "readbackVerified",
            "persistedReadback",
            "sceneSaveNotice",
            "cleanupState",
            "retryable",
            "safeToRetry",
            "recoveryAction",
            "recoveryToolCall",
            "nextAction",
            "result",
            "writeFailure",
            "requestTrace",
            "error",
            "message",
            "errorDetails",
            "consoleVerification",
            "completionVerification",
            "checkpointSkipped",
            "sourceQuote",
            "rollbackAvailable",
        ):
            if key in applied:
                value = applied[key]
                if key == "nextAction" and value in (None, "", [], {}):
                    value = outcome.get("nextAction")
                payload[key] = external_mcp_visible_value(value)
        # An absent or unknown wrapper fact cannot hide a known Core fact.
        for key in ("toolRoutingStarted", "mutationStarted", "committed"):
            value = outcome.get(key)
            if not isinstance(value, bool) and isinstance(outcome.get("data"), Mapping):
                value = outcome["data"].get(key)
            if isinstance(value, bool) and not isinstance(payload.get(key), bool):
                payload[key] = value
        for key in ("readback", "readbackEvidence", "changed", "reason", "affectedFiles", "consoleErrors", "approvalId", "what", "why", "next"):
            if key in outcome and key not in payload:
                payload[key] = external_mcp_visible_value(outcome[key])
        # The transaction owner persists the full checkpoint and recovery
        # records, but the external receipt needs only bounded identifiers and
        # lifecycle facts.  The complete records remain available through the
        # existing checkpoint/recovery read tools.
        checkpoint = self._external_mcp_checkpoint_projection(applied.get("checkpoint"))
        if checkpoint is not None:
            payload["checkpoint"] = checkpoint
            payload["checkpointId"] = checkpoint.get("id", "")
        elif outcome_status in {"ok", "done"} and tool in {"vrcforge_create_project_checkpoint", "vrcforge_restore_checkpoint"}:
            if checkpoint_id := ensure_dict(applied.get("result")).get("checkpointId"):
                payload["checkpointId"] = checkpoint_id
        recovery = self._external_mcp_recovery_projection(applied.get("recovery"))
        if recovery is not None:
            payload["recovery"] = recovery
            payload["recoveryId"] = recovery.get("id", "")
        if is_mcp_error_status(status) and "errorDetails" not in payload:
            error_object = build_external_tool_error(
                error=payload.get("error") or outcome.get("summary") or "External MCP write was rejected.",
                # Match the internal call_tool rejection boundary so its
                # diagnostics projection remains transport-independent.
                failure_layer="agent_tool_result",
                failure_phase="tool_returned_rejection",
                operation_kind="write",
                tool=tool,
                tool_routing_started=None,
                raw_result=applied,
            )
            payload["errorDetails"] = external_mcp_visible_value(error_object)
            payload.setdefault(
                "writeFailure",
                external_mcp_visible_value(external_write_failure_view(error_object)),
            )
        if is_mcp_error_status(status):
            re_normalized = normalize_agent_tool_result(
                payload,
                fallback_summary=f"{tool} failed.",
                write=True,
            )
            if str(re_normalized.get("status") or "") in WRITE_STATUS_SET:
                re_normalized["status"] = status
            payload["outcome"] = external_mcp_visible_value(re_normalized)
        if isinstance(payload.get("outcome"), Mapping):
            outcome_projection = dict(payload["outcome"])
            outcome_projection["status"] = status
            for key in ("completionKnown", "jobId", "jobStatus"):
                if key in outcome_projection:
                    payload[key] = outcome_projection[key]
            retryable = outcome_projection.get("safeToRetry")
            if isinstance(retryable, bool):
                retry_fields = {"retryable": retryable, "safeToRetry": retryable}
                payload.update(retry_fields)
                for key in ("errorDetails", "writeFailure"):
                    if isinstance(payload.get(key), Mapping):
                        payload[key] = {**payload[key], **retry_fields}
                        if isinstance(payload[key].get("error"), Mapping):
                            payload[key]["error"] = {**payload[key]["error"], "retryable": retryable}
                if isinstance(payload.get("error"), Mapping):
                    payload["error"] = {**payload["error"], "retryable": retryable}
            for key in (
                "mutationStarted",
                "mutationApplied",
                "persistenceState",
                "cleanupState",
                "nextAction",
            ):
                if key in payload:
                    if key == "nextAction" and payload[key] in (None, "", [], {}):
                        continue
                    outcome_projection[key] = payload[key]
            if payload.get("operationId"):
                outcome_projection["operationId"] = payload["operationId"]
            if payload.get("executionTargetDigest"):
                outcome_projection["executionTargetDigest"] = payload["executionTargetDigest"]
            strip_deleted_status_fields(outcome_projection)
            payload["outcome"] = outcome_projection
        if status == "awaiting_approval" and not payload.get("reason"):
            payload["reason"] = str(outcome.get("summary") or "User approval or verification is required.")
        strip_deleted_status_fields(payload)
        for nested_key in ("errorDetails", "writeFailure"):
            if isinstance(payload.get(nested_key), dict):
                strip_deleted_status_fields(payload[nested_key])
        if status == "rollback_failed":
            ordered_payload = {"status": "rollback_failed"}
            if "affectedFiles" in payload:
                ordered_payload["affectedFiles"] = payload["affectedFiles"]
            ordered_payload.update(payload)
            payload = ordered_payload
        return redact_sensitive(payload)

    @staticmethod
    def _external_mcp_checkpoint_projection(value: Any) -> dict[str, Any] | None:
        if not isinstance(value, Mapping):
            return None
        allowed = (
            "schema", "id", "createdAt", "operationId", "targetTool", "status",
            "projectRoot", "restoreTool", "resolveTool", "blockingWrites",
        )
        projected = {key: value[key] for key in allowed if key in value}
        return projected if projected.get("id") else None

    @staticmethod
    def _external_mcp_recovery_projection(value: Any) -> dict[str, Any] | None:
        if not isinstance(value, Mapping):
            return None
        allowed = (
            "schema", "id", "status", "resolution", "createdAt", "resolvedAt",
            "operationId", "targetTool", "projectRoot", "checkpointId",
            "restoreTool", "resolveTool", "blockingWrites",
        )
        projected = {key: value[key] for key in allowed if key in value}
        return projected if projected.get("id") else None


def create_agent_mcp_app(
    gateway,
    *,
    on_pending_approval: Callable[[dict[str, Any]], None] | None = None,
    on_connection_changed: Callable[[], None] | None = None,
):
    def list_tools(params: Mapping[str, Any]) -> list[dict[str, Any]]:
        return gateway.build_external_mcp_tools(
            params.get("exposureLayer", EXPOSURE_LAYER_EXECUTION),
            tool_blocks=params.get("toolBlocks"),
        )

    async def notify(result: dict[str, Any]) -> None:
        if on_pending_approval is not None:
            on_pending_approval(result)

    def settled_call(
        name: str, arguments: dict[str, Any], loop: asyncio.AbstractEventLoop,
        *, withdrawn: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # Keep a started operation and its receipt in the same worker. Closing
        # the response stream can cancel the await, while the operation settles.
        result = withdrawn if withdrawn is not None else gateway.external_tools.call_external_mcp_tool(
            name, arguments, agent_name="mcp-agent",
        )
        try:
            awaiting_decision = result.get("status") in {"user_confirmation_required", "awaiting_approval"}
            confirming = "confirmation" in arguments
            if on_pending_approval and (
                (awaiting_decision and not confirming) or (confirming and not awaiting_decision and result.get("operationId"))
            ):
                notice = notify(result)
                try:
                    asyncio.run_coroutine_threadsafe(notice, loop).result()
                except Exception as exc:  # The tool receipt survives UI notification failure.
                    notice.close()
                    result["approvalNotificationError"] = redact_credential_text(str(exc))
        finally:
            if not result.get("operationResource") and (withdrawn is not None or "resources" not in result):
                capture_tool_receipt_resources(
                    gateway.resources.publish_mcp_tool_result_resource, name, arguments, result,
                    source_mode="external_agent",
                )
        return result

    async def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        from backend.application.external_batch import NAME as batch_name
        from unity_mcp_core_client import bind_runtime_core_dispatch
        if name != batch_name and name not in gateway._write_handlers:
            return await asyncio.to_thread(settled_call, name, arguments, loop)
        transactions = gateway.approval_transactions
        stop = Event()
        with transactions.external_call_cancellation(stop), bind_runtime_core_dispatch(
                lambda *, write, settlement_read: settlement_read or not stop.is_set()):
            try:
                return await asyncio.to_thread(settled_call, name, arguments, loop)
            except asyncio.CancelledError:
                transactions.stop_queued_external_call(stop)
                raise

    def input_required(operation_id: str) -> dict[str, Any]:
        return {
            "resultType": "input_required",
            "requestState": operation_id,
            "inputRequests": {
                "review": {"method": "elicitation/create", "params": {
                    "mode": "form",
                    "message": (
                        "Review the prepared write in the VRCForge App. "
                        "After the App decision, use this dialog to resume the request."
                    ),
                    "requestedSchema": {"type": "object", "properties": {}},
                }},
            },
        }

    async def call_tool_mrtr(name: str, arguments: dict[str, Any], params: Mapping[str, Any]) -> dict[str, Any]:
        meta = ensure_dict(params.get("_meta"))
        capabilities = ensure_dict(meta.get(CLIENT_CAPABILITIES_META_KEY))
        elicitation = capabilities.get("elicitation")
        form_supported = isinstance(elicitation, Mapping) and (
            not elicitation or isinstance(elicitation.get("form"), Mapping)
        )
        state = params.get("requestState")
        if state is None:
            if "inputResponses" in params:
                raise Mcp2026Error(-32602, "This tool requires the requestState issued with its input request.", 400)
            # Keep the exact original arguments for validation only when the
            # Tool can offer a continuation. Never execute retry arguments.
            may_pause = form_supported and name in gateway._write_handlers and "confirmation" not in arguments
            original = deepcopy(arguments) if may_pause else None
            result = await call_tool(name, arguments)
            if original is not None and result.get("status") == "awaiting_approval":
                operation_id = ensure_dict(result.get("confirmation")).get("operationId")
                with gateway._lock:
                    record = gateway._external_mcp_write_confirmations.get(operation_id)
                    if record is not None:
                        record["mrtrOwner"] = gateway.workspace_guard.execution_target_session_context()
                        record["mrtrArguments"] = original
                        return input_required(operation_id)
            return result

        if not form_supported:
            raise Mcp2026Error(-32602, "This continuation requires the client's form elicitation capability.", 400)
        review = ensure_dict(params.get("inputResponses")).get("review")
        with gateway._lock:
            record = gateway._external_mcp_write_confirmations.get(state)
            if (record is None or record.get("targetTool") != name
                    or record.get("mrtrOwner") != gateway.workspace_guard.execution_target_session_context()
                    or record.get("mrtrArguments") != arguments):
                raise Mcp2026Error(-32602, "The write continuation is invalid or has already been consumed.", 400)
            if review is None:
                return input_required(state)
            action = ensure_dict(review).get("action")
            if action not in ("accept", "decline", "cancel"):
                raise Mcp2026Error(-32602, "The review response must be accept, decline, or cancel.", 400)
            if action == "accept":
                if not record.get("desktopDecision"):
                    return input_required(state)
            else:
                gateway._external_mcp_write_confirmations.pop(state)

        prepared_arguments = ensure_dict(ensure_dict(record.get("prepared")).get("arguments"))
        project = extract_project_root(prepared_arguments)
        retry_arguments = {
            **arguments,
            **({"projectPath": str(project)} if project else {}),
            "confirmation": {"operationId": state, "targetTool": name},
        }
        if action == "accept":
            # The App decision, not elicitation, authorizes the stored write.
            return await call_tool(name, retry_arguments)
        withdrawn = {
            "status": "denied",
            "reason": "client_withdrew_request",
            "tool": name,
            "operationId": state,
            "toolRoutingStarted": False,
            "mutationStarted": False,
            "committed": False,
            "what": "The external write was withdrawn before execution.",
            "why": "The MCP client declined or cancelled the review dialog.",
            "next": {
                "action": "follow_instruction",
                "instruction": "Continue without applying this write.",
            },
        }
        return await asyncio.to_thread(
            settled_call, name, retry_arguments, asyncio.get_running_loop(), withdrawn=withdrawn,
        )

    def validate_bearer(token: str) -> bool:
        config = gateway.external_config.ensure_config()
        return bool(config.enabled and config.token and hmac.compare_digest(token.encode(), config.token.encode()))

    router = Mcp2026Router(
        list_tools,
        call_tool,
        server_name="VRCForge Agent Gateway",
        server_version=read_vrcforge_version(),
        tool_name_resolver=gateway.external_catalog.resolve_external_mcp_tool_name,
        tool_call_mrtr=call_tool_mrtr,
        resource_list=gateway.list_mcp_resources,
        resource_templates=gateway.resources.list_mcp_resource_templates,
        resource_read=gateway.resources.read_mcp_resource,
        resource_list_revision=lambda: gateway.resources.registry.generation,
        prompt_list=gateway.prompts.list,
        prompt_get=gateway.prompts.get,
        prompt_list_revision=gateway.prompts.generation,
    )
    app = create_agent_mcp_2026_asgi_app(
        router,
        bearer_validator=validate_bearer,
        route_path="/mcp",
        request_context=lambda context_id: gateway.resources.resource_context(f"external:{context_id}"),
        on_knowledge_delivery=gateway.external_knowledge.delivered,
        on_connection_changed=on_connection_changed,
    )
    gateway._external_mcp_connection_status = app.state.mcp_connection_status
    return app
