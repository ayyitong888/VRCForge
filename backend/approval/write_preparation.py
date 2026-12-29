"""Shared pre-dispatch checks for individual and composed supervised writes."""
from contextlib import contextmanager
from typing import Any

from agent_approval_policy import resolve_write_risk
from backend.approval.import_scope import require_single_package
from backend.tools.contracts import AgentGatewayError, AgentWriteHandler, before_write_facts
from external_tool_result_contract import build_external_tool_error


def _write_rejection(tool: str, message: str, status_code: int = 400) -> AgentGatewayError:
    return AgentGatewayError(
        message, status_code=status_code, tool=tool, operation_kind="write",
        tool_routing_started=False, mutation_started=False, committed=False, commit_state="not_started",
    )


def check_import_scope(tool, plan):
    """Check a built or validated plan, including calls before a resume offset."""
    try:
        require_single_package((row["toolName"].strip(), row["arguments"]) for row in plan["calls"])
    except ValueError as exc:
        raise _write_rejection(tool, str(exc), 409) from exc


@contextmanager
def _write_preparation(tool: str, phase: str, message: str, status_code: int = 500, *, external: bool = False):
    """Scope only to pre-dispatch validation, never to approval or execution."""
    try:
        yield
    except Exception as exc:
        error = exc if isinstance(exc, AgentGatewayError) else AgentGatewayError(
            f"{type(exc).__name__}: {exc} ({message} for {tool}.)",
            status_code=status_code, cause_code="agent_gateway_rejected" if external else "write_request_preparation_failed",
        )
        error.external_error = build_external_tool_error(
            exception=exc, error=str(error), tool=tool, operation_kind="write",
            failure_layer="write_preparation" if external else "write_request_preparation", failure_phase=phase,
            **before_write_facts(exc),
        )
        if error is exc:
            raise
        raise error from exc


def _write_policy(handler: AgentWriteHandler, arguments: dict[str, Any], preview: Any, *, external=False):
    reason = ""
    with _write_preparation(handler.name, "manual_approval_resolver", "Could not determine the manual approval policy", external=external):
        if handler.manual_approval_resolver is not None:
            reason = str(handler.manual_approval_resolver(dict(arguments), preview) or "").strip()
    with _write_preparation(handler.name, "risk_level_resolver", "Could not determine write risk", external=external):
        return reason, *resolve_write_risk(handler, arguments)
