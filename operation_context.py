"""Request-local operation identity carried from Gateway to Unity Core."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import secrets
from typing import Any, Iterator, Mapping

from external_tool_result_contract import receipt_operation_status
from execution_target import future_provenance_metadata
from agent_tool_result_contract import normalize_agent_tool_result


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
    """Complete the Stage 1 result envelope without inventing Stage 2/3 data."""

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

    raw_status = str(result.get("status") or "").strip().casefold().replace("-", "_")
    error_details = result.get("errorDetails")
    if (
        result.get("ok") is False
        and isinstance(error_details, Mapping)
        and error_details.get("status") == "failed"
        and error_details.get("toolRoutingStarted") is False
        and error_details.get("mutationStarted") is False
        and error_details.get("committed") is False
        and error_details.get("commitState") == "not_started"
        and result.get("toolRoutingStarted", False) is False
        and result.get("mutationStarted", False) is False
        and result.get("mutationApplied", False) is False
        and result.get("committed", False) is False
        and result.get("commitState", "not_started") == "not_started"
    ):
        # A Gateway rejection may carry definitive facts only in errorDetails.
        # Promote them only when no outer routing/commit fact contradicts them.
        if canonical_status == "unknown":
            canonical_status = "failed"
        result.setdefault("mutationStarted", False)
        result.setdefault("commitState", "not_started")
        if error_details.get("temporaryCleanupRequired") is False:
            result.setdefault("cleanupState", "not_applicable")
    result["operationStatus"] = canonical_status
    if not raw_status:
        result["status"] = canonical_status

    mutation_started = result.get("mutationStarted")
    if not isinstance(mutation_started, bool):
        # A failed response can follow a committed write; failure alone is not no-write evidence.
        mutation_started = False if not write or canonical_status in {"preview", "user_confirmation_required"} else None
        result["mutationStarted"] = mutation_started
    mutation_applied = result.get("mutationApplied")
    if not isinstance(mutation_applied, bool):
        mutation_applied = False if mutation_started is False else None
        result["mutationApplied"] = mutation_applied
    result.setdefault(
        "commitState",
        "not_started" if mutation_started is False else "unknown",
    )
    result.setdefault(
        "persistenceState",
        "not_applicable" if not write else ("not_started" if mutation_started is False else "unknown"),
    )
    result.setdefault(
        "readbackState",
        "complete" if not write and canonical_status == "success" else "unknown",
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
    return result


def public_tool_receipt(value: Any, *, write: bool, tool: str, surface: str = "http") -> dict[str, Any]:
    """Normalize the handler receipt before filling in public transport defaults."""
    outcome = normalize_agent_tool_result(value, fallback_summary=tool, write=write, surface=surface)
    result = ensure_operation_result(value, write=write)
    # The public envelope can establish an unrouted rejection from errorDetails.
    if outcome["operationStatus"] == "unknown" and result["operationStatus"] == "failed":
        outcome["operationStatus"] = "failed"
    previous = result.get("outcome")
    result["outcome"] = {**(previous if isinstance(previous, Mapping) else {}), **outcome}
    for key in ("what", "why", "next", "operationStatus", "completionKnown", "jobId", "jobStatus", "nextAction",
                "commitState", "persistenceState", "readbackState"):
        if key in outcome:
            result[key] = outcome[key]
    if outcome.get("status") == "ok":
        for key in ("summary", "references", "referencesTruncated", "readbackEvidence"):
            if key in result["outcome"]:
                result[key] = result["outcome"][key]
    return result
