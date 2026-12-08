"""Dispatch registered tools through the configured permission, audit and resource owners."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
import secrets
import time
from typing import Any

from agent_tool_result_contract import normalize_agent_tool_result
from backend.approval.audit import AuditService
from backend.common.redaction import summarize_params
from backend.common.values import utc_now_iso
from backend.external.catalog import external_tool_argument_rejection, external_tool_validation_input
from backend.external.config import AgentGatewayConfig, ExternalConfigStore
from backend.external.resources import ExternalResources
from backend.memory.instructions import UserInstructions, inject_user_constraints
from backend.tools.contracts import AgentTool, _gateway_tool_admission_error
from backend.tools.results import capture_tool_receipt_resources
from backend.workspace.projects import extract_project_root
from execution_target import reported_prompt_provenance
from external_tool_result_contract import build_external_tool_error, is_mcp_error_status, strip_deleted_status_fields
from mcp_tool_descriptor import execution_target_recovery
from unity_mcp_core_client import capture_unity_mcp_core_call_audits


def reject_invalid_tool_arguments(
    name: str, arguments: Mapping[str, Any], schema: dict[str, Any], *, write: bool, validate: Callable,
) -> dict[str, Any] | None:
    schema, arguments = external_tool_validation_input(arguments, schema, write=write)
    validation = validate(schema, arguments, tool_name=name)
    return external_tool_argument_rejection(name, validation, write=write)


@dataclass(frozen=True)
class ToolApprovalRequest:
    request: dict[str, Any]


@dataclass
class ToolDispatch:
    config: ExternalConfigStore
    find_tool: Callable[[str], AgentTool | None]
    tool_available: Callable[[AgentTool, AgentGatewayConfig], bool]
    write_input_schema: Callable[[str], dict[str, Any]]
    guard_project_scope: Callable
    reject_invalid_arguments: Callable
    params_audit: Callable[[str, dict[str, Any]], dict[str, Any]]
    instructions: UserInstructions
    resources: ExternalResources
    audit: AuditService
    agent_context: ContextVar[str]
    owner_context: ContextVar[str]

    def call_tool(
        self,
        name: str,
        params: dict[str, Any] | None = None,
        agent_name: str = "external-agent",
    ) -> dict[str, Any] | ToolApprovalRequest:
        return self._call_registered_tool(name, params, agent_name, require_external_gateway=True)

    def _call_registered_tool(
        self,
        name: str,
        params: dict[str, Any] | None,
        agent_name: str,
        *,
        require_external_gateway: bool = False,
    ) -> dict[str, Any] | ToolApprovalRequest:
        """Dispatch a registered tool from the external entry or a trusted local service."""
        config = self.config.ensure_config()
        if require_external_gateway and not config.enabled:
            raise _gateway_tool_admission_error(
                name, "Agent Gateway is disabled in config/agent_gateway.json.", status_code=403,
                cause_code="external_gateway_disabled", failure_phase="tool_access_check",
            )

        tool = self.find_tool(name)
        if not tool or not self.tool_available(tool, config):
            raise _gateway_tool_admission_error(
                name, f"Unknown or unavailable agent tool: {name}", status_code=404,
                cause_code="external_tool_not_exposed", failure_phase="tool_access_check",
            )

        params = dict(params or {})
        prompt_skill_provenance = reported_prompt_provenance(params.pop("promptSkillProvenance", None))
        if tool.effect is None:
            schema = self.write_input_schema(name)
            if require_external_gateway:
                self.guard_project_scope(name, params, schema=schema)
            invalid = self.reject_invalid_arguments(name, params, schema, write=True)
            if invalid:
                return invalid
            return ToolApprovalRequest({
                "agentName": agent_name, "targetTool": name, "arguments": params,
                "reason": "Tool effects were not declared.",
            })
        request_id = f"call_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{secrets.token_hex(4)}"
        started_at = time.perf_counter()
        invocation_started_at = utc_now_iso()
        params_summary = self.params_audit(name, params)
        user_constraints = self.instructions.read()
        tool_params = inject_user_constraints(params, tool, user_constraints)
        core_call_audits: list[dict[str, Any]] = []
        project_scope = self.resources.registry.project_context(extract_project_root(params)) if self.resources.registry else nullcontext()
        try:
            with capture_unity_mcp_core_call_audits() as core_call_audits, project_scope:
                agent_token = self.agent_context.set(agent_name)
                owner_token = self.owner_context.set(f"agent:{agent_name}")
                try:
                    result = tool.handler(tool_params)
                finally:
                    self.owner_context.reset(owner_token)
                    self.agent_context.reset(agent_token)
            duration_ms = round((time.perf_counter() - started_at) * 1000, 3)
            outcome = normalize_agent_tool_result(
                result,
                fallback_summary=tool.description,
                write=tool.write,
            )
            outcome_status = str(outcome["status"])
            result_summary = summarize_params(result if isinstance(result, dict) else {"result": result})
            request_trace = (
                {"gatewayRequestId": request_id, "unityCoreCallAudits": core_call_audits}
                if core_call_audits
                else None
            )
            audit_event = {
                "event": "tool_call",
                "requestId": request_id,
                "tool": name,
                "agent": agent_name,
                "modelReplyOrdinal": None,
                "effect": tool.effective_effect.value,
                "startedAt": invocation_started_at,
                "endedAt": utc_now_iso(),
                "paramsSummary": params_summary,
                "resultSummary": result_summary,
                "durationMs": duration_ms,
                "status": outcome_status,
            }
            if request_trace is not None:
                audit_event["requestTrace"] = request_trace
            audit_error = self.audit.append_tool_call(audit_event)
            response = {
                "status": outcome_status,
                "requestId": request_id,
                "tool": name,
                "agent": agent_name,
                "result": result,
                "resultSummary": result_summary,
                "durationMs": duration_ms,
                "outcome": outcome,
                **({"auditError": audit_error} if audit_error else {}),
            }
            for key in ("readback", "readbackEvidence", "changed", "persistenceState", "reason", "affectedFiles", "consoleErrors", "approvalId"):
                if key in outcome:
                    response[key] = outcome[key]
            if is_mcp_error_status(outcome_status):
                response["error"] = outcome["summary"]
                response.update({key: outcome[key] for key in ("what", "why", "next")})
                if isinstance(result, Mapping):
                    # Project the same lossless rejection facts that the
                    # external MCP boundary exposes, while retaining the
                    # handler's original result verbatim.
                    error_object = build_external_tool_error(
                        error=result.get("error") or result.get("message") or outcome["summary"],
                        failure_layer="agent_tool_result",
                        failure_phase="tool_returned_rejection",
                        operation_kind="write" if tool.write else "read",
                        tool=name,
                        tool_routing_started=outcome.get("toolRoutingStarted", True),
                        raw_result=result,
                        **({} if tool.write else {"mutation_started": False, "committed": False}),
                    )
                    response["errorDetails"] = error_object
                    for key in (
                        "errorCode", "failureLayer", "failurePhase", "causeChain",
                        "toolRoutingStarted", "mutationStarted", "committed",
                    ):
                        if key in error_object:
                            response[key] = error_object[key]
            if request_trace is not None:
                response["requestTrace"] = request_trace
            if prompt_skill_provenance is not None:
                response["promptSkillProvenance"] = prompt_skill_provenance
            strip_deleted_status_fields(response)
            capture_tool_receipt_resources(
                self.resources.publish_mcp_tool_result_resource, name,
                params,
                response,
                source_mode="internal_agent",
            )
            return response
        except Exception as exc:  # noqa: BLE001 - tool errors must be returned to external agents.
            duration_ms = round((time.perf_counter() - started_at) * 1000, 3)
            request_trace = (
                {"gatewayRequestId": request_id, "unityCoreCallAudits": core_call_audits}
                if core_call_audits
                else None
            )
            audit_event = {
                "event": "tool_call",
                "requestId": request_id,
                "tool": name,
                "agent": agent_name,
                "modelReplyOrdinal": None,
                "effect": tool.effective_effect.value,
                "startedAt": invocation_started_at,
                "endedAt": utc_now_iso(),
                "paramsSummary": params_summary,
                "resultSummary": {"status": "error"},
                "durationMs": duration_ms,
                "status": "error",
                "error": str(exc),
            }
            if request_trace is not None:
                audit_event["requestTrace"] = request_trace
            audit_error = self.audit.append_tool_call(audit_event)
            error_object = build_external_tool_error(
                exception=exc,
                failure_layer="agent_tool_handler",
                failure_phase="tool_handler_exception",
                operation_kind="write" if tool.write else "read",
                tool=name,
                **({} if tool.write else {"mutation_started": False, "committed": False}),
            )
            if error_object["toolRoutingStarted"] is None:
                error_object["toolRoutingStarted"] = True
            guidance = execution_target_recovery(
                getattr(exc, "external_error", {}), name, tool_params, write=tool.write,
            )
            if guidance:
                error_object = {**exc.external_error, **guidance}
            response = {
                "status": str(error_object.get("status") or ("unknown" if tool.write else "failed")),
                "requestId": request_id,
                "tool": name,
                "agent": agent_name,
                "error": str(exc),
                "errorDetails": error_object,
                "toolRoutingStarted": error_object["toolRoutingStarted"],
                "mutationStarted": error_object["mutationStarted"],
                "committed": error_object["committed"],
                "resultSummary": {"status": "error"},
                "durationMs": duration_ms,
                **({"auditError": audit_error} if audit_error else {}),
                **guidance,
            }
            response["outcome"] = normalize_agent_tool_result(
                response,
                fallback_summary=tool.description,
                write=tool.write,
            )
            response["status"] = str(response["outcome"].get("status") or response["status"])
            response.update({key: response["outcome"][key] for key in ("what", "why", "next")})
            if request_trace is not None:
                response["requestTrace"] = request_trace
            strip_deleted_status_fields(response)
            return response
