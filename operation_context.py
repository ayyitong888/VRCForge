"""Request-local operation identity carried from Gateway to Unity Core."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import secrets
from typing import Any, Iterator, Mapping

from external_tool_result_contract import (
    receipt_operation_status,
    strip_deleted_status_fields,
)
from execution_target import future_provenance_metadata
from agent_tool_result_contract import normalize_agent_tool_result
from tool_failure_guidance import catalogue_guidance


_CURRENT_OPERATION: ContextVar[dict[str, Any] | None] = ContextVar("vrcforge_operation_context", default=None)


@contextmanager
def bind_operation_context(operation_id: str, execution_target: Mapping[str, Any] | None = None) -> Iterator[None]:
    value: dict[str, Any] = {"operationId": str(operation_id)}
    if isinstance(execution_target, Mapping):
        value["executionTarget"] = dict(execution_target)
    token = _CURRENT_OPERATION.set(value)
    try:
        yield
    finally:
        _CURRENT_OPERATION.reset(token)


def current_operation_context() -> dict[str, Any] | None:
    value = _CURRENT_OPERATION.get()
    return dict(value) if isinstance(value, Mapping) else None


def ensure_operation_result(
    value: Any,
    *,
    write: bool,
    operation_kind: str = "tool",
) -> dict[str, Any]:
    """Complete the Stage 1 result envelope without emitting deleted pass/fail keys."""

    result = dict(value) if isinstance(value, Mapping) else {"value": value}
    canonical_status = receipt_operation_status(result, write=write)
    operation_id = str(result.get("operationId") or "").strip()
    if not operation_id:
        prefix = "mcpwrite" if write else "mcpread"
        operation_id = (
            f"{prefix}_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_"
            f"{secrets.token_hex(4)}"
        )
        result["operationId"] = operation_id

    error_details = result.get("errorDetails")
    unrouted_rejection = (
        result.get("ok") is False
        and isinstance(error_details, Mapping)
        and (error_details.get("status") in {"failed", "not_executed", "denied"} or error_details.get("toolRoutingStarted") is False)
        and error_details.get("toolRoutingStarted") is False
        and error_details.get("mutationStarted") is False
        and error_details.get("committed") is False
        and result.get("toolRoutingStarted", False) is False
        and result.get("mutationStarted", False) is False
        and result.get("mutationApplied", False) is False
        and result.get("committed", False) is False
        and result.get("commitState", "not_started") == "not_started"
    )
    if unrouted_rejection:
        # A Gateway rejection may carry definitive facts only in errorDetails.
        # Promote them only when no outer routing/commit fact contradicts them.
        if canonical_status == "unknown":
            canonical_status = (
                "denied"
                if error_details.get("status") == "denied"
                else ("not_executed" if write else "failed")
            )
        result.setdefault("mutationStarted", False)
        if error_details.get("temporaryCleanupRequired") is False:
            result.setdefault("cleanupState", "not_applicable")
    result["status"] = canonical_status

    mutation_started = result.get("mutationStarted")
    if not isinstance(mutation_started, bool):
        # A failed response can follow a committed write; failure alone is not no-write evidence.
        mutation_started = False if not write or canonical_status in {"awaiting_approval", "not_executed", "denied"} else None
        result["mutationStarted"] = mutation_started
    mutation_applied = result.get("mutationApplied")
    if not isinstance(mutation_applied, bool):
        mutation_applied = False if mutation_started is False else None
        result["mutationApplied"] = mutation_applied
    result.setdefault(
        "persistenceState",
        "not_applicable" if (not write or canonical_status in {"not_executed", "denied"}) else ("not_started" if mutation_started is False else "unknown"),
    )
    result.setdefault("cleanupState", "not_applicable" if not write else "unknown")
    result.setdefault("retryable", False)
    result.setdefault("nextAction", None)
    for key in ("beforeResource", "afterResource", "diffResource", "operationResource"):
        result.setdefault(key, None)
    provenance = future_provenance_metadata()
    result.setdefault("resources", provenance["resources"])
    result.setdefault("promptSkillProvenance", provenance["promptSkillProvenance"])
    result.setdefault("operationKind", str(operation_kind or "tool"))
    strip_deleted_status_fields(result)
    return result


def _public_guidance(receipt: dict, surface: str) -> dict:
    # Cached gateway outcomes already own the status. Adapt their instructions
    # at each transport hop without touching the tool's original result.
    public = catalogue_guidance(receipt, surface)
    for key in ("outcome", "errorDetails", "writeFailure"):
        if isinstance(receipt.get(key), dict):
            view = catalogue_guidance(receipt[key], surface)
            if view is not receipt[key]:
                public = {**public, key: view}
    return public


def public_tool_receipt(value: Any, *, write: bool, tool: str, surface: str = "http") -> dict[str, Any]:
    """Normalize the handler receipt before filling in public transport defaults."""
    existing_outcome = value.get("outcome") if isinstance(value, Mapping) else None
    if (
        isinstance(existing_outcome, Mapping)
        and existing_outcome.get("schema") == "vrcforge.tool_result.v1"
        and "gatewayContext" in value
    ):
        outcome = strip_deleted_status_fields(dict(existing_outcome))
    else:
        outcome = normalize_agent_tool_result(value, tool_name=tool, write=write, surface=surface)
    result = ensure_operation_result(value, write=write)
    # The public envelope can establish an unrouted rejection from errorDetails.
    if outcome["status"] == "unknown" and result["status"] in {"not_executed", "denied", "failed"}:
        outcome["status"] = result["status"]
    else:
        result["status"] = outcome["status"]
    previous = result.get("outcome")
    merged_outcome = {**(previous if isinstance(previous, Mapping) else {}), **outcome}
    strip_deleted_status_fields(merged_outcome)
    result["outcome"] = merged_outcome
    for key in (
        "what", "why", "next", "completionKnown", "jobId", "jobStatus",
        "nextAction", "persistenceState", "reason", "approvalId",
        "affectedFiles", "changed", "consoleErrors", "readbackTarget",
    ):
        if key in outcome:
            result[key] = outcome[key]
    if outcome.get("status") in {"done", "ok", "empty", "truncated"}:
        for key in ("summary", "references", "referencesTruncated", "readbackEvidence", "readback"):
            if key in result["outcome"]:
                result[key] = result["outcome"][key]
    strip_deleted_status_fields(result)
    if isinstance(result.get("errorDetails"), dict):
        strip_deleted_status_fields(result["errorDetails"])
    if isinstance(result.get("writeFailure"), dict):
        strip_deleted_status_fields(result["writeFailure"])
    result = _public_guidance(result, surface)
    if isinstance(result.get("observations"), list):
        result["observations"] = [
            _public_guidance(row, surface) if isinstance(row, dict) and "outcome" in row else row
            for row in result["observations"]
        ]
    if result.get("status") == "rollback_failed":
        ordered: dict[str, Any] = {"status": "rollback_failed"}
        if "affectedFiles" in result:
            ordered["affectedFiles"] = result["affectedFiles"]
        ordered.update(result)
        result = ordered
    return result
