"""Project a tool attempt onto task history, acceptance evidence and the timeline."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from backend.agent import settlement, tool_actions
from backend.agent.shell_receipts import shell_not_executed
from backend.common.values import ensure_dict, utc_now_iso


def registration_outcome(step_payload):
    """Use the pending question or selection as the summary of this attempt."""
    action_outcome = ensure_dict(step_payload.get("outcome"))
    if step_payload.get("pendingInteraction") and str(
        action_outcome.get("status") or ""
    ).strip() in {"needs_user_action", "awaiting_approval"}:
        question_payload = ensure_dict(step_payload.get("result")).get("question")
        question_text = str(ensure_dict(question_payload).get("question") or "").strip()
        selection_text = str(ensure_dict(step_payload.get("result")).get("summary") or "").strip()
        if question_text or selection_text:
            action_outcome = {**action_outcome, "summary": question_text or selection_text}
            step_payload["outcome"] = action_outcome
    return action_outcome


def apply_recorded_action(action_kind, step_payload, task_action, loop_state, completion_catalog, runtime_exposure_layer):
    step_payload["outcome"] = task_action["outcome"]
    if action_kind in {"skill", "shell"}:
        step_payload["actionId"] = task_action["actionId"]
    elif action_kind == "write" and task_action["outcome"].get("status") in {"not_executed", "unknown", "pending"}:
        step_payload["taskActionId"] = task_action["actionId"]
    if loop_state:
        loop_state[-1]["actionId"] = task_action["actionId"]
        loop_state[-1]["outcome"] = tool_actions.model_action_outcome(
            task_action, completion_catalog, runtime_exposure_layer)
        if transaction := task_action.get("writeTransaction"):
            loop_state[-1]["checkpointId"] = transaction["checkpointId"]
        if task_action.get("correctedActionId"):
            loop_state[-1]["correctionForActionId"] = task_action["correctedActionId"]
        for prior_step in loop_state[:-1]:
            if prior_step.get("actionId") in task_action.get("correctedActionIds", []):
                prior_step["status"] = "superseded"
                prior_step["supersededBy"] = task_action["actionId"]


def blocked_correction_plan(plan, reason):
    return {
        **plan,
        "businessStatus": {"code": "checkpoint_skip_correction_scope_unverified", "message": reason},
        "continueLoop": False,
        "nextStep": "needs_user_action",
        "completionClaim": {"satisfied": False},
        "completionGate": {
            "status": "needs_user_action",
            "reason": "checkpoint_skip_correction_scope_unverified",
        },
    }


@dataclass
class StepDecision:
    status: str
    failure_class: str
    recoverable_failure_refeeds: int
    visual_failure: dict[str, Any] | None = None
    gate_outcome: dict[str, Any] | None = None


@dataclass(frozen=True)
class ToolReceipt:
    """Keep the tool payload paired with its task action for this turn."""

    turn_id: str
    kind: str
    tool: str
    payload: dict[str, Any]
    action: dict[str, Any]
    planned_action_id: str

    def append_step(self, steps, loop_state, plan, native_turn, activation_receipt_id):
        steps.append(
            {
                # A preceding vision step also occupies a timeline index.
                "index": len(steps),
                "kind": self.kind,
                "tool": self.tool,
                "summary": plan.get("summary") or "",
                "status": self.payload.get("status") or "",
                "actionId": self.action["actionId"],
                **({"correctionForActionId": self.action["correctedActionId"]}
                   if self.action.get("correctedActionId") else {}),
            }
        )
        if self.payload.get("recordedInteraction"):
            steps[-1]["recordedInteraction"] = True
        if native_turn.active_call_id:
            loop_state[-1].update(turnId=self.turn_id, toolCallId=native_turn.active_call_id)
        if activation_receipt_id:
            steps[-1]["skillActivationReceiptId"] = activation_receipt_id
        step_timeline_outcome = ensure_dict(self.payload.get("outcome"))
        if step_timeline_outcome:
            steps[-1]["outcome"] = step_timeline_outcome
        return step_timeline_outcome

    def archive_acceptance(
        self, step, receipt, visual_id, step_timeline_outcome, native_turn,
        project_memory_tools, goal, acceptance_goal_id, acceptance_scope,
    ):
        """Archive accepted evidence after the progress hooks have enriched it."""
        receipt_id = native_turn.dispatch_call_id
        selector = native_turn.batch.active_label if native_turn.batch else {}
        if acceptance_goal_id and not receipt_id:
            receipt_id = str(
                step_timeline_outcome.get("executionId") or f"{self.turn_id}:{step['index']}"
            )
        if receipt_id and (self.tool in project_memory_tools or "stepIds" in selector):
            step.update(receiptId=receipt_id, **selector)
        elif visual_id:
            step["receiptId"] = visual_id
        if acceptance_goal_id:
            goal.record_acceptance(acceptance_goal_id, acceptance_scope, {**receipt, "id": receipt_id, **selector})

    def timeline_result(self, step, call_trace, dispatched_trace, native_turn, finished_native_calls):
        result_outcome = ensure_dict(self.payload.get("outcome"))
        result_summary = str(
            result_outcome.get("summary")
            or self.payload.get("error")
            or step.get("summary")
            or ""
        )
        if ((self.kind == "shell" or self.tool == "vrcforge_shell_process")
                and result_outcome.get("toolRoutingStarted") is False):
            dispatched_trace = {**call_trace, "endedAt": utc_now_iso(), "dispatchStarted": False}
        result_status = str(
            result_outcome.get("status")
            or self.payload.get("status")
            or self.action.get("status")
            or "completed"
        )
        if native_turn.active_call_id:
            finished_native_calls.add(native_turn.active_call_id)
        result_trace = dispatched_trace or {
            **call_trace,
            "endedAt": utc_now_iso(),
            "dispatchStarted": ensure_dict(self.payload.get("result")).get(
                "toolRoutingStarted",
                result_status not in {"approval_pending", "pending_approval", "awaiting_approval"},
            ),
        }
        if self.action.get("correctedActionId"):
            result_trace = {**result_trace, "correctionForActionId": self.action["correctedActionId"]}
        return result_summary, result_status, result_trace

    def mark_completion(self, plan, task_loop):
        if (
            str(plan.get("planner") or "").strip().casefold() != "llm"
            and plan.get("continueLoop") is not True
            and self.action.get("actionId") in (completed_ids := task_loop.completed_action_ids())
        ):
            plan["completionSatisfied"] = True
            plan["completionActionIds"] = completed_ids

    def waits_for_approval(self, approval_record, session_id):
        context = ensure_dict((approval_record or {}).get("taskContext"))
        return bool(
            self.action.get("runtimeStatus") != "polling" and approval_record
            and approval_record.get("status") == "pending"
            and context.get("sessionId", session_id) == session_id
            and str(self.payload.get("status") or "").casefold()
            in {"approval_pending", "pending", "pending_approval", "awaiting_approval"}
        )

    def review(
        self, plan, unresolved, visual_progress, recoverable_failure_refeeds, *,
        waits_for_approval, replan_after_restore, is_mcp_error_status, reportable_pre_mutation_write_failure,
    ) -> StepDecision:
        failure_class = settlement.runtime_step_failure_class(self.payload)
        outcome = ensure_dict(self.payload.get("outcome"))
        status = str(outcome.get("status") or "").strip()
        action_id = str(self.action.get("actionId") or "").strip()
        error_code = str(ensure_dict(outcome.get("error")).get("code") or "")
        # A different proposal must still pass the existing authority checks.
        replan_after_rejection = (
            replan_after_restore
            or error_code == "visual_evidence_inconclusive"
            or (self.tool in tool_actions.GENERAL_READ_TOOLS and error_code == "authorization_scope_denied")
            or (self.kind == "shell" and shell_not_executed(outcome))
        )
        decision = StepDecision(status, failure_class, recoverable_failure_refeeds)
        if (
            self.tool == "vrcforge_vision_audit_multi"
            and status == "ok"
            and ensure_dict(outcome.get("verification")).get("state") == "passed"
        ):
            # Only an authoritative completed audit closes the correction cycle.
            visual_progress.reset()
        if (
            self.tool == "vrcforge_vision_audit_multi"
            and status == "failed"
            and ensure_dict(outcome.get("error")).get("code") == "verification_failed"
        ):
            unresolved[action_id or self.planned_action_id] = outcome
            decision.visual_failure = outcome
            return decision

        if status in {"needs_user_action", "awaiting_approval"}:
            unresolved[action_id or self.planned_action_id] = outcome
            requires_direct_user_input = bool(waits_for_approval or self.payload.get("pendingInteraction"))
            safe_failure_recovery = (
                not requires_direct_user_input
                and recoverable_failure_refeeds == 0
                and reportable_pre_mutation_write_failure(self.payload, outcome)
            )
            corrective_failure = settlement.explicit_corrective_tool_failure(
                self.payload, outcome, action_kind=self.kind,
            )
            if (
                safe_failure_recovery
                or corrective_failure
                or (replan_after_rejection and not requires_direct_user_input)
                or (
                    not requires_direct_user_input
                    and str(plan.get("planner") or "").strip().casefold() != "llm"
                )
            ):
                if safe_failure_recovery:
                    decision.recoverable_failure_refeeds += 1
                # Expose the next action without retrying the rejected write.
                plan["continueLoop"] = True
            else:
                if requires_direct_user_input:
                    # Do not request another plan until the pending answer arrives.
                    plan["continueLoop"] = False
                decision.gate_outcome = outcome
        elif is_mcp_error_status(status):
            unresolved[action_id or self.planned_action_id] = outcome
            # The shared repeated-failure guard bounds identical corrections.
            # Unknown or partial writes stay terminal.
            corrective_failure = settlement.explicit_corrective_tool_failure(
                self.payload, outcome, action_kind=self.kind,
            )
            safe_failure_recovery = (
                recoverable_failure_refeeds == 0
                and reportable_pre_mutation_write_failure(self.payload, outcome)
            )
            if (
                str(plan.get("planner") or "").strip().casefold() != "llm"
                or corrective_failure
                or safe_failure_recovery
                or replan_after_rejection
            ):
                if safe_failure_recovery:
                    decision.recoverable_failure_refeeds += 1
                # Give the model the structured result after deterministic routing.
                plan["continueLoop"] = True
        return decision

    def repeated_failure_plan(self, plan, guard, arguments, failure_class, steps):
        if not guard.record_failure(self.tool, arguments, failure_class):
            return None
        suppression = guard.snapshot()
        steps[-1]["loopSuppressed"] = True
        steps[-1]["failureClass"] = failure_class
        return {
            **plan,
            "businessStatus": {"code": "tool_loop_repeated", "message": (
                "VRCForge stopped after the same tool call failed three times. "
                "Review the reported error or change the inputs before retrying."
            )},
            "nextStep": "loop_suppressed",
            "loopSuppression": suppression,
        }
