"""Turn outcomes, handoff settlement and corrective failure classification."""
from __future__ import annotations

import os
from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Any, Mapping

from agent_runtime_event_projection import is_sub_agent_wait, project_runtime_turn_event, runtime_user_action_summary
from agent_task_loop import AgentTaskLoop, merge_provider_usage, pending_question_plan
from agent_tool_result_contract import completion_gate_plan
from backend.agent import completion_feedback, events as runtime_events, menu_receipts, parameter_receipts, unconfirmed
from backend.agent.cancellation import cancelled_runtime_plan
from backend.sessions.turn_history import without_dialogue
from backend.tasks import goal_recovery
from backend.common import values as backend_values
from backend.common.redaction import summarize_params
from backend.common.values import ensure_dict, summarize_text, utc_now_iso
from backend.compaction import handoff as compaction_handoff
from background_goal_runtime import classify_runtime_plan_outcome, classify_runtime_step_failure
from context_compaction import project_memory_evidence
from request_usage_reconciliation import reconcile_request_usage
from runtime_error_schema import PROVIDER_HARD_ERROR_CODES, runtime_turn_status
from stage1_atomic_writes import user_adjustment_receipt


_TURN_TERMINAL_STEP_MAP = {
    "done": "completed", "completed": "completed", "final": "completed",
    "cancelled": "cancelled", "canceled": "cancelled",
    "interrupted": "interrupted",
    "needs_user_action": "waiting_user", "paused": "waiting_user",
    "waiting_for_tool": "running",
    "output_length_limit": "waiting_user",
}


def terminal_turn_status(plan: Mapping[str, Any]) -> dict[str, Any]:
    """Keep business outcomes in the plan and hard errors in the error envelope."""
    plan = ensure_dict(plan)
    next_step = str(plan.get("nextStep") or "").strip().lower()
    hard_error = ensure_dict(plan.get("hardError"))
    error = hard_error if hard_error.get("code") in PROVIDER_HARD_ERROR_CODES else None
    status = _TURN_TERMINAL_STEP_MAP.get(next_step, "failed")
    if next_step == "done" and classify_runtime_plan_outcome(plan)[0] == "failed":
        status = "failed"
    return runtime_turn_status(status, error=error)


def user_adjustment_wait_plan(reason: str = "") -> dict[str, Any]:
    notice = reason or "The adjustment proxy is ready. Finish the manual adjustment, then send a new message."
    return {"planner": "runtime", "businessStatus": {"code": "user_adjustment_handoff", "message": notice},
            "continueLoop": False, "nextStep": "await_user_instruction",
            "completionClaim": {"satisfied": False},
            "completionGate": {"status": "awaiting_user", "reason": "user_adjustment_handoff"}}


def user_adjustment_stop_plan(cancellation: dict[str, Any]) -> dict[str, Any]:
    if (cancellation.get("subAgentCancelPartialFailure") or cancellation.get("failedSubAgentTaskIds")
            or cancellation.get("subAgentLookupFailed")):
        plan = user_adjustment_wait_plan(
            "Background work could not be confirmed stopped. Do not start manual adjustment yet; retry after resolving the stop failure."
        )
        plan["completionGate"]["reason"] = "user_adjustment_stop_unconfirmed"
        return plan
    return user_adjustment_wait_plan()


def accept_user_adjustment_receipt(
    sessions, cancel_owned_work, payload: Any, arguments: dict[str, Any], *, session_id: str,
    project_root: str, turn_id: str, client_turn_id: str,
) -> dict[str, Any] | None:
    receipt = user_adjustment_receipt(payload)
    if receipt is None or os.path.normcase(os.path.abspath(str(receipt["projectPath"]))) != os.path.normcase(os.path.abspath(project_root)):
        return None
    previous = sessions.user_adjustment(session_id, project_root)
    if receipt["operation"] != "user_adjustment_prepare":
        nested_arguments = ensure_dict(arguments.get("arguments")) or arguments
        if previous and previous["receipt"]["handoffId"] == nested_arguments.get("handoffId"):
            sessions.set_user_adjustment(session_id, project_root, {**previous, "closed": True})
        return None
    if receipt.get("status") != "awaiting_user" or receipt.get("commitState") != "committed":
        return None
    # Publish the barrier before cancellation callbacks can deliver late completions.
    sessions.set_user_adjustment(session_id, project_root, {
        "receipt": receipt, "arguments": arguments, "turnId": turn_id,
        "clientTurnId": client_turn_id, "closed": False,
    })
    cancellation = cancel_owned_work(session_id=session_id, turn_id=turn_id,
        client_turn_id=client_turn_id, reason="user_adjustment_handoff")
    handoff = sessions.user_adjustment(session_id, project_root)
    sessions.set_user_adjustment(session_id, project_root, {**handoff, "cancellation": cancellation})
    plan = user_adjustment_stop_plan(cancellation)
    plan["handoffId"] = receipt["handoffId"]
    plan["handoffCancellation"] = cancellation
    return plan


def runtime_step_failure_class(payload: Any) -> str:
    """Return one bounded failure class for a runtime tool step."""

    return classify_runtime_step_failure(payload)


def explicit_corrective_tool_failure(
    payload: Mapping[str, Any],
    outcome: Mapping[str, Any],
    *,
    action_kind: str,
) -> bool:
    """Allow one model correction for an explicit, pre-mutation tool failure.

    Tool routing and argument validation failures can carry their own recovery
    action even when the public ``retryable`` flag is false.  Re-feed only when
    the envelope proves that no mutation started; unknown or partial writes
    remain governed by the normal recovery path.
    """
    candidates: list[Mapping[str, Any]] = []

    def collect(value: Any, depth: int = 0) -> None:
        if depth > 5 or not isinstance(value, Mapping):
            return
        candidates.append(value)
        for key in ("result", "outcome", "error", "errorDetails", "diagnostics", "failureCause"):
            collect(value.get(key), depth + 1)

    collect(payload)
    collect(outcome)
    if not candidates:
        return False
    write_facts = {
        candidate.get("write")
        for candidate in candidates
        if isinstance(candidate.get("write"), bool)
    }
    declared_write = True if True in write_facts else False if write_facts == {False} else None
    has_next_action = any(
        bool(candidate.get("nextAction")) or bool(candidate.get("nextActions"))
        for candidate in candidates
    )
    if (action_kind == "write" or declared_write is True) and not has_next_action:
        return False
    failure_codes = {
        str(candidate.get("errorCode") or candidate.get("code") or "")
        .strip()
        .casefold()
        for candidate in candidates
    }
    if failure_codes & {
        "permission_denied",
        "authorization_scope_denied",
        "user_stop",
        "cancelled",
        "approval_denied",
        "checkpoint_recovery_required",
    }:
        return False
    if any(
        candidate.get("mutationStarted") is True
        or candidate.get("saved") is True
        or candidate.get("committed") is True
        or candidate.get("checkpointRecoveryRequired") is True
        or candidate.get("temporaryCleanupRequired") is True
        or candidate.get("safeToRetry") is False
        or (
            candidate.get("commitState") is not None
            and str(candidate.get("commitState") or "").strip().casefold()
            not in {"", "not_started"}
        )
        for candidate in candidates
    ):
        return False
    mutation_facts = {
        candidate.get("mutationStarted")
        for candidate in candidates
        if isinstance(candidate.get("mutationStarted"), bool)
    }
    commit_states = {
        str(candidate.get("commitState") or "").strip().casefold()
        for candidate in candidates
        if candidate.get("commitState") is not None
    }
    if action_kind == "write" or declared_write is True:
        if mutation_facts != {False} or commit_states != {"not_started"}:
            return False
    elif declared_write is None and (
        mutation_facts != {False} or commit_states != {"not_started"}
    ):
        # A skill/adapter without effect metadata is not assumed read-only;
        # only an explicit no-mutation envelope can make it correctable.
        return False
    return True


def summarize_loop_plan(
    first_plan: dict[str, Any],
    last_plan: dict[str, Any],
    steps: list[dict[str, Any]],
) -> dict[str, Any]:
    """Synthesize the top-level plan for a multi-step turn.

    The user-facing fields (reply/summary/planner/nextStep) come from the final
    plan — the turn's actual outcome (e.g. "I proposed adding the object on the
    only model"). The per-action flags are reset to False because each concrete
    tool action lives in `steps`; leaving them set would invite a re-fire.
    """
    plan = dict(last_plan or {})
    plan["shellNeeded"] = False
    plan["shellCommand"] = ""
    plan["skillNeeded"] = False
    plan["skillTool"] = ""
    plan["writeNeeded"] = False
    plan["multiStep"] = True
    plan["stepCount"] = len(steps)
    plan["steps"] = steps
    if not plan.get("planner"):
        plan["planner"] = first_plan.get("planner") or "llm"
    return plan


def settle_context_usage(context_usage, *, prior_provider_request_count, prior_provider_usage,
                         continuation_context, task_id, turn_id):
    context_usage = ensure_dict(context_usage)
    observed_context_usage = deepcopy(context_usage)
    if prior_provider_request_count:
        context_usage["priorRequestCount"] = prior_provider_request_count
        context_usage["requestCount"] = (
            prior_provider_request_count
            + int(context_usage.get("requestCount") or 0)
        )
    if continuation_context:
        merged_provider_usage = merge_provider_usage(
            prior_provider_usage,
            context_usage,
        )
        if merged_provider_usage:
            if prior_provider_request_count and not prior_provider_usage:
                merged_provider_usage = {
                    **merged_provider_usage,
                    "exact": False,
                    "unavailableReason": "prior_provider_usage_missing",
                    "cacheUsageComplete": False,
                    "cacheWriteUsageComplete": False,
                }
            context_usage.update(merged_provider_usage)
            for token_key in ("inputTokens", "outputTokens", "totalTokens"):
                context_usage["cumulative" + token_key[0].upper() + token_key[1:]] = (
                    merged_provider_usage.get(token_key)
                )
            context_usage["scope"] = "task_total_context_usage"
            context_usage["taskTotalAvailable"] = (
                merged_provider_usage.get("exact") is True
            )
    usage_reconciliation = reconcile_request_usage(
        chain_id=task_id,
        expected_chain_id=(
            str(continuation_context.get("taskId") or "").strip()
            if continuation_context
            else task_id
        ),
        parent_turn_id=(
            str(continuation_context.get("usageParentTurnId") or "").strip()
            if continuation_context
            else ""
        ),
        expected_parent_turn_id=(
            str(continuation_context.get("usageParentTurnId") or "").strip()
            if continuation_context
            else None
        ),
        expected_parent_snapshot_sha256=(
            continuation_context.get("providerUsageSnapshotSha256")
            if continuation_context
            else None
        ),
        turn_id=turn_id,
        parent_request_count=prior_provider_request_count,
        parent_usage=prior_provider_usage,
        observed_delta=observed_context_usage,
        cumulative_usage=context_usage,
    )
    return context_usage, usage_reconciliation


def select_terminal_plan(
    first_plan, last_plan, *, handoff_terminal, iterations, budget_pause, steps,
    failure_progress, task_loop, child_read_only,
):
    first_plan = first_plan or last_plan or {}
    # 单步（含纯回复/未连接）保持与历史一致的顶层 plan 形状；多步才综合成 loop 计划。
    terminal_override = (
        handoff_terminal is not None
        or last_plan.get("scopeDenied") is True
        or last_plan.get("restoreFailureTurnStop") is True
        or last_plan.get("reason") in {"tool_poll_timeout", "tool_observation_unavailable"}
        or str(last_plan.get("nextStep") or "") in {
            "plan_mode_blocked",
            "cancelled",
            "paused",
            "context_compaction_required",
            "loop_suppressed",
            "output_length_limit",
        }
    )
    top_plan = last_plan if terminal_override else (
        first_plan if iterations <= 1 and budget_pause is None else summarize_loop_plan(
            first_plan, last_plan, steps
        )
    )
    memory_usage = top_plan.pop("memoryUsage", [])
    attributed_reply = str(top_plan.get("reply") or "").strip() if memory_usage else ""
    actual_response_model = str(
        failure_progress.get("model")
        or last_plan.get("model") or first_plan.get("model") or ""
    ).strip()
    if actual_response_model and isinstance(top_plan, dict):
        top_plan["model"] = actual_response_model
    if budget_pause is not None:
        top_plan.update(
            budget_pause, stepLimitReached=True, continueLoop=False,
            multiStep=iterations > 1,
            pauseStatus={"reason": budget_pause["reason"], "limit": task_loop.budget_policy.max_model_turns,
                         "canResume": not child_read_only},
        )
    return top_plan, memory_usage, attributed_reply, actual_response_model


def apply_completion_gates(
    top_plan, *, pending_question, unresolved_completion_outcomes,
    task_loop, pending_approval_outcome, native_binding, loop_state,
):
    terminal_status = str(top_plan.get("nextStep") or "").strip()
    # Re-evaluate after all actions: later requirements can make an earlier
    # observation mandatory. Missing technical readback is reported at delivery.
    reported = task_loop.unconfirmed_actions()
    claim = top_plan.get("completionClaim") or top_plan.get("completion_claim")
    blocking_completion_outcomes = [
        (action_id, outcome) for action_id, outcome in unresolved_completion_outcomes.items()
        if action_id not in reported and task_loop.action_blocks_completion(action_id, claim)
    ]
    planner_failure = ensure_dict(top_plan.get("plannerFailure"))
    terminal_planner_failure = (
        top_plan.get("plannerFailed") is True
        and terminal_status == "planner_failed"
    )
    question = ensure_dict(ensure_dict(pending_question.get("result")).get("question")) if pending_question else {}
    # A non-blocking question stays answerable while the parent waits for a
    # child. At this stage the raw plan still describes the dispatch itself.
    pending_question_boundary = bool(pending_question) and terminal_status not in {
        "cancelled", "context_compaction_required", "loop_suppressed", "paused",
    } and not (
        question.get("blocking") is False and (
            terminal_planner_failure
            or (task_loop.has_running_actions() and is_sub_agent_wait(task_loop.gate_terminal(top_plan)))
        )
    )
    if (
        pending_approval_outcome is not None
        and not pending_question_boundary
        and not top_plan.get("scopeDenied")
        and terminal_status not in {
            "cancelled",
            "context_compaction_required",
            "loop_suppressed",
            "paused",
        }
    ):
        gated_pending = completion_gate_plan(top_plan, pending_approval_outcome)
        if gated_pending is not None:
            gated_pending["completionGate"] = {
                **ensure_dict(gated_pending.get("completionGate")),
                "reason": "approval_pending",
            }
            top_plan = gated_pending
    elif blocking_completion_outcomes and not task_loop.has_running_actions() and not terminal_planner_failure and not pending_question_boundary and not top_plan.get("scopeDenied") and terminal_status not in {
        "cancelled",
        "context_compaction_required",
        "loop_suppressed",
        "paused",
    }:
        # A rejected proposal remains in history, but cannot explain a
        # later execution failure or an uncertain write.
        outstanding = blocking_completion_outcomes
        failed_id, current_failure = next((item for item in reversed(outstanding)
                                           if item[1].get("status") != "not_executed"), outstanding[-1])
        gated_plan = completion_gate_plan(top_plan, current_failure)
        if gated_plan is not None:
            failed_step = next((step for step in reversed(loop_state) if step.get("actionId") == failed_id), {})
            completion_feedback.attach_failure(gated_plan, failed_step, current_failure)
            top_plan = gated_plan
    elif terminal_planner_failure:
        # The final planner failure is the current terminal cause. Earlier
        # failed actions remain in the task/step ledger, but must not replace
        # the current error and reply in the user-facing terminal result.
        top_plan.setdefault(
            "completionGate",
            {"status": "failed", "reason": str(planner_failure.get("code") or "planner_failed")},
        )
    elif (native_binding and terminal_status in {"done", "output_length_limit"}
          and not pending_question_boundary and not top_plan.get("scopeDenied")
          and (not task_loop.completed_action_ids() or task_loop.pending_obligations())):
        code = "planner_invalid_response"
        for entry in reversed(loop_state):
            # A schema error for a callable action still requires repair.
            # Inadmissible controls and unavailable tools remain refusals.
            if (entry.get("argumentValidation") is not True or entry.get("status") != "failed"
                    or entry.get("kind") == "control"):
                continue
            rejection = entry["result"]
            if any(issue["code"] in {"tool_not_visible", "tool_scope_mismatch"}
                   for issue in rejection["issues"]):
                continue
            top_plan = {
                **top_plan,
                "businessStatus": {"code": code, "message": rejection["summary"]},
                "completionGate": {"status": "failed", "reason": code},
                "plannerFailed": True,
                "plannerFailure": {"code": code, "phase": "post_tool", "retryable": True},
                "continueLoop": False,
                "nextStep": "planner_failed",
            }
            break
    if pending_question_boundary:
        prompt = str(question.get("question") or "").strip()
        top_plan = pending_question_plan(
            top_plan, prompt, str(question.get("questionId") or ""),
            user_action_summary=question.get("userActionSummary"),
        )
    return top_plan


def settle_public_reply(
    top_plan, *, handoff_terminal, task_loop, assess_task_terminal, native_binding, last_plan,
    params, native_turn, turn_id, model_messages, iterations, budget_pause, vision_payload,
    publish_model_messages, visual_review=None,
):
    if top_plan.get("nextStep") == "cancelled":
        native_turn.settle(top_plan)
        return cancelled_runtime_plan(task_id=task_loop.task_id), False, False
    if handoff_terminal is not None:
        top_plan = {**handoff_terminal, "task": task_loop.snapshot("await_user_instruction")}
    elif isinstance(top_plan, dict):
        top_plan = assess_task_terminal(top_plan)
        if (native_binding and last_plan.get("nextStep") == "done"
                and not last_plan.get("nativeCallIds")
                and top_plan.get("nextStep") == "done"
                and not top_plan.get("completionGate")):
            # A native final ends conversation; canonical gates above still
            # decide task completion independently of its displayed text.
            for field in ("reply", "summary"):
                if isinstance(last_plan.get(field), str):
                    top_plan[field] = last_plan[field]
    if params.get("_questionFeedbackPending") and isinstance(top_plan, dict):
        # Keep the human visual checkpoint authoritative before public
        # turn and runtime-ledger finalization.
        top_plan["nextStep"] = "needs_user_action"
        top_plan["continueLoop"] = False
        top_plan["completionGate"] = {
            "status": "needs_user_action",
            "reason": "visual_checkpoint_pending",
        }
        task_snapshot = ensure_dict(top_plan.get("task"))
        task_snapshot["status"] = "needs_user_action"
        top_plan["task"] = task_snapshot
    if native_binding:
        top_plan = native_turn.output_truncation.finish(top_plan, turn_id=turn_id)
        if last_plan.get("outputTruncation"):
            # An existing approval or failure may still decide the turn's
            # terminal state. Its text should not replace the model fragments.
            top_plan.update({field: last_plan[field] for field in (
                "reply", "summary", "publicMessages", "outputTruncation",
            ) if field in last_plan})
    delegated_wait = is_sub_agent_wait(top_plan)
    user_action_wait = bool(runtime_user_action_summary(top_plan))
    runtime_events.remember_model_messages(
        model_messages, top_plan, turn_id=turn_id, iteration=iterations,
        include_finals=not (delegated_wait or user_action_wait),
    )
    if delegated_wait or user_action_wait:
        for message_id in [key for key, item in model_messages.items() if item.get("phase") != "commentary"]:
            model_messages.pop(message_id)
        top_plan.pop("publicMessages", None)
    if delegated_wait:
        top_plan.update(reply="", summary="")
    elif ensure_dict(top_plan.get("businessStatus")).get("code") == "native_final_answer_missing":
        top_plan["reply"] = ""
    else:
        final_message = next((item for item in reversed(model_messages.values())
                              if item.get("phase") != "commentary"), None)
        top_plan["reply"] = final_message["text"] if final_message else (
            next(reversed(model_messages.values()))["text"] if model_messages else ""
        )
    top_plan.pop("visualReview", None)
    if not delegated_wait and not user_action_wait and top_plan.get("nextStep") == "done":
        if visual_review and (evidence := visual_review()):
            top_plan["visualReview"] = evidence
            if notice := evidence.get("notice"):
                top_plan["reply"] = top_plan["summary"] = (notice + "\n\n" + top_plan["reply"]).strip()
                first = next((m for m in model_messages.values() if m.get("phase") != "commentary"), None)
                if first:
                    first["text"] = notice + "\n\n" + first["text"]
                else:
                    mid = f"{turn_id}:visual-review"
                    model_messages[mid] = {"id": mid, "phase": "final_answer", "text": notice}
        notices = {"unverified-menus": menu_receipts.unverified_notice(task_loop.snapshot()["actions"])}
        notices["parameter-budget"] = parameter_receipts.over_budget_notice(top_plan.get("steps"))
        if reported := ensure_dict(top_plan.get("task")).get("unconfirmedActions"):
            notices["unconfirmed-actions"] = unconfirmed.notice(reported, top_plan["task"]["actions"])
        for suffix, notice in notices.items():
            if not notice:
                continue
            mid = f"{turn_id}:{suffix}"
            model_messages[mid] = {"id": mid, "phase": "final_answer", "text": notice}
            top_plan["reply"] = (top_plan["reply"] + "\n\n" + notice).strip()
            top_plan["summary"] = top_plan["reply"]
    top_plan.setdefault("summary", "")
    top_plan.setdefault("shellNeeded", False)
    if budget_pause is not None:
        top_plan["summary"] = top_plan["reply"]
    if model_messages:
        top_plan["publicMessages"] = list(model_messages.values())
    native_turn.settle(top_plan)
    # Non-analyzed image state is rendered by the structured vision step.
    if (
        vision_payload is not None
        and str(vision_payload.get("status") or "") != "analyzed"
        and isinstance(top_plan, dict)
    ):
        top_plan["visionStatus"] = vision_payload.get("status")

    publish_model_messages(
        model_messages.values(), final_status="output_length_limit" if top_plan.get("outputTruncation") else "done",
    )
    top_plan.pop("_modelReply", None)
    return top_plan, delegated_wait, user_action_wait


@dataclass(frozen=True)
class SettledTurn:
    """The completed turn shared by the transcript, audit, run ledger and public reply."""

    agent_name: str
    session_id: str
    turn_id: str
    client_turn_id: str
    project_root: str
    goal_delivery_id: str
    identity: Mapping[str, Any]
    now: str
    message: str
    observe: dict[str, Any]
    top_plan: dict[str, Any]
    memory_attribution: dict[str, Any]
    actual_response_model: str
    attachments: list[dict[str, Any]]
    vision_payload: dict[str, Any] | None
    steps: list[dict[str, Any]]
    timeline: list[dict[str, Any]]
    context_usage: dict[str, Any]
    runtime_compaction: dict[str, Any] | None
    shell_payload: dict[str, Any] | None
    skill_payload: dict[str, Any] | None
    write_payload: dict[str, Any] | None
    approval_id: str
    runtime_exposure_layer: str
    mode: str
    continuation_source: str
    resumed_approval_id: str

    def record(
        self, *, state, runs, audit, memory_access, task_loop: AgentTaskLoop, params,
        delegated_wait, user_action_wait, native_binding, native_turn, consumed_steer_input_ids,
        child_read_only, usage_reconciliation, cancellation_reason, assignment_objective="",
    ) -> dict[str, Any]:
        if self.top_plan.get("nextStep") == "cancelled":
            self = replace(self, message="", attachments=[], vision_payload=None, observe={},
                           timeline=without_dialogue(self.timeline))
        turn = self._history_entry(task_loop)
        state.append_turn(
            self.session_id,
            now=self.now,
            updated_at=utc_now_iso(),
            turn=turn,
        )
        params["_runtimeTurnRecorded"] = True

        # A delivered reply can still report unfinished work.
        obligations = task_loop.pending_obligations()
        receipts = task_loop.pending_receipts()
        if self.top_plan.get("nextStep") == "done":
            reported = ensure_dict(self.top_plan.get("task")).get("unconfirmedActions", {})
            receipts = [a for a in receipts if a["actionId"] not in reported]
        paused = self.top_plan.get("nextStep") in {"paused", "context_compaction_required"}
        state.set_pending_obligations(
            self.session_id, obligations, project_root=self.project_root, receipts=receipts,
            task_id=task_loop.task_id if obligations or receipts or paused or assignment_objective else "",
            objective=assignment_objective,
        )

        audit.append(
            {
                "event": "agent_runtime_turn",
                "agent": self.agent_name,
                "sessionId": self.session_id,
                "turnId": self.turn_id,
                "messageSummary": summarize_text(self.message),
                "attachmentCount": len(self.attachments),
                "plan": self.top_plan,
                "stepCount": len(self.steps),
                "shellStatus": self.shell_payload.get("status") if self.shell_payload else "none",
                "skillStatus": self.skill_payload.get("status") if self.skill_payload else "none",
                "skillTool": self.skill_payload.get("tool") if self.skill_payload else "",
                "writeStatus": self.write_payload.get("status") if self.write_payload else "none",
                "contextUsage": self.context_usage,
                "modelReplyCount": task_loop.model_turns_used,
                "contextCompaction": compaction_handoff.runtime_compaction_audit_view(self.runtime_compaction),
                "goalDeliveryId": self.goal_delivery_id,
            }
        )
        run_status = "blocked" if user_action_wait else runs.turn_run_status(
            top_plan=self.top_plan,
            shell_payload=self.shell_payload,
            skill_payload=self.skill_payload,
            write_payload=self.write_payload,
            approval_id=self.approval_id,
        )
        # A returned blocked invocation also has a durable response boundary;
        # its projected taskCompletion/nextStep remain blocked or waiting.
        foreground_source = (
            "sub_agent_waiting" if delegated_wait else "foreground_completed"
            if run_status in {"completed", "failed", "denied", "cancelled", "blocked"}
            else ""
        )
        if native_binding:
            consumed_steer_input_ids[:] = native_turn.consumed_steer_input_ids
        stop_identity = {"session_id": self.session_id, "turn_id": self.turn_id, "client_turn_id": self.client_turn_id}
        stop_flags = {}
        if state.dispatch_stopped(**stop_identity):
            stop_flags = {
                "dispatchStopped": True,
                "unityWriteMayHaveExecuted": state.core_write_admitted(**stop_identity),
            }
        continuation_event = project_runtime_turn_event(
            {
                **self.identity,
                "continuationSource": self.continuation_source or foreground_source,
                "sessionId": self.session_id,
                "turnId": self.turn_id,
                "clientTurnId": self.client_turn_id,
                "consumedSteerInputIds": consumed_steer_input_ids,
                "plan": self.top_plan,
                "timeline": self.timeline,
                "contextUsage": self.context_usage,
                "contextCompaction": compaction_handoff.runtime_compaction_audit_view(self.runtime_compaction),
                **self.memory_attribution,
                **stop_flags,
                **({"model": self.actual_response_model} if self.actual_response_model else {}),
            }
        )
        memory_evidence = []
        if (self.project_root and not child_read_only and run_status == "completed" and self.steps
                and memory_access.preferences()["crossSessionEnabled"]):
            memory_evidence = project_memory_evidence(self.steps)
        memory_candidates = [{key: row[key] for key in ("kind", "key", "receiptId")} for row in memory_evidence[-5:]]
        payload = self._response(task_loop, delegated_wait, user_action_wait, stop_flags, consumed_steer_input_ids)
        terminal_record = runs.append(
            {**runs.build_run_from_turn(
                event=("runtime_turn_parked" if delegated_wait else
                       "runtime_turn_waiting_user" if user_action_wait else "runtime_turn_completed"),
                status=run_status,
                agent_name=self.agent_name,
                session_id=self.session_id,
                turn_id=self.turn_id,
                client_turn_id=self.client_turn_id,
                message=self.message,
                attachments=self.attachments,
                params=params,
                top_plan=self.top_plan,
                steps=self.steps,
                shell_payload=self.shell_payload,
                skill_payload=self.skill_payload,
                write_payload=self.write_payload,
                approval_id=self.approval_id,
                continuation_event=continuation_event,
                context_usage=self.context_usage,
                usage_reconciliation=usage_reconciliation,
                context_compaction=compaction_handoff.runtime_compaction_audit_view(self.runtime_compaction),
                cancellation_reason=cancellation_reason if run_status == "cancelled" else None,
            ), "chatTurnFields": runs.retain_chat_fields(payload), **self.identity, **stop_flags, "modelReplyCount": task_loop.model_turns_used,
             **goal_recovery.terminal_fields(params, payload, terminal_turn_status),
             **({"memoryCandidates": memory_candidates} if memory_candidates else {})}
        )
        if memory_candidates:
            memory_access.admit_verified_project_memory(self.project_root, memory_candidates, memory_evidence)

        payload.update({key: terminal_record[key] for key in ("completedAt", "startedAt")
                        if ensure_dict(terminal_record).get(key)})
        return payload

    def _history_entry(self, task_loop: AgentTaskLoop) -> dict[str, Any]:
        turn = {
            "id": self.turn_id,
            **self.identity,
            "createdAt": self.now,
            "message": self.message,
            "observe": summarize_params(self.observe),
            "plan": self.top_plan,
            **self.memory_attribution,
        }
        if self.actual_response_model:
            turn["model"] = self.actual_response_model
        if self.client_turn_id:
            turn["clientTurnId"] = self.client_turn_id
        if self.goal_delivery_id:
            turn["goalDeliveryId"] = self.goal_delivery_id
        if self.attachments:
            turn["attachments"] = self.attachments
        if self.vision_payload is not None:
            turn["vision"] = self.vision_payload
        if self.steps:
            turn["steps"] = self.steps
        if self.timeline:
            turn["timeline"] = self.timeline
        turn["modelReplyCount"] = task_loop.model_turns_used
        if self.context_usage:
            turn["contextUsage"] = self.context_usage
        if self.runtime_compaction:
            turn["contextCompaction"] = compaction_handoff.runtime_compaction_audit_view(self.runtime_compaction)
        if self.shell_payload is not None:
            turn["shell"] = self.shell_payload
        if self.skill_payload is not None:
            turn["skill"] = self.skill_payload
        if self.write_payload is not None:
            turn["write"] = self.write_payload

        return backend_values.public_runtime_payload(turn)

    def _response(self, task_loop: AgentTaskLoop, delegated_wait, user_action_wait,
                  stop_flags, consumed_steer_input_ids) -> dict[str, Any]:
        payload = {
            **self.identity,
            "ok": True,
            "session_id": self.session_id,
            "sessionId": self.session_id,
            "turn_id": self.turn_id,
            "turnId": self.turn_id,
            "observe": self.observe,
            "plan": self.top_plan,
            "task": ensure_dict(self.top_plan.get("task")) or task_loop.snapshot(),
            "modelReplyCount": task_loop.model_turns_used,
            **({"status": "parked"} if delegated_wait else {}),
            **({"status": "blocked"} if user_action_wait else {}),
            **self.memory_attribution,
            **stop_flags,
        }
        if self.actual_response_model:
            payload["model"] = self.actual_response_model
        if self.timeline:
            payload["timeline"] = self.timeline
        if self.resumed_approval_id:
            payload["resumedApprovalId"] = self.resumed_approval_id
        if self.client_turn_id:
            payload["clientTurnId"] = self.client_turn_id
        if consumed_steer_input_ids:
            payload["consumedSteerInputIds"] = consumed_steer_input_ids
        if self.goal_delivery_id:
            payload["goalDeliveryId"] = self.goal_delivery_id
        if self.attachments:
            payload["attachments"] = self.attachments
        if self.vision_payload is not None:
            payload["vision"] = self.vision_payload
        if self.steps:
            payload["steps"] = self.steps
        if self.context_usage:
            payload["contextUsage"] = self.context_usage
        payload["agentMode"] = self.mode
        payload["exposureLayer"] = self.runtime_exposure_layer
        payload["planMode"] = task_loop.plan_mode
        if self.runtime_compaction:
            payload["contextCompaction"] = self.runtime_compaction
        if self.shell_payload is not None:
            payload["shell"] = self.shell_payload
        if self.skill_payload is not None:
            payload["skill"] = self.skill_payload
        if self.write_payload is not None:
            payload["write"] = self.write_payload
        if self.approval_id:
            payload["approval_id"] = self.approval_id
            payload["approvalId"] = self.approval_id
        # 结果回显：优先写入结果，其次 shell 结果（保持既有契约）。
        if self.write_payload is not None and self.write_payload.get("result") is not None:
            payload["result"] = self.write_payload["result"]
        elif self.shell_payload is not None and self.shell_payload.get("result"):
            payload["result"] = self.shell_payload["result"]
        return payload


def observation_unconfirmed(plan, reason, target=None):
    next_action = {"action": "follow_instruction", "instruction": "先读取原作业确认状态，不要重复发起。"}
    return {
        **plan,
        "businessStatus": {"code": reason, "message": "该操作仍待核验，已保留原操作的状态和查询入口。",
                           "next": next_action, **({"pollTarget": target} if target else {})},
        "nextStep": "waiting_for_tool", "continueLoop": False, "reason": reason,
        "completionGate": {"status": "unknown", "reason": reason, "why": reason,
                           "next": next_action,
                           **({"pollTarget": target} if target else {})},
    }


def timed_out_tool_observation(outcome: Mapping[str, Any]) -> dict[str, Any]:
    prior_why = str(outcome.get("why") or "").strip()
    return {
        **outcome,
        "what": outcome.get("what") or "The runtime wait ended before the original operation was verified.",
        "why": "tool_poll_timeout: the wait budget expired." + (f" Last observation: {prior_why}" if prior_why else ""),
        "next": {"action": "follow_instruction", "instruction": (
            "Use the last observation to choose whether to recheck the original operation, use another read tool, "
            "or ask the user. Do not treat the timeout as an operation failure or repeat the original write."
        )},
    }
