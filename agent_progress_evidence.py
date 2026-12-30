"""Match explicit TODO/Goal acceptance checks against runtime-owned receipts."""

from collections.abc import Mapping
from typing import Any

from agent_tool_result_contract import paged_observation_status
from backend.tasks.goal_acceptance import (
    completion_checks,
    goal_acceptance_checks,
    goal_acceptance_receipt,
    matched_checks,
    selects_receipt,
)
from backend.tasks.evidence_matching import contains as _contains


def investigation_refs(investigation):
    attempt = investigation.get("lastAttempt") or {}
    refs = set(investigation.get("deliveryRefs", ())) | set(attempt.get("deliveryRefs", ()))
    if action := attempt.get("actionRef"):
        refs.add(action)
    for use in investigation.get("useOutcomes", ()):
        if use.get("attribution") != "unresolved":
            refs.update(use[key] for key in ("actionRef", "observationRef") if use.get(key))
    return refs


def step_refs(step):
    return {step.get("actionId"), step.get("receiptId"), step.get("operationResource"),
            (step.get("resultRead") or {}).get("resultRef"), (step.get("modelInformationRead") or {}).get("resultRef")} - {None}


def visual_receipt_id(result: Any, turn_id: str, call_id: str) -> str:
    """A new capture or audit is evidence of this occurrence, even for repeated arguments."""
    if not turn_id or not call_id or not isinstance(result, Mapping):
        return ""
    has_preview = result.get("readbackVerified") and (result.get("captures") or result.get("preview") or result.get("imageUrl"))
    observed = result.get("observationRunId") and result.get("verified") is True and result.get("frames")
    return f"{turn_id}:{call_id}" if has_preview or observed or result.get("captureEvidenceVerified") else ""


def accepted_receipt(
    tool: str, kind: str, receipt_id: str, arguments: Mapping[str, Any], result: Any,
    outcome: Mapping[str, Any], *, status: str,
) -> dict[str, Any] | None:
    if (not receipt_id or status not in {"executed", "applied", "done"}
            or not isinstance(result, Mapping) or tool.startswith("vrcforge_progress_")):
        return None
    if any(facts.get(key) is True for facts in (arguments, result, outcome)
           for key in ("preview", "mock", "mock_execute", "mockExecute")):
        return None
    if any(facts.get("status") in (
               "incomplete", "preview", "planned", "pending",
               "needs_user_action", "awaiting_approval", "running", "failed",
               "unknown", "not_executed", "denied", "rolled_back", "rollback_failed",
           )
           for facts in (result, outcome)):
        return None
    if kind == "write":
        outcome_status = str(outcome.get("status") or result.get("status") or "").strip().casefold()
        if outcome_status not in {"done", "ok"}:
            return None
    elif kind in {"read", "skill"}:
        outcome_status = str(outcome.get("status") or "").strip().casefold()
        if outcome_status == "truncated":
            if not (result := paged_observation_status(arguments, result)):
                return None
        elif outcome_status not in {"", "done", "ok", "partial"}:
            return None
    else:
        return None
    receipt = {"id": receipt_id, "kind": kind, "tool": tool, "arguments": arguments,
               "result": result, "outcome": outcome}
    question = result.get("question")
    if isinstance(question, Mapping) and question.get("kind") == "visual_checkpoint" and question.get("reviewedTodoIds"):
        receipt["reviewedTodoIds"] = question["reviewedTodoIds"]
    return receipt
