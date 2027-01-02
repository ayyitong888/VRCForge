"""Small task-loop contract for evidence-bound agent completion.

The planner may choose the next action and may propose that a task is done.
This owner records the actual actions and decides whether that terminal claim
is supported.  It deliberately owns no tools, Provider, process, approval,
filesystem, network, or persistence capability.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import copy
import hashlib
import json
import re
from typing import Any

from agent_question_service import project_user_action_summary
from agent_tool_result_contract import (
    TERMINAL_JOB_STATUSES,
    completion_gate_plan,
    interrupted_import_poll,
    job_receipt,
    normalize_agent_tool_result,
    observed_import_job_status,
    pending_execution_receipt,
    runtime_observation_receipt,
    verified_observation_completion,
)
from agent_tool_result_reader import PAGE_SCHEMA as RETAINED_RESULT_PAGE_SCHEMA
from agent_tool_result_reader import TOOL_NAME as RESULT_READER_TOOL
from agent_tool_result_reader import RetainedResultPosition, retained_result_position
from agent_budget_policy import AgentBudgetPolicy, freeze_agent_budget_policy
from external_tool_result_contract import (
    INCOMPLETE_OPERATION_STATES,
    OPERATION_PROGRESS_FIELDS,
    PAGE_PROGRESS_FIELDS,
    read_page_views,
)
from agent_action_targets import action_target
from core_upgrade_readiness import core_action_binding, ready_process_binding
from os.path import normcase, normpath
from background_goal_runtime import classify_runtime_step_failure
from agent_runtime_turn_identity import MAX_RUNTIME_CLIENT_TURN_ID_LENGTH, continuation_client_turn_id
from backend.sessions.queue import cross_session_wake_chain
from backend.agent.write_receipts import mapping_views as _mapping_views, observe_write, restored_failure
from backend.agent import child_results, completion_feedback, import_receipts, menu_receipts, scene_save_receipts, unconfirmed, visual_audit_review
from backend.agent.child_results import SUB_AGENT_TASK_TOOLS
from backend.agent.shell_receipts import (
    finished_shell_failure, observe_process, pending_shell_approvals, record_process_exit, shell_not_executed,
)
from backend.skills.scope import bounded_skill_policy as _bounded_skill_policy, tool_block_reason
from checkpoint_unity_evidence import restore_failure_replan
from checkpoint_user_policy import (
    checkpoint_skip_authority_for_context,
    checkpoint_skip_authority_from_policy,
)
from request_usage_reconciliation import PROVIDER_TOKEN_FIELDS, usage_snapshot_sha256


TASK_LOOP_SCHEMA = "vrcforge.agent_task_loop.v2"
CONVERSATION_HANDOFF_TOOLS = frozenset({
    "vrcforge_create_conversation", "vrcforge_send_message", "vrcforge_followup_task",
})
TASK_APPROVAL_CONTEXT_SCHEMA = "vrcforge.agent_task_approval.v1"
WRITE_TRANSACTION_SCHEMA = "vrcforge.approved_write_transaction.v1"
_RUNNING_STATUSES = frozenset(
    {"accepted", "in_progress", "queued", "running", "started", "starting"}
)
_TERMINAL_BYPASS_STEPS = frozenset(
    {
        "await_user_instruction",
        "cancelled",
        "context_compaction_required",
        "loop_suppressed",
        "needs_user_action",
        "output_length_limit",
        "paused",
        "plan_mode_blocked",
        "planner_failed",
        "tool_failed",
        "waiting_for_tool",
    }
)
_VERIFICATION_PROFILES: dict[str, tuple[tuple[str, Any], ...]] = {
    # The tool-result contract itself is the registered baseline verifier for
    # read actions and host Shell commands that have no stronger postcondition.
    "canonical_tool_result": (),
    "core_upgrade_ready": (),
    **scene_save_receipts.PROFILES,
    "unity_asset_write_console": (),
    "multi_angle_visual": (
        ("visualVerified", True),
        ("coverageComplete", True),
        ("captureEvidenceVerified", True),
    ),
    "shell_exit_zero": (("exitCode", 0),),
}
_TOOL_DEFAULT_VERIFICATION_PROFILE = {
    "vrcforge_set_gameobject_layer": "persisted_scene_write_console",
    "vrcforge_create_gameobject": "persisted_scene_write_console",
    "vrcforge_capture_multi_screenshot": "canonical_tool_result",
    "vrcforge_vision_audit_multi": "multi_angle_visual",
    "shell": "shell_exit_zero",
}


def _status(value: Any) -> str:
    return str(value or "").strip().casefold().replace("-", "_")


def _bounded_text(value: Any, limit: int | None) -> str:
    return str(value or "").strip()[:limit]


def _bounded_snapshot_digest(value: Any) -> str:
    text = _bounded_text(value, 64).lower()
    if len(text) != 64 or any(character not in "0123456789abcdef" for character in text):
        return ""
    return text


def _approval_history(value: Any) -> list[dict[str, str]]:
    """Preserve the accepted textual conversation for approval resumption.

    Approval state is a durable continuation boundary.  Its history must not
    silently become a preview. Keep only the established role/text shape, retaining
    every accepted entry and its complete text; model context admission still
    applies when the resumed turn is sent to a provider.
    """
    if not isinstance(value, list):
        return []
    preserved: list[dict[str, str]] = []
    for item in value:
        if not isinstance(item, Mapping):
            continue
        role = str(item.get("role") or "").strip()
        text = str(item.get("text") or item.get("content") or "").strip()
        if role and text:
            preserved.append({"role": role, "text": text})
    return preserved


def _bounded_provider_usage(value: Any) -> dict[str, Any]:
    """Keep only authenticated, non-negative provider token measurements."""
    if not isinstance(value, Mapping):
        return {}
    result: dict[str, Any] = {}
    if value.get("exact") is True:
        result["exact"] = True
    for key in PROVIDER_TOKEN_FIELDS:
        item = value.get(key)
        if isinstance(item, int) and not isinstance(item, bool) and item >= 0:
            result[key] = item
    if not any(key in result for key in ("inputTokens", "outputTokens", "totalTokens")):
        return {}
    if result.get("exact") is not True:
        result["exact"] = False
    if "cacheUsageComplete" in value or "cacheUsageRequestCount" in value:
        count = value.get("cacheUsageRequestCount")
        result["cacheUsageRequestCount"] = count if isinstance(count, int) and not isinstance(count, bool) and count >= 0 else 0
        result["cacheUsageComplete"] = (
            value.get("cacheUsageComplete") is True
            and result["cacheUsageRequestCount"] > 0
            and result.get("exact") is True
            and "inputTokens" in result and "cacheReadTokens" in result
        )
    if "cacheWriteUsageComplete" in value or "cacheWriteUsageRequestCount" in value:
        count = value.get("cacheWriteUsageRequestCount")
        result["cacheWriteUsageRequestCount"] = count if type(count) is int and count >= 0 else 0
        result["cacheWriteUsageComplete"] = (
            value.get("cacheWriteUsageComplete") is True
            and result["cacheWriteUsageRequestCount"] > 0
            and result.get("exact") is True
            and "inputTokens" in result and "cacheWriteTokens" in result
        )
    return result


def merge_provider_usage(
    prior: Mapping[str, Any] | None,
    current: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Merge two adjacent authenticated responses without re-adding either."""
    previous = _bounded_provider_usage(prior)
    latest = _bounded_provider_usage(current)
    if not previous:
        return latest
    if not latest:
        return {
            **{key: previous[key] for key in PROVIDER_TOKEN_FIELDS if key in previous},
            "exact": False,
            "unavailableReason": "provider_usage_missing",
            **({"cacheUsageComplete": False, "cacheUsageRequestCount": previous.get("cacheUsageRequestCount", 0)}
               if "cacheUsageComplete" in previous else {}),
            **({"cacheWriteUsageComplete": False, "cacheWriteUsageRequestCount": previous.get("cacheWriteUsageRequestCount", 0)}
               if "cacheWriteUsageComplete" in previous else {}),
        }
    primary_keys = ("inputTokens", "outputTokens", "totalTokens")
    complete = all(key in previous and key in latest for key in primary_keys)
    merged: dict[str, Any] = {
        "exact": (
            complete
            and previous.get("exact") is True
            and latest.get("exact") is True
        ),
    }
    for key in PROVIDER_TOKEN_FIELDS:
        if key in previous and key in latest:
            merged[key] = previous[key] + latest[key]
        elif key in previous and key != "cacheReadTokens":
            merged[key] = previous[key]
        elif key in latest and key != "cacheReadTokens":
            merged[key] = latest[key]
    if not merged["exact"]:
        merged["unavailableReason"] = "provider_usage_incomplete"
    if "cacheUsageComplete" in previous or "cacheUsageComplete" in latest:
        merged["cacheUsageRequestCount"] = previous.get("cacheUsageRequestCount", 0) + latest.get("cacheUsageRequestCount", 0)
        merged["cacheUsageComplete"] = previous.get("cacheUsageComplete") is True and latest.get("cacheUsageComplete") is True
    if "cacheWriteUsageComplete" in previous or "cacheWriteUsageComplete" in latest:
        merged["cacheWriteUsageRequestCount"] = previous.get("cacheWriteUsageRequestCount", 0) + latest.get("cacheWriteUsageRequestCount", 0)
        merged["cacheWriteUsageComplete"] = previous.get("cacheWriteUsageComplete") is True and latest.get("cacheWriteUsageComplete") is True
    return merged


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def canonical_action_id(kind: str, tool: str, arguments: Any) -> str:
    payload = [_bounded_text(kind, 32), _bounded_text(tool, 160), _action_identity_arguments(arguments)]
    digest = hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()
    return f"action_{digest[:24]}"


def native_call_action_id(turn_id: str, call_id: str) -> str:
    digest = hashlib.sha256(_canonical_json([turn_id, call_id]).encode("utf-8")).hexdigest()
    return f"action_{digest[:24]}"


def repair_legacy_subagent_batch_identities(members: list[dict[str, Any]]) -> None:
    """Recover each child from a durable batch whose old semantic IDs collided."""
    by_action_id: dict[str, list[dict[str, Any]]] = {}
    for member in members:
        context = member["context"]
        if context.get("_nativeCallId") and context.get("requestedActionId"):
            by_action_id.setdefault(context["requestedActionId"], []).append(member)
    latest_context = members[-1]["context"]
    for action_id, duplicates in by_action_id.items():
        if len(duplicates) < 2:
            continue
        prior_requirements = latest_context.get("priorRequirements", [])
        templates = [item for item in prior_requirements if item.get("actionId") == action_id]
        latest_context["priorRequirements"] = [
            item for item in prior_requirements if item.get("actionId") != action_id
        ]
        latest_context["priorActions"] = [
            item for item in latest_context.get("priorActions", []) if item.get("actionId") != action_id
        ]
        for member in duplicates:
            context = member["context"]
            turn_id = context.get("usageParentTurnId") or context["turnId"]
            occurrence_id = native_call_action_id(turn_id, context["_nativeCallId"])
            context.update(requestedActionId=occurrence_id, actionId=occurrence_id)
            member["completion"]["actionId"] = occurrence_id
            for requirement in templates:
                restored = _bounded_requirement({**requirement, "requirementId": "", "actionId": occurrence_id})
                if restored is not None:
                    latest_context["priorRequirements"].append(restored)


def _action_identity_arguments(value: Any, _active: set[int] | None = None) -> Any:
    """Copy public action arguments without runtime task-seed backreferences."""
    if _active is None:
        _active = set()
    if isinstance(value, Mapping):
        identity = id(value)
        if identity in _active:
            raise ValueError("Action arguments contain a circular reference.")
        _active.add(identity)
        try:
            return {
                str(key): _action_identity_arguments(item, _active)
                for key, item in value.items()
                if str(key) != "_taskSeed"
            }
        finally:
            _active.remove(identity)
    if isinstance(value, (list, tuple)):
        identity = id(value)
        if identity in _active:
            raise ValueError("Action arguments contain a circular reference.")
        _active.add(identity)
        try:
            return [_action_identity_arguments(item, _active) for item in value]
        finally:
            _active.remove(identity)
    return value


def canonical_task_id(session_id: str, client_turn_id: str, objective: str) -> str:
    payload = [
        _bounded_text(session_id, 180),
        _bounded_text(client_turn_id, MAX_RUNTIME_CLIENT_TURN_ID_LENGTH),
        _bounded_text(objective, 600),
    ]
    digest = hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()
    return f"task_{digest[:24]}"


def pending_question_plan(
    plan: Mapping[str, Any], prompt: str, question_id: str = "", *, user_action_summary: object = None,
) -> dict[str, Any]:
    text = prompt or "The tool action needs user input before it can continue."
    question = {"questionId": question_id} if question_id else {}
    handoff = project_user_action_summary(user_action_summary)
    return {
        **plan, "continueLoop": False, "nextStep": "needs_user_action",
        "businessStatus": {
            "code": "question_pending", "message": text, **question,
            **({"userActionSummary": handoff} if handoff else {}),
        },
        "completionGate": {
            "status": "needs_user_action", "reason": "question_pending", **question,
        },
    }


def _running_state(value: Any) -> str:
    for view in _mapping_views(value):
        state = _status(view.get("status"))
        if state in _RUNNING_STATUSES:
            return state
        session = view.get("session")
        if isinstance(session, Mapping):
            state = _status(session.get("status"))
            if state in _RUNNING_STATUSES:
                return state
    return ""


_FIELD_MISSING = object()


def _field_value(value: Any, field_name: str) -> Any:
    for view in _mapping_views(value):
        if field_name in view:
            return view.get(field_name)
    return _FIELD_MISSING


def _bounded_contract_fact(value: Any, *, depth: int = 0) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _bounded_text(value, 600)
    if depth >= 3:
        return "[bounded]"
    if isinstance(value, Mapping):
        return {
            _bounded_text(key, 120): _bounded_contract_fact(item, depth=depth + 1)
            for key, item in list(value.items())[:24]
        }
    if isinstance(value, (list, tuple)):
        return [
            _bounded_contract_fact(item, depth=depth + 1)
            for item in list(value)[:24]
        ]
    return _bounded_text(value, 600)


def _bounded_outcome(value: Mapping[str, Any]) -> dict[str, Any]:
    verification = value.get("verification")
    error = value.get("error")
    evidence = value.get("evidence")
    bounded_error: dict[str, Any] | None = None
    if isinstance(error, Mapping):
        bounded_error = {
            "type": _bounded_text(error.get("type"), 80),
            "code": _bounded_text(error.get("code"), 120),
            "likelyCauses": [
                _bounded_text(item, 240)
                for item in (
                    list(error.get("likelyCauses") or [])[:6]
                    if isinstance(error.get("likelyCauses"), (list, tuple))
                    else []
                )
                if _bounded_text(item, 240)
            ],
            "nextActions": [
                _bounded_text(item, 240)
                for item in (
                    list(error.get("nextActions") or [])[:6]
                    if isinstance(error.get("nextActions"), (list, tuple))
                    else []
                )
                if _bounded_text(item, 240)
            ],
            "retryable": error.get("retryable") is True,
        }
        for key, limit in (
            ("provider", 80),
            ("providerLabel", 120),
            ("model", 180),
            ("source", 40),
            ("disposition", 80),
        ):
            text = _bounded_text(error.get(key), limit)
            if text:
                bounded_error[key] = text
        if isinstance(error.get("retainImages"), bool):
            bounded_error["retainImages"] = error["retainImages"]
    result: dict[str, Any] = {}
    if value.get("status") == "rollback_failed":
        result["status"] = "rollback_failed"
        if isinstance(value.get("affectedFiles"), (list, tuple)):
            result["affectedFiles"] = _bounded_contract_fact(value["affectedFiles"])
    result.update({
        "status": _bounded_text(value.get("status"), 40),
        "summary": _bounded_text(value.get("summary"), 1000 if value.get("questionId") else 600),
        "error": bounded_error,
        "evidence": [
            {
                key: _bounded_text(item.get(key), 160)
                for key in ("ref", "kind", "sha256")
                if _bounded_text(item.get(key), 160)
            }
            for item in (list(evidence)[:12] if isinstance(evidence, (list, tuple)) else [])
            if isinstance(item, Mapping) and _bounded_text(item.get("ref"), 160)
        ],
        "verification": (
            {
                "state": _bounded_text(verification.get("state"), 40),
                "checks": [
                    {
                        "kind": _bounded_text(item.get("kind"), 80),
                        "state": _bounded_text(item.get("state"), 80),
                        **{key: item[key] for key in ("newErrorCount", "newWarningCount") if type(item.get(key)) is int},
                    }
                    for item in verification.get("checks", [])[:12]
                    if isinstance(item, Mapping)
                ],
            }
            if isinstance(verification, Mapping)
            else {"state": "not_required", "checks": []}
        ),
    })
    for key in (
        *OPERATION_PROGRESS_FIELDS, *visual_audit_review.FIELDS,
        "what", "why", "next",
        "coreActionBinding",
        "importProgress",
        "invocationWindow", "invokedMenuItemPath",
        "coreReadyBinding",
        "questionId",
        "reason",
        "approvalId",
        "changed",
        "readback",
        "readbackEvidence",
        "references",
        "referencesTruncated",
        "affectedFiles",
        "consoleErrors", "consoleVerification", "editedScene",
        "ready",
        "blockingReasons",
        "errorCode",
        "failureLayer",
        "failurePhase",
        "failureCause",
        "rootCause",
        "observed",
        "expected",
        "delta",
        "causeChain",
        "nextAction",
        "recovery",
        "toolRoutingStarted",
        "mutationStarted",
        "mutationMayHaveStarted",
        "exitCode",
        "temporaryCleanupRequired",
        "operationState", "restored", "cleanupVerified", "cleanupRequired", "commitStateKnown",
        "triggered",
        "dispatchState",
        "resultVerification",
        "committed",
        "checkpointRecoveryRequired",
        "requestMayHaveCommitted",
        "safeToRetry",
    ):
        if key in value:
            executable_route = key in {"next", "nextRequest"} or (
                key == "nextAction" and isinstance(value[key], Mapping)
                and isinstance(value[key].get("arguments"), Mapping)
            )
            result[key] = copy.deepcopy(value[key]) if executable_route else _bounded_contract_fact(value[key])
    diagnostics = value.get("diagnostics")
    source_error = (
        diagnostics.get("sourceError")
        if isinstance(diagnostics, Mapping)
        and isinstance(diagnostics.get("sourceError"), Mapping)
        else None
    )
    if isinstance(source_error, Mapping):
        bounded_source: dict[str, Any] = {}
        for key in (
            "schema",
            "tool",
            "operationKind",
            "errorCode",
            "error",
            "failureLayer",
            "failurePhase",
            "toolRoutingStarted",
            "mutationStarted",
            "committed",
            "retryable",
            "checkpointRecoveryRequired",
            "temporaryCleanupRequired",
            "checkpointId",
            "recoveryId",
        ):
            item = source_error.get(key)
            if isinstance(item, str):
                bounded_source[key] = _bounded_text(item, 600)
            elif item is None or isinstance(item, (bool, int, float)):
                bounded_source[key] = item
        result["diagnostics"] = {
            "schema": "vrcforge.internal_tool_diagnostics.v1",
            "sourceError": bounded_source,
        }
        if isinstance(diagnostics.get("editorWait"), dict):
            # The editor wait producer bounds controls and reports any omissions.
            result["diagnostics"]["editorWait"] = copy.deepcopy(diagnostics["editorWait"])
    cause = value.get("cause")
    if isinstance(cause, Mapping):
        bounded_cause = {
            key: (_bounded_text(item, 600) if isinstance(item, str) else item)
            for key, item in cause.items()
            if key in {
                "layer", "phase", "category", "code", "message",
                "mutationStarted", "committed",
            }
            and (isinstance(item, (str, bool, int, float)) or item is None)
        }
        if bounded_cause:
            result["cause"] = bounded_cause
    return result


def _failure_summary(value: Any, *, depth: int = 0) -> str:
    """Find the additive plain-language failure summary in a bounded result envelope."""
    if depth > 5 or not isinstance(value, Mapping):
        return ""
    summary = _bounded_text(value.get("failureSummary"), 600)
    if summary:
        return summary
    for key in ("result", "execution", "writeFailure", "recovery", "diagnostics"):
        found = _failure_summary(value.get(key), depth=depth + 1)
        if found:
            return found
    return ""


def _failure_envelope(value: Any, *, depth: int = 0) -> dict[str, Any]:
    """Collect only bounded machine-failure fields from nested result envelopes."""
    if depth > 5 or not isinstance(value, Mapping):
        return {}
    fields: dict[str, Any] = {}
    for key in (
        "status", "error", "code", "failureLayer", "mutationStarted", "saved", "safeToRetry", "committed",
        "checkpointRecoveryRequired", "temporaryCleanupRequired",
        "failureSummary", "currentStateDigest", "turnControl", "diagnostics",
    ):
        if key in value:
            fields[key] = value[key]
    for key in ("result", "execution", "writeFailure", "recovery", "diagnostics"):
        nested = _failure_envelope(value.get(key), depth=depth + 1)
        for nested_key, nested_value in nested.items():
            fields.setdefault(nested_key, nested_value)
    return fields


def reportable_pre_mutation_write_failure(*values: Any) -> bool:
    """Admit a failed write to the planner when the receipt proves no mutation."""
    candidates: list[Mapping[str, Any]] = []

    def collect(value: Any, depth: int = 0) -> None:
        if depth > 5 or not isinstance(value, Mapping):
            return
        candidates.append(value)
        for key in ("result", "outcome", "writeFailure", "error", "diagnostics", "sourceError"):
            collect(value.get(key), depth + 1)

    for value in values:
        collect(value)
    if not candidates:
        return False
    if any(candidate.get("mutationStarted") is True or candidate.get("saved") is True
           or candidate.get("committed") is True or candidate.get("mutationApplied") is True
           or candidate.get("checkpointRecoveryRequired") is True
           or candidate.get("temporaryCleanupRequired") is True
           or candidate.get("requestMayHaveCommitted") is True
           or _status(candidate.get("status")) in {"partial", "unknown", "rollback_failed", "rolled_back", "done", "pending"}
           or (candidate.get("commitState") is not None
               and str(candidate.get("commitState") or "").strip().casefold() != "not_started")
           for candidate in candidates):
        return False
    mutation_facts = {candidate.get("mutationStarted") for candidate in candidates if isinstance(candidate.get("mutationStarted"), bool)}
    committed_facts = {candidate.get("committed") for candidate in candidates if isinstance(candidate.get("committed"), bool)}
    commit_states = {str(candidate.get("commitState") or "").strip().casefold() for candidate in candidates if candidate.get("commitState") is not None}
    no_write_status = any(
        _status(candidate.get("status")) in {"not_executed", "denied"}
        for candidate in candidates
    )
    if mutation_facts != {False}:
        return False
    if not no_write_status and (committed_facts != {False} or commit_states != {"not_started"}):
        return False
    for candidate in candidates:
        phase = str(candidate.get("failurePhase") or "").strip().casefold()
        code = str(candidate.get("errorCode") or candidate.get("code") or "").strip().casefold()
        if "restore" in phase or "rollback" in phase or "restore" in code or "rollback" in code:
            return False
    return any(
        candidate.get("mutationStarted") is False
        and (
            _status(candidate.get("status")) in {"not_executed", "denied"}
            or (
                candidate.get("committed") is False
                and str(candidate.get("commitState") or "").strip().casefold() == "not_started"
            )
        )
        and (candidate.get("checkpointRecoveryRequired") is False or candidate.get("safeToRetry") is True)
        and candidate.get("saved") is not True
        for candidate in candidates
    )


def rejected_write_proposal(outcome: Mapping[str, Any]) -> bool:
    """No execution to reconcile. A declared acceptance condition still applies."""
    return outcome.get("status") == "not_executed" and reportable_pre_mutation_write_failure(outcome)


def settled_action_keys(plan: Any) -> frozenset[tuple[str, str]]:
    """Bind settled attempts to this delivered report, independently of goal success."""
    if not isinstance(plan, dict) or plan.get("nextStep") != "done":
        return frozenset()
    task = plan.get("task")
    if (not isinstance(task, dict) or task.get("status") not in {"completed", "reported", "unconfirmed", "incomplete"}
            or not isinstance(task.get("actions"), list)):
        return frozenset()
    verified = frozenset(
        ("verified_write", action["actionId"]) for action in task["actions"]
        if isinstance(action, dict) and action.get("kind") == "write" and action.get("actionId")
        and action.get("status") == "superseded" and action.get("supersededBy")
        and (action.get("outcome") or {}).get("status") in {"unknown", "pending"}
    )
    return verified | frozenset(
        (action["kind"], action["actionId"])
        for action in task["actions"]
        if isinstance(action, dict) and isinstance(action.get("actionId"), str) and action["actionId"]
        and action.get("kind") in ("skill", "write", "shell")
        and action.get("status") in ("completed", "superseded", "failed")
        and (action.get("status") == "completed" or not action.get("writeTransaction"))
    )


def settled_failure(kind, receipt, settled):
    if kind not in ("skill", "write", "shell") or not isinstance(receipt, dict):
        return False
    key = receipt.get("taskActionId") if kind == "write" else None
    action_id = str(key or receipt.get("actionId") or "")
    if (kind == "write" and ("verified_write", action_id) in settled
            and (receipt.get("outcome") or {}).get("status") in {"unknown", "pending"}):
        return True
    if (kind, action_id) not in settled:
        return False
    outcome = receipt.get("outcome") if isinstance(receipt.get("outcome"), dict) else {}
    if kind == "shell":
        return shell_not_executed(outcome) or finished_shell_failure(outcome)
    if classify_runtime_step_failure(receipt) in {"permission_denied", "cancelled"}:
        return False
    if kind == "write":
        return ((outcome.get("status") == "not_executed" and reportable_pre_mutation_write_failure(receipt))
                or (receipt.get("status") == "failed" and AgentTaskLoop._finished_without_commit(receipt)))
    return (outcome.get("status") or receipt.get("status")) in ("failed", "not_executed")


def _bounded_action(value: Mapping[str, Any]) -> dict[str, Any] | None:
    action_id = _bounded_text(value.get("actionId"), 80)
    tool = _bounded_text(value.get("tool"), 160)
    if not action_id or not tool:
        return None
    status = _status(value.get("status"))
    if status not in {
        "completed",
        "failed",
        "needs_user_action",
        "paused",
        "pending",
        "running",
        "superseded",
    } | INCOMPLETE_OPERATION_STATES:
        return None
    outcome = value.get("outcome")
    result = {
        "actionId": action_id,
        "kind": _bounded_text(value.get("kind"), 32),
        "tool": tool,
        "status": status,
        "attempts": max(1, min(int(value.get("attempts") or 1), 3)),
        "outcome": _bounded_outcome(outcome if isinstance(outcome, Mapping) else {}),
    }
    if isinstance(value.get("target"), Mapping) and value["target"]:
        result["target"] = copy.deepcopy(dict(value["target"]))
    if value.get("killSessionId"):
        result["killSessionId"] = value["killSessionId"]
    if value.get("operationId"):
        result["operationId"] = value["operationId"]
    if isinstance(value.get("parameterGoal"), Mapping):
        result["parameterGoal"] = dict(value["parameterGoal"])
    if isinstance(value.get("pendingSceneSave"), Mapping):
        result["pendingSceneSave"] = copy.deepcopy(value["pendingSceneSave"])
    superseded_by = _bounded_text(value.get("supersededBy"), 80)
    if status == "superseded" and superseded_by:
        result["supersededBy"] = superseded_by
    if value.get("completionReadActionId"):
        result["completionReadActionId"] = _bounded_text(value["completionReadActionId"], 80)
    if isinstance(value.get("childReceipt"), Mapping):
        result["childReceipt"] = _bounded_contract_fact(value["childReceipt"])
    if value.get("continuedBy"):
        result["continuedBy"] = _bounded_text(value["continuedBy"], 80)
    if value.get("preProvider") is True:
        result["preProvider"] = True
    for key in ("_readSemanticId", "_readReceiptId"):
        if identifier := _bounded_text(value.get(key), 180):
            result[key] = identifier
    if isinstance(value.get("_conversationFollowup"), Mapping):
        result["_conversationFollowup"] = dict(value["_conversationFollowup"])
    if isinstance(value.get("_runtimeObservation"), Mapping):
        result["_runtimeObservation"] = dict(value["_runtimeObservation"])
    if value.get("runtimeStatus") == "polling":
        result["runtimeStatus"] = "polling"
    transaction = _bounded_write_transaction(value.get("writeTransaction"))
    if transaction is not None:
        result["writeTransaction"] = transaction
    return result


def _bounded_write_transaction(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    transaction = {
        "schema": _bounded_text(value.get("schema"), 80),
        "status": _status(value.get("status")),
        "approvalId": _bounded_text(value.get("approvalId"), 180),
        "checkpointId": _bounded_text(value.get("checkpointId"), 180),
        "checkpointVerified": value.get("checkpointVerified") is True,
        "taskId": _bounded_text(value.get("taskId"), 80),
        "sessionId": _bounded_text(value.get("sessionId"), 180),
        "actionId": _bounded_text(value.get("actionId"), 80),
        "kind": _bounded_text(value.get("kind"), 32),
        "tool": _bounded_text(value.get("tool"), 160),
    }
    if (
        transaction["schema"] != WRITE_TRANSACTION_SCHEMA
        or transaction["status"] != "applied"
        or not transaction["approvalId"]
        or not transaction["checkpointId"]
        or transaction["checkpointVerified"] is not True
        or not transaction["taskId"]
        or not transaction["sessionId"]
        or not transaction["actionId"]
        or transaction["kind"] != "write"
        or not transaction["tool"]
    ):
        return None
    return transaction


def _write_transaction_from_execution(
    execution: Any,
    *,
    task_id: str,
    session_id: str,
    action_id: str,
    kind: str,
    tool: str,
) -> dict[str, Any] | None:
    if not isinstance(execution, Mapping) or _bounded_text(kind, 32) != "write":
        return None
    approval = execution.get("approval")
    if not isinstance(approval, Mapping):
        return None
    checkpoint = execution.get("checkpoint")
    if not isinstance(checkpoint, Mapping):
        checkpoint = approval.get("checkpoint")
    if not isinstance(checkpoint, Mapping):
        return None
    context = approval.get("taskContext")
    if not isinstance(context, Mapping):
        context = {}
    return _bounded_write_transaction(
        {
            "schema": WRITE_TRANSACTION_SCHEMA,
            "status": approval.get("status") or execution.get("status"),
            "approvalId": approval.get("id"),
            "checkpointId": checkpoint.get("id"),
            "checkpointVerified": checkpoint.get("ok") is True,
            "taskId": context.get("taskId") or task_id,
            "sessionId": context.get("sessionId") or session_id,
            "actionId": context.get("requestedActionId") or context.get("actionId") or action_id,
            "kind": context.get("kind") or kind,
            "tool": context.get("tool") or approval.get("targetTool") or tool,
        }
    )


def _bounded_requirement(value: Mapping[str, Any]) -> dict[str, Any] | None:
    kind = _bounded_text(value.get("kind"), 32)
    tool = _bounded_text(value.get("tool"), 160)
    if not kind or not tool:
        return None
    action_id = _bounded_text(value.get("actionId"), 80)
    profile = _bounded_text(value.get("verificationProfile"), 80)
    requirement_id = _bounded_text(value.get("requirementId"), 80)
    if not requirement_id:
        digest = hashlib.sha256(
            _canonical_json([kind, tool, action_id, profile, value.get("target") or {}]).encode("utf-8")
        ).hexdigest()
        requirement_id = f"requirement_{digest[:24]}"
    return {
        "requirementId": requirement_id,
        "kind": kind,
        "tool": tool,
        "actionId": action_id,
        "verificationProfile": profile,
        **({"target": copy.deepcopy(dict(value["target"]))}
           if isinstance(value.get("target"), Mapping) and value["target"] else {}),
    }


def _bounded_skill_source(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    source = {key: text for key in ("name", "file", "version")
              if isinstance(text := value.get(key), str) and 0 < len(text) <= 512}
    for key in ("read", "receipt"):
        route = value.get(key)
        if not isinstance(route, Mapping) or not isinstance(tool := route.get("tool"), str) or not 0 < len(tool) <= 160:
            continue
        args = route.get("arguments")
        if (isinstance(args, Mapping) and 0 < len(args) <= 6
                and all(isinstance(field, str) and len(field) <= 80
                        and (isinstance(arg, str) and 0 < len(arg) <= 512 or type(arg) is int)
                        for field, arg in args.items())):
            source[key] = {"tool": tool, "arguments": dict(args)}
    return source


def _bounded_skill_context(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    if value.get("status") == "inactive":
        return {"status": "inactive"}
    name = _bounded_text(value.get("name"), 160)
    if not name:
        return {}
    scope = _bounded_text(value.get("scope"), 512)
    return {
        "status": "active", "name": name,
        **({"scope": scope} if scope else {}),
        "source": _bounded_skill_source(value.get("source")),
    }


def apply_declared_verification(
    tool: str,
    raw_result: Any,
    outcome: Mapping[str, Any],
    *,
    verification_profile: str = "",
    write_project: str = "",
) -> dict[str, Any]:
    """Apply a Runtime-owned postcondition profile, if one was declared."""

    bounded = _bounded_outcome(outcome)
    if tool == menu_receipts.TOOL:
        menu_receipts.bind_invocation(bounded, pending_execution_receipt(raw_result))
    if tool == "vrcforge_import_outfit_package" and bounded.get("status") in {"failed", "partial", "unknown", "not_executed"}:
        if poll := interrupted_import_poll(raw_result, write_project):
            bounded.update(status="pending", nextAction=poll, jobId=poll["arguments"]["jobId"],
                           checkpointRecoveryRequired=True, requestMayHaveCommitted=True)
    declared_profile = _bounded_text(verification_profile, 80)
    profile = declared_profile or _TOOL_DEFAULT_VERIFICATION_PROFILE.get(
        str(tool or "").strip(),
        "",
    )
    if _status(bounded.get("status")) not in {"done", "ok"}:
        return bounded
    if _running_state(raw_result):
        return bounded
    if declared_profile and profile not in _VERIFICATION_PROFILES:
        return {
            "status": "awaiting_approval",
            "reason": f"The runtime has no verifier registered for '{profile}'.",
            "what": "The declared verification could not run.",
            "why": f"The runtime has no verifier registered for '{profile}'.",
            "next": {"action": "follow_instruction", "instruction": "Select a registered verification profile and run the check."},
            "summary": f"The declared verification profile '{profile}' is not registered.",
            "error": {
                "type": "verification",
                "code": "verification_profile_unknown",
                "likelyCauses": ["The action declared a verifier that this runtime cannot execute."],
                "nextActions": ["Use a registered verification profile before claiming completion."],
                "retryable": False,
            },
            "verification": {
                "state": "needs_user_action",
                "checks": [{"kind": profile, "state": "unknown"}],
            },
        }
    requirements = _VERIFICATION_PROFILES.get(profile, ())
    if not requirements:
        return bounded

    if profile in scene_save_receipts.PROFILES:
        if edit := scene_save_receipts.memory_readback(_mapping_views(raw_result), write_project):
            return {**bounded, **edit}
    checks: list[dict[str, str]] = []
    failed: list[str] = []
    for field_name, expected in requirements:
        actual = _field_value(raw_result, field_name)
        state = (
            "passed"
            if actual is not _FIELD_MISSING
            and type(actual) is type(expected)
            and actual == expected
            else "failed"
        )
        checks.append({"kind": field_name, "state": state})
        if state == "failed":
            failed.append(field_name)
    if profile == "multi_angle_visual":
        return _bounded_outcome(visual_audit_review.project(_mapping_views(raw_result), bounded, checks))
    if failed:
        # A failed read-only check is model feedback, not a request for a human.
        # Persisted-write uncertainty retains its protected recovery boundary.
        if profile == "shell_exit_zero":
            reason = "Shell verification failed for " + ", ".join(failed) + "."
            return {
                **bounded, "status": "partial" if bounded.get("status") == "done" else "failed",
                "summary": reason, "what": "The shell check did not pass.", "why": reason,
                "next": {"action": "follow_instruction", "instruction": "Inspect the exit code and command output."},
                "error": {"type": "verification", "code": "verification_failed", "retryable": False},
                "verification": {"state": "failed", "checks": checks},
            }
        reason = "Required evidence is missing or differs from the expected value for " + ", ".join(failed) + "."
        return {
            "status": "awaiting_approval", "reason": reason,
            "what": "The required verification did not pass.", "why": reason,
            "next": {"action": "follow_instruction", "instruction":
                     "Inspect the failed checks and their recorded evidence before running verification again."},
            "summary": "The Unity write returned, but its required persisted readback did not pass: " + ", ".join(failed) + ".",
            "verification": {"state": "needs_user_action", "checks": checks},
        }
    bounded["verification"] = {"state": "passed", "checks": checks}
    return bounded


def approval_task_context(
    seed: Mapping[str, Any] | None,
    *,
    tool: str,
    arguments: Mapping[str, Any],
) -> dict[str, Any] | None:
    if not isinstance(seed, Mapping) or seed.get("schema") != TASK_LOOP_SCHEMA:
        return None
    objective = _bounded_text(seed.get("objective"), None)
    if not objective:
        return None
    seeded_tool = _bounded_text(seed.get("requestedTool"), 160)
    requested_kind = _bounded_text(seed.get("requestedKind"), 32) or "write"
    requested_tool = seeded_tool or tool
    requested_arguments = (
        _action_identity_arguments(seed.get("requestedArguments"))
        if seeded_tool and isinstance(seed.get("requestedArguments"), Mapping)
        else _action_identity_arguments(arguments)
    )
    seeded_action_id = _bounded_text(seed.get("requestedActionId"), 80)
    prior_requirements = [
        bounded
        for item in list(seed.get("requirements") or [])
        if isinstance(item, Mapping)
        if (bounded := _bounded_requirement(item)) is not None
    ]
    seeded_action_matches_requirement = bool(
        seeded_action_id
        and any(
            requirement.get("kind") == requested_kind
            and requirement.get("tool") == requested_tool
            and requirement.get("actionId") == seeded_action_id
            for requirement in prior_requirements
        )
    )
    # The private native child seed already carries the dispatch occurrence.
    if seeded_action_matches_requirement or (
        seeded_action_id and requested_kind == "skill"
        and requested_tool in SUB_AGENT_TASK_TOOLS and seed.get("_nativeCallId")
    ):
        requested_action_id = seeded_action_id
    else:
        requested_action_id = canonical_action_id(requested_kind, requested_tool, requested_arguments)
    context = {
        "schema": TASK_APPROVAL_CONTEXT_SCHEMA,
        **({"_modelOverrideBase": base} if (base := _bounded_snapshot_digest(seed.get("_modelOverrideBase"))) else {}),
        "taskId": _bounded_text(seed.get("taskId"), 80),
        "objective": objective,
        **({"currentWriteRequest": dict(seed["currentWriteRequest"])}
           if isinstance(seed.get("currentWriteRequest"), Mapping) else {}),
        "sessionId": _bounded_text(seed.get("sessionId"), 180),
        "turnId": _bounded_text(seed.get("turnId"), 180),
        "parentChatId": _bounded_text(seed.get("parentChatId"), 180),
        "acceptanceGoalId": _bounded_text(seed.get("acceptanceGoalId"), 80),
        "usageParentTurnId": _bounded_text(seed.get("usageParentTurnId"), 180),
        "clientTurnId": _bounded_text(seed.get("clientTurnId"), MAX_RUNTIME_CLIENT_TURN_ID_LENGTH),
        "projectRoot": _bounded_text(seed.get("projectRoot"), 600),
        "agentName": _bounded_text(seed.get("agentName"), 160),
        "provider": _bounded_text(seed.get("provider"), 80),
        "providerLabel": _bounded_text(seed.get("providerLabel"), 160),
        "model": _bounded_text(seed.get("model"), 160),
        "contextLimit": (
            max(1, min(int(seed.get("contextLimit")), 10_000_000))
            if isinstance(seed.get("contextLimit"), int)
            else None
        ),
        "toolCallsUsed": max(0, int(seed.get("toolCallsUsed") or 0)),
        "providerRequestCount": max(0, int(seed.get("providerRequestCount") or 0)),
        "providerUsage": _bounded_provider_usage(seed.get("providerUsage")),
        "providerUsageSnapshotSha256": _bounded_snapshot_digest(
            seed.get("providerUsageSnapshotSha256")
        ),
        "modelTurnsUsed": max(0, int(seed.get("modelTurnsUsed") or 0)),
        "budgetPolicy": {
            "maxModelTurns": freeze_agent_budget_policy(seed.get("budgetPolicy")).max_model_turns,
            "normalToolCallLimit": None,
        },
        "continueAfterApproval": seed.get("continueAfterApproval") is True,
        "approvalRevisionUsed": seed.get("approvalRevisionUsed") is True,
        "planMode": seed.get("planMode") is True,
        **{key: copy.deepcopy(seed[key]) for key in ("agentMode", "subAgentRoute", "thinkingLevel", "_executionWorker", "_pinnedSubAgentRoute", "_foregroundProjectType", "playReservation") if key in seed},
        "exposureLayer": (
            "execution"
            if _status(seed.get("exposureLayer")) == "execution"
            else "planning"
        ),
        "priorActions": [
            bounded
            for item in list(seed.get("actions") or [])
            if isinstance(item, Mapping)
            if (bounded := _bounded_action(item)) is not None
        ],
        "priorRequirements": prior_requirements,
        "managedVisualCaptureActionIds": [
            bounded
            for item in list(seed.get("managedVisualCaptureActionIds") or [])[:2]
            if (bounded := _bounded_text(item, 80))
        ],
        "skillPolicy": _bounded_skill_policy(seed.get("skillPolicy") or seed.get("skillContext")),
        "skillContext": _bounded_skill_context(seed.get("skillContext")),
        "history": _approval_history(seed.get("history")),
        "requestedArguments": requested_arguments,
        "requestedActionId": requested_action_id,
        "actionId": requested_action_id,
        "kind": requested_kind,
        "tool": requested_tool,
        "verificationProfile": next(
            (
                _bounded_text(item.get("verificationProfile"), 80)
                for item in list(seed.get("requirements") or [])
                if isinstance(item, Mapping)
                and _bounded_text(item.get("kind"), 32) == requested_kind
                and _bounded_text(item.get("tool"), 160) == requested_tool
                and (
                    not _bounded_text(item.get("actionId"), 80)
                    or _bounded_text(item.get("actionId"), 80) == requested_action_id
                )
                and _bounded_text(item.get("verificationProfile"), 80)
            ),
            _TOOL_DEFAULT_VERIFICATION_PROFILE.get(tool, "canonical_tool_result"),
        ),
    }
    user_checkpoint_policy = seed.get("checkpointUserPolicy")
    if isinstance(user_checkpoint_policy, Mapping):
        # This host-attested record is created only by the runtime after it
        # matches a model quote to the current app user message.
        context["checkpointUserPolicy"] = copy.deepcopy(dict(user_checkpoint_policy))
    if "checkpointSkipAuthority" in seed:
        # A present but invalid/revoked capability must not be recreated from
        # an older per-write record carried beside it.
        checkpoint_skip_authority = checkpoint_skip_authority_for_context(
            seed.get("checkpointSkipAuthority"), context,
        )
    else:
        checkpoint_skip_authority = checkpoint_skip_authority_from_policy(
            user_checkpoint_policy, context,
        )
    if checkpoint_skip_authority is not None:
        context["checkpointSkipAuthority"] = checkpoint_skip_authority
    if seed.get("_waitForResult") is True:
        context["_waitForResult"] = True
    if seed.get("_progressDelta"):
        context["_progressDelta"] = dict(seed["_progressDelta"])
    if isinstance(seed.get("_outputTruncation"), Mapping):
        context["_outputTruncation"] = copy.deepcopy(seed["_outputTruncation"])
    native_conversation = seed.get("_nativeConversation")
    if isinstance(native_conversation, Mapping):
        # Private continuation state is frozen outside the normal task-loop
        # projection so later provider/history mutation cannot rewrite it.
        context["_nativeConversation"] = copy.deepcopy(native_conversation)
        if seed.get("_nativeCallId"):
            context["_nativeCallId"] = str(seed["_nativeCallId"])
        native_names = seed.get("_nativeAdmittedToolNames")
        if isinstance(native_names, list):
            context["_nativeAdmittedToolNames"] = copy.deepcopy(native_names)
    if seed.get("_attachmentInspectionAllowed") is True:
        context["_attachmentInspectionAllowed"] = True
    if chain := cross_session_wake_chain(seed.get("_crossSessionWakeChain"), context["sessionId"]):
        context["_crossSessionWakeChain"] = list(chain)
    return context


def approval_completion(
    context: Mapping[str, Any] | None,
    *,
    raw_result: Any,
    outcome: Mapping[str, Any],
) -> dict[str, Any] | None:
    if not isinstance(context, Mapping) or context.get("schema") != TASK_APPROVAL_CONTEXT_SCHEMA:
        return None
    tool = _bounded_text(context.get("tool"), 160)
    if context.get("kind") == "write":
        outcome = restored_failure(outcome, raw_result) or outcome
    verified = apply_declared_verification(
        tool,
        raw_result,
        outcome,
        verification_profile=_bounded_text(context.get("verificationProfile"), 80),
        write_project=context.get("projectRoot"),
    )
    status = _status(verified.get("status"))
    if status in {"done", "ok"}:
        if binding := core_action_binding(tool, _mapping_views(raw_result)):
            verified["coreActionBinding"] = binding
    observation = runtime_observation_receipt(raw_result) if status == "pending" else None
    if status in {"done", "ok"}:
        task_status = "running" if context.get("continueAfterApproval") is True else "completed"
    elif status == "pending" and (
        observation or pending_execution_receipt(raw_result)
        or tool == "vrcforge_import_outfit_package" and verified.get("checkpointRecoveryRequired") is True and verified.get("nextAction")
    ):
        task_status = "running"
    elif status == "pending":
        task_status = status
    elif status in {"failed", "not_executed", "denied", "rollback_failed"}:
        task_status = "failed"
    elif status in INCOMPLETE_OPERATION_STATES:
        task_status = status
    else:
        task_status = "needs_user_action"
    return {
        "schema": TASK_LOOP_SCHEMA,
        "taskId": _bounded_text(context.get("taskId"), 80),
        "status": task_status,
        "objective": _bounded_text(context.get("objective"), None),
        "actionId": _bounded_text(context.get("actionId"), 80),
        "tool": tool,
        "outcome": verified,
        **({"_runtimeObservation": {key: observation[key] for key in ("jobId", "avatarPath", "coreIdentity")}}
           if observation else {}),
    }


def _approval_action_status(completion: Mapping[str, Any]) -> str:
    status = _status(completion.get("status"))
    outcome = completion.get("outcome")
    if status == "running" and isinstance(outcome, Mapping) and outcome.get("status") in {"done", "ok"}:
        return "completed"
    return status


def rejected_approval_completion(
    context: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    if not isinstance(context, Mapping) or context.get("schema") != TASK_APPROVAL_CONTEXT_SCHEMA:
        return None
    return {
        "schema": TASK_LOOP_SCHEMA,
        "taskId": _bounded_text(context.get("taskId"), 80),
        "status": "needs_user_action",
        "objective": _bounded_text(context.get("objective"), None),
        "actionId": _bounded_text(context.get("actionId"), 80),
        "tool": _bounded_text(context.get("tool"), 160),
        "outcome": {
            "status": "denied",
            "reason": "The user rejected the requested change.",
            "summary": "The requested project change was rejected by the user.",
            "what": "The project change was not approved.",
            "why": "The user rejected the requested change.",
            "next": {"action": "follow_instruction", "instruction": "Stop this write and report the decision."},
            "verification": {"state": "not_run", "checks": []},
        },
    }


def revision_requested_approval_completion(
    context: Mapping[str, Any] | None,
    *,
    reason: str = "",
) -> dict[str, Any] | None:
    if not isinstance(context, Mapping) or context.get("schema") != TASK_APPROVAL_CONTEXT_SCHEMA:
        return None
    summary = _bounded_text(reason, 600) or "The user requested changes before approval."
    return {
        "schema": TASK_LOOP_SCHEMA,
        "taskId": _bounded_text(context.get("taskId"), 80),
        "status": "needs_user_action",
        "objective": _bounded_text(context.get("objective"), None),
        "actionId": _bounded_text(context.get("actionId"), 80),
        "tool": _bounded_text(context.get("tool"), 160),
        "outcome": {
            "status": "awaiting_approval",
            "reason": summary,
            "summary": summary,
            "what": "The proposed change needs revision.",
            "why": summary,
            "next": {"action": "follow_instruction", "instruction": "Revise the proposal according to the user's requested changes."},
            "verification": {"state": "not_run", "checks": []},
        },
    }


def prepare_approval_task_continuation(
    approval: Mapping[str, Any] | None,
    execution: Mapping[str, Any] | None = None,
    *,
    rejected: bool = False,
    revision_requested: bool = False,
) -> dict[str, Any] | None:
    """Build the inert inputs needed to return an approval to its task loop."""

    approval = approval if isinstance(approval, Mapping) else {}
    execution = execution if isinstance(execution, Mapping) else {}
    context = approval.get("taskContext")
    if not isinstance(context, Mapping) or not context:
        return None
    invocation = pending_execution_receipt(execution.get("result")) or {}
    dispatched = invocation.get("triggered") is True and invocation.get("checkpointRecoveryRequired") is False
    if revision_requested:
        completion = revision_requested_approval_completion(
            context,
            reason=_bounded_text(approval.get("revisionReason"), 600),
        )
    elif rejected:
        completion = rejected_approval_completion(context)
    else:
        awaiting_result = (context.get("_waitForResult") is True or dispatched) and _status(execution.get("status")) == "pending"
        if not awaiting_result and _status(execution.get("status")) not in {
            "applied", "done", "failed", "needs_user_action", "partial", "unknown",
            "not_executed", "denied", "rolled_back", "rollback_failed",
        }:
            return None
        completion = execution.get("taskCompletion")
        if not isinstance(completion, Mapping) or not completion:
            completion = approval.get("taskCompletion")
    if not isinstance(completion, Mapping) or not completion:
        return None

    approval_id = _bounded_text(approval.get("id"), 100)
    original_client_turn_id = _bounded_text(context.get("clientTurnId"), MAX_RUNTIME_CLIENT_TURN_ID_LENGTH)
    continuation_marker = "revision" if revision_requested else "approval"
    params: dict[str, Any] = {
        "message": _bounded_text(context.get("objective"), None),
        "session_id": _bounded_text(context.get("sessionId"), 180),
        "clientTurnId": continuation_client_turn_id(original_client_turn_id, continuation_marker, approval_id),
        "projectRoot": _bounded_text(context.get("projectRoot"), 600),
        **{key: copy.deepcopy(context[key]) for key in ("agentMode", "subAgentRoute", "thinkingLevel", "_executionWorker", "_pinnedSubAgentRoute") if key in context},
        "history": _approval_history(context.get("history")),
    }
    if context.get("agentMode") == "orchestrator":
        # The planner that delegated the task also reviews its result.
        params.update(provider=context.get("provider"), model=context.get("model"))
    elif base := _bounded_snapshot_digest(context.get("_modelOverrideBase")):
        params["_resumeModelSelection"] = {
            "base": base, "provider": _bounded_text(context.get("provider"), 80),
            "model": _bounded_text(context.get("model"), 160),
        }
    parent_chat_id = _bounded_text(context.get("parentChatId"), 180)
    if parent_chat_id:
        params["chatId"] = parent_chat_id
    action_status = _approval_action_status(completion)
    terminal_plan: dict[str, Any] | None = None
    outcome = completion.get("outcome")
    outcome = outcome if isinstance(outcome, Mapping) else {}
    shell_result = execution.get("result") if context.get("kind") == "shell" else None
    shell_finished = (isinstance(shell_result, Mapping) and shell_result.get("processTreeIdle") is True
                      and shell_result.get("commitState") != "unknown")
    if revision_requested:
        terminal_plan = None
    elif action_status == "completed" and context.get("continueAfterApproval") is False:
        summary = _bounded_text(outcome.get("summary"), 600) or "The approved task completed."
        terminal_plan = {
            "businessStatus": {"code": "approved_write_completed", "message": summary},
            "planner": "runtime",
            "shellNeeded": False,
            "continueLoop": False,
            "nextStep": "done",
        }
    elif (
        (action_status == "failed" or (action_status == "partial" and shell_finished))
        and not rejected
        and context.get("continueAfterApproval") is not False
        and (
            restore_failure_replan(str(context.get("tool") or ""), execution)
            if _status(context.get("tool")) == "vrcforge_restore_checkpoint"
            else shell_finished or reportable_pre_mutation_write_failure(execution, outcome)
        )
    ):
        # Preserve the failed write facts and let the owner planner decide
        # whether to diagnose or choose another action. This does not retry it.
        terminal_plan = None
    elif action_status == "running" and (context.get("_waitForResult") is True or dispatched):
        terminal_plan = None
    elif action_status != "completed":
        summary = _bounded_text(outcome.get("summary"), 600) or "The approved task needs user action."
        reason = "approval_rejected" if rejected else "approved_write_not_verified"
        terminal_plan = {
            "businessStatus": {"code": reason, "message": summary},
            "planner": "runtime",
            "shellNeeded": False,
            "continueLoop": False,
            "nextStep": "tool_failed" if action_status == "failed" else "needs_user_action",
            "completionGate": {
                "status": "failed" if action_status == "failed" else "needs_user_action",
                "reason": reason,
            },
        }
    requested_arguments = context.get("requestedArguments")
    approval_arguments = approval.get("arguments")
    continuation_context = dict(context)
    if revision_requested:
        continuation_context["approvalRevisionUsed"] = True
    task_continuation: dict[str, Any] = {
        "source": "approval_revision_requested" if revision_requested else "approval_finished",
        "context": continuation_context,
        "completion": {**completion, "status": action_status},
        "approvalId": approval_id,
        "arguments": dict(
            requested_arguments
            if isinstance(requested_arguments, Mapping) and requested_arguments
            else approval_arguments
            if isinstance(approval_arguments, Mapping)
            else {}
        ),
        "execution": dict(execution),
        "terminalPlan": terminal_plan,
    }
    if action_status == "failed" and not revision_requested:
        execution_result = _failure_envelope(execution)
        write_failure = execution.get("writeFailure")
        write_failure = write_failure if isinstance(write_failure, Mapping) else {}
        checkpoint = execution.get("checkpoint")
        checkpoint = checkpoint if isinstance(checkpoint, Mapping) else {}
        failure_result: dict[str, Any] = {}
        for key in (
            "status",
            "error",
            "code",
            "failureLayer",
            "mutationStarted",
            "saved",
            "safeToRetry",
            "committed",
            "checkpointRecoveryRequired",
            "temporaryCleanupRequired",
            "failureSummary",
            "currentStateDigest",
            "turnControl",
            "canRetry",
            "readbackRequired",
            "restoreFailurePolicy",
            "nextAction",
            "diagnostics",
        ):
            value = execution_result.get(key)
            if isinstance(value, str):
                failure_result[key] = _bounded_text(value, 600)
            elif value is None or isinstance(value, (bool, int, float, Mapping)):
                failure_result[key] = value
        if "error" not in failure_result:
            failure_result["error"] = _bounded_text(execution.get("error"), 600)
        task_continuation["plannerObservation"] = {
            "tool": _bounded_text(context.get("tool"), 160),
            "kind": "write_failure_diagnosis",
            "status": "failed",
            "result": failure_result,
            "writeFailure": dict(write_failure),
            "checkpointId": _bounded_text(checkpoint.get("id"), 180),
            "outcome": _bounded_outcome(outcome),
        }
        summary = _failure_summary(execution)
        if summary and terminal_plan is not None:
            terminal_plan["businessStatus"]["message"] = summary
            terminal_plan["failureSummary"] = summary
        if terminal_plan is not None and execution_result:
            terminal_plan["restoreFailure"] = dict(execution_result)
        if (
            _status(context.get("tool")) == "vrcforge_restore_checkpoint"
            and terminal_plan is not None
        ):
            terminal_plan["restoreFailureTurnStop"] = True
            terminal_plan["businessStatus"]["code"] = "restore_failure_turn_stop"
            terminal_plan["completionGate"] = {
                **dict(terminal_plan.get("completionGate") or {}),
                "status": "failed",
                "reason": "restore_failure_turn_stop",
                "checkpointRecoveryRequired": True,
            }
    if shell_finished and action_status in {"failed", "partial"} and not revision_requested:
        from agent_shell_service import summarize_shell_result

        task_continuation["plannerObservation"] = {
            "tool": _bounded_text(context.get("tool"), 160), "kind": "shell", "status": "failed",
            "result": summarize_shell_result(dict(shell_result)), "outcome": _bounded_outcome(outcome),
        }
    if revision_requested:
        revision = {
            "reasonCode": _bounded_text(approval.get("denyReasonCode"), 80),
            "reason": _bounded_text(approval.get("revisionReason"), 600),
            "note": _bounded_text(approval.get("revisionNote"), 600),
        }
        # Keep the original choice and its work boundary. A revision changes the
        # proposal; neither the discarded write nor its old grant can authorize it.
        previous = dict(context.get("currentWriteRequest") or {})
        if not previous:
            previous = {
                "inputId": "approval-revision:" + approval_id, "text": revision["reason"],
                "assignmentTaskId": context.get("taskId"), "assignmentObjective": context.get("objective"),
            }
        continuation_context["currentWriteRequest"] = {
            **previous, "revisionOf": approval_id, "requestedRevision": revision,
        }
        task_continuation["plannerObservation"] = {
            "tool": _bounded_text(context.get("tool"), 160),
            "kind": "approval_revision",
            "status": "revision_requested",
            "result": revision,
            "outcome": _bounded_outcome(completion.get("outcome")),
        }
    execution_result = execution.get("result")
    execution_result = execution_result if isinstance(execution_result, Mapping) else {}
    capture_data = execution_result.get("data")
    capture_data = capture_data if isinstance(capture_data, Mapping) else execution_result
    capture_receipt = _bounded_text(capture_data.get("captureReceipt"), 256)
    if (
        _bounded_text(context.get("tool"), 160) == "vrcforge_capture_multi_screenshot"
        and capture_receipt
    ):
        task_continuation["plannerObservation"] = {
            "tool": "vrcforge_capture_multi_screenshot",
            "kind": "write",
            "status": _status(execution.get("status")),
            "result": {
                "captureReceipt": capture_receipt,
                "captureEvidenceId": _bounded_text(
                    capture_data.get("captureEvidenceId"), 160
                ),
                "angles": [
                    _bounded_text(item, 32)
                    for item in (
                        list(capture_data.get("angles") or [])[:4]
                        if isinstance(capture_data.get("angles"), (list, tuple))
                        else []
                    )
                    if _bounded_text(item, 32)
                ],
            },
            "outcome": _bounded_outcome(outcome),
        }
    return {
        "params": params,
        "agentName": (
            _bounded_text(context.get("agentName"), 160)
            or _bounded_text(approval.get("agentName"), 160)
            or "desktop-agent"
        ),
        "taskContinuation": task_continuation,
    }


def _shell_exit_receipt(event: Mapping[str, Any]) -> dict[str, Any]:
    from backend.desktop.agent_shell_process_supervisor import shell_failure_guidance

    cancelled = event.get("cancelled") is True or event.get("killed") is True
    success = (
        _status(event.get("status")) == "finished" and type(event.get("exitCode")) is int
        and event["exitCode"] == 0 and not cancelled
        and event.get("timedOut") is not True and event.get("terminationFailed") is not True
    )
    receipt = {
        "ok": success, "status": "executed" if success else "failed", "exitCode": event.get("exitCode"),
        "timedOut": event.get("timedOut") is True, "cancelled": cancelled,
        "terminationFailed": event.get("terminationFailed") is True,
    }
    receipt.update(shell_failure_guidance(receipt))
    return receipt


def stopped_shell_receipt(event: Mapping[str, Any]) -> dict[str, Any]:
    """Record the terminal fact without constructing a new planner turn."""
    completion = event.get("taskCompletion")
    if isinstance(completion, Mapping):
        return {"status": _approval_action_status(completion), "outcome": completion["outcome"],
                "executionId": event["executionId"], "result": event["result"]}
    return _shell_exit_receipt(event)


def prepare_shell_task_continuation(
    seed: Mapping[str, Any] | None,
    event: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Turn one terminal background Shell event into an inert task continuation."""

    if not isinstance(seed, Mapping) or not isinstance(event, Mapping):
        return None
    requested_arguments = seed.get("requestedArguments")
    if not isinstance(requested_arguments, Mapping):
        return None
    shell_session_id = _bounded_text(event.get("shellSessionId"), 100)
    context = seed if seed.get("schema") == TASK_APPROVAL_CONTEXT_SCHEMA else approval_task_context(
        seed, tool="shell", arguments=dict(requested_arguments),
    )
    if context is None or context.get("kind") != "shell":
        return None
    completion = event.get("taskCompletion")
    if isinstance(completion, Mapping):
        raw_result = dict(event["result"])
        execution = {
            "status": raw_result["status"], "result": raw_result, "taskCompletion": completion,
            "outcome": completion["outcome"], "executionId": event["executionId"],
        }
    else:
        raw_result = _shell_exit_receipt(event)
        success = raw_result["ok"]
        outcome = normalize_agent_tool_result(
            raw_result,
            fallback_summary=("The background Shell action finished successfully." if success
                              else "The background Shell action did not finish successfully."),
            write=False,
        )
        completion = approval_completion(context, raw_result=raw_result, outcome=outcome)
        execution = {"status": "applied" if success else "failed", "result": raw_result, "taskCompletion": completion}
    prepared = prepare_approval_task_continuation(
        {"id": raw_result.get("approvalId") or shell_session_id, "agentName": seed.get("agentName"),
         "arguments": dict(requested_arguments), "taskContext": context},
        execution,
    )
    if prepared is None:
        return None
    original_client_turn_id = _bounded_text(context.get("clientTurnId"), MAX_RUNTIME_CLIENT_TURN_ID_LENGTH)
    prepared["params"]["clientTurnId"] = continuation_client_turn_id(original_client_turn_id, "shell", shell_session_id)
    prepared["taskContinuation"]["source"] = "shell_process_finished"
    if (
        _status(event.get("status")) == "finished"
        and type(event.get("exitCode")) is int
        and event["exitCode"] != 0
        and raw_result.get("commitState") != "unknown"
        and event.get("timedOut") is not True
        and event.get("cancelled") is not True
        and event.get("terminationFailed") is not True
    ):
        # A normally exited command failure is evidence for model correction,
        # not an approval failure. Keep cancellation and unsafe process states terminal.
        prepared["taskContinuation"]["terminalPlan"] = None
    return prepared


def prepare_sub_agent_task_continuation(
    seed: Mapping[str, Any] | None,
    event: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Return one durable sub-agent terminal result to its original task."""

    if not isinstance(seed, Mapping) or not isinstance(event, Mapping):
        return None
    requested_arguments = seed.get("requestedArguments")
    if not isinstance(requested_arguments, Mapping):
        return None
    task_tool = str(seed.get("requestedTool") or seed.get("tool") or "vrcforge_delegate_subagent")
    if task_tool not in SUB_AGENT_TASK_TOOLS:
        return None
    context = approval_task_context(
        seed,
        tool=task_tool,
        arguments=dict(requested_arguments),
    )
    if context is None:
        return None
    parent_session_id = _bounded_text(event.get("parentSessionId"), 180)
    context_session_id = _bounded_text(context.get("sessionId"), 180)
    if parent_session_id and parent_session_id != context_session_id:
        return None
    task_status = _status(event.get("status"))
    result_payload = event.get("result")
    result_payload = result_payload if isinstance(result_payload, Mapping) else {}
    cancelled = task_status == "cancelled"
    paused = task_status == "paused"
    success = task_status == "completed" and result_payload.get("ok") is not False
    raw_result = {
        "ok": success,
        "status": "executed" if success else task_status if (cancelled or paused) else "failed",
        "subAgentTaskId": _bounded_text(event.get("subAgentTaskId"), 100),
        "subAgentStatus": task_status,
        "summary": _bounded_text(event.get("summary") or event.get("error"), 600),
    }
    if paused:
        raw_result.update({
            "reason": _bounded_text(event.get("reason") or result_payload.get("reason"), 80),
            "resumable": result_payload.get("resumable") is True,
        })
    elif not success:
        raw_result["error"] = result_payload.get("error") or event.get("error") or (
            "The delegated sub-agent task did not complete successfully."
        )
    if not success:
        raw_result.update({
            "what": f"The delegated task reported {task_status}.",
            "why": _bounded_text(raw_result.get("error") or raw_result.get("summary") or raw_result.get("reason"), 600)
                   or "The delegated task supplied no completion evidence.",
            "next": {"action": "follow_instruction", "instruction":
                     "Inspect the delegated task's last result before deciding whether to continue its remaining work."},
        })
    outcome = normalize_agent_tool_result(
        raw_result,
        fallback_summary=(
            "The delegated sub-agent task completed."
            if success
            else "The delegated sub-agent task did not complete successfully."
        ),
        write=False,
    )
    completion = approval_completion(context, raw_result=raw_result, outcome=outcome)
    if completion is None:
        return None
    if paused:
        completion = {**completion, "status": "paused", "outcome": {
            "status": "paused",
            "summary": raw_result["summary"] or "The sub-agent paused before completing its task.",
            "verification": {"state": "not_run", "checks": []},
        }}
    if cancelled:
        completion = {
            **completion,
            "status": "cancelled",
            "outcome": {
                **dict(outcome),
                "status": "needs_user_action",
                "summary": (
                    _bounded_text(event.get("error") or event.get("summary"), 600)
                    or "The delegated sub-agent task was cancelled."
                ),
            },
        }
    sub_agent_task_id = _bounded_text(event.get("subAgentTaskId"), 100)
    prepared = prepare_approval_task_continuation(
        {
            "id": sub_agent_task_id,
            "agentName": seed.get("agentName"),
            "arguments": dict(requested_arguments),
            "taskContext": context,
        },
        {
            "status": "applied" if success else "needs_user_action" if (cancelled or paused) else "failed",
            "result": raw_result,
            "taskCompletion": completion,
        },
    )
    if prepared is None:
        return None
    original_client_turn_id = _bounded_text(context.get("clientTurnId"), MAX_RUNTIME_CLIENT_TURN_ID_LENGTH)
    prepared["params"]["clientTurnId"] = continuation_client_turn_id(original_client_turn_id, "subagent", sub_agent_task_id)
    prepared["taskContinuation"]["source"] = "sub_agent_finished"
    if cancelled:
        summary = _bounded_text(event.get("error") or event.get("summary"), 600) or (
            "The delegated sub-agent task was cancelled."
        )
        prepared["taskContinuation"]["terminalPlan"] = {
            "businessStatus": {"code": "sub_agent_cancelled", "message": summary},
            "planner": "runtime",
            "continueLoop": False,
            "nextStep": "cancelled",
            "completionGate": {"status": "cancelled", "reason": "sub_agent_cancelled"},
        }
    elif not success:
        # A worker failure is a correlated tool result, not the end of the
        # parent task.  Return it to the model so it can correct parameters,
        # choose another tool, or explain the actionable failure.
        prepared["taskContinuation"]["terminalPlan"] = None
    return prepared


@dataclass
class AgentTaskLoop:
    objective: str
    session_id: str = ""
    turn_id: str = ""
    client_turn_id: str = ""
    project_root: str = ""
    task_id: str = ""
    agent_name: str = ""
    provider: str = ""
    provider_label: str = ""
    model: str = ""
    context_limit: int | None = None
    tool_calls_used: int = 0
    provider_request_count: int = 0
    # Authenticated provider usage accumulated before an async continuation.
    # Kept separately from request_count so a resumed turn can merge the
    # current response exactly once at its completion boundary.
    provider_usage: dict[str, Any] = field(default_factory=dict)
    model_turns_used: int = 0
    budget_policy: AgentBudgetPolicy = field(default_factory=AgentBudgetPolicy)
    exposure_layer: str = "planning"
    plan_mode: bool = False
    approval_revision_used: bool = False
    history: list[dict[str, Any]] = field(default_factory=list)
    model_override_base: str = ""
    _actions: dict[str, dict[str, Any]] = field(default_factory=dict)
    _restored_actions: set[str] = field(default_factory=set)
    _latest_action_id: str = ""
    _requirements: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Requirements seeded from the previous turn's pending obligations, mapped
    # to their carryover generation for observation, never automatic dismissal.
    _inherited_obligations: dict[str, int] = field(default_factory=dict)
    _skill_policy: dict[str, Any] = field(default_factory=dict)
    _skill_context: dict[str, Any] = field(default_factory=dict)
    _managed_visual_capture_action_ids: list[str] = field(default_factory=list)
    # Result references are scoped to this turn; retain exact call identities
    # only here, never reconstruct them from redacted summaries or persisted tasks.
    _result_reader_targets: dict[str, RetainedResultPosition] = field(default_factory=dict)
    _pagination_receipts: dict[str, dict[str, Any]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.objective = _bounded_text(self.objective, None)
        self.task_id = _bounded_text(self.task_id, 80) or canonical_task_id(
            self.session_id,
            self.client_turn_id,
            self.objective,
        )
        self.tool_calls_used = max(0, int(self.tool_calls_used or 0))
        self.provider_request_count = max(0, int(self.provider_request_count or 0))
        self.provider_usage = _bounded_provider_usage(self.provider_usage)
        self.model_turns_used = max(0, int(self.model_turns_used or 0))
        self.exposure_layer = (
            "execution" if _status(self.exposure_layer) == "execution" else "planning"
        )

    @classmethod
    def from_approval_context(
        cls,
        context: Mapping[str, Any],
        completion: Mapping[str, Any],
        *,
        execution: Mapping[str, Any] | None = None,
        previous_completions: list[tuple[Mapping[str, Any], Mapping[str, Any]]] | None = None,
    ) -> AgentTaskLoop:
        loop = cls(
            _bounded_text(context.get("objective"), None),
            session_id=_bounded_text(context.get("sessionId"), 180),
            turn_id=_bounded_text(context.get("turnId"), 180),
            client_turn_id=_bounded_text(context.get("clientTurnId"), MAX_RUNTIME_CLIENT_TURN_ID_LENGTH),
            project_root=_bounded_text(context.get("projectRoot"), 600),
            task_id=_bounded_text(context.get("taskId"), 80),
            agent_name=_bounded_text(context.get("agentName"), 160),
            provider=_bounded_text(context.get("provider"), 80),
            provider_label=_bounded_text(context.get("providerLabel"), 160),
            model=_bounded_text(context.get("model"), 160),
            model_override_base=_bounded_snapshot_digest(context.get("_modelOverrideBase")),
            context_limit=(
                int(context.get("contextLimit"))
                if isinstance(context.get("contextLimit"), int)
                else None
            ),
            tool_calls_used=max(0, int(context.get("toolCallsUsed") or 0)),
            provider_request_count=max(0, int(context.get("providerRequestCount") or 0)),
            provider_usage=_bounded_provider_usage(context.get("providerUsage")),
            model_turns_used=max(0, int(context.get("modelTurnsUsed") or 0)),
            budget_policy=freeze_agent_budget_policy(context.get("budgetPolicy")),
            exposure_layer=str(context.get("exposureLayer") or "execution"),
            plan_mode=context.get("planMode") is True,
            approval_revision_used=context.get("approvalRevisionUsed") is True,
            history=_approval_history(context.get("history")),
        )
        for item in list(context.get("priorActions") or []):
            if isinstance(item, Mapping) and (bounded := _bounded_action(item)) is not None:
                loop._actions[bounded["actionId"]] = bounded
        for item in list(context.get("priorRequirements") or []):
            if isinstance(item, Mapping) and (bounded := _bounded_requirement(item)) is not None:
                loop._requirements[bounded["requirementId"]] = bounded
        loop._managed_visual_capture_action_ids = list(
            dict.fromkeys(
                bounded
                for item in list(context.get("managedVisualCaptureActionIds") or [])[:2]
                if (bounded := _bounded_text(item, 80))
            )
        )
        loop._skill_context = _bounded_skill_context(context.get("skillContext"))
        if loop._skill_context.get("status") != "inactive":
            loop._skill_policy = _bounded_skill_policy(context.get("skillPolicy") or context.get("skillContext"))
            if not loop._skill_context:
                loop._skill_context = _bounded_skill_context(loop._skill_policy)
        for previous_context, previous_completion in previous_completions or ():
            loop._apply_approval_completion(previous_context, previous_completion)
        loop._apply_approval_completion(context, completion, execution=execution)
        return loop

    def _apply_approval_completion(
        self, context: Mapping[str, Any], completion: Mapping[str, Any],
        *, execution: Mapping[str, Any] | None = None,
    ) -> None:
        completion_outcome = completion.get("outcome")
        current_target = action_target(context.get("requestedArguments"))
        current_seed = {
            "actionId": completion.get("actionId") or context.get("actionId"),
            "kind": _bounded_text(context.get("kind"), 32) or "write",
            "tool": completion.get("tool") or context.get("tool"),
            "status": _approval_action_status(completion),
            "attempts": 1,
            "outcome": (
                completion_outcome if isinstance(completion_outcome, Mapping) else {}
            ),
            **({"target": current_target} if current_target else {}),
        }
        menu_receipts.record_invocation(current_seed)
        if (current_seed["status"] == "running" and isinstance(completion_outcome, Mapping)
                and completion_outcome.get("jobId")):
            current_seed["runtimeStatus"] = "polling"
            if isinstance(completion.get("_runtimeObservation"), Mapping):
                current_seed["_runtimeObservation"] = completion["_runtimeObservation"]
        transaction = _write_transaction_from_execution(
            execution,
            task_id=self.task_id,
            session_id=self.session_id,
            action_id=_bounded_text(current_seed["actionId"], 80),
            kind=_bounded_text(current_seed["kind"], 32),
            tool=_bounded_text(current_seed["tool"], 160),
        )
        if transaction is not None:
            current_seed["writeTransaction"] = transaction
        current = _bounded_action(current_seed)
        if current is not None:
            views = _mapping_views(execution)
            if current["tool"] in {import_receipts.IMPORT, import_receipts.REFRESH}:
                import_receipts.observe_import(self._actions.values(), current, views)
            args = context.get("requestedArguments") or {}
            if current["tool"] == scene_save_receipts.TOOL:
                corrected = scene_save_receipts.observe(self._actions.values(), current, views)
                self._supersede(corrected, current["actionId"])
            self._supersede(observe_write(self._actions.values(), current, args, views, canonical_action_id), current["actionId"])
            self._actions[current["actionId"]] = current
            self._bind_opened_core_process(current)
            if (
                current["tool"] == "vrcforge_capture_multi_screenshot"
                and current["status"] == "completed"
            ):
                self._remember_managed_visual_capture(current["actionId"])

    def _remember_managed_visual_capture(self, action_id: Any) -> None:
        bounded = _bounded_text(action_id, 80)
        if not bounded:
            return
        self._managed_visual_capture_action_ids = [
            item
            for item in self._managed_visual_capture_action_ids
            if item != bounded
        ]
        self._managed_visual_capture_action_ids.append(bounded)
        self._managed_visual_capture_action_ids = self._managed_visual_capture_action_ids[-2:]

    def approval_seed(
        self,
        *,
        tool_calls_used: int | None = None,
        exposure_layer: str | None = None,
        requested_tool: str = "",
        requested_kind: str = "write",
        requested_arguments: Mapping[str, Any] | None = None,
        requested_action_id: str = "",
        continue_after_approval: bool = True,
        provider_request_count: int | None = None,
        provider_usage: Mapping[str, Any] | None = None,
        usage_parent_turn_id: str | None = None,
        # Kept as a compatibility-shaped argument for callers that adopted
        # the pre-freeze candidate; it must not alter the task's turnId.
        turn_id: str | None = None,
        provider_usage_snapshot_sha256: str | None = None,
    ) -> dict[str, Any]:
        effective_kind = _bounded_text(requested_kind, 32) or "write"
        effective_tool = _bounded_text(requested_tool, 160)
        effective_arguments = _action_identity_arguments(requested_arguments or {})
        effective_provider_request_count = max(
            0,
            int(self.provider_request_count if provider_request_count is None else provider_request_count),
        )
        effective_provider_usage = _bounded_provider_usage(
            self.provider_usage if provider_usage is None else provider_usage
        )
        effective_snapshot = _bounded_snapshot_digest(provider_usage_snapshot_sha256)
        if not effective_snapshot:
            effective_snapshot = usage_snapshot_sha256(
                effective_provider_request_count,
                effective_provider_usage,
            )
        return {
            "schema": TASK_LOOP_SCHEMA,
            "taskId": self.task_id,
            "objective": _bounded_text(self.objective, None),
            "sessionId": _bounded_text(self.session_id, 180),
            "turnId": _bounded_text(self.turn_id, 180),
            "usageParentTurnId": _bounded_text(usage_parent_turn_id, 180),
            "clientTurnId": _bounded_text(self.client_turn_id, MAX_RUNTIME_CLIENT_TURN_ID_LENGTH),
            "projectRoot": _bounded_text(self.project_root, 600),
            "agentName": _bounded_text(self.agent_name, 160),
            **({"_modelOverrideBase": self.model_override_base} if self.model_override_base else {}),
            "provider": _bounded_text(self.provider, 80),
            "providerLabel": _bounded_text(self.provider_label, 160),
            "model": _bounded_text(self.model, 160),
            "contextLimit": self.context_limit,
            "toolCallsUsed": max(
                0, int(self.tool_calls_used if tool_calls_used is None else tool_calls_used)
            ),
            "providerRequestCount": effective_provider_request_count,
            "providerUsage": effective_provider_usage,
            "providerUsageSnapshotSha256": effective_snapshot,
            "modelTurnsUsed": max(0, int(self.model_turns_used or 0)),
            "budgetPolicy": {
                "maxModelTurns": self.budget_policy.max_model_turns,
                "normalToolCallLimit": None,
            },
            "exposureLayer": exposure_layer or self.exposure_layer,
            "planMode": self.plan_mode,
            # These are completion obligations, not a conversational preview.
            # Dropping older entries lets approval resume forget unresolved
            # failures or missing verification. The pending snapshot owner
            # enforces its existing byte limit atomically instead of truncating.
            "actions": [dict(item) for item in self._actions.values()],
            "requirements": [dict(item) for item in self._requirements.values()],
            "managedVisualCaptureActionIds": list(
                self._managed_visual_capture_action_ids
            ),
            "skillPolicy": self.skill_policy_snapshot(),
            "skillContext": dict(self._skill_context),
            "history": _approval_history(self.history),
            "requestedTool": effective_tool,
            "requestedKind": effective_kind,
            "requestedArguments": effective_arguments,
            "requestedActionId": _bounded_text(requested_action_id, 80) or (
                canonical_action_id(effective_kind, effective_tool, effective_arguments)
                if effective_tool
                else ""
            ),
            "continueAfterApproval": bool(continue_after_approval),
            "approvalRevisionUsed": self.approval_revision_used,
        }

    def planner_observations(self) -> list[dict[str, Any]]:
        observations: list[dict[str, Any]] = []
        if self._skill_context.get("status") == "active":
            observations.append(
                {
                    "kind": "skill_context",
                    "status": "loaded",
                    "synthetic": True,
                    "skillContext": dict(self._skill_context),
                    "skillPolicy": self.skill_policy_snapshot(),
                }
            )
        observations.extend(
            [
            {
                "tool": item["tool"],
                "kind": item["kind"],
                "status": item["status"],
                "result": {"summary": item["outcome"].get("summary", "")},
                "outcome": dict(item["outcome"]),
                "actionId": item["actionId"],
                **({"checkpointId": item["writeTransaction"]["checkpointId"]} if item.get("writeTransaction") else {}),
                **({"supersededBy": item["supersededBy"]}
                   if item["status"] == "superseded" and item.get("supersededBy") else {}),
            }
            for item in self._actions.values()
            ]
        )
        return observations

    @staticmethod
    def _requires_execution_resolution(action):
        outcome = action.get("outcome") or {}
        return (action.get("writeTransaction") or action.get("completionReadActionId")
                or outcome.get("status") in {"denied", "rollback_failed"}
                or outcome.get("mutationStarted") is True or outcome.get("requestMayHaveCommitted") is True
                or outcome.get("checkpointRecoveryRequired") is True)

    def _read_corrections(self, tool, action_id, correction_id, target, identity, reader_target, import_job):
        # Match before verification so a retry uses the original verifier.
        # Do not transfer the requirement until the result is confirmed.
        for key, prior in self._actions.items():
            if (key == action_id or prior.get("status") != "failed" or prior.get("kind") != "skill"
                    or prior.get("tool") != tool):
                continue
            if self._requires_execution_resolution(prior) and not (
                identity and prior.get("_readSemanticId") == identity[0]
                and import_receipts.corrected_import_read(prior, import_job)
            ):
                continue
            outcome = prior.get("outcome") or {}
            if reader_target is not None:
                if self._result_reader_targets.get(key) == reader_target:
                    yield key
                continue
            if identity or prior.get("_readSemanticId"):
                # A shared path (or two empty targets) cannot establish the
                # identity of a native read. Only exploratory lookups may move.
                if identity and prior.get("_readSemanticId") == identity[0] and prior.get("_readReceiptId") != identity[1]:
                    yield key
                elif key == correction_id and not self.action_blocks_completion(key):
                    yield key
                continue
            if key == correction_id:
                # A corrected exploratory lookup may change paths. It cannot
                # redirect a required target or dismiss a verification failure.
                if (prior.get("target") or {}) == target or not self.action_blocks_completion(key):
                    yield key
            elif tool == "vrcforge_load_internal_tool_block" and (
                (outcome.get("error") or {}).get("code") or outcome.get("errorCode")
            ) in {"internal_tool_selection_invalid", "internal_tool_block_selector_invalid"}:
                # A rejected discovery request has no execution obligation.
                yield key

    def record_action(
        self,
        *,
        kind: str,
        tool: str,
        arguments: Any,
        raw_result: Any,
        outcome: Mapping[str, Any],
        action_id: str = "",
        correction_for_action_id: str = "",
        pre_provider: bool = False,
        native_read_identity: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        action_id = _bounded_text(action_id, 80) or canonical_action_id(kind, tool, arguments)
        reader_target = retained_result_position(arguments) if kind == "skill" and tool == RESULT_READER_TOOL else None
        if reader_target is not None:
            self._result_reader_targets[action_id] = reader_target
        correction_id = _bounded_text(correction_for_action_id, 80)
        target = action_target(arguments)
        import_job = None
        if kind == "skill" and tool == import_receipts.STATUS:
            import_job = import_receipts.completed_import_read(arguments, _mapping_views(raw_result))
            import_receipts.note_query(self._actions.values(), arguments)
        correction_candidates = list(self._read_corrections(
            tool, action_id, correction_id, target, native_read_identity, reader_target, import_job,
        )) if kind == "skill" else []
        requirement_profile = next(
            (
                _bounded_text(requirement.get("verificationProfile"), 80)
                for requirement in self._requirements.values()
                if (
                    (
                        not _bounded_text(requirement.get("actionId"), 80)
                        or _bounded_text(requirement.get("actionId"), 80) == action_id
                        or native_read_identity and requirement.get("actionId") == native_read_identity[0]
                        or requirement.get("actionId") in correction_candidates
                    )
                    and _bounded_text(requirement.get("kind"), 32) == _bounded_text(kind, 32)
                    and _bounded_text(requirement.get("tool"), 160) == _bounded_text(tool, 160)
                    and _bounded_text(requirement.get("verificationProfile"), 80)
                )
            ),
            "",
        )
        if kind == "write":
            outcome = restored_failure(outcome, raw_result) or outcome
        effective = apply_declared_verification(
            tool,
            raw_result,
            outcome,
            verification_profile=requirement_profile,
            write_project=(arguments.get("projectPath") or self.project_root) if kind == "write" and isinstance(arguments, Mapping) else "",
        )
        if kind == "shell":
            record_process_exit(effective, raw_result)
            if effective.get("status") == "awaiting_approval" and effective.get("approvalId"):
                self.require_action(kind=kind, tool=tool, action_id=action_id, target=target)
        outcome_status = _status(effective.get("status"))
        if outcome_status in {"awaiting_approval", "needs_user_action"} and tool in {"vrcforge_ask_user", "vrcforge_call_user"}:
            for view in _mapping_views(raw_result):
                question = view.get("question")
                if isinstance(question, Mapping) and question.get("question"):
                    effective["summary"] = str(question["question"])
                    if question.get("questionId"):
                        effective["questionId"] = str(question["questionId"])
                    if tool == "vrcforge_call_user" and (summary := project_user_action_summary(question.get("userActionSummary"))):
                        effective["userActionSummary"] = summary
                    break
        # Process controls return a snapshot of the target process. Its lifetime
        # belongs to the original launch, including after stdin is delivered.
        running_state = "" if tool == "vrcforge_shell_process" else _running_state(raw_result)
        shell_poll = raw_result.get("pollTarget") if kind == "shell" and isinstance(raw_result, Mapping) else None
        if shell_poll and running_state:
            running_state = "polling"
            effective.update(nextAction=shell_poll, status="pending")
        observation = runtime_observation_receipt(raw_result)
        job = job_receipt(raw_result)
        if outcome_status == "pending" and job:
            running_state = "polling"
        # An attributed send completes when the target mailbox accepts it.
        # Reading a follow-up reports its state without itself becoming a job.
        if tool in {"vrcforge_send_message", "vrcforge_read_conversation", "vrcforge_read_subagent"} or (
            tool in SUB_AGENT_TASK_TOOLS and _field_value(raw_result, "background") is True
        ):
            running_state = ""
        elif tool == "vrcforge_followup_task" and running_state:
            running_state = "polling"
        if outcome_status in {"failed", "not_executed", "denied", "rollback_failed"}:
            lifecycle = "failed"
        elif outcome_status in INCOMPLETE_OPERATION_STATES:
            lifecycle = outcome_status
        elif outcome_status in {"awaiting_approval", "needs_user_action"}:
            lifecycle = "needs_user_action"
        elif running_state:
            lifecycle = "running"
        elif outcome_status == "pending":
            lifecycle = "pending"
        else:
            lifecycle = "completed"
        previous = self._actions.get(action_id)
        attempts = int((previous or {}).get("attempts") or 0) + 1
        record = {
            "actionId": action_id,
            "kind": _bounded_text(kind, 32),
            "tool": _bounded_text(tool, 160),
            "status": lifecycle,
            "attempts": attempts,
            "outcome": effective,
        }
        if native_read_identity:
            record["_readSemanticId"], record["_readReceiptId"] = native_read_identity
        if isinstance(arguments, Mapping) and type(effective.get("hasMore")) is bool:
            for key in ("source", "uri", "sourceId", "resourceUri", "query", "textSearch"):
                if key in arguments:
                    target[key] = copy.deepcopy(arguments[key])
        if target:
            record["target"] = target
        transaction = _write_transaction_from_execution(
            raw_result,
            task_id=self.task_id,
            session_id=self.session_id,
            action_id=action_id,
            kind=_bounded_text(kind, 32),
            tool=_bounded_text(tool, 160),
        )
        if transaction is not None:
            record["writeTransaction"] = transaction
        if pre_provider:
            record["preProvider"] = True
        if running_state:
            record["runtimeStatus"] = running_state
        if tool == "vrcforge_shell_process":
            observe_process(self._actions.values(), record, arguments, _mapping_views(raw_result),
                            self._requirements.values(), _shell_exit_receipt)
        if tool in {"vrcforge_followup_task", "vrcforge_read_conversation"}:
            receipt = next((view for view in _mapping_views(raw_result)
                            if view.get("chatId") and view.get("clientTurnId")), None)
            if receipt is not None:
                identity = {key: receipt[key] for key in ("chatId", "clientTurnId")}
                status = receipt.get("status")
                if tool == "vrcforge_followup_task" and running_state:
                    record["_conversationFollowup"] = identity
                elif tool == "vrcforge_read_conversation":
                    completed = receipt.get("completed") is True and status == "completed" and not receipt.get("reply")
                    failed = status in {"failed", "cancelled", "interrupted", "result_unavailable"}
                    delivered = receipt.get("replyDelivered") is True and not failed
                    if completed or delivered or failed:
                        for prior in self._actions.values():
                            if (
                                prior.get("tool") == "vrcforge_followup_task"
                                and prior.get("status") == "running"
                                and prior.get("_conversationFollowup") == identity
                            ):
                                prior.update(status="completed" if completed or delivered else "failed",
                                             runtimeStatus=receipt.get("executionStatus") or status,
                                             completionReadActionId=action_id,
                                             **({"targetTaskStatus": receipt["taskStatus"]}
                                                if isinstance(receipt.get("taskStatus"), str) else {}))
                                if failed:
                                    prior["outcome"] = {**prior["outcome"], "status": "failed",
                                                        "summary": f"The target follow-up is {status}."}
        if job and not observation:
            job_id = job.get("jobId", job.get("job_id"))
            if _status(job.get("status")) in TERMINAL_JOB_STATUSES and outcome_status in {"done", "ok", "empty", "truncated", "failed"} | INCOMPLETE_OPERATION_STATES:
                for prior in self._actions.values():
                    if (isinstance(prior.get("outcome"), Mapping)
                            and prior["outcome"].get("jobId") == job_id and prior.get("status") == "running"):
                        prior_outcome = prior["outcome"]
                        if prior_outcome.get("failureLayer") == "unity_core_job_polling" and prior.get("tool") == "vrcforge_import_outfit_package":
                            observed_status = observed_import_job_status(raw_result, tool, arguments, prior_outcome.get("nextAction"))
                            if kind != "skill" or not observed_status:
                                continue
                            # This job covers one package. Refresh, subsequent packages,
                            # and the original approval's recovery remain independently owned.
                            prior["status"] = "partial" if lifecycle == "completed" else lifecycle
                            prior_outcome.update(status=prior["status"], jobStatus=observed_status)
                            prior_outcome.pop("nextAction", None)
                        else:
                            prior["status"] = lifecycle
                            if prior.get("kind") == "write" and lifecycle == "completed":
                                prior["outcome"] = {**effective, "status": "done"}
                            else:
                                prior["outcome"] = effective
                        prior["completionReadActionId"] = action_id
                        prior.pop("runtimeStatus", None)
        if observation and tool in {"vrcforge_start_runtime_observation", "vrcforge_get_runtime_observation"}:
            identity = {key: observation[key] for key in ("jobId", "avatarPath", "coreIdentity")}
            record["_runtimeObservation"] = identity
            # The Core receipt describes the job. The read envelope can be
            # truncated because it describes how much frame detail was returned.
            verified_completion = verified_observation_completion(observation)
            cancelled_completion = outcome_status == "cancelled" and observation.get("status") in {"partial", "cancelled", "canceled"}
            failed_completion = outcome_status in {"failed", "partial", "unknown", "not_executed", "rollback_failed"} and observation.get("status") in {"partial", "failed", "unknown", "timeout"}
            if tool == "vrcforge_get_runtime_observation" and (verified_completion or cancelled_completion or failed_completion):
                for prior in self._actions.values():
                    if (prior.get("tool") == "vrcforge_start_runtime_observation"
                            and prior.get("status") == "running"
                            and prior.get("_runtimeObservation") == identity):
                        terminal_status = "completed" if verified_completion else ("cancelled" if cancelled_completion else "failed")
                        prior_outcome = dict(effective)
                        if verified_completion:
                            for key in PAGE_PROGRESS_FIELDS:
                                prior_outcome.pop(key, None)
                            if outcome_status == "truncated":
                                prior_outcome.pop("next", None)
                            if prior.get("kind") == "write":
                                prior_outcome["status"] = "done"
                            elif outcome_status == "truncated":
                                prior_outcome["status"] = "ok"
                        prior.update(status=terminal_status, runtimeStatus=terminal_status, outcome=prior_outcome,
                            completionReadActionId=action_id)
        if kind == "write" and effective.get("status") == "done":
            if binding := core_action_binding(tool, _mapping_views(raw_result)):
                effective["coreActionBinding"] = binding
                self._bind_opened_core_process(record)
        if kind == "skill" and tool == "vrcforge_core_upgrade_status" and isinstance(arguments, Mapping):
            receipt = next((r for r in _mapping_views(raw_result)
                            if r.get("schema") == "vrcforge.core_upgrade_status.v1"), None)
            if (receipt and receipt.get("projectPath")
                    and normcase(normpath(receipt["projectPath"])) == normcase(normpath(str(arguments.get("projectPath") or "")))
                    and (receipt.get("installedAt") or "") == (arguments.get("installedAt") or "")):
                self._record_core_readiness(record, receipt)
        child_results.observe(self._actions, record, raw_result, arguments)
        menu_receipts.record_invocation(record)
        if import_job or tool in {import_receipts.IMPORT, import_receipts.REFRESH}:
            views = () if import_job else _mapping_views(raw_result)
            import_receipts.observe_import(self._actions.values(), record, views, import_job)
        self._restored_actions.discard(action_id)
        self._actions[action_id] = record
        self._latest_action_id = action_id
        page = self._remember_pagination_receipt(action_id, raw_result, effective) if kind == "skill" else None
        continuation_source_key = None
        # A continuation advances the same read obligation. Preserve every
        # page's original status, and move exact requirements onto the page
        # the tool actually requested, including intermediate partial pages.
        if kind == "skill" and outcome_status in {"ok", "truncated", "empty", "partial"}:
            for prior in reversed(list(self._actions.values())):
                if prior is record or prior["kind"] != kind or prior.get("continuedBy"):
                    continue
                previous = prior["outcome"]
                continuation = previous.get("nextRequest") or previous.get("nextAction")
                if (previous.get("hasMore") is not True or not isinstance(continuation, Mapping)
                        or continuation.get("tool") != tool or not isinstance(continuation.get("arguments"), Mapping)):
                    continue
                expected = continuation["arguments"]
                if reader_target is not None:
                    if retained_result_position(expected) != reader_target:
                        continue
                elif _action_identity_arguments(expected) != _action_identity_arguments(arguments):
                    continue
                prior["continuedBy"] = action_id
                prior_page = self._pagination_receipts.get(prior["actionId"], {})
                continuation_source_key = continuation_source_key or prior_page.get("sourceKey")
                for requirement in self._requirements.values():
                    if requirement.get("actionId") == prior["actionId"]:
                        requirement["actionId"] = action_id
        if page is not None:
            if continuation_source_key is not None:
                page["sourceKey"] = continuation_source_key
            elif reader_target is not None or isinstance(page.get("nextRequest"), Mapping):
                page["sourceKey"] = f"page:{action_id}"
        views = _mapping_views(raw_result)
        corrected_ids = []
        if tool == scene_save_receipts.TOOL and kind == "write":
            corrected_ids = scene_save_receipts.observe(self._actions.values(), record, views)
        elif kind == "shell" and correction_id and lifecycle == "completed" and effective.get("exitCode") == 0:
            prior = self._actions.get(correction_id)
            if (prior and prior["kind"] == kind and prior["tool"] == tool and prior["status"] == "failed"
                    and finished_shell_failure(prior["outcome"]) and not self._requires_execution_resolution(prior)
                    and not completion_feedback.unresolved_observation(
                        prior, self._requirements.values(), self._requirement_matched)):
                corrected_ids.append(correction_id)
        elif lifecycle == "completed" and outcome_status in {"ok", "empty", "truncated"}:
            corrected_ids = correction_candidates
        corrected_ids.extend(observe_write(self._actions.values(), record, arguments, views, canonical_action_id))
        self._supersede(corrected_ids, action_id)
        if tool == "vrcforge_capture_multi_screenshot" and lifecycle == "completed":
            self._remember_managed_visual_capture(action_id)
        result = dict(record)
        if correction_id in corrected_ids:
            result["correctedActionId"] = correction_id
        if corrected_ids:
            result["correctedActionIds"] = corrected_ids
        return result

    def _supersede(self, corrected_ids, action_id):
        for previous_id in corrected_ids:
            self._actions[previous_id].update(status="superseded", supersededBy=action_id)
            for requirement in self._requirements.values():
                if requirement.get("actionId") == previous_id:
                    requirement["actionId"] = action_id

    def _bind_opened_core_process(self, action):
        binding = action["outcome"].get("coreActionBinding") or {}
        if "processId" not in binding:
            return
        for key, requirement in list(self._requirements.items()):
            expected = requirement.get("target") or {}
            if (requirement["verificationProfile"] == "core_upgrade_ready"
                    and expected.get("projectPath") == binding["projectPath"]
                    and expected.get("processId") != binding["processId"]):
                del self._requirements[key]
                self.require_action(kind="skill", tool=requirement["tool"], verification_profile="core_upgrade_ready",
                                    target={**expected, "processId": binding["processId"]})

    def _record_core_readiness(self, record, receipt):
        project = normcase(normpath(receipt["projectPath"]))
        install = process = None
        for action in self._actions.values():
            binding = action["outcome"].get("coreActionBinding") or {}
            if binding.get("projectPath") != project:
                continue
            if "installedAt" in binding:
                install = action
            elif "processId" in binding:
                process = action
        inherited = [r for r in self._requirements.values()
                     if r["verificationProfile"] == "core_upgrade_ready"
                     and r.get("target", {}).get("projectPath") == project]
        if install:
            expected = dict(install["outcome"]["coreActionBinding"])
        elif inherited:
            expected = dict(inherited[-1]["target"])
        elif process:
            expected = {"projectPath": project, "installedAt": ""}
        else:
            return  # An independent health query does not introduce an installation obligation.
        if process:
            expected["processId"] = process["outcome"]["coreActionBinding"]["processId"]
        for previous in inherited:
            if previous["target"] != expected:
                del self._requirements[previous["requirementId"]]
        self.require_action(kind="skill", tool=record["tool"], verification_profile="core_upgrade_ready", target=expected)
        observed = ready_process_binding(receipt)
        if (record["status"] != "completed" or not observed
                or any(observed.get(k) != v for k, v in expected.items())):
            return
        record["outcome"]["coreReadyBinding"] = observed
        for action in (install, process):
            if action:
                action.setdefault("completionReadActionId", record["actionId"])

    def require_action(
        self,
        *,
        kind: str,
        tool: str,
        arguments: Any | None = None,
        action_id: str = "",
        verification_profile: str = "",
        inherited: bool = False,
        generation: int = 0,
        target: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        default = _TOOL_DEFAULT_VERIFICATION_PROFILE.get(
            str(tool or "").strip(), "canonical_tool_result" if _status(kind) == "skill" else "",
        )
        # A tool's edit readback does not implicitly request a separate save.
        effective_profile = _bounded_text(verification_profile, 80) or ("" if default in scene_save_receipts.PROFILES else default)
        requirement = _bounded_requirement(
            {
                "kind": kind,
                "tool": tool,
                "actionId": _bounded_text(action_id, 80) or (
                    canonical_action_id(kind, tool, arguments)
                    if arguments is not None
                    else ""
                ),
                "verificationProfile": effective_profile,
                "target": target if target is not None else action_target(arguments),
            }
        )
        if requirement is None:
            raise ValueError("task requirement requires kind and tool")
        self._requirements[requirement["requirementId"]] = requirement
        if inherited:
            self._inherited_obligations[requirement["requirementId"]] = max(
                0, min(int(generation), 1000)
            )
        else:
            self._inherited_obligations.pop(requirement["requirementId"], None)
        return dict(requirement)

    def activate_skill_policy(
        self,
        *,
        name: str,
        scope: Any = "",
        allowed_tools: Any = None,
        disallowed_tools: Any = None,
        recommended_tools: Any = None,
        permission_mode: Any = "",
        source: Any = None,
    ) -> dict[str, Any]:
        self._skill_context = _bounded_skill_context({"name": name, "scope": scope, "source": source})
        guard = {"name": name, "permissionMode": permission_mode, "disallowedTools": disallowed_tools}
        self._skill_policy = _bounded_skill_policy({
            "name": name, "permissionMode": permission_mode,
            "recommendedTools": recommended_tools or allowed_tools,
            "activeGuards": [*self._skill_policy.get("activeGuards", ()), guard],
        })
        return self.skill_policy_snapshot()

    def skill_policy_snapshot(self) -> dict[str, Any]:
        return copy.deepcopy(self._skill_policy)

    def skill_policy_block_reason(self, tool: Any, *, is_write: bool | None = None) -> str:
        if isinstance(tool, str):
            tool = _bounded_text(tool, 160)
        return tool_block_reason(self._skill_policy, tool, is_write=is_write)

    def exit_skill(self, *, name: str, reason: str) -> dict[str, Any]:
        active = str(self._skill_policy.get("name") or "")
        if not active:
            return {"ok": True, "skillScopeStatus": "inactive", "name": "",
                    "reason": _bounded_text(reason, 600), "completionVerified": False,
                    "message": "当前没有激活的Skill，无需退出，可继续收尾。"}
        guards = self._skill_policy.get("activeGuards", ())
        current = self._skill_context.get("name")
        if name != current and not any(guard["name"] == name for guard in guards):
            raise ValueError("The exact active Skill name is required.")
        reason = _bounded_text(reason, 600)
        if not reason:
            raise ValueError("A Skill exit reason is required.")
        if any(action.get("status") in {"running", "needs_user_action"} for action in self._actions.values()):
            raise ValueError("Resolve the pending task action before leaving Skill scope.")
        remaining = [guard for guard in guards if guard["name"] != name]
        if current == name:
            self._skill_context = _bounded_skill_context(remaining[-1]) if remaining else {"status": "inactive"}
        self._skill_policy = _bounded_skill_policy({
            "name": self._skill_context.get("name"),
            "recommendedTools": self._skill_policy.get("recommendedTools") if current != name else [],
            "activeGuards": remaining,
        })
        return {"ok": True, "skillScopeStatus": "exited", "name": name,
                "reason": reason, "completionVerified": False,
                "message": "Left the named Skill. Other guards, permissions and task evidence remain in effect."}

    def planner_projection(self) -> dict[str, Any]:
        return {
            "schema": TASK_LOOP_SCHEMA,
            "taskId": self.task_id,
            "objective": _bounded_text(self.objective, None),
            "actions": [dict(item) for item in self._actions.values()],
            "requirements": [dict(item) for item in self._requirements.values()],
            "skillPolicy": self.skill_policy_snapshot(),
            "skillContext": dict(self._skill_context) or {"status": "inactive"},
        }

    def pending_child_reads(self):
        return child_results.pending_reads(self._actions.values())

    def completed_action_ids(self) -> list[str]:
        return [
            str(action.get("actionId") or "")
            for action in self._actions.values()
            if self._action_completion_confirmed(action)
        ]

    @staticmethod
    def _action_completion_confirmed(action: Mapping[str, Any]) -> bool:
        if _status(action.get("status")) != "completed":
            return False
        if receipt := action.get("childReceipt"):
            return receipt["status"] == "completed"
        if action.get("kind") == "write":
            outcome = action.get("outcome") or {}
            if action.get("tool") == menu_receipts.TOOL and outcome.get("resultVerification") == "pending":
                return False
            return _status(outcome.get("status")) in {"done", "ok", ""}
        return True

    def _requirement_matched(self, requirement: Mapping[str, Any], *, actions=None) -> bool:
        candidates = self._actions.values() if actions is None else actions
        required_action_id = str(requirement.get("actionId") or "")
        if requirement.get("verificationProfile") == "core_upgrade_ready":
            expected = requirement.get("target") or {}
            if not expected.get("projectPath") or not (expected.get("installedAt") or expected.get("processId")):
                return False
            return any(action["tool"] == requirement["tool"] and self._action_completion_confirmed(action)
                       and all((action["outcome"].get("coreReadyBinding") or {}).get(k) == v
                               for k, v in expected.items()) for action in candidates)
        def verified(action):
            if scene_save_receipts.awaiting_persistence(action, requirement):
                return False
            if action.get("childReceipt") and action["tool"] in SUB_AGENT_TASK_TOOLS:
                action = self._actions.get(action.get("completionReadActionId"), {})
            return self._action_completion_confirmed(action)

        return any(
            verified(action)
            and (
                (
                    str(requirement.get("kind") or "") == "action"
                    and str(requirement.get("tool") or "") == "*"
                )
                or (
                    str(action.get("kind") or "") == str(requirement.get("kind") or "")
                    and str(action.get("tool") or "") == str(requirement.get("tool") or "")
                )
            )
            and (not requirement.get("target") or action.get("target") == requirement["target"])
            and (
                not required_action_id
                or str(action.get("actionId") or "") == required_action_id
                or action.get("_readSemanticId") == required_action_id
            )
            for action in candidates
        )

    def has_unmet_requirements(self) -> bool:
        return any(not self._requirement_matched(item) for item in self._requirements.values())

    @staticmethod
    def _finished_without_commit(action):
        outcome = action.get("outcome") or {}
        return (action["status"] == "failed" and outcome.get("status") == "failed"
                and outcome.get("committed") is False and not action.get("writeTransaction")
                and not outcome.get("checkpointRecoveryRequired") and not outcome.get("requestMayHaveCommitted")
                and not outcome.get("temporaryCleanupRequired"))

    def reconcile_shell_approvals(self, read_outcomes, *, recover=False) -> None:
        """Only the owning transaction can confirm a yielded approved Shell write."""
        pending = pending_shell_approvals(self._actions.values(), self.session_id)
        if not pending:
            return
        for action_id, settled in read_outcomes(self.session_id, self.task_id, pending, recover=recover).items():
            action = self._actions[action_id]
            status = _status(settled.get("status"))
            if status in {"ok", "done", "failed"} | INCOMPLETE_OPERATION_STATES:
                action.update(status="completed" if status in {"ok", "done"} else status,
                              outcome=_bounded_outcome(settled))
                action.pop("runtimeStatus", None)

    def pending_receipts(self) -> list[dict[str, Any]]:
        """Keep live operation identities for the existing poll and reconciliation paths."""
        receipts = []
        for action in self._actions.values():
            status, outcome = action["status"], action["outcome"]
            if action["kind"] == "shell" and outcome.get("status") == "awaiting_approval" and outcome.get("approvalId"):
                receipts.append(dict(action))
            elif status == "running" or any(scene_save_receipts.awaiting_persistence(action, requirement)
                                          for requirement in self._requirements.values()):
                receipts.append(dict(action))
            elif action["kind"] == "write" or self._requires_execution_resolution(action):
                if status in {"pending", "unknown", "partial", "rollback_failed"} or (
                    status == "failed" and outcome.get("status") != "denied"
                    and self._requires_execution_resolution(action) and not self._finished_without_commit(action)
                ):
                    receipts.append(dict(action))
            elif status == "pending" and outcome.get("persistenceState") == "unknown" and outcome.get("safeToRetry") is False:
                receipts.append(dict(action))
        return receipts

    def resume_pending_task(self, task: Mapping[str, Any]) -> None:
        # Only completion evidence crosses this boundary. Approval, permission,
        # budget and Stop ownership remain with the current invocation.
        for item in task.get("receipts", ()):
            if action := _bounded_action(item):
                self._actions[action["actionId"]] = action
                self._restored_actions.add(action["actionId"])
        for item in task.get("obligations", ()):
            self.require_action(kind=item["kind"], tool=item["tool"], action_id=item.get("actionId", ""),
                                verification_profile=item.get("verificationProfile", ""),
                                inherited=True, generation=item.get("generation", 0), target=item.get("target"))

    def pending_task(self, plan, objective, prior_task):
        """Keep the owner of unresolved work separate from the turn reporting on it."""
        receipts = self.pending_receipts()
        obligations = self.pending_obligations()
        end = plan.get("nextStep")
        if end == "done":
            reported = (plan.get("task") or {}).get("unconfirmedActions", {})
            receipts = [item for item in receipts if item["actionId"] not in reported]
        elif end == "cancelled":
            objective = ""
            if not receipts:
                obligations = []
        task_id = self.task_id
        paused = end in {"paused", "context_compaction_required"}
        if prior_task and not (obligations or receipts or paused) and end != "cancelled":
            # Matching evidence may settle prior work without importing it as a new instruction.
            obligations = [item for item in prior_task.get("obligations", ()) if not self._requirement_matched(item)]
            if obligations and not objective:
                task_id = prior_task.get("taskId", "")
        return {"task_id": task_id if obligations or receipts or objective or paused else "",
                "obligations": obligations, "receipts": receipts, "objective": objective}

    def pending_obligations(self) -> list[dict[str, Any]]:
        """Carry unmet requirements with their original identity, without replaying history."""
        obligations = []
        required_ids = set()
        for requirement in self._requirements.values():
            if self._requirement_matched(requirement):
                continue
            if requirement.get("tool") in {"vrcforge_ask_user", "vrcforge_call_user"}:
                action = self._actions.get(requirement.get("actionId"))
                if (action and action.get("tool") == requirement["tool"]
                        and _status(action.get("status")) in {"needs_user_action", "awaiting_approval"}
                        and (action.get("outcome") or {}).get("questionId")):
                    # The question service owns the open card and its answer.
                    # Handing this occurrence to a fresh turn would request a second card.
                    continue
            inherited_generation = self._inherited_obligations.get(
                str(requirement.get("requirementId") or "")
            )
            generation = 0 if inherited_generation is None else inherited_generation + 1
            action_id = requirement.get("actionId")
            action = self._actions.get(action_id, {})
            if action_id:
                required_ids.add(action_id)
            obligations.append({
                "kind": requirement["kind"], "tool": requirement["tool"],
                "verificationProfile": requirement.get("verificationProfile", ""),
                "generation": generation,
                **({"actionId": action.get("_readSemanticId") or action_id} if action_id else {}),
                **({"target": copy.deepcopy(requirement["target"])} if requirement.get("target") else {}),
            })
        for action_id, action in self._actions.items():
            outcome = action["outcome"]
            if outcome.get("status") == "awaiting_approval" and outcome.get("approvalId"):
                continue
            if (action.get("kind") == "shell" and finished_shell_failure(outcome)
                    and not self._requires_execution_resolution(action)
                    and not completion_feedback.unresolved_observation(
                        action, self._requirements.values(), self._requirement_matched)):
                # Keep a settled process error in history for the model to correct,
                # but do not turn an optional probe into a required retry next turn.
                continue
            if action_id in required_ids or not (
                action["status"] == "failed" or action["status"] == "needs_user_action" and action["kind"] == "write"
            ) or not self.action_blocks_completion(action_id):
                continue
            target = action.get("target")
            obligations.append({
                "kind": action["kind"], "tool": action["tool"], "verificationProfile": "", "generation": 0,
                **({"target": copy.deepcopy(target)} if target else {}),
                **({"actionId": action.get("_readSemanticId") or action_id}
                   if not target or action.get("_readSemanticId") or self._requires_execution_resolution(action) else {}),
            })
        return obligations

    def historical_steps(self) -> list[dict[str, Any]]:
        """Project only bounded action identity for a resumed Runtime turn."""

        steps: list[dict[str, Any]] = []
        for action in self._actions.values():
            lifecycle = _status(action.get("status"))
            outcome = action.get("outcome")
            outcome_status = (
                _status(outcome.get("status"))
                if isinstance(outcome, Mapping)
                else ""
            )
            status = outcome_status if lifecycle == "superseded" else lifecycle
            step = {
                "index": len(steps),
                "kind": _bounded_text(action.get("kind"), 32),
                "tool": _bounded_text(action.get("tool"), 160),
                "status": status,
                "actionId": _bounded_text(action.get("actionId"), 80),
                "historical": True,
            }
            if action.get("preProvider") is True:
                step["preProvider"] = True
            steps.append(step)
        return steps

    def snapshot(self, status_override: str = "") -> dict[str, Any]:
        statuses = {
            str(item.get("status") or "")
            for action_id, item in self._actions.items()
            if _status(item.get("status")) != "superseded"
            and (item.get("status") != "failed" or self.action_blocks_completion(action_id))
        }
        if "cancelled" in statuses:
            status = "cancelled"
        elif "needs_user_action" in statuses:
            status = "needs_user_action"
        elif "running" in statuses:
            status = "running"
        elif "failed" in statuses:
            status = "failed"
        elif statuses == {"completed"} and self.completed_action_ids():
            status = "completed" if self._requirements and not self.has_unmet_requirements() else "unconfirmed"
        else:
            status = "planning"
        return {
            **self.planner_projection(),
            "status": _bounded_text(status_override, 40) or status,
        }

    def has_running_actions(self) -> bool:
        return any(_status(action.get("status")) == "running" for action in self._actions.values())

    def reconcile_write_notice(self, notice: Mapping[str, Any]) -> tuple[str, dict] | None:
        status = notice.get("autoReconcileStatus")
        if (status not in {"done", "not_executed"} or notice.get("status") not in {status, "verified_by_evidence"}
                or not notice.get("executionId") or not notice.get("readback")):
            return None
        for action_id, action in self._actions.items():
            previous = action["outcome"]
            if (action["kind"] != "write" or action["status"] != "unknown"
                    or action["tool"] != notice.get("targetTool")
                    or previous.get("executionId") != notice["executionId"]):
                continue
            outcome = normalize_agent_tool_result({
                "ok": status == "done", "status": status, "readbackVerified": True,
                "executionId": notice["executionId"], "readback": notice["readback"],
                "summary": notice.get("what"), "checkpointRecoveryRequired": False,
                **({"checkpointId": previous["checkpointId"]} if previous.get("checkpointId") else {}),
            }, write=True, fallback_summary="Read back the affected write.")
            action.update(status="completed" if status == "done" else "failed", outcome=_bounded_outcome(outcome))
            return action_id, action["outcome"]
        return None

    def action_blocks_completion(self, action_id: str) -> bool:
        """A failed observation is history unless it blocks an actual obligation."""
        action = self._actions.get(action_id)
        if action is None:
            return True
        status = _status(action.get("status"))
        if status in {"completed", "superseded"}:
            return False
        if status != "failed":
            return True
        finished_without_commit = self._finished_without_commit(action)
        if not finished_without_commit and self._requires_execution_resolution(action):
            return True
        outcome = action.get("outcome") or {}
        if action.get("kind") == "write":
            if not finished_without_commit and not rejected_write_proposal(outcome):
                return True
        elif action.get("kind") == "shell":
            if not shell_not_executed(outcome):
                if not finished_shell_failure(outcome) or self._requires_execution_resolution(action):
                    return True
                if not (self._requirements and not self.has_unmet_requirements()) and not self._later_evidence(action_id):
                    return True
        elif action.get("kind") != "skill":
            return True
        return completion_feedback.unresolved_observation(action, self._requirements.values(), self._requirement_matched)

    def _later_evidence(self, action_id):
        # A later observation can support a report even without a completion
        # claim. Explicit requirements and execution uncertainty still decide
        # whether the failed command itself needs resolution.
        for key, row in reversed(self._actions.items()):
            if key == action_id:
                break
            if not row["tool"].startswith("vrcforge_progress_") and self._action_completion_confirmed(row):
                return True
        return False

    def _remember_pagination_receipt(self, action_id: str, raw_result: Any, outcome: Mapping[str, Any]) -> dict[str, Any] | None:
        # Use the same receipt route as the tool outcome. Prefer a page agreeing
        # with the canonical hasMore flag when an envelope has multiple views.
        pages = read_page_views(raw_result) if isinstance(raw_result, Mapping) else ()
        has_more = outcome.get("hasMore")
        page = next((view for view in pages if type(view.get("hasMore")) is bool
                     and (type(has_more) is not bool or view["hasMore"] is has_more)), outcome)
        facts = {
            key: page[key]
            for key in ("hasMore", "remainingPages", "pageCount", "currentPage",
                        "offset", "textOffset", "returnedItems", "totalItems", "nextRequest", "nextCursor", "cursor",
                        "nextOffset", "nextTextOffset", "nextPage", "nextPageTextOffset")
            if key in page
        }
        if page.get("schema") == RETAINED_RESULT_PAGE_SCHEMA and page.get("ok") is True:
            facts.update({key: page[key] for key in ("sourceTool", "sourceStep", "jsonPointer") if key in page})
            if type(page.get("textOffset")) is int and type(page.get("textTotalChars")) is int:
                chunk = page.get("text")
                items = page.get("items")
                if isinstance(items, list) and len(items) == 1 and isinstance(items[0], Mapping):
                    chunk = items[0].get("value")
                if isinstance(chunk, str):
                    facts.update(textLength=len(chunk), totalChars=page["textTotalChars"])
        if facts:
            self._pagination_receipts[action_id] = facts
            return facts
        self._pagination_receipts.pop(action_id, None)
        return None

    def pagination_display(self, action_id: str) -> dict[str, Any] | None:
        """Project page metadata for a tool row without returning the cursor or payload."""
        page = self._pagination_receipts.get(action_id, {})
        if type(page.get("hasMore")) is not bool:
            return None
        display = {"hasMore": page["hasMore"]}
        text_offset = page.get("textOffset")
        if type(text_offset) is int and text_offset >= 0:
            display["offset"] = text_offset
            for key in ("textLength", "totalChars"):
                value = page.get(key)
                if type(value) is int and value >= 0:
                    display[key] = value
        else:
            for key in ("offset", "returnedItems", "totalItems"):
                value = page.get(key)
                if type(value) is int and value >= 0:
                    display[key] = value
        if source_key := page.get("sourceKey"):
            display["sourceKey"] = source_key
        if page["hasMore"] and (remaining := self._remaining_pagination_pages(page)) is not None:
            display["remainingPages"] = remaining
        return display

    @staticmethod
    def _remaining_pagination_pages(page: Mapping[str, Any]) -> int | None:
        remaining = page.get("remainingPages")
        if type(remaining) is int and remaining > 0:
            return remaining
        total, current = page.get("pageCount"), page.get("currentPage")
        if type(total) is int and type(current) is int and 0 < current < total:
            return total - current
        return None

    @staticmethod
    def _pagination_cursor_and_remaining(result: Mapping[str, Any], outcome: Mapping[str, Any]) -> tuple[Any, int | None] | None:
        sources = [source for source in (result, outcome) if isinstance(source, Mapping)]
        if any(source.get("hasMore") is False for source in sources):
            return None
        has_more = any(source.get("hasMore") is True for source in sources)
        next_req = next((source.get("nextRequest") for source in sources if isinstance(source.get("nextRequest"), Mapping)), None)
        cursor = None
        for source in sources:
            for key in ("nextCursor", "cursor", "nextTextOffset", "nextOffset", "nextPage", "nextPageTextOffset"):
                val = source.get(key)
                if val not in (None, ""):
                    cursor = val
                    break
            if cursor is not None:
                break
        if cursor is None and isinstance(next_req, Mapping):
            req_args = next_req.get("arguments") if isinstance(next_req.get("arguments"), Mapping) else next_req
            if isinstance(req_args, Mapping):
                for key in ("cursor", "nextCursor", "textOffset", "offset", "page"):
                    val = req_args.get(key)
                    if val not in (None, ""):
                        cursor = val
                        break
        if not has_more and cursor is None and next_req is None:
            return None

        remaining_pages = next((count for source in sources
                                if (count := AgentTaskLoop._remaining_pagination_pages(source)) is not None), None)
        return cursor, remaining_pages

    def unfinished_pagination_info(self, *, settled: bool = False) -> dict[str, Any] | None:
        """Return unread pagination info for the newest uncontinued read action, if any."""
        closed_sources = []
        settled_write = False
        for action in reversed(list(self._actions.values())):
            tool_name = str(action.get("tool") or "")
            # A ranked tool search is a shortlist, not a source that must be read to the end.
            if action.get("continuedBy") or tool_name == "vrcforge_load_internal_tool_block":
                continue
            status = _status(action.get("status"))
            if status in {"superseded", "failed", "cancelled"}:
                continue
            outcome = action.get("outcome") if isinstance(action.get("outcome"), Mapping) else {}
            inner_result = self._pagination_receipts.get(action["actionId"], {})
            if isinstance(outcome.get("readback"), Mapping) and not inner_result:
                inner_result = outcome
            # A verified write closes the investigation phase for optional reads.
            # Explicit read requirements and the page receipts themselves survive.
            if (settled and action.get("kind") == "write" and self._action_completion_confirmed(action)
                    and (outcome.get("verification") or {}).get("state") == "passed"):
                settled_write = True
            # Ignore in-progress async job polls; this only checks paged reads.
            if status == "running" or action.get("runtimeStatus") == "polling":
                continue
            target = action.get("target")
            source = (tool_name, target)
            info = self._pagination_cursor_and_remaining(inner_result, outcome)
            if info is None:
                # The retained reader has distinct projections, fields and filters
                # on the same tool target. Only its exact continuation may close
                # the progress associated with that position.
                if tool_name and tool_name != RESULT_READER_TOOL and target and any(
                    src.get("hasMore") is False for src in (inner_result, outcome) if isinstance(src, Mapping)
                ):
                    closed_sources.append(source)
                continue
            if source in closed_sources:
                continue
            if settled_write and not any(self._requirement_matched(req, actions=(action,))
                                         for req in self._requirements.values()):
                continue
            cursor, remaining_pages = info
            next_req = next(
                (src.get("nextRequest") for src in (inner_result, outcome) if isinstance(src.get("nextRequest"), Mapping)),
                None,
            )
            return {
                "actionId": str(action.get("actionId") or ""),
                "tool": str(action.get("tool") or ""),
                "cursor": cursor,
                "nextRequest": dict(next_req) if isinstance(next_req, Mapping) else None,
                **({"remainingPages": remaining_pages} if remaining_pages is not None else {}),
                **{key: inner_result[key] for key in ("sourceKey", "sourceTool", "sourceStep", "jsonPointer")
                   if key in inner_result},
            }
        return None

    def unconfirmed_actions(self):
        return unconfirmed.unconfirmed_actions(self._actions.values(), self._restored_actions)

    def gate_terminal(self, plan: Mapping[str, Any], *, previous_receipts=None) -> dict[str, Any]:
        gated = dict(plan)
        next_step = _status(gated.get("nextStep"))
        if next_step in _TERMINAL_BYPASS_STEPS:
            gated["task"] = self.snapshot(next_step)
            return gated

        # A live user question is the current terminal boundary.  Older failed
        # receipts remain in the snapshot, but must not replace the prompt the
        # user can actually answer now.
        reported = self.unconfirmed_actions()
        actions = [a for key, a in self._actions.items() if key not in reported]
        running = [action for action in actions if _status(action.get("status")) == "running"]
        child_pending = any(action.get("tool") in SUB_AGENT_TASK_TOOLS for action in running)
        for item in reversed(actions):
            if (_status(item.get("status")) in {"needs_user_action", "awaiting_approval"}
                    and item.get("tool") in {"vrcforge_ask_user", "vrcforge_call_user"}):
                outcome = item["outcome"]
                return {
                    **pending_question_plan(
                        gated, outcome.get("summary") or "", outcome.get("questionId") or "",
                        user_action_summary=outcome.get("userActionSummary"),
                    ),
                    "task": self.snapshot(),
                }
        reported_write = None
        for action in actions:
            status = _status(action.get("status"))
            if status == "superseded":
                continue
            if status == "failed" and running:
                continue
            if status == "failed" and not self.action_blocks_completion(action["actionId"]):
                continue
            outcome = action.get("outcome")
            if status in {"pending", "partial", "unknown"}:
                # Parking for a child is not a completion claim. Keep the write for its parent's return.
                if child_pending:
                    continue
                claim = gated.get("completionClaim") or gated.get("completion_claim") or {}
                if status == "pending":
                    # Reportable readbacks were separated above. Unresolved
                    # dispatches and required checkpoint recovery still wait.
                    outcome = outcome if isinstance(outcome, Mapping) else {}
                    pending_write = (
                        _status(action.get("kind")) == "write"
                        or outcome.get("persistenceState") == "unknown"
                        and outcome.get("safeToRetry") is False
                    )
                    if not pending_write:
                        continue
                    next_action = outcome.get("nextAction")
                    next_step = outcome.get("next")
                    return {**gated, "nextStep": "paused", "continueLoop": False,
                            "completionClaim": {"satisfied": False},
                            "businessStatus": {
                                "code": "write_readback_pending",
                                "message": outcome.get("summary") or "The write is awaiting readback.",
                                **({"next": next_step} if next_step else {}),
                                **({"pollTarget": next_action} if isinstance(next_action, Mapping) else {}),
                            },
                            "completionGate": {"status": status, "reason": "write_readback_pending"},
                            "task": self.snapshot("paused")}
                # A reply without a success claim can report an uncertain
                # write, but cannot establish its result.
                if action.get("kind") == "write" and (not isinstance(claim, Mapping) or claim.get("satisfied") is not True):
                    reported_write = reported_write or action
                if not isinstance(claim, Mapping) or claim.get("satisfied") is not True:
                    continue
                if action.get("kind") != "write":
                    cited = claim.get("evidenceActionIds") or claim.get("evidence_action_ids") or []
                    if not isinstance(cited, list) or action.get("actionId") not in cited:
                        continue
            if status in {"failed", "needs_user_action", "awaiting_approval", "rolled_back", "partial", "unknown", "rollback_failed"} and isinstance(outcome, Mapping):
                replacement = completion_gate_plan(gated, outcome)
                if replacement is not None:
                    completion_feedback.attach_failure(replacement, action, outcome)
                    replacement["task"] = self.snapshot("failed" if status in {"partial", "unknown", "rollback_failed"} else "")
                    return replacement

        if running:
            return completion_feedback.running_plan(gated, running, child_pending, self.snapshot())

        if reported_write:
            return {**gated, "nextStep": "paused", "continueLoop": False,
                    "completionGate": {"status": reported_write["status"], "reason": "unresolved_write"},
                    "task": self.snapshot("paused")}

        claim = gated.get("completionClaim") or gated.get("completion_claim")
        if missing := child_results.missing_evidence(actions, claim, self._action_completion_confirmed):
            gated.pop("completion_claim", None)
            return {**gated, "nextStep": "paused", "continueLoop": False, "task": self.snapshot("paused"),
                    "reply": "", "summary": "", "publicMessages": [], "completionClaim": {"satisfied": False},
                    "completionGate": {"status": "pending", "reason": "child_result_missing", "child": missing}}
        gated["nextStep"] = "done"
        # The reply ends the turn. A successful step alone says nothing about
        # whether all the work the user requested has been performed.
        claim = claim if isinstance(claim, Mapping) else {}
        citations = completion_feedback.resolve_citations(
            claim, self._actions, previous_receipts, self._action_completion_confirmed,
        )
        if claim.get("satisfied") is False:
            completion_feedback.record_partial_result(gated, claim, self.snapshot("incomplete"))
        elif self.has_unmet_requirements() or (any(
                action["kind"] == "write" and action["status"] == "failed" for action in actions)
                and not self.completed_action_ids()):
            gated["task"] = self.snapshot("failed")
        elif reported or citations.get("unresolvedEvidenceActionIds") or citations.get("evidenceActionIds") == []:
            gated["task"] = self.snapshot("unconfirmed")
        else:
            # Citations identify evidence, not the scope of the assignment.
            # Only checks owned by this task can establish a verified result.
            gated["task"] = self.snapshot("completed" if self._requirements else "reported")
        gated["task"].update(citations)
        unconfirmed.attach_report(gated, reported)
        return gated
