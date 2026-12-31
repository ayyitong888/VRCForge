"""Shared pre-dispatch checks for individual and composed supervised writes."""
import json
from collections.abc import Mapping
from contextlib import contextmanager
from pathlib import Path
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


def check_write_input(ports, target, task) -> None:
    """An automatic action belongs to the turn that actually requested it."""
    session_id, client_id = task.get("sessionId"), task.get("clientTurnId")
    if not session_id or not client_id:
        return
    turn_id = task.get("usageParentTurnId") or task.get("turnId") or ""
    if ports.runtime_cancel_requested and ports.runtime_cancel_requested(
        session_id=session_id, turn_id=turn_id, client_turn_id=client_id,
    ):
        code = "user_stop"
        reason = "The user stopped the turn before the write started."
    elif ports.runtime_steer_pending(session_id=session_id, client_turn_id=client_id):
        code = "write_instruction_changed"
        reason = "A newer user input is waiting. Reassess this operation against it."
    else:
        return
    raise AgentGatewayError(reason, cause_code=code, operation_kind="write", tool=target,
                            tool_routing_started=False, mutation_started=False, committed=False, commit_state="not_started")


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


def _prepare_write_arguments(handler: AgentWriteHandler, arguments: dict[str, Any], preview: Any, *, external=False):
    with _write_preparation(handler.name, "request_preparer", "Could not prepare the supervised write request", external=external):
        locks = _explicit_write_preconditions(arguments)
        prepared, preview = handler.request_preparer(dict(arguments), preview)
        if not isinstance(prepared, dict):
            raise AgentGatewayError(
                f"Write request preparation returned invalid arguments for {handler.name}.",
                status_code=500, cause_code="write_request_preparation_failed",
            )
        _verify_prepared_write_preconditions(locks, prepared)
        return prepared, preview


def _explicit_write_preconditions(arguments: Mapping[str, Any]) -> dict[str, str | Path]:
    """Snapshot caller locks before preparers can normalize or mutate envelopes."""
    locks: dict[str, str | Path] = {}
    envelopes = [arguments]
    for key in ("arguments", "params"):
        nested = arguments.get(key)
        if isinstance(nested, Mapping):
            envelopes.append(nested)
    for envelope in envelopes:
        for key, value in envelope.items():
            if not isinstance(key, str) or not key.startswith("expected"):
                continue
            encoded = (
                Path(value) if key == "expectedProjectPath" and isinstance(value, str)
                else json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
            )
            if key in locks and locks[key] != encoded:
                raise AgentGatewayError(f"Conflicting explicit write precondition: {key}.", status_code=409)
            locks[key] = encoded
    return locks


def _verify_prepared_write_preconditions(locks: Mapping[str, str | Path], prepared: Mapping[str, Any]) -> None:
    if not locks:
        return
    # If preparation creates an execution envelope, locks must survive in
    # that actual payload, not merely as ignored outer wrapper metadata.
    canonical = prepared.get("arguments")
    if not isinstance(canonical, Mapping):
        canonical = prepared.get("params")
    if not isinstance(canonical, Mapping):
        canonical = prepared
    actual = _explicit_write_preconditions(canonical)
    for key, value in locks.items():
        if actual.get(key) != value:
            raise AgentGatewayError(
                f"Explicit write precondition {key} no longer matches the authoritative preview; inspect and approve a fresh preview.",
                status_code=409,
                cause_code="write_precondition_mismatch",
                failure_layer="gateway_validation",
                failure_phase="preview_rejected",
                operation_kind="write",
                tool_routing_started=False,
                mutation_started=False,
                committed=False,
                commit_state="not_started",
            )


def _write_policy(handler: AgentWriteHandler, arguments: dict[str, Any], preview: Any, *, external=False):
    reason = ""
    with _write_preparation(handler.name, "manual_approval_resolver", "Could not determine the manual approval policy", external=external):
        if handler.manual_approval_resolver is not None:
            reason = str(handler.manual_approval_resolver(dict(arguments), preview) or "").strip()
    with _write_preparation(handler.name, "risk_level_resolver", "Could not determine write risk", external=external):
        return reason, *resolve_write_risk(handler, arguments)
