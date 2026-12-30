"""Bind checkpoint choices to their owning turn and evaluate incomplete native replies."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping
from backend.common.values import ensure_dict, ensure_list
from agent_task_loop import reportable_pre_mutation_write_failure
from external_tool_result_contract import INCOMPLETE_OPERATION_STATES
from checkpoint_user_policy import (
    bind_checkpoint_skip_for_correction,
    bind_continued_checkpoint_skip,
    bind_session_checkpoint_skip,
    bind_user_checkpoint_choice,
    bind_user_checkpoint_skip,
    checkpoint_skip_authority_for_context,
    checkpoint_skip_authority_from_policy,
)


@dataclass
class TurnCheckpointPolicy:
    authority: dict[str, Any] | None = None
    correction_block_reason: str = ""
    correction_retryable: bool = False

    def restore(self, task_loop, continuation_source, continuation_context, sessions, *, session_id, project_root):
        if (
            continuation_source in {
                "question_answered",
                "approval_finished",
                "approval_revision_requested",
                "shell_finished",
                "sub_agent_finished",
            }
            and task_loop.session_id == session_id
            and task_loop.project_root == project_root
        ):
            self.authority = checkpoint_skip_authority_for_context(
                continuation_context.get("checkpointSkipAuthority"),
                {
                    "taskId": task_loop.task_id,
                    "sessionId": task_loop.session_id,
                    "turnId": task_loop.turn_id,
                    "clientTurnId": task_loop.client_turn_id,
                    "projectRoot": task_loop.project_root,
                },
            )
        saved_checkpoint_choice = sessions.checkpoint_choice(session_id)
        if saved_checkpoint_choice and saved_checkpoint_choice.get("mode") == "require":
            self.authority = None

    def attach_authority(self, seed, checkpoint_user_policy):
        if checkpoint_user_policy:
            seed["operationId"] = checkpoint_user_policy["operationId"]
            seed["checkpointUserPolicy"] = dict(checkpoint_user_policy)
            if self.authority is None:
                self.authority = checkpoint_skip_authority_from_policy(
                    checkpoint_user_policy, seed,
                )
        if self.authority is not None:
            self.authority = checkpoint_skip_authority_for_context(
                self.authority, seed,
            )
            if self.authority is not None:
                seed["checkpointSkipAuthority"] = dict(self.authority)

    def apply_session_choice(self, plan, params, task_loop, project_root, sessions, audit):
        """A quoted choice also applies when the reply proposes no write."""
        setting_choice = plan.get("checkpointChoice")
        if not isinstance(setting_choice, Mapping):
            setting_choice = ensure_dict(plan.get("writeParams")).get("checkpointChoice")
        if not isinstance(setting_choice, Mapping):
            return
        owner_source = params.get("_humanUserMessageSource")
        if not isinstance(owner_source, Mapping):
            return
        validated_choice = bind_user_checkpoint_choice(
            owner_source,
            setting_choice,
            session_id=task_loop.session_id,
            turn_id=task_loop.turn_id,
            client_turn_id=task_loop.client_turn_id,
            project_root=project_root,
        )
        if validated_choice is None or str(owner_source.get("message") or "") != str(params.get("message") or ""):
            return
        sessions.set_checkpoint_choice(
            task_loop.session_id, validated_choice,
        )
        audit.append({
            "event": "checkpoint_session_choice_changed",
            "sessionId": task_loop.session_id,
            "mode": validated_choice["mode"],
            "sourceQuote": validated_choice["quote"],
            "source": "user_message",
        })
        if validated_choice["mode"] == "require":
            self.authority = None

    def bind(
        self,
        policy_tool: str,
        policy_arguments: dict[str, Any],
        choice: object,
        *,
        sessions, task_loop, project_root, loop_state, task_continuation, continuation_source,
        params, session_id, client_turn_id, correction_for_action_id: str = "",
    ) -> dict[str, Any] | None:
        checkpoint_user_policy = None
        self.correction_block_reason = ""
        self.correction_retryable = False
        saved_choice = sessions.checkpoint_choice(task_loop.session_id)
        if saved_choice and saved_choice.get("mode") == "require":
            return None
        session_policy = bind_session_checkpoint_skip(
            saved_choice,
            session_id=task_loop.session_id,
            turn_id=task_loop.turn_id,
            client_turn_id=task_loop.client_turn_id,
            project_root=project_root,
            tool=policy_tool,
            arguments=policy_arguments,
        )
        if session_policy is not None:
            return session_policy
        correction_id = str(correction_for_action_id or "").strip()
        if correction_id:
            failed_action = next(
                (
                    item for item in reversed(loop_state)
                    if isinstance(item, Mapping)
                    and str(item.get("actionId") or "") == correction_id
                ),
                None,
            )
            correction_task_context = {
                "taskId": task_loop.task_id,
                "sessionId": task_loop.session_id,
                "turnId": task_loop.turn_id,
                "clientTurnId": task_loop.client_turn_id,
                "projectRoot": task_loop.project_root,
            }
            original_target = (
                failed_action.get("_checkpointResolvedExecutionTarget")
                if isinstance(failed_action, Mapping) else None
            )
            corrected_target = (
                dict(policy_arguments["executionTarget"])
                if isinstance(policy_arguments.get("executionTarget"), Mapping)
                else None
            )
            rebound_policy = bind_checkpoint_skip_for_correction(
                failed_action,
                correction_id,
                correction_task_context,
                tool=policy_tool,
                arguments=policy_arguments,
                original_execution_target=original_target,
                corrected_execution_target=corrected_target,
            )
            if isinstance(failed_action, Mapping):
                original_policy = failed_action.get("_checkpointUserPolicy")
                original_arguments = failed_action.get("_checkpointWriteArguments")
                original_tool = str(failed_action.get("tool") or "")
                original_outcome = ensure_dict(failed_action.get("outcome"))
                source_quote = str(ensure_dict(original_policy).get("sourceQuote") or "")
                original_grant = None
                if (
                    str(failed_action.get("actionId") or "") == correction_id
                    and failed_action.get("kind") == "write"
                    and original_tool
                    and str(original_outcome.get("status") or "") in {
                    "failed",
                    "needs_user_action",
                    "awaiting_approval",
                    "not_executed",
                    "denied",
                    "partial",
                    "unknown",
                    "rollback_failed",
                }
                    and isinstance(original_arguments, Mapping)
                    and source_quote
                ):
                    original_grant = bind_continued_checkpoint_skip(
                        checkpoint_skip_authority_from_policy(
                            original_policy, correction_task_context,
                        ),
                        {"mode": "skip", "quote": source_quote},
                        task_context=correction_task_context,
                        tool=original_tool,
                        arguments=original_arguments,
                    )
                if original_grant is not None and rebound_policy is None:
                    self.authority = None
                    self.correction_block_reason = (
                        "The corrected write target cannot be proven to be the same host-resolved object. "
                        "It was not executed and no checkpoint was created. Rebind the target to the original object; "
                        "if it is a different object, provide fresh explicit authorization."
                    )
                    original_object = ensure_dict(original_target).get("object")
                    self.correction_retryable = bool(
                        str(ensure_dict(original_object).get("globalObjectId") or "")
                        and corrected_target is None
                    )
            return rebound_policy
        authenticated_question_answer = ensure_dict(
            ensure_dict(task_continuation).get("authenticatedQuestionAnswer")
        )
        if continuation_source == "question_answered" and authenticated_question_answer:
            # Only the answer captured by the authenticated Question endpoint
            # is eligible here; the model's continuation prose is not authority.
            answer = str(authenticated_question_answer.get("answer") or "")
            valid_answer_source = bool(
                answer
                and str(authenticated_question_answer.get("questionId") or "")
                == str(ensure_dict(task_continuation).get("questionId") or "")
                and str(authenticated_question_answer.get("sessionId") or "") == task_loop.session_id
                and str(authenticated_question_answer.get("turnId") or "") == task_loop.turn_id
                and str(authenticated_question_answer.get("clientTurnId") or "") == task_loop.client_turn_id
                and str(authenticated_question_answer.get("projectRoot") or "") == task_loop.project_root
                and task_loop.session_id == session_id
                and task_loop.project_root == project_root
            )
            if valid_answer_source:
                answered_policy = bind_user_checkpoint_skip(
                    {
                        "source": "app_user_message",
                        "message": answer,
                        "sessionId": task_loop.session_id,
                        "turnId": task_loop.turn_id,
                        "clientTurnId": task_loop.client_turn_id,
                        "projectRoot": task_loop.project_root,
                    },
                    choice,
                    session_id=task_loop.session_id,
                    turn_id=task_loop.turn_id,
                    client_turn_id=task_loop.client_turn_id,
                    project_root=task_loop.project_root,
                    tool=policy_tool,
                    arguments=policy_arguments,
                )
                if answered_policy is not None:
                    return answered_policy
            else:
                return None
        user_source = params.get("_humanUserMessageSource")
        if isinstance(user_source, Mapping):
            # A fresh authenticated owner message supersedes an
            # inherited continuation grant. It may explicitly
            # re-authorize this write below, but the old capability
            # cannot silently survive a changed owner instruction.
            self.authority = None
            owner_message = str(user_source.get("message") or "")
            supplied_session = str(params.get("session_id") or params.get("sessionId") or "")
            supplied_client_turn = str(params.get("client_turn_id") or params.get("clientTurnId") or "")
            if (
                owner_message == str(params.get("message") or "")
                and str(user_source.get("sessionId") or "") == supplied_session
                and str(user_source.get("clientTurnId") or "") == supplied_client_turn
                and str(user_source.get("projectRoot") or "") == project_root
                and task_loop.session_id == session_id
                and task_loop.client_turn_id == client_turn_id
                and task_loop.project_root == project_root
            ):
                authority = {
                    **dict(user_source),
                    "sessionId": task_loop.session_id,
                    "turnId": task_loop.turn_id,
                    "clientTurnId": task_loop.client_turn_id,
                }
                checkpoint_user_policy = bind_user_checkpoint_skip(
                    authority,
                    choice,
                    session_id=task_loop.session_id,
                    turn_id=task_loop.turn_id,
                    client_turn_id=task_loop.client_turn_id,
                    project_root=project_root,
                    tool=policy_tool,
                    arguments=policy_arguments,
                )
        elif self.authority is not None:
            checkpoint_user_policy = bind_continued_checkpoint_skip(
                self.authority,
                choice,
                task_context={
                    "taskId": task_loop.task_id,
                    "sessionId": task_loop.session_id,
                    "turnId": task_loop.turn_id,
                    "clientTurnId": task_loop.client_turn_id,
                    "projectRoot": task_loop.project_root,
                },
                tool=policy_tool,
                arguments=policy_arguments,
            )
        return checkpoint_user_policy


def deferred_review_plan(question_id: str) -> dict[str, Any]:
    return {
        "planner": "runtime", "nextStep": "paused", "continueLoop": False, "shellNeeded": False,
        "businessStatus": {"code": "user_deferred", "message": "Visual review deferred; the task remains open."},
        "completionGate": {"status": "pending", "reason": "user_deferred", "questionId": question_id},
        "completionClaim": {"satisfied": False},
    }


def _missing_todo_receipt(item):
    evidence = ensure_dict(item.get("completionEvidence"))
    return item.get("status") in {"pending", "in_progress", "running"} and any(
        not evidence.get(str(index)) for index, _ in enumerate(item.get("completionChecks") or ())
    )


def waiting_for_deferred_review(question_id, visual_feedback, active_todo, task_loop, assessment) -> bool:
    review = next((issue for issue in visual_feedback
                   if issue["questionId"] == question_id and issue.get("resolution") == "later"), None)
    if not review:
        return False
    if any(issue["questionId"] != question_id and issue.get("originTurnId") == review.get("originTurnId")
           for issue in visual_feedback):
        return False
    actions = ensure_dict(assessment.get("task")).get("actions", [])
    if task_loop.pending_obligations() or any(task_loop.action_blocks_completion(action["actionId"]) for action in actions):
        return False
    return all(
        question_id in item.get("pendingVisualReviewIds", []) or item.get("progressId") in review.get("reviewedTodoIds", [])
        for item in active_todo if _missing_todo_receipt(item)
    )


def conflicting_write_receipts(plan: Mapping[str, Any], assessment: Mapping[str, Any]) -> list[dict[str, Any]]:
    claim = ensure_dict(plan.get("completionClaim") or plan.get("completion_claim"))
    if claim.get("satisfied") is not True or ensure_dict(assessment.get("completionGate")).get("reason") != "tool_failed":
        return []
    return [
        {"actionId": action["actionId"], "tool": action["tool"], "status": action["status"],
         **({"target": action["target"]} if action.get("target") else {}),
         **{key: action["outcome"][key] for key in ("summary", "why", "nextAction", "next", "jobId", "executionId", "checkpointId")
            if action["outcome"].get(key)}}
        for action in ensure_dict(assessment.get("task")).get("actions", [])
        if action.get("kind") == "write" and action.get("status") in {"partial", "unknown", "rollback_failed"}
    ]


def _cites_blocker(claim, task):
    cited = ensure_list(claim.get("evidenceActionIds") or claim.get("evidence_action_ids"))
    for action in task.get("actions", ()):
        if action["actionId"] not in cited:
            continue
        status = action["status"]
        if status == "failed" or status in INCOMPLETE_OPERATION_STATES:
            return True
        outcome = ensure_dict(action.get("outcome"))
        if status == "completed" and outcome.get("ready") is False and outcome.get("blockingReasons"):
            return True
    return False


def native_incomplete_reply_reason(
    plan: Mapping[str, Any], assessment: Mapping[str, Any],
    *, active_todo, native_binding, child_read_only, task_loop,
    conflicting_writes=(),
    missing_goal_receipt=False, visual_feedback=(), standalone_answer=False, has_steps=False, unfinished_todos=(),
) -> str:
    """Return the outstanding requirement for a premature native final."""
    if ensure_dict(assessment.get("completionGate")).get("reason") == "child_result_missing":
        return "child_result_missing"
    if not native_binding or plan.get("outputTruncation"):
        return ""
    if any(plan.get(key) for key in ("shellNeeded", "writeNeeded", "skillNeeded")):
        return ""
    if plan.get("plannerFailed") or plan.get("scopeDenied"):
        return ""
    next_step = str(plan.get("nextStep") or assessment.get("nextStep") or "").strip()
    if next_step in {"await_user_instruction", "cancelled", "context_compaction_required", "loop_suppressed",
                     "needs_user_action", "paused", "plan_mode_blocked", "planner_failed", "waiting_for_tool"}:
        return ""
    gate = ensure_dict(assessment.get("completionGate") or plan.get("completionGate"))
    status = str(gate.get("status") or "").strip().casefold()
    reason = str(gate.get("reason") or plan.get("reason") or "").strip().casefold()
    blocker_reasons = {
        "approval_pending", "question_pending", "visual_checkpoint_pending",
        "user_adjustment_handoff", "user_adjustment_stop_unconfirmed",
        "write_readback_pending", "tool_poll_required", "preview_rejection_reported",
        "action_not_terminal", "sub_agent_pending", "context_compaction_required",
        "checkpoint_skip_correction_scope_unverified",
    }
    claim = ensure_dict(plan.get("completionClaim") or plan.get("completion_claim"))
    explicit_incomplete = claim.get("satisfied") is False
    task_snapshot = ensure_dict(assessment.get("task") or plan.get("task"))
    task_status = str(task_snapshot.get("status") or "").strip().casefold()
    missing_check = missing_goal_receipt or any(_missing_todo_receipt(item) for item in active_todo or ())
    if conflicting_writes:
        return "unresolved_write"
    if (standalone_answer and not has_steps and not unfinished_todos
            and claim.get("satisfied") is None and str(plan.get("reply") or "").strip()):
        # A new question can be answered without certifying or cancelling earlier work.
        return ""
    if reason == "unresolved_write":
        if not missing_check:
            return ""
    elif reason in blocker_reasons or status in {"needs_user_action", "awaiting_user", "pending", "unknown", "running"}:
        return ""
    if (child_read_only and status != "failed" and assessment.get("nextStep") == "done"
            and not (plan.get("hardError") or plan.get("businessStatus"))
            and str(plan.get("reply") or "").strip() and task_loop.completed_action_ids()):
        # A read-only child can deliver its findings with explicitly partial coverage.
        return ""
    if reason == "tool_failed" or status == "failed":
        if reason == "tool_failed" and claim.get("satisfied") is True:
            return "tool_failed"
        failures = [action for action in task_snapshot.get("actions", [])
                    if action.get("status") in {"failed", "unknown", "partial", "rollback_failed"}
                    and task_loop.action_blocks_completion(action["actionId"])]
        if not (explicit_incomplete and missing_check and failures and
                all(reportable_pre_mutation_write_failure(action["outcome"]) for action in failures)):
            return ""
    if task_status in {"needs_user_action", "running"}:
        return ""
    if not missing_check and not (explicit_incomplete and visual_feedback):
        if unfinished_todos and not gate and assessment.get("nextStep") == "done":
            if explicit_incomplete and _cites_blocker(claim, task_snapshot):
                return ""
            return "unfinished_task_todos"
        if explicit_incomplete or not task_loop.has_unmet_requirements(include_inherited=not standalone_answer):
            return ""
    return "visual_review_pending" if explicit_incomplete and not missing_check else "missing_acceptance_receipt"
