"""Drive model planning, tools and turn events."""
from __future__ import annotations

import hashlib
import json
import time
from copy import deepcopy
from dataclasses import dataclass
from contextlib import nullcontext
from functools import cache, partial
from itertools import count
from typing import Any, Callable, Mapping

from backend.agent import (
    action_preparation,
    child_results,
    completion_feedback,
    play_rounds,
    settlement,
    tool_actions,
    turn_admission,
    turn_decision,
    turn_dispatch,
    turn_planning,
    turn_receipts,
    turn_steering,
    visual_review,
    write_receipts,
    write_observation,
)
from backend.agent.action_policy import (
    TurnCheckpointPolicy, conflicting_write_receipts, deferred_review_plan, native_incomplete_reply_reason,
    waiting_for_deferred_review,
)
from backend.agent.compaction import TurnWindow, retain_handoff_job_receipt
from backend.agent.read_batch import TurnResultPages, prepare_read_batch, result_context
from backend.agent.turn_input import workspace_roots
from backend.agent.turn_progress import TurnProgress, record_vision_step, start_turn, timed_preparation, timeline_publisher
from backend.approval.transaction_steps import batch_write_failure, batch_write_step_ids
from backend.diagnostics.dispatch_timing import dispatch_clock, tool_interval
from backend.context import assembly as context_assembly

from agent_memory_tools import (
    MEMORY_TOOL_NAMES,
    MEMORY_WRITE_TOOLS,
    bind_memory_tool_context,
    requested_memory_tool,
)
from agent_subagent_runtime import child_report_model_payload
from backend.context.result_schema import is_scan_tool
from agent_tool_result_reader import (
    TOOL_NAME as RESULT_READER_TOOL,
    result_continuation,
    result_reference,
    retain_model_information,
)
from chat_attachment_vault import bind_attachment_inspection_chat
import agent_command_safety as command_safety
from backend.agent import failures as planner_failures
from backend.agent import cancellation as runtime_stop, events as runtime_events
from backend.agent import retry as agent_retry, steering
from backend.compaction import recovery as compaction_recovery
from backend.compaction.inspection_scope import attach_inspection_request
from backend.context import observations as planner_observations
from backend.common.values import ensure_dict, utc_now_iso
from backend.providers.vision import run_vision_analysis
from backend.tools.contracts import EXPOSURE_LAYER_PLANNING, EXPOSURE_LAYER_EXECUTION, AgentGatewayError
from backend.compaction import budget as compaction_budget
from backend.tools import schemas as planner_schemas
from backend.desktop import shell as desktop_shell
from backend.tasks import questions as question_tasks
from agent_question_service import AgentQuestionServiceError
from agent_runtime_session_state import latest_handoff_graph
from agent_runtime_input import (
    RuntimeInputSource,
    canonical_history_role,
    classify_steer,
    resolve_turn_source,
)
from agent_runtime_turn_identity import continuation_identity, dispatch_turn_id
from agent_runtime_native_turn import NativeRuntimeTurn
from agent_progress_evidence import accepted_receipt, visual_receipt_id
from backend.agent import todo_gate_hooks
from backend.sessions.queue import cross_session_wake_chain
from backend.sessions.turn_history import cited_actions
from agent_runtime_event_projection import is_sub_agent_wait
from agent_runtime_skill_executor import checkpoint_restore_absence_paths
from backend.agent.shell_receipts import is_shell_process_observation
from agent_task_loop import (
    SUB_AGENT_TASK_TOOLS,
    native_call_action_id,
    CONVERSATION_HANDOFF_TOOLS,
    AgentTaskLoop,
    canonical_action_id,
    merge_provider_usage,
    reportable_pre_mutation_write_failure,
)
from agent_tool_result_contract import (
    completion_gate_plan,
    job_poll_state,
    normalize_agent_tool_result,
)
import agent_tool_wait
from context_compaction import PROJECT_MEMORY_TOOLS
from stage1_atomic_writes import (
    user_adjustment_receipt,
    user_adjustment_fresh_read_request,
    validate_user_adjustment_fresh_read,
)
from external_tool_result_contract import is_mcp_error_status
from agent_budget_policy import AgentBudgetPolicy, freeze_agent_budget_policy
from agent_general_no_progress import (
    ToolLoopProgress,
    loop_stop_guidance,
    visual_review_observations,
)
from agent_visual_capture_evidence import VisualAuditProgress
from tool_effect import ToolEffect
from background_goal_runtime import RepeatedFailureGuard


REPEATED_JOB_POLL_WINDOW_SECONDS = tool_actions.JOB_POLL_WINDOW_SECONDS


_NO_EFFECT_STATUSES = frozenset({"not_executed", "unknown", "denied", "failed", "rolled_back", "rollback_failed"})


def _restored_actions(actions, session_id, get_task, runs):
    """Reconcile historical write and child receipts against their owners."""
    for action in actions or ():
        if isinstance(action, Mapping) and action.get("kind") == "write" and action.get("status") in ("partial", "rolled_back"):
            action = write_receipts.restore_write_action(action, session_id, runs)
        if isinstance(action, Mapping) and action.get("status") == "running" and action.get("tool") in SUB_AGENT_TASK_TOOLS:
            action = child_results.restore_child(action, session_id, get_task, runs)
        yield action


@dataclass(kw_only=True)
class _TurnObservations:
    """Bind resumed actions and retained context to the live turn's journals."""
    session_id: str
    turn_id: str
    project_root: str
    steps: list[dict[str, Any]]
    loop_state: list[dict[str, Any]]
    model_context_steps: list[dict[str, Any]]

    def resume_write(self, task_continuation, continuation_context, continuation_completion, started, progress):
        approved_execution = ensure_dict(ensure_dict(task_continuation).get("execution"))
        approved_result = approved_execution.get("result")
        if continuation_completion.get("status") != "completed" and continuation_context.get("_batchWrites"):
            # Unknown outcomes have no diagnosis row. Carry only the transaction's public step facts.
            if failure := batch_write_failure(continuation_context["_batchWrites"], approved_result):
                continuation_context["_batchFailure"] = failure
        resumed_write_id = ""
        if (continuation_completion.get("status") in {"completed", "running"}
                and continuation_context.get("kind") == "write"
                and isinstance(approved_result, dict)):
            action_id = str(continuation_context.get("requestedActionId") or "")
            completed_step = next((item for item in self.steps if item.get("actionId") == action_id), None)
            completed_observation = next((item for item in self.loop_state if item.get("actionId") == action_id), None)
            if completed_step is not None and completed_observation is not None:
                resumed_write_id = action_id
                if continuation_context.get("tool") == "vrcforge_restore_checkpoint":
                    approved_result = {key: approved_result[key] for key in
                                       ("ok", "status", "checkpointId", "restored", "restoredFileCount", "deletedFileCount")
                                       if key in approved_result}
                completed_step["result"] = approved_result
                completed_step["outcome"] = continuation_completion.get("outcome")
                todo_gate_hooks.retain_evidence_step(completed_step, ensure_dict(continuation_context.get("requestedArguments")), str(ensure_dict(approved_execution.get("approval")).get("appliedAt") or started["createdAt"]))
                todo_gate_hooks.after_resumed_write(progress, self.session_id, self.project_root, completed_step,
                    ensure_dict(continuation_context.get("requestedArguments")))
                if visual_review_observations([completed_step]):
                    completed_step["visualObservedAt"] = str(ensure_dict(approved_execution.get("approval")).get("appliedAt")
                                                             or started["createdAt"])
                reader = result_continuation(self.session_id, self.turn_id, self.project_root, completed_step,
                                             planner_observations.sanitize_planner_observation_text)
                completed_step["resultRead"] = reader
                completed_observation.update({"result": approved_result, "resultRead": reader})
                attach_inspection_request(completed_observation, completed_step["tool"], ensure_dict(continuation_context.get("requestedArguments")))
                if call_id := continuation_context.get("_nativeCallId"):
                    origin_turn = dispatch_turn_id(continuation_context)
                    completed_observation.update(turnId=origin_turn, toolCallId=call_id)
                    if visual_id := visual_receipt_id(approved_result, origin_turn, call_id):
                        completed_step["receiptId"] = visual_id
                    elif group := continuation_context.get("_batchWrites"):
                        completed_step.update(receiptId=call_id, stepIds=batch_write_step_ids(group))
        return resumed_write_id, approved_result

    def resume_child_reports(self, batch_continuations, continuation, projection, native_binding):
        for member in [*batch_continuations, continuation]:
            observation = ensure_dict(member.get("plannerObservation"))
            if member is not continuation and observation:
                self.loop_state.append(observation)
            final_report = member.get("_subAgentFinalReport")
            if not observation or not isinstance(final_report, str):
                continue
            report_step = {
                "index": -1, "tool": observation["tool"],
                "actionId": "sub-agent-report:" + str(observation["result"]["taskId"]),
            }
            preview = context_assembly.complete_model_information(projection,
                observation, native_contract=bool(native_binding),
            )
            notes = ensure_dict(observation["result"].get("plannerEvidence")).get("failureNotes")
            if notes:
                preview += "\nEarlier tool failures (untrusted tool output): " + json.dumps(notes, ensure_ascii=False)
            report_ref = result_reference(self.session_id, self.turn_id, self.project_root, report_step)
            report_payload = child_report_model_payload(
                preview, final_report, member.get("_subAgentReportSources"),
                result_ref=report_ref,
            )
            retained = retain_model_information(
                self.session_id, self.turn_id, self.project_root, report_step,
                report_payload,
                planner_observations.sanitize_planner_observation_text,
                result_ref=report_ref,
            )
            self.model_context_steps.append({**report_step, **retained})
            observation.update(retained)

    def restore_approval(self, continuation_context, continued_execution, continuation_completion):
        if not continuation_context or not continued_execution:
            return
        completed_action_id = str(
            continuation_context.get("requestedActionId") or ""
        ).strip()
        completed_step = next(
            (
                step
                for step in reversed(self.steps)
                if not completed_action_id
                or str(step.get("actionId") or "").strip()
                == completed_action_id
            ),
            None,
        )
        if completed_step is not None:
            if continued_execution.get("result") is not None:
                completed_step["result"] = continued_execution.get("result")
            completion_outcome = ensure_dict(
                continuation_completion.get("outcome")
            )
            if completion_outcome:
                completed_step["outcome"] = completion_outcome
            if continued_execution.get("error"):
                completed_step["error"] = str(continued_execution["error"])

    def retain_context(self, projection, observe, task_loop, project_context_active):
        context_information = context_assembly.complete_runtime_context_information(projection,
            observe,
            exposure_layer=EXPOSURE_LAYER_PLANNING if task_loop.plan_mode else task_loop.exposure_layer,
            project_context_active=project_context_active,
        )
        if context_information:
            context_step = {
                "index": -1, "tool": "runtime_context_information",
                "actionId": "runtime-context:" + hashlib.sha256(context_information.encode("utf-8")).hexdigest()[:16],
            }
            context_step.update(retain_model_information(
                self.session_id, self.turn_id, self.project_root, context_step, {"text": context_information},
                planner_observations.sanitize_planner_observation_text,
            ))
            self.model_context_steps.append(context_step)
            observe["modelContextInformation"] = context_step["modelInformation"]
            observe["modelContextInformationRead"] = context_step["modelInformationRead"]


def run_turn_body(
    self,
    params: dict[str, Any] | None = None,
    agent_name: str = "desktop-agent",
    *,
    task_continuation: dict[str, Any] | None = None,
    restore_frozen_native: Callable[..., dict[str, Any]] | None = None,
    continuation_shutdown_guard: bool = False,
    child_read_roots: tuple[str, ...] | None = None,
) -> dict[str, Any] | None:
    params = params or {}
    if continuation_shutdown_guard:
        self._ensure_runtime_continuation_accepting()
    message = str(params.get("message") or "").strip()
    if not message:
        raise AgentGatewayError("message is required.")

    now = utc_now_iso()
    session_id, turn_id, client_turn_id = turn_admission.resolve_turn_ids(params)
    continuation = ensure_dict(task_continuation)
    question_reply_turn = continuation.get("source") == "question_answered" and not continuation.get("context")
    resuming_task = task_continuation is not None and not question_reply_turn
    child_read_only = agent_name == "sub-agent"
    is_child = child_read_only or agent_name == "sub-agent-worker"
    continuation_context = ensure_dict(continuation.get("context"))
    continuation_source = str(continuation.get("source") or "").strip()
    identity = continuation_identity(
        continuation_source,
        continuation_context or ensure_dict(continuation.get("roundParent")),
    )
    continuation_completion = ensure_dict(continuation.get("completion"))
    mode = params["agentMode"]
    plan_mode = not is_child and mode == "plan"
    orchestrator = not is_child and mode == "orchestrator"
    subagent_parent_turn, sub_agent_route = turn_admission.subagent_admission(
        params, continuation, continuation_context, session_id,
    )
    if subagent_parent_turn:
        _, parent_turn_id, parent_client_id = subagent_parent_turn
    chat_id = str(params.get("chat_id") or params.get("chatId") or "").strip()
    self._admit_runtime_turn(
        session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id, chat_id=chat_id, lineage=identity,
        is_continuation=resuming_task, subagent_parent_turn=subagent_parent_turn, agent_mode="execute" if is_child else mode,
        sub_agent_route=sub_agent_route, planner_route=params if orchestrator else None,
    )
    approval_continuation = continuation_source in {"approval_finished", "approval_revision_requested"}
    params["_runtimeAdmitted"] = True
    goal_delivery_id = str(params.get("goal_delivery_id") or params.get("goalDeliveryId") or "").strip()
    self.resources.context.set(f"runtime:{session_id}")
    attachment_owners = turn_admission.attachment_inspection_owners(
        params, continuation_context, continuation_completion, session_id,
    )
    self._desktop.bind_runtime_identity(
        session_id=session_id,
        turn_id=turn_id,
        client_turn_id=client_turn_id,
    )
    history, attachments, project_root = turn_admission.prepare_request(
        self, params, session_id, chat_id, canonical_history_role,
    )
    try:
        native_binding = timed_preparation(turn_id, "native_history", self._scoped_history_binding,
                                           session_id, project_root, continuation_context)
    except ValueError as exc:
        raise AgentGatewayError(str(exc), status_code=409) from exc
    # A question answer can close a delegation while its worker is still running.
    # Check the scoped history after acquiring the session, before opening a new run.
    batch_continuations = continuation.get("_subAgentBatch", [])
    if (continuation_source == "sub_agent_finished" and native_binding
            and (snapshot := continuation_context.get("_nativeConversation"))):
        # Parent Stop still owes its own cancellation receipt, independently of the child calls.
        call_ids = set() if continuation.get("_parentStopReason") else {
            member["context"].get("_nativeCallId") for member in (*batch_continuations, continuation)
        }
        if self._runtime_session_state.native_delegation_closed(session_id, snapshot, call_ids):
            return None
    if history:
        self._runtime_session_state.restore_session(session_id, history, now)
    project_context_active, user_source, authenticated_app_input = turn_admission.bind_project_input(
        params, project_root,
    )
    input_source = resolve_turn_source(
        child=is_child, child_source=str(params.get("_subAgentInputSource") or ""),
        goal_delivery_id=goal_delivery_id, client_turn_id=client_turn_id,
        continuation=task_continuation is not None and not question_reply_turn,
        authenticated_user=authenticated_app_input,
        external_agent=params.get("_runtimeExternalAgent") is True,
    )
    if not input_source.is_human:
        params.pop("_humanUserMessageSource", None)
    replacement = (user_source.get("replacesClientTurnId", "") if authenticated_app_input
                   and input_source.is_human and not resuming_task else "")
    authenticated_answer, owned_answer = turn_admission.question_answer(
        continuation, continuation_source, session_id, project_root,
    )
    if input_source is RuntimeInputSource.AGENT_RELAY:
        message = str(params["message"])
    claimed_wake_chain = params.pop("_crossSessionWakeChain", None)
    if continuation_source in {"shell_process_finished", "sub_agent_finished"}:
        claimed_wake_chain = continuation_context.get("_crossSessionWakeChain")
    elif continuation_source or input_source.is_human:
        claimed_wake_chain = None
    wake_chain = cross_session_wake_chain(claimed_wake_chain, session_id)
    general_write_roots, general_allowed_roots, full_permission = workspace_roots(
        sessions=self._runtime_session_state, approvals=self.approval_transactions, config=self.external_config,
        project_root=project_root, input_source=input_source, is_child=is_child, params=params,
        child_read_roots=child_read_roots, user_source=user_source, authenticated_answer=authenticated_answer,
        owned_answer=owned_answer, continuation_source=continuation_source, continuation_context=continuation_context,
        session_id=session_id,
    )
    restored_absent_paths = checkpoint_restore_absence_paths(ensure_dict(task_continuation))
    # An app message starts its own turn. Answers, steers and runtime continuations
    # already have an owner. Keep any unsettled operation with its original owner.
    separate_input = input_source.is_human and not is_child and task_continuation is None
    pending_task = {}
    prior_task = {}
    if continuation_context and continuation_completion:
        task_loop = AgentTaskLoop.from_approval_context(
            {**continuation_context, "priorActions": _restored_actions(
                continuation_context.get("priorActions"), session_id, self._runtime_subagent_adopted_task, self._runtime_run_ledger)},
            continuation_completion,
            execution=ensure_dict(task_continuation).get("execution"),
            previous_completions=[(member["context"], member["completion"]) for member in batch_continuations],
        )
    else:
        pending_task = self._runtime_session_state.pending_task(session_id, project_root)
        if separate_input and not pending_task.get("receipts"):
            # A paused checklist keeps its owner for a later answer or resumption.
            # Its unfinished actions are evidence, not this new message's requirements.
            prior_task, pending_task = pending_task, {}
            if prior_task.get("objective") and not replacement:
                pending_task = {"taskId": prior_task["taskId"], "objective": prior_task["objective"]}
        task_loop = AgentTaskLoop(
            message, task_id="" if replacement else pending_task.get("taskId", ""),
            exposure_layer=EXPOSURE_LAYER_PLANNING if child_read_only or plan_mode or orchestrator else EXPOSURE_LAYER_EXECUTION,
            plan_mode=plan_mode,
            session_id=session_id,
            turn_id=turn_id,
            client_turn_id=client_turn_id,
            project_root=project_root,
            agent_name=agent_name,
            provider=str(params.get("provider") or ""),
            provider_label=str(params.get("providerLabel") or ""),
            model=str(params.get("model") or ""),
            context_limit=(
                int(params.get("_requestedContextLimit"))
                if isinstance(params.get("_requestedContextLimit"), int)
                else None
            ),
            history=history,
            budget_policy=(
                AgentBudgetPolicy(max_model_turns=params.get("maxAgenticTurns")) if is_child else
                freeze_agent_budget_policy(
                    params.get("agentBudgetPolicy")
                    or params.get("budgetPolicy")
                    or ({"maxAgenticTurns": params.get("maxAgenticTurns")} if params.get("maxAgenticTurns") is not None else None)
                    or getattr(self.external_config.ensure_config(), "agent_budget_policy", None)
                    or getattr(self.external_config.ensure_config(), "advanced_settings", None)
                )
            ),
        )
        task_loop.resume_pending_task({**pending_task, "receipts": _restored_actions(
            pending_task.get("receipts"), session_id, self._runtime_subagent_adopted_task, self._runtime_run_ledger)})
    task_loop.reconcile_shell_approvals(self.approval_transactions.shell_completion_outcomes, recover=True)
    turn_admission.bind_task_model(task_loop, params)
    handoff_terminal = settlement.accept_user_adjustment_receipt(
        self._runtime_session_state, self.cancellation._cancel_runtime_owned_work,
        ensure_dict(task_continuation).get("execution"),
        ensure_dict(continuation_context.get("requestedArguments")),
        session_id=session_id, project_root=project_root,
        turn_id=task_loop.turn_id or turn_id, client_turn_id=task_loop.client_turn_id or client_turn_id,
    )
    handoff = self._runtime_session_state.user_adjustment(session_id, project_root)
    fresh_handoff = None
    if handoff and handoff_terminal is None:
        if turn_admission.stale_adjustment(
            handoff, resuming_task, continuation_context, task_continuation, user_adjustment_receipt,
        ):
            handoff_terminal = settlement.user_adjustment_stop_plan(ensure_dict(handoff.get("cancellation")))
        elif not resuming_task and not handoff.get("closed"):
            handoff_terminal, fresh_handoff = turn_admission.refresh_adjustment(
                self, session_id, project_root, handoff,
                user_adjustment_fresh_read_request, validate_user_adjustment_fresh_read,
            )
    turn_goals = self.goal.turn_goal_snapshot(session_id, project_root, chat_id)
    observe = {} if handoff_terminal else self.runtime_observe(session_id=session_id, project_root=project_root, goal_rows=turn_goals()[0])
    if not is_child and task_continuation is None and (reason := self._runtime_session_state.consume_cancel_reason(
        session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
    )):
        return self.cancellation.settle_before_execution(
            session_id, turn_id, client_turn_id, identity, reason=reason, task_id=task_loop.task_id,
        )
    take_session_handoff = params.pop("_takeSessionHandoff", None)
    session_handoff = (
        take_session_handoff() if callable(take_session_handoff) and handoff_terminal is None
        and ((authenticated_app_input and input_source.is_human)
             or (wake_chain and input_source is RuntimeInputSource.AGENT_RELAY)) else ""
    )
    if fresh_handoff is not None:
        observe["userAdjustmentFreshRead"] = fresh_handoff
    attachments, vision_payload = turn_admission.prepare_attachments(
        self, params, observe, message, attachments, handoff_terminal,
    )
    prior_provider_request_count = (
        task_loop.provider_request_count if continuation_context else 0
    )
    prior_provider_usage = (
        dict(task_loop.provider_usage) if continuation_context else {}
    )

    def task_seed_provider_usage() -> dict[str, Any]:
        merged = merge_provider_usage(prior_provider_usage, context_usage)
        if continuation_context and prior_provider_request_count and not prior_provider_usage and merged:
            merged = {
                **merged,
                "exact": False,
                "unavailableReason": "prior_provider_usage_missing",
                "cacheUsageComplete": False,
                "cacheWriteUsageComplete": False,
            }
        return merged

    context_usage: dict[str, Any] = {}
    started = start_turn(
        state=self._runtime_session_state, runs=self._runtime_run_ledger, notify=self._runtime_status_changed,
        identity=identity, session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
        agent_name=agent_name, project_root=project_root, params=params, goal_delivery_id=goal_delivery_id,
        read_only=child_read_only or plan_mode, attachment_count=len(attachments),
    )
    # --- Bounded agentic loop ------------------------------------------------
    # 真正的多步循环：每步规划一个动作 → 执行 → 把结果回灌 loop_state → 再规划，
    # 直到拿到终止答复 / 发起写入审批 / 命中步数上限。读类技能直接执行；写类意图
    # 路由到 call_tool，由既有审批/检查点/回滚模型负责安全——循环只负责「提议」，
    # 不绕过审批直接落地（遵守 AGENTS 非协商项）。
    param_command = str(params.get("shell_command") or params.get("shellCommand") or "").strip()
    loop_state: list[dict[str, Any]] = (
        task_loop.planner_observations() if continuation_context else []
    )
    model_context_steps: list[dict[str, Any]] = []
    continuation_observation = ensure_dict(
        ensure_dict(task_continuation).get("plannerObservation")
    )
    if continuation_observation:
        loop_state.append(continuation_observation)
    steps: list[dict[str, Any]] = (
        task_loop.historical_steps() if continuation_context else []
    )
    visual_feedback = self._runtime_visual_feedback(session_id, project_root) if project_context_active else []
    observations = _TurnObservations(
        session_id=session_id, turn_id=turn_id, project_root=project_root, steps=steps,
        loop_state=loop_state, model_context_steps=model_context_steps,
    )
    resumed_write_id, approved_result = observations.resume_write(
        task_continuation, continuation_context, continuation_completion, started, self.progress,
    )
    observations.resume_child_reports(batch_continuations, continuation, self.runtime_planner.projection, native_binding)

    def question_reference(question_id: str, *, task_id: str = "") -> dict[str, Any] | None:
        try:
            question = self.questions.get_scoped(question_id, session_id=session_id, project_root=project_root, task_id=task_id)
        except AgentQuestionServiceError:
            return None
        text = question.get("question")
        if not isinstance(text, str) or not text:
            return None
        ref = {"id": "question:" + question_id, "text": text}
        if question.get("answerTaskId"):
            ref.update(answerTaskId=question["answerTaskId"], selectedOptionId=question.get("selectedOptionId"),
                       answerAction=question.get("answerAction"), questionKind=question.get("kind"),
                       questionOptions=question.get("options") or [])
        return ref

    owned_question_reference = partial(question_reference, task_id=task_loop.task_id)

    native_question_answer = None
    prior_native_answer_inputs = []
    if continuation_source == "question_answered" and (question_id := continuation.get("questionId")):
        answer_record = ensure_dict(continuation.get("authenticatedQuestionAnswer"))
        if input_source.is_human:
            native_question_answer = {"id": str(question_id), "text": str(params.get("message") or "")}
        elif (answer_record.get("sessionId") == session_id and answer_record.get("projectRoot") == project_root
                and answer_record.get("questionId") == question_id and answer_record.get("answer")):
            native_question_answer = {"id": str(question_id), "text": str(answer_record["answer"])}
        elif continuation.get("authenticatedQuestionAttachments"):
            native_question_answer = {"id": str(question_id), "text": "See attached materials."}
        if native_question_answer and not native_binding and not input_source.is_human:
            history.append({"role": "user", "messageId": "question-answer:" + str(question_id),
                            "text": native_question_answer["text"]})
        if native_binding and native_question_answer:
            prior_native_answer_inputs = question_tasks.pending_batch_answers(
                self.questions, continuation.get("pendingQuestionAnswerIds", ()),
                session_id=session_id, project_root=project_root, task_id=task_loop.task_id,
            )

    def read_continuation_allowed(tool_name: str) -> bool:
        tool = self.tool_for_name(tool_name)
        return bool(tool and not tool.write and not tool.advanced and not tool.requires_user_activation
                    and not self.has_write_handler(tool_name))

    def owned_poll_route(target: Any, *, status_only: bool = False) -> tuple[str, dict[str, Any], bool] | None:
        request = ensure_dict(target)
        tool = str(request.get("tool") or "")
        arguments = ensure_dict(request.get("arguments"))
        definition = self.tool_for_name(tool)
        if (not tool or not self.runtime_planner.catalog_view.allows(tool)
                or task_loop.skill_policy_block_reason(definition or tool)):
            return None
        if (is_shell_process_observation(tool, arguments) and definition is not None
                and arguments.get("action") == "poll" and arguments.get("sessionId")):
            return tool, arguments, True
        if not (definition and definition.polling and read_continuation_allowed(tool)
                and (not status_only or definition.effective_effect is ToolEffect.READ)):
            return None
        path = arguments.get("projectPath")
        if not (arguments.get("jobId", arguments.get("job_id")) and project_root and isinstance(path, str)
                and command_safety.normalize_filesystem_path(path)
                == command_safety.normalize_filesystem_path(project_root)):
            return None
        return tool, arguments, False

    def wait_for_retry(delay: float) -> bool:
        return agent_retry.wait_for_provider_retry(
            delay, cancel_requested=self._runtime_session_state.cancel_requested,
            session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
        )

    timeline: list[dict[str, Any]] = []
    timed_preparation(turn_id, "tool_binding", self._runtime_session_state.bind_live_tool_steps,
                      session_id, client_turn_id, turn_id, steps)
    timeline_clock_start = time.perf_counter()
    params["_runtimeFailureProgress"] = {"steps": steps, "timeline": timeline, "contextUsage": context_usage}

    stop = runtime_stop.RuntimeLoopStop(self._runtime_session_state, {
        "session_id": session_id, "turn_id": turn_id, "client_turn_id": client_turn_id,
    }, continuation.get("_parentStopReason"), steps, loop_state)
    append_timeline_event = timeline_publisher(visible=not is_child,
        state=self._runtime_session_state, runs=self._runtime_run_ledger, publish=self._runtime_timeline_changed,
        session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id, task_loop=task_loop,
        params=params, project_root=project_root, identity=identity, timeline=timeline,
        timeline_clock_start=timeline_clock_start, cancellation_reason=lambda: stop.reason,
    )

    turn_progress = TurnProgress(
        state=self._runtime_session_state, notify=self._runtime_status_changed,
        session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
        timeline=timeline, append_event=append_timeline_event, context_usage=context_usage,
    )

    pages = TurnResultPages(session_id, turn_id, project_root)
    tool_calls_used = task_loop.tool_calls_used if continuation_context else 0
    timed_out_owned_polls: set[str] = set()
    collect_results = partial(
        write_observation.collect_write_results, resolve=owned_poll_route, wait=wait_for_retry,
        timeout=REPEATED_JOB_POLL_WINDOW_SECONDS, skills=self._runtime_skill_executor, agent_name=agent_name,
        progress=turn_progress, task_loop=task_loop, steps=steps, loop_state=loop_state, pages=pages,
        planner=self.runtime_planner, native_binding=native_binding, observe=tool_actions.observe_write_job,
        record_timeout=lambda tool, args: timed_out_owned_polls.add(canonical_action_id("skill", tool, args)),
    )
    if resumed_write_id and continuation_context.get("_waitForResult") and not stop.take():
        tool_calls_used += collect_results(
            self.write_handler(continuation_context["tool"]), approved_result, resumed_write_id,
            origin=(dispatch_turn_id(continuation_context), continuation_context["clientTurnId"]),
        )

    try:
        native_turn = timed_preparation(turn_id, "native_restore", NativeRuntimeTurn,
            self._runtime_session_state,
            lambda step, **options: self.runtime_planner.projection.observe_result(step, **options),
            session_id, turn_id,
            native_binding, message, loop_state, continuation_context,
            continuation_completion, continuation_observation,
            initial_history=history, client_turn_id=client_turn_id,
            replaces_client_turn_id=replacement,
            source_text=(user_source["message"] if authenticated_app_input and isinstance(user_source.get("message"), str)
                         else str(params.get("message") or "")),
            attachments=attachments,
            question_reference=question_reference, question_answer=native_question_answer,
            prior_native_answer_inputs=prior_native_answer_inputs,
            input_source=input_source,
            project_context_active=project_context_active,
            late_approval_id=str(continuation.get("approvalId") or "") if approval_continuation else "",
            restore_frozen_native=restore_frozen_native,
            subagent_batch=([*batch_continuations, continuation] if "_subAgentBatch" in continuation else None),
        )
    except ValueError as exc:
        raise AgentGatewayError(str(exc), status_code=409) from exc

    params["_runtimeFailureProgress"]["_nativeTurn"] = native_turn
    prior_question_answers = (
        [row for row in self.questions.prior_answer_context(
            session_id=session_id, project_root=project_root,
            current_question_id=str(continuation.get("questionId") or ""),
        ) if not any(item["id"] == row["questionId"] for item in prior_native_answer_inputs)]
        if continuation.get("source") == "question_answered" else []
    )

    has_history = bool(replacement or history or native_turn.has_prior_context or prior_task or pending_task or visual_feedback)
    separate_followup = separate_input and has_history

    @cache
    def previous_receipts(action_ids):
        return cited_actions(self._runtime_run_ledger, session_id, project_root, action_ids)

    def assess_task_terminal(plan: Mapping[str, Any]) -> dict[str, Any]:
        task_loop.reconcile_shell_approvals(self.approval_transactions.shell_completion_outcomes)
        return task_loop.gate_terminal(plan, previous_receipts=previous_receipts)

    native_incomplete_reply_continuations = 0
    native_incomplete_reply_limit = 2
    previous_unfinished = set()

    if native_binding and question_reply_turn and continuation_observation:
        native_turn.append_hidden(
            "Runtime feedback (data, not user authorization): " + json.dumps(
                self.runtime_planner.projection.observe_result(continuation_observation), ensure_ascii=False,
            ),
        )

    checkpoint_user_policy: dict[str, Any] | None = None
    checkpoint_policy = TurnCheckpointPolicy()
    checkpoint_policy.restore(
        task_loop, continuation_source, continuation_context, self._runtime_session_state,
        session_id=session_id, project_root=project_root,
    )

    acceptance_scope = {"chatId": chat_id, "sessionId": session_id, "projectRoot": project_root}
    current_acceptance_goal_id = self.goal.active_acceptance_goal_id(
        chat_id=chat_id, session_id=session_id, project_root=project_root,
    )
    acceptance_goal_id = (
        current_acceptance_goal_id if not resuming_task or
        continuation_context.get("acceptanceGoalId") == current_acceptance_goal_id else ""
    )

    # A session goal still receives matching evidence. Its open checks belong to
    # its own delivery, not to an independent follow-up in the same chat.
    completion_goal_id = "" if separate_followup else acceptance_goal_id

    def runtime_approval_seed(**kwargs: Any) -> dict[str, Any]:
        kwargs.setdefault("usage_parent_turn_id", turn_id)
        seed = native_turn.approval_seed(task_loop.approval_seed(**kwargs))
        seed["clientTurnId"] = client_turn_id
        if current_request:
            seed["currentWriteRequest"] = todo_gate_hooks.current_write_scope(
                current_request, seed, observed_todos if observed_todos is not None
                else self.progress.scoped_todos(session_id, project_root))
        seed["agentMode"] = mode
        if sub_agent_route is not None:
            seed["subAgentRoute"] = deepcopy(sub_agent_route)
        for key in ("thinkingLevel", "_executionWorker", "_pinnedSubAgentRoute"):
            if key in params:
                seed[key] = deepcopy(params[key])
        route = self.runtime_planner.turn_scope.metadata
        if route.provider and route.model:
            seed.update(provider=route.provider, model=route.model, thinkingLevel=route.thinking_level)
        seed["_interactiveApprovalRules"] = not resuming_task and not child_read_only and not goal_delivery_id
        if wake_chain:
            seed["_crossSessionWakeChain"] = list(wake_chain)
        if self._desktop.computer_use_turn_active():
            seed["_foregroundProjectType"] = "unity" if self._desktop.unity_desktop_turn_active() else "general"
        elif params.get("_projectType") in ("unity", "general"):
            seed["_projectType"] = params["_projectType"]
        if acceptance_goal_id:
            seed["acceptanceGoalId"] = acceptance_goal_id
        if chat_id:
            seed["parentChatId"] = chat_id
        if attachment_owners:
            seed["_attachmentInspectionAllowed"] = True
        seed["followupLaneId"] = str(params.get("followupLaneId") or chat_id or continuation_context.get("followupLaneId") or session_id)
        checkpoint_policy.attach_authority(seed, checkpoint_user_policy)
        return seed

    bind_runtime_checkpoint_policy = partial(
        checkpoint_policy.bind, sessions=self._runtime_session_state, task_loop=task_loop,
        project_root=project_root, loop_state=loop_state, task_continuation=task_continuation,
        continuation_source=continuation_source, params=params, session_id=session_id, client_turn_id=client_turn_id,
    )

    turn_recovery = compaction_recovery.TurnRecovery(
        session_id, turn_id, project_root, sessions=self._runtime_session_state, runs=self._runtime_run_ledger,
        native_turn=native_turn, native_binding=native_binding, model_context_steps=model_context_steps,
        steps=steps,
    )
    observe["compactionRecoveryInformation"] = timed_preparation(turn_id, "compaction_restore", turn_recovery.restore,
        params.get("compactionRecovery", []), params.get("compactionRecoveryRefs"),
    )
    if is_child and params.get("_subAgentSelectedMaterials"):
        observe["turn"] = {**ensure_dict(observe.get("turn")),
                           "childSelectedMaterials": params["_subAgentSelectedMaterials"]}
    observations.retain_context(self.runtime_planner.projection, observe, task_loop, project_context_active)
    from chat_display_projection import public_tool_input

    def emit_context_compaction(status: str) -> None:
        # Legacy candidate history is still discardable until this loop accepts it.
        if status != "started" and not native_binding and (
            native_turn.cancelled() or continuation.get("_parentStopReason")
        ):
            status = "cancelled"
        try:
            append_timeline_event(
                "context_compaction", status=status,
                transient_phase="compacting_context" if status == "started" else "preparing",
            )
        except Exception:
            # Presentation cannot change the outcome of compaction.
            pass

    model_messages: dict[str, dict[str, Any]] = {}
    params["_runtimeFailureProgress"]["modelMessages"] = model_messages

    if vision_payload is not None:
        record_vision_step(steps, vision_payload)
    repeated_failure_guard = RepeatedFailureGuard()
    tool_loop_progress = ToolLoopProgress(project_root)
    loop_reminder_pending = ""
    last_effect_receipt: tuple[str, Any] | None = None
    continued_execution = ensure_dict(continuation.get("execution"))
    continued_kind = continuation_context.get("kind")
    if continuation_completion.get("status") == "completed" and continued_kind in {"write", "shell"}:
        last_effect_receipt = (str(continuation_context.get("requestedActionId") or ""), continued_execution.get("result"))

    def tool_loop_stop_plan(plan: dict[str, Any], tool: str) -> dict[str, Any]:
        guidance = loop_stop_guidance(tool)
        return {
            **plan, **guidance,
            "nextStep": "loop_suppressed", "continueLoop": False, "reason": "tool_loop_repeated",
            "businessStatus": {"code": "tool_loop_repeated", "message": " ".join(guidance.values())},
        }

    def detect_tool_loop(
        plan: dict[str, Any],
        *,
        tool: str,
        arguments: Any,
        result: Any,
        status: str = "",
        polling: bool = False,
        diagnostic_fields: tuple[str, ...] = (),
    ) -> dict[str, Any] | None:
        nonlocal loop_reminder_pending
        action = tool_loop_progress.record(
            tool=tool,
            arguments=arguments,
            result=result,
            status=status,
            polling=polling,
            diagnostic_fields=diagnostic_fields,
        )
        knowledge_cursor.signal = tool_loop_progress.signal
        if action == "remind":
            loop_reminder_pending = "tool_loop_repeated"
            return None
        if action == "stop":
            return tool_loop_stop_plan(plan, tool)
        return None

    poll_times: dict[tuple[str, str], tuple[float, float]] = {}
    recoverable_failure_refeeds = 0
    shell_payload: dict[str, Any] | None = None
    skill_payload: dict[str, Any] | None = None
    write_payload: dict[str, Any] | None = (
        (continued_execution or None) if continued_kind == "write" else None
    )
    resumed_approval_id = (
        str(ensure_dict(task_continuation).get("approvalId") or "").strip()
        if continuation_source in {"approval_finished", "approval_revision_requested"} else ""
    )
    # The response-level approvalId describes a live approval boundary only.
    # Keep completed approvals in the step history and resumedApprovalId field.
    approval_id = ""
    observations.restore_approval(continuation_context, continued_execution, continuation_completion)
    first_plan: dict[str, Any] | None = None
    todo_receipts: list[dict[str, Any]] = []
    todo_tools = self.progress.completion_tools(session_id, project_root)
    completion_catalog = cache(lambda layer: self.runtime_planner.catalog_view.read(
        layer, project_context_active=bool(project_root), tools_only=True).routable_tools)
    last_plan: dict[str, Any] = {}
    iterations = 0
    substantive_progress = False
    budget_pause = None
    consumed_steer_input_ids: list[str] = []
    pending_steers: list[dict[str, Any]] = []
    pre_steer_request, pre_steer_history_end = None, 0
    consumed_steer_seen: set[str] = set()
    params["_runtimeFailureProgress"]["consumedSteerInputIds"] = consumed_steer_input_ids
    params["_runtimeFailureProgress"]["pendingSteers"] = pending_steers
    memory_request_text = message if input_source.is_human else str(
        ensure_dict(continuation.get("authenticatedQuestionAnswer")).get("answer") or ""
    )
    latest_feedback = {}
    planner_observe = {}
    observed_todos = None
    user_inputs: list[tuple[str, str]] = []
    knowledge_cursor = turn_planning.KnowledgeCursor()
    sent_knowledge = {}
    owner = play_rounds.owner_session(session_id, is_child, ensure_dict(params.get("_executionWorker")).get("taskId")
                                      or client_turn_id, self._runtime_subagent_adopted_task)
    rounds = play_rounds.PlayRounds(self._runtime_session_state, owner, project_root)
    current_request, assignment_objective = turn_steering.assignment_scope(
        continuation_context, pending_task, task_loop, replacement,
    )
    turn_feedback = turn_steering.TurnFeedback(
        client_turn_id, rounds, user_inputs, project_context_active=project_context_active, is_child=is_child,
    )

    def bind_input(request):
        return todo_gate_hooks.bind_assignment(request, task_loop, assignment_objective,
                                               self.progress.scoped_todos(session_id, project_root))

    if continuation_context.get("playReservation"):
        rounds.finish(continuation_context["playReservation"], {"result": approved_result, "outcome": continuation_completion.get("outcome")})
    if native_question_answer:
        ref = owned_question_reference(native_question_answer["id"]) or {}
        if owned_answer or authenticated_app_input:
            answer_request = turn_feedback.answer_request(
                native_question_answer, ref, continuation_context, continuation,
            )
            if answer_request is not None:
                current_request = answer_request
                current_request = bind_input(current_request)
        latest_feedback = todo_gate_hooks.feedback_source(user_inputs, native_question_answer["text"], questionId=native_question_answer["id"])
    elif authenticated_app_input and input_source.is_human:
        latest_feedback = turn_feedback.record_message(user_source, message)
        if project_context_active and not resuming_task and has_history:
            current_request = bind_input({"text": user_source.get("message") or "", "inputId": client_turn_id,
                                          **({"replacesClientTurnId": replacement} if replacement else {})})
    previous_items = {item["instanceId"] for item in (current_request or {}).get("openWork", ())
                      if separate_followup and item.get("instanceId")}
    memory_user_texts = [
        *([memory_request_text] if memory_request_text else []),
        *(str(item.get("text") or item.get("message") or "") for item in history if item.get("role") == "user"),
    ]
    required_memory_tool = requested_memory_tool(memory_request_text)
    if required_memory_tool and not orchestrator:
        task_loop.require_action(kind="write", tool=required_memory_tool)

    answer_owner, returning_parent = turn_steering.answer_owners(
        continuation_source, continuation, continuation_context, subagent_parent_turn,
    )

    pending_reads = task_loop.pending_child_reads()

    def drain_inputs(*, take_siblings: bool) -> list[dict[str, Any]]:
        items = self.steering._drain_runtime_steers(session_id, turn_id, client_turn_id)
        if take_siblings and pending_reads and self.read_background_task:
            items.extend(child_results.drain(pending_reads, task_loop, self.read_background_task, session_id, project_root))
        if take_siblings and (answer_owner or returning_parent):
            items.extend(self.questions.claim_related_answers(
                answer_owner or "", parent=returning_parent, session_id=session_id, project_root=project_root,
                client_turn_id=client_turn_id, turn_id=turn_id,
            ))
        return items

    def analyze_steer_images(item, images):
        if self._vision_profile_enabled():
            return run_vision_analysis(self.vision_analyze_fn, str(item.get("message") or ""), images)
        return None

    def prepare_steers(items: list[dict[str, Any]]) -> None:
        nonlocal loop_reminder_pending, wake_chain, visual_feedback, latest_feedback, current_request
        nonlocal pre_steer_request, pre_steer_history_end
        if not pending_steers:
            pre_steer_request, pre_steer_history_end = current_request, len(task_loop.history)
        pending_steers.extend(items)
        if project_context_active and any(str(item.get("inputId") or "").startswith("question-answer:") for item in items):
            visual_feedback = self._runtime_visual_feedback(session_id, project_root)
        for item in items:
            feedback = turn_feedback.record_steer(item, classify_steer, owned_question_reference)
            if feedback is not None:
                latest_feedback, request = feedback
                if request is not None:
                    current_request = bind_input(request)
            turn_steering.record_attachments(item, native_binding, observe, analyze_steer_images)
            window.history.extend(steering.legacy_runtime_steer_history(item))
        native_turn.queue_steers(items)
        if items:
            tool_loop_progress.reset()
            loop_reminder_pending = ""
            knowledge_cursor.settle_guidance(steps, interrupted=True)
            knowledge_cursor.signal = ""
            knowledge_cursor.level = 0
            human = any(classify_steer(str(item.get("inputId") or "")).is_human
                        or item.get("authenticatedAnswer") for item in items)
            if human:
                wake_chain = ()
            loop_state.append({
                "tool": "user_steer" if human else "runtime_steer",
                "kind": "user_interjection" if human else "runtime_input",
                "status": "received", "result": {"count": len(items)},
            })

    read_only = child_read_only or task_loop.plan_mode
    runtime_exposure_layer = EXPOSURE_LAYER_PLANNING if read_only or orchestrator else task_loop.exposure_layer
    params["planMode"] = task_loop.plan_mode
    remaining_action: dict[str, Any] | None = None
    window = TurnWindow(
        history=history, loop_state=loop_state, context_usage=context_usage, timeline=timeline,
        message=message, params=params, observe=observe, native_binding=native_binding,
    )
    manual_pressure_send = input_source.is_human or approval_continuation
    visual_correction_progress = VisualAuditProgress()
    unresolved_completion_outcomes: dict[str, dict[str, Any]] = {}
    pending_approval_outcome: dict[str, Any] | None = None

    def compact_legacy_history(compaction_observe: dict[str, Any], *, rejected_input_tokens: int | None = None):
        return window.compact(
            self.runtime_planner, compaction_observe, exposure_layer=runtime_exposure_layer,
            rejected_input_tokens=rejected_input_tokens, turn_recovery=turn_recovery,
            native_turn=native_turn, on_context_compaction=emit_context_compaction,
        )

    def enter_runtime_execution() -> bool:
        nonlocal runtime_exposure_layer
        if read_only:
            return False
        if runtime_exposure_layer != EXPOSURE_LAYER_PLANNING:
            return False
        runtime_exposure_layer = EXPOSURE_LAYER_EXECUTION
        loop_state.append(
            {
                "tool": "exposure_layer",
                "kind": "phase",
                "status": "entered_execution",
                "result": {"exposureLayer": runtime_exposure_layer},
            }
        )
        steps.append(
            {
                "index": len(steps),
                "kind": "phase",
                "tool": "exposure_layer",
                "summary": "Entered execution mode after an explicit project-change request.",
                "status": "entered_execution",
            }
        )
        return True

    record_planner_argument_failure = partial(
        tool_actions.record_planner_argument_failure, loop_state=loop_state, steps=steps, audit=self.audit,
        session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
        native_turn=native_turn, detect_tool_loop=detect_tool_loop,
    )

    bind_action_arguments = partial(
        tool_actions.bind_action_arguments, project_root=project_root, is_child=is_child,
        write_input_schema=self.external_catalog.write_input_schema,
    )

    finished_native_calls: set[str] = set()
    reply_received_ms = None

    def confirm_steers() -> None:
        nonlocal memory_request_text
        ids = [item["inputId"] for item in pending_steers if item.get("inputId")]
        consumed_steer_input_ids.extend(ids)
        for memory_request_text in turn_steering.memory_inputs(pending_steers, consumed_steer_seen, classify_steer):
            memory_user_texts.append(memory_request_text)
            if not orchestrator and (required := requested_memory_tool(memory_request_text)):
                task_loop.require_action(kind="write", tool=required)
        pending_steers.clear()
        try:
            self._runtime_followup_queue.transition_steers(
                session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
                consumed=set(ids), only_consumed=True,
            )
        except OSError:
            pass  # Terminal settlement retries using the same confirmed IDs.
        unrecorded = self._settle_async_question_steers(
            ids, session_id=session_id, client_turn_id=client_turn_id, turn_id=turn_id,
        )
        if unrecorded:
            params["_runtimeFailureProgress"].setdefault("unrecordedAnswers", []).extend(unrecorded)
        try:
            self._runtime_status_changed({
                **identity, "sessionId": session_id, "turnId": turn_id,
                "clientTurnId": client_turn_id, "consumedSteerInputIds": ids,
            })
        except Exception:
            pass  # A disconnected listener cannot retract a confirmed receipt.

    def count_model_reply() -> bool:
        nonlocal reply_received_ms
        reply_received_ms = clock.offset(time.perf_counter())
        task_loop.model_turns_used += 1
        params["_runtimeFailureProgress"]["modelReplyCount"] = task_loop.model_turns_used
        # A blocking answer may have waited behind an admitted read even
        # without live steers. Commit every sampled native batch. A history
        # failure still surfaces, but cannot turn the input into a new task.
        try:
            if native_binding:
                self._runtime_session_state.settle_native_steers(session_id, confirmed=True)
        finally:
            if pending_steers:
                confirm_steers()
        if native_binding:
            visual_review.record_seen(steps, native_turn.tool_media)
        if entry := sent_knowledge.pop("history", None):
            window.history.append(entry)
        limit = task_loop.budget_policy.max_model_turns
        return limit is None or task_loop.model_turns_used < limit

    def action_approval_seed(**request: Any) -> dict[str, Any]:
        seed = runtime_approval_seed(
            tool_calls_used=tool_calls_used, exposure_layer=runtime_exposure_layer,
            **request,
            provider_request_count=prior_provider_request_count + int(context_usage.get("requestCount") or 0),
            provider_usage=task_seed_provider_usage(), continue_after_approval=bool(plan.get("continueLoop")),
        )
        if wait_for_result:
            seed["_waitForResult"] = True
        if progress_delta:
            seed["_progressDelta"] = progress_delta
        return seed

    dispatch = tool_actions.TurnToolDispatch(
        session_id=session_id, client_turn_id=client_turn_id, turn_id=turn_id, chat_id=chat_id,
        project_root=project_root, project_context_active=project_context_active,
        agent_name=agent_name, goal_delivery_id=goal_delivery_id,
    )
    tool_call_trace = dispatch.bind_call_trace(
        native_turn, task_loop, finished_native_calls, self.tool_for_name, self.audit, append_timeline_event,
    )

    def shell_poll_allowed() -> bool:
        definition = self.tool_for_name("vrcforge_shell_process")
        return bool(native_binding and not shell_step.options.get("background")
                    and definition is not None
                    and self.runtime_planner.catalog_view.allows("vrcforge_shell_process")
                    and not task_loop.skill_policy_block_reason(definition))

    read_batch = prepare_read_batch(
        timeline_clock_start=timeline_clock_start,
        tool_results=self.tool_results,
        planner=self.runtime_planner, tool_for_name=self.tool_for_name, has_write_handler=self.has_write_handler,
        skills=self._runtime_skill_executor, native_turn=native_turn, task_loop=task_loop,
        finished_native_calls=finished_native_calls, append_timeline_event=append_timeline_event,
        bind_action_arguments=bind_action_arguments, tool_call_trace=tool_call_trace,
        current_exposure=lambda: runtime_exposure_layer, turn_id=turn_id, client_turn_id=client_turn_id,
        session_id=session_id, project_root=project_root, goal_delivery_id=goal_delivery_id,
        project_context_active=project_context_active, general_allowed_roots=general_allowed_roots,
        child_read_only=child_read_only, agent_name=agent_name, restored_absent_paths=restored_absent_paths,
    )

    # A final assistant response is the ordinary termination boundary.
    # Optional model-turn limits support automation. Tool-call count is
    # telemetry only; normal turns end at the model's final response.
    subagent_batch_started = False
    with self._runtime_session_state.defer_native_selection_flush(session_id), dispatch_clock(timeline_clock_start) as clock:
        for step_index in count():
            if stop.take():
                window.discard_for_cancel()
                last_plan = runtime_stop.cancelled_runtime_plan()
                break
            iteration_started = time.perf_counter()
            settle_started = time.perf_counter()
            clock.reset(settle_started)
            self.runtime_planner.begin_catalog_dispatch(
                runtime_exposure_layer, project_context_active, queued=native_turn.has_queued_calls)
            native_turn.settle(flush_steers=False, split=clock.mark)
            # Only already-dispatched siblings share this group's catalog. The
            # next owner must see fresh permissions before launching any reads.
            if not read_batch.buffered:
                native_turn.read_catalogs = None
            settled_at = time.perf_counter()
            clock.mark("settle.commit", settled_at)
            if handoff_terminal is not None:
                last_plan = handoff_terminal
                break
            params["_internalToolBlocks"] = sorted(
                self._runtime_session_state.internal_tool_blocks(session_id)
            )
            params["_internalToolSelections"] = self._runtime_session_state.internal_tool_selections(session_id)
            budget_decision = task_loop.budget_policy.check(
                model_turns_used=task_loop.model_turns_used,
                tool_calls_used=tool_calls_used,
                remaining_action=remaining_action,
            )
            if budget_decision.get("paused") and not (native_binding and native_turn.has_queued_calls):
                budget_pause = budget_decision
                runtime_stop.cancel_turn_questions_at_pause(
                    self.questions, self._runtime_session_state, session_id, turn_id, client_turn_id,
                )
                break
            if continuation_shutdown_guard:
                self._ensure_runtime_continuation_accepting()
            continuation_terminal_plan = ensure_dict(
                ensure_dict(task_continuation).get("terminalPlan")
            )
            if step_index == 0 and continuation_terminal_plan:
                last_plan = continuation_terminal_plan
                if str(continuation_completion.get("status") or "").casefold() == "completed":
                    last_plan["completionSatisfied"] = True
                    last_plan["completionActionIds"] = task_loop.completed_action_ids()
                iterations += 1
                break
            if step_index == 0:
                pause = window.adopt_handoff(self.runtime_planner, runtime_exposure_layer, manual_pressure_send)
                if pause is not None:
                    last_plan = pause
                    iterations += 1
                    break
            if step_index > 0:
                if native_binding:
                    compaction_result, compaction_blocked = None, False
                elif (window.result or {}).get("pressure"):
                    last_plan = compaction_budget.context_pressure_pause_plan()
                    break
                else:
                    compaction_result, compaction_blocked = compact_legacy_history({
                        **observe, "runtimeInputSource": input_source, "sessionHandoff": session_handoff,
                        **({"relatedContext": knowledge_cursor.related} if knowledge_cursor.related else {}),
                        **self.progress.model_context(session_id, project_root),
                    })
                if stop.take():
                    window.discard_for_cancel()
                    last_plan = runtime_stop.cancelled_runtime_plan()
                    break
                if compaction_result and compaction_result.get("applied") is True:
                    turn_progress.publish_context_usage()
                    if compaction_result.get("pressure") and not compaction_blocked:
                        last_plan = compaction_budget.context_pressure_pause_plan()
                        break
                if compaction_blocked:
                    last_plan = planner_failures.blocked_compaction_plan(compaction_result, phase="post_tool")
                    iterations += 1
                    break
            # Pick up inputs that arrived during the tool batch before sampling again.
            clock.mark("ready.budget")
            if step_index > 0 or answer_owner or returning_parent or pending_reads:
                steer_inputs = drain_inputs(take_siblings=not native_turn.has_queued_calls)
                if steer_inputs:
                    prepare_steers(steer_inputs)
            # Keep the caller's observation immutable; publish current authority
            # and capabilities without host-owned budget counters.
            planner_observe = dict(observe) if isinstance(observe, dict) else {}
            planner_observe["runtimeInputSource"] = input_source
            if session_handoff:
                planner_observe["sessionHandoff"] = session_handoff
            planner_observe["agentMode"] = mode
            planner_observe["planMode"] = task_loop.plan_mode
            if separate_followup and not pending_task.get("receipts"):
                planner_observe["turnOrigin"] = "edited user message" if replacement else "new user message"
            if child_read_only:
                planner_observe["childReadOnly"] = True
            turn_planning.add_task_context(
                planner_observe, task_loop, self._runtime_session_state.checkpoint_choice(session_id),
                self.approval_transactions, self.questions,
                continuation, prior_question_answers, visual_feedback,
            )
            native_turn.settle(flush_steers=not budget_decision.get("paused"))
            clock.mark("ready.inputs")
            queued_native_action = bool(native_binding and native_turn.has_queued_calls)
            if subagent_batch_started and not queued_native_action:
                break
            # Steer may discard the queue after the first budget check. A fresh
            # provider request must still obey the original model-turn cap.
            if not queued_native_action and budget_decision.get("paused"):
                budget_pause = budget_decision
                runtime_stop.cancel_turn_questions_at_pause(
                    self.questions, self._runtime_session_state, session_id, turn_id, client_turn_id,
                )
                break
            # The loop detector is host state, never a message from the user.
            planner_observe["toolLoopDetected"] = bool(loop_reminder_pending and not queued_native_action)
            if planner_observe["toolLoopDetected"]:
                tool_loop_progress.reminded_reason = loop_reminder_pending
                loop_reminder_pending = ""
            if native_binding and not queued_native_action:
                turn_planning.add_native_questions(
                    planner_observe, self.questions, dispatch, native_binding, child_read_only, turn_goals,
                )
            observed_todos = None
            if session_id and not queued_native_action:
                planner_observe.update(self.progress.model_context(session_id, project_root))
                observed_todos = planner_observe["activeTodo"]
                if not knowledge_cursor.observe(
                    planner_observe, latest_feedback, steps, input_source.is_human, resumed_write_id,
                    dispatch, self._runtime_session_state, self.project_knowledge, self._runtime_related_knowledge, stop,
                    native_turn=native_turn if native_binding else None, binding=native_binding,
                    index=self.installed_knowledge_index, archive_lookup=turn_recovery.read_archive,
                    audit=self.audit,
                ):
                    last_plan = runtime_stop.cancelled_runtime_plan()
                    break
                turn_planning.add_recoveries(
                    planner_observe, dispatch, task_loop, self.approval_transactions,
                    self.checkpoint_recovery, unresolved_completion_outcomes,
                )
            native_turn.allow_pressure_send = step_index == 0 and manual_pressure_send
            clock.mark("ready.context")
            if session_id and not queued_native_action:
                self._runtime_session_state.flush_native_selection(session_id)
            planner_started = time.perf_counter()
            clock.mark("ready.selection", planner_started)

            # Compaction can replace history and advance the prompt window between attempts.
            def request_plan(legacy_overflow_retry):
                return self.runtime_planner.plan_agent_turn(
                    message,
                    params,
                    planner_observe,
                    window.history,
                    loop_state=loop_state,
                    context_usage=context_usage,
                    **({"prompt_loop_state": loop_state[window.compacted_steps:]}
                       if not native_binding else {}),
                    exposure_layer=runtime_exposure_layer,
                    on_model_reply=count_model_reply,
                    sent_knowledge=sent_knowledge,
                    on_context_usage_changed=turn_progress.publish_context_usage,
                    on_context_compaction=emit_context_compaction,
                    provider_retry_callback=turn_progress.publish_retry,
                    provider_retry_wait=wait_for_retry,
                    **({"native_turn": native_turn} if native_binding else {}),
                    **({"legacy_overflow_retry": legacy_overflow_retry} if legacy_overflow_retry else {}),
                )

            plan = turn_planning.plan_with_overflow_retry(
                request_plan, planner_observe, native_turn, compact_legacy_history, turn_progress.publish_context_usage,
            )
            turn_progress.finish_retry(native_turn, plan)
            planned_at = time.perf_counter()
            clock.mark("plan.routing", planned_at)
            # Child cancellation can arrive with the provider result, before
            # the forwarding watcher has been scheduled. Settle it before dispatch.
            from agent_subagent_runtime import forward_child_cancellation
            forward_child_cancellation(self.cancellation.request_runtime_cancel)
            # Planner model is populated only from the provider response;
            # preserve it before cancellation or a subsequent tool can fail.
            if str(plan.get("model") or "").strip():
                params["_runtimeFailureProgress"]["model"] = str(plan["model"]).strip()
            if native_binding and native_turn.compaction is not None:
                window.result = native_turn.compaction
            iterations += 1
            if stop.take():
                window.discard_for_cancel()
                if not plan.get("_outputContinuation"):
                    runtime_events.remember_model_messages(
                        model_messages, plan, turn_id=turn_id, iteration=iterations,
                        from_planner=True,
                    )
                last_plan = runtime_stop.cancelled_runtime_plan()
                break
            if native_binding:
                turn_planning.publish_truncation_notices(
                    native_turn, task_loop, finished_native_calls, tool_call_trace, append_timeline_event,
                )
                if plan.get("_outputContinuation"):
                    if continuation_shutdown_guard:
                        self._ensure_runtime_continuation_accepting()
                    last_plan = plan
                    continue
                if not (plan.get("skillNeeded") or plan.get("writeNeeded") or plan.get("shellNeeded")):
                    plan = native_turn.output_truncation.finish(plan, turn_id=turn_id)
            if continuation_shutdown_guard:
                self._ensure_runtime_continuation_accepting()
            last_plan = plan
            if first_plan is None:
                first_plan = plan
            # Preserve model-authored commentary as soon as the provider
            # response is accepted. A provisional final stays held until the
            # completion check below accepts it.
            runtime_events.remember_model_messages(
                model_messages, plan, turn_id=turn_id, iteration=iterations,
                from_planner=True, include_finals=False,
            )

            checkpoint_policy.apply_session_choice(
                plan, params, task_loop, project_root, self._runtime_session_state, self.audit,
            )

            # User-selected Plan and child isolation are read-only even under
            # full permission. Only a parent can start a bounded worker.
            plan_tool_name = str(plan.get("writeTool") or plan.get("skillTool") or "").strip()
            plan_tool = self.tool_for_name(plan_tool_name)
            if read_only and (
                plan.get("enterExecution")
                or plan.get("writeNeeded")
                or plan.get("shellNeeded")
                or plan.get("shellCommand")
                or self.has_write_handler(plan_tool_name)
                or (plan_tool is not None and plan_tool.write)
                or plan_tool_name in CONVERSATION_HANDOFF_TOOLS
                or (child_read_only and plan_tool_name in SUB_AGENT_TASK_TOOLS)
                or (plan.get("skillNeeded") and plan_tool is None)
            ):
                last_plan = turn_decision.blocked_plan(child_read_only)
                break

            # A user steer is accepted only for this exact active turn. Drain
            # after the current model boundary and before any newly planned
            # action executes, then re-plan from the synthetic user messages.
            # A sibling's saved answer joins the next sampling boundary. Finish independent
            # tool work already proposed by this turn; a terminal reply can consume it now.
            steer_inputs = drain_inputs(take_siblings=not any(plan.get(key) for key in ("skillNeeded", "writeNeeded", "shellNeeded")))
            if steer_inputs:
                prepare_steers(steer_inputs)
                continue

            planner_argument_validation = ensure_dict(plan.get("argumentValidation"))
            if (
                planner_argument_validation
                and planner_argument_validation.get("ok") is not True
            ):
                pause_plan = record_planner_argument_failure(
                    plan=plan,
                    action_kind=str(
                        planner_argument_validation.get("actionKind") or "skill"
                    ),
                    tool_name=str(planner_argument_validation.get("tool") or ""),
                    action_id=str(
                        planner_argument_validation.get("actionId") or ""
                    ),
                    validation=planner_argument_validation,
                    in_batch=bool(queued_native_action or native_turn.has_queued_calls),
                )
                if plan.get("enterExecution") is True:
                    enter_runtime_execution()
                if pause_plan:
                    last_plan = pause_plan
                    break
                continue

            command, final_candidate = turn_decision.classify_reply(plan, step_index, param_command)
            terminal_assessment = assess_task_terminal(plan) if final_candidate else {}
            conflicting_writes = conflicting_write_receipts(plan, terminal_assessment)
            delegated_wait = is_sub_agent_wait(terminal_assessment)
            completion_todos = planner_observe.get("activeTodo")
            if final_candidate and separate_followup:
                completion_todos = [item for item in completion_todos or ()
                                    if item.get("ownerTaskId") == task_loop.task_id
                                    and item.get("instanceId") not in previous_items]
            unfinished_todos = todo_gate_hooks.unfinished_task_todos(
                terminal_assessment, completion_todos,
                resumed=resuming_task or latest_feedback.get("questionId"),
                substantive_progress=substantive_progress or bool(previous_unfinished),
                claim=ensure_dict(plan.get("completionClaim") or plan.get("completion_claim")),
            ) if final_candidate and native_binding and not is_child and not plan_mode else ()
            incomplete_reply_reason = native_incomplete_reply_reason(
                plan, terminal_assessment,
                native_binding=native_binding, child_read_only=child_read_only, task_loop=task_loop,
                active_todo=completion_todos,
                missing_goal_receipt=any(check["goalId"] == completion_goal_id for check in
                                         planner_observe.get("outstandingGoalChecks", {}).get("items", ())),
                visual_feedback=visual_feedback if not separate_followup or latest_feedback.get("questionId") else (),
                conflicting_writes=conflicting_writes, unfinished_todos=unfinished_todos,
            )
            incomplete_reply_reason = todo_gate_hooks.final_reply_advice(
                incomplete_reply_reason, conflicting_writes, plan, terminal_assessment, completion_todos,
                enabled=full_permission, substantive_progress=substantive_progress, native_turn=native_turn if native_binding else None,
                steps=steps, questions=self.questions, session_id=session_id, project_root=project_root)
            decision = turn_decision.ReplyDecision(
                plan, terminal_assessment, ensure_dict(terminal_assessment.get("completionGate")),
                final_candidate=final_candidate, held=delegated_wait or bool(incomplete_reply_reason),
            )
            if native_binding and decision.final_candidate and decision.held:
                native_turn.discard_unconfirmed_final()
            poll_target = decision.prepare_poll(model_messages, turn_id, iterations)
            if poll_route := owned_poll_route(poll_target):
                poll_tool, poll_arguments, shell_poll = poll_route
                route_key = canonical_action_id("skill", poll_tool, poll_arguments)
                if route_key in timed_out_owned_polls:
                    # The model has already received the last observation. A
                    # final reply does not restart a host-owned wait window.
                    last_plan = settlement.observation_unconfirmed(plan, "tool_poll_timeout", poll_target)
                    break
                owner = desktop_shell.runtime_shell_owner(turn_id, client_turn_id, session_id)
                turn_progress.running_tool(poll_tool)

                @tool_interval("readback")
                def read_owned_poll():
                    trace = tool_call_trace(poll_tool)
                    if shell_poll:
                        trace["effect"] = ToolEffect.READ.value
                    payload = self._runtime_skill_executor.execute(poll_tool, poll_arguments, agent_name, owner_id=owner)
                    self.audit.append({"event": "runtime_host_tool", "tool": poll_tool,
                        "sessionId": session_id, "turnId": turn_id, **trace,
                        "endedAt": utc_now_iso(), "status": payload.get("status")})
                    return payload

                def own_poll_state(payload):
                    return turn_decision.owned_poll_state(payload, poll_arguments, shell_poll, job_poll_state)

                observed, expired = agent_tool_wait.await_tool_observation(
                    read_owned_poll, wait_for_retry, is_pending=lambda payload: own_poll_state(payload) == "pending",
                    timeout=None if shell_poll else 3.0, interval=1.0,
                )
                if stop.take():
                    last_plan = runtime_stop.cancelled_runtime_plan()
                    break
                poll_state = own_poll_state(observed)
                if poll_state != "input":
                    if poll_state != "terminal":
                        if poll_state == "pending":
                            row = turn_decision.record_pending_poll(poll_tool, observed, expired, steps)
                            if expired:
                                timed_out_owned_polls.add(route_key)
                                loop_state.append(row)
                                if native_binding:
                                    turn_decision.append_poll_observation(native_turn, self.runtime_planner.projection, row)
                                continue
                        last_plan = settlement.observation_unconfirmed(
                            plan, "tool_poll_timeout" if expired else "tool_observation_unavailable", poll_target,
                        )
                        break
                    row = turn_decision.record_terminal_poll(
                        poll_route, observed, task_loop, steps, loop_state, append_timeline_event, clock,
                    )
                    tool_calls_used += 1
                    remaining_gate = ensure_dict(assess_task_terminal(plan).get("completionGate"))
                    if remaining_gate.get("reason") == "tool_poll_required" and remaining_gate.get("pollTarget") == poll_target:
                        last_plan = settlement.observation_unconfirmed(plan, "tool_observation_unavailable", poll_target)
                        break
                    if native_binding:
                        turn_decision.append_poll_observation(native_turn, self.runtime_planner.projection, row)
                    continue
            if isinstance(poll_target, str) and poll_target:
                if turn_decision.remind_pending_job(poll_target, loop_state, native_turn if native_binding else None):
                    continue
                last_plan = assess_task_terminal(plan)
                break
            progress_published = decision.publish(
                model_messages, turn_progress.publish_model_messages, turn_id, iterations,
                continuing=bool(incomplete_reply_reason) and not delegated_wait,
            )

            planning_selected_write = action_preparation.selects_write(
                plan, self.tool_for_name, self.has_write_handler,
            )
            if runtime_exposure_layer == EXPOSURE_LAYER_PLANNING and planning_selected_write:
                enter_runtime_execution()
                continue

            shell_step = action_preparation.prepare_shell(
                plan, command, params, dispatch, general_write_roots, self.shell, clock,
            )

            action_kind = action_preparation.action_kind(plan, command)
            if action_kind is None:
                if not incomplete_reply_reason:
                    # 没有工具动作（终止答复 / 未连接 / 让用户选模型）→ 结束本轮。
                    break
                if waiting_for_deferred_review(latest_feedback.get("questionId"), visual_feedback,
                                               planner_observe.get("activeTodo", []), task_loop, terminal_assessment):
                    last_plan = {**plan, **deferred_review_plan(latest_feedback["questionId"])}
                    break
                guidance = completion_feedback.correction(
                    incomplete_reply_reason, assessment=terminal_assessment,
                    observe={**planner_observe, "activeTodo": completion_todos},
                    goal_id=completion_goal_id, task_loop=task_loop, conflicting_writes=conflicting_writes,
                    visual_feedback=visual_feedback, unfinished_todos=unfinished_todos,
                )
                remaining = completion_feedback.remaining_checks(incomplete_reply_reason, guidance)
                if remaining and (not previous_unfinished or remaining < previous_unfinished):
                    if previous_unfinished:
                        native_incomplete_reply_continuations = 0
                    previous_unfinished = remaining
                native_incomplete_reply_continuations += 1
                exhausted_incomplete = native_incomplete_reply_continuations > native_incomplete_reply_limit
                pause_plan = action_preparation.record_incomplete_reply(
                    plan, loop_state, incomplete_reply_reason, guidance,
                    exhausted_incomplete, planner_observe, task_loop, progress_published=progress_published,
                )
                if pause_plan:
                    last_plan = pause_plan
                    break
                continue

            rejection = action_preparation.policy_rejection(
                plan, action_kind, self.runtime_planner.catalog_view, task_loop,
                self.tool_for_name, self.has_write_handler,
            )
            if rejection:
                pause_plan = rejection.record(
                    plan, shell_step, loop_state, steps, repeated_failure_guard,
                    normalize_result=normalize_agent_tool_result,
                )
                if pause_plan:
                    last_plan = pause_plan
                    break
                continue

            planned_tool, planned_arguments = action_preparation.planned_call(plan, action_kind, shell_step)
            # Internal Agent turns already carry a bound Unity project in the
            # runtime/session context.  Keep the model's action identity based
            # on its submitted arguments, but inject that bound project only
            # into the validated/executed call.  The external MCP boundary
            # remains strict and still requires an explicit projectPath.
            execution_arguments = dict(planned_arguments)
            if action_kind in {"skill", "write"}:
                clock.mark("prepare.action")
                try:
                    execution_arguments = bind_action_arguments(action_kind, planned_tool, planned_arguments)
                    from backend.agent.batch_arguments import is_compiled_group
                    if is_compiled_group(native_turn.batch, planned_tool, execution_arguments):
                        execution_argument_validation = {"ok": True}
                    else:
                        execution_argument_validation = self.runtime_planner.validate_tool_arguments(
                            planned_tool, execution_arguments, exposure_layer=runtime_exposure_layer,
                        )
                except AgentGatewayError as exc:
                    execution_argument_validation = {
                        "ok": False, "summary": str(exc),
                        "issues": [{"path": "projectPath", "code": "tool_scope_mismatch"}],
                    }
                clock.mark("prepare.arguments")
                if execution_argument_validation.get("ok") is not True:
                    pause_plan = record_planner_argument_failure(
                        plan=plan,
                        action_kind=action_kind,
                        tool_name=planned_tool,
                        action_id=planner_schemas.planner_argument_validation_id(
                            action_kind,
                            planned_tool,
                            planned_arguments,
                        ),
                        validation=execution_argument_validation,
                        in_batch=bool(queued_native_action or native_turn.has_queued_calls),
                    )
                    if pause_plan:
                        last_plan = pause_plan
                        break
                    continue
            planned_action_id = canonical_action_id(
                action_kind,
                planned_tool,
                planned_arguments,
            )
            loop_action_id = (canonical_action_id(action_kind, planned_tool, execution_arguments)
                              if execution_arguments != planned_arguments else planned_action_id)
            progress_delta = todo_gate_hooks.bind_delta(self.progress, session_id, project_root, plan)
            planned_definition = self.tool_for_name(planned_tool)
            process_observation = is_shell_process_observation(planned_tool, execution_arguments)
            process_poll = process_observation and str(execution_arguments.get("action") or "").strip().lower() == "poll"
            polling = process_poll or bool(planned_definition and planned_definition.polling)
            if polling:
                poll_id = planned_arguments.get("sessionId") if process_poll else planned_arguments.get("jobId")
                poll_key = (planned_tool, str(poll_id or planned_action_id))
                now = time.monotonic()
                started, previous = poll_times.get(poll_key, (now, now - 1.0))
                delay = max(0.0, previous + 1.0 - now)
                if not process_poll and now + delay - started >= REPEATED_JOB_POLL_WINDOW_SECONDS:
                    poll_times.pop(poll_key, None)
                    timed_out_owned_polls.add(canonical_action_id("skill", planned_tool, execution_arguments))
                    row = {"kind": action_kind, "tool": planned_tool, "status": "not_executed",
                           "result": {"code": "tool_poll_timeout"},
                           "outcome": settlement.timed_out_tool_observation({"status": "not_executed", "toolRoutingStarted": False})}
                    loop_state.append(row)
                    steps.append({**row, "index": len(steps)})
                    native_turn.settle(flush_steers=False)
                    continue
                if delay:
                    turn_progress.running_tool(planned_tool)
                if delay and not wait_for_retry(delay):
                    stop.take()
                    last_plan = {**plan, "nextStep": "cancelled", "continueLoop": False}
                    break
                poll_times[poll_key] = (started, time.monotonic())
            duplicate_effect = bool(last_effect_receipt and planned_action_id == last_effect_receipt[0])
            if not polling and duplicate_effect:
                # Preserve the effect boundary for an already-completed write or
                # Shell command. Its replay receives evidence, not a second write.
                summary = "This request was not dispatched again. Refer to the original action and its receipt."
                previous = ensure_dict(last_effect_receipt[1])
                duplicate = {"summary": summary, "originalActionId": planned_action_id,
                             **{key: previous[key] for key in ("jobId", "status", "executionId") if key in previous}}
                if native_turn.batch and native_turn.batch.committed:
                    duplicate["originalStepId"] = native_turn.batch.committed[-1]
                loop_state.append({"tool": "runtime_no_progress", "kind": "verification", "status": "suppressed",
                                   "result": duplicate, "actionId": planned_action_id})
                pause_plan = detect_tool_loop(
                    plan,
                    tool=planned_tool,
                    arguments=execution_arguments,
                    result=last_effect_receipt[1] if last_effect_receipt else None,
                    diagnostic_fields=planned_definition.progress_diagnostic_fields if planned_definition else (),
                )
                if pause_plan:
                    last_plan = pause_plan
                    break
                continue
            # Keep semantic identity for loop detection and effect suppression.
            # Each native read/delegation has its own task record.
            occurrence_id = ""
            ordinary_native_read = read_batch.ordinary_read(action_kind, planned_definition, planned_arguments)
            validation_scope = read_batch.validation_scope(
                read=ordinary_native_read and planned_definition.effective_effect is ToolEffect.READ, queued=queued_native_action,
            )
            if ordinary_native_read or (
                native_turn.active_call_id and action_kind == "skill" and planned_tool in SUB_AGENT_TASK_TOOLS
            ):
                occurrence_id = native_call_action_id(turn_id, native_turn.active_call_id)
            # Delegation remains an ordinary Runtime tool call. Its separate
            # created/started/completed/failed lifecycle is projected only by
            # the durable Sub Agent registry, so no synthetic lifecycle event
            # is emitted here.
            # Preparation and the eventual tool_result share one occurrence.
            # A supervised request is not evidence that a file is being edited.
            timeline_kind = "tool_call"
            dispatch_ready = time.perf_counter()
            clock.mark("prepare.dispatch", dispatch_ready)
            call_trace = tool_call_trace(planned_tool, call_id=native_turn.active_call_id,
                                         ordinal=task_loop.model_turns_used or None)
            if process_observation:
                call_trace["effect"] = ToolEffect.READ.value
            if native_turn.active_call_id in read_batch.buffered:
                call_trace["startedAt"] = read_batch.buffered[native_turn.active_call_id][2]["startedAt"]
            dispatched_trace = None
            call_event_id = f"timeline-{turn_id}-{len(timeline)}"
            append_timeline_event(
                timeline_kind,
                chat_tool_input=public_tool_input(planned_arguments),
                label=("Run command" if action_kind == "shell" else planned_tool or action_kind),
                summary=str(plan.get("summary") or ""),
                status="prepared" if action_kind in {"write", "shell"} else "started",
                tool=planned_tool,
                action_id=occurrence_id or planned_action_id,
                call_trace=call_trace,
                timing={
                    "queuedNativeCall": queued_native_action,
                    "replyReceivedMs": reply_received_ms,
                    "segmentsMs": clock.milliseconds(),
                    "includedCosts": clock.included,
                    "iterationStartMs": round((iteration_started - timeline_clock_start) * 1000, 3),
                    "settleMs": round((settled_at - settle_started) * 1000, 3),
                    "readinessMs": round((planner_started - settled_at) * 1000, 3),
                    "plannerMs": round((planned_at - planner_started) * 1000, 3),
                    "prepareMs": round((dispatch_ready - planned_at) * 1000, 3),
                },
            )
            # Includes approval/preflight, handler execution and result projection;
            # this is not a measurement of Unity handler execution alone.
            tool_phase_started = time.perf_counter()

            completion_requirement = ensure_dict(plan.get("completionRequirement"))
            if completion_requirement:
                required_kind = str(completion_requirement.get("kind") or action_kind)
                required_tool = str(completion_requirement.get("tool") or planned_tool)
                required_arguments = completion_requirement.get("arguments")
                if required_kind == action_kind == "shell" and required_tool == planned_tool:
                    # Bind a declared command to the same defaults as its dispatch and callback.
                    submitted = {**ensure_dict(plan.get("shellParams")), "command": command}
                    if required_arguments is None or required_arguments == submitted:
                        required_arguments = planned_arguments
                task_loop.require_action(
                    kind=required_kind,
                    tool=required_tool,
                    arguments=required_arguments if isinstance(required_arguments, dict) else None,
                    action_id=(
                        occurrence_id
                        if required_kind == action_kind
                        and required_tool == planned_tool
                        and required_arguments == planned_arguments
                        else ""
                    ),
                    verification_profile=str(
                        completion_requirement.get("verificationProfile") or ""
                    ),
                )

            step_tool = ""
            tool_wait_timed_out = False
            tool_wait_target = None
            action_arguments: Any = {}
            if continuation_shutdown_guard:
                self._ensure_runtime_continuation_accepting()
            turn_progress.running_tool(planned_tool)
            # Stop may be accepted after planning or validation has finished.
            # This is the last common boundary before the handler starts.
            if stop.take():
                window.discard_for_cancel()
                last_plan = runtime_stop.cancelled_runtime_plan()
                break
            tool_calls_used += 1
            private_material_scan_result: dict[str, Any] | None = None
            activation_receipt_id = ""
            activation_instructions = ""
            step_payload, todo_warning = todo_gate_hooks.pre_write_pointer_decision(
                self.progress, native_turn, session_id, project_root, action_kind, planned_definition,
                tool=planned_tool, arguments=planned_arguments, full_permission=full_permission,
            )
            wait_for_result = False
            play_token = ""
            if not step_payload and action_kind == "write" and play_rounds.entering(planned_tool, execution_arguments):
                play_token = f"{turn_id}:{tool_calls_used}"
                step_payload = rounds.reserve(play_token)
            if step_payload:
                step_tool, action_arguments = planned_tool, execution_arguments
                loop_state.append({"tool": step_tool, "kind": action_kind, **step_payload})
            elif action_kind == "shell":
                step_tool = planned_tool
                explicit_shell_location = bool(
                    shell_step.options.get("cwd")
                    or params.get("cwd")
                    or params.get("workspace_root")
                    or params.get("workspaceRoot")
                )
                action_arguments, checkpoint_arguments = turn_dispatch.bind_shell_arguments(command, shell_step)
                checkpoint_user_policy = bind_runtime_checkpoint_policy(
                    step_tool, checkpoint_arguments, plan.get("checkpointChoice"),
                )
                step_payload = dispatch.execute_shell(
                    self.shell, step_tool=step_tool, command=command, shell_cwd=shell_step.cwd,
                    shell_workspace_root=shell_step.workspace_root, shell_step_params=shell_step.options,
                    summary=plan.get("summary"), action_approval_seed=action_approval_seed,
                    unity_shell_access=shell_step.unity_project_access, bound_shell_project=shell_step.bound_project,
                    shell_poll_allowed=shell_poll_allowed,
                )
                shell_payload = step_payload
                if stop.returned_tool(step_payload, kind=action_kind, tool=step_tool):
                    last_plan = runtime_stop.cancelled_runtime_plan()
                    break
                tool_actions.record_shell_observation(loop_state, step_payload, command=command, shell_cwd=shell_step.cwd)
            elif action_kind == "write":
                step_tool = str(plan.get("writeTool") or "")
                checkpoint_user_policy = None
                checkpoint_resolved_execution_target = None
                action_arguments, argument_checkpoint_choice = turn_dispatch.bind_write_arguments(
                    step_tool, execution_arguments, general_write_roots,
                )
                writer = self.write_handler(step_tool)
                if writer and writer.await_observation:
                    wait_for_result = action_arguments.pop("waitForResult", getattr(writer.handler, "wait_by_default", False)) is True
                if step_tool == "vrcforge_shell_process":
                    # Use the same trusted runtime owner that launched the shell.
                    # The process service still enforces its input and ownership rules.
                    step_payload = self._runtime_skill_executor.execute(
                        step_tool, action_arguments, agent_name,
                        owner_id=desktop_shell.runtime_shell_owner(turn_id, client_turn_id, session_id),
                    )
                elif step_tool in MEMORY_WRITE_TOOLS:
                    with bind_memory_tool_context(project_root, memory_request_text, tuple(memory_user_texts)):
                        step_payload = self._runtime_skill_executor.execute(step_tool, action_arguments, agent_name)
                else:
                    checkpoint_user_policy = bind_runtime_checkpoint_policy(
                        step_tool,
                        action_arguments,
                        plan.get("checkpointChoice") or argument_checkpoint_choice,
                        correction_for_action_id=str(plan.get("correctionForActionId") or ""),
                    )
                    step_payload, checkpoint_resolved_execution_target = dispatch.execute_supervised_write(
                        self.approval_transactions, step_tool, action_arguments,
                        checkpoint_user_policy=checkpoint_user_policy, checkpoint_policy=checkpoint_policy,
                        planned_action_id=planned_action_id, action_approval_seed=action_approval_seed,
                        play_reservation=play_token,
                    )
                    if play_token:
                        rounds.finish(play_token, step_payload)
                write_payload = step_payload
                if stop.returned_tool(step_payload, kind=action_kind, tool=step_tool):
                    last_plan = runtime_stop.cancelled_runtime_plan()
                    break
                tool_actions.record_write_observation(
                    loop_state, step_tool, step_payload, checkpoint_user_policy, action_arguments,
                    checkpoint_resolved_execution_target,
                )
            else:  # skill
                step_tool = str(plan.get("skillTool") or "")
                scan_generation, material_capture_state = read_batch.scan_state(
                    native_turn.active_call_id, step_tool, execution_arguments)
                step_params, action_arguments = dispatch.bind_skill_arguments(
                    step_tool, execution_arguments, bind_read_arguments=read_batch.bind_arguments,
                    task_loop=task_loop, action_approval_seed=action_approval_seed, occurrence_id=occurrence_id,
                    native_turn=native_turn, message=message,
                    runtime_exposure_layer=runtime_exposure_layer, input_source=input_source,
                    native_question_answer=native_question_answer, planned_action_id=planned_action_id,
                    wake_chain=wake_chain,
                )
                material_capture_token = (
                    self.tool_results.material_capture.set(material_capture_state)
                    if material_capture_state is not None else None
                )
                read_scope = None
                if child_read_only and step_tool == "vrcforge_inspect_outfit_package":
                    from sub_agent_delegate import child_outfit_read_scope

                    read_scope = child_outfit_read_scope(project_root, tuple(general_allowed_roots))
                legacy_progress_graph = None
                if not native_binding and (step_tool.startswith("vrcforge_progress_") or step_tool == "vrcforge_update_goal"):
                    legacy_progress_graph = latest_handoff_graph(window.history)
                selection_token = self._selection_recorded.set(False)
                try:
                    with validation_scope, self.scope._bind_runtime_skill_scope(
                        task_loop, subagent_read_roots=general_allowed_roots,
                        legacy_progress_graph=legacy_progress_graph, progress_binding=native_binding,
                        progress_steps=todo_gate_hooks.progress_scope_steps(step_tool, step_params, task_loop, steps),
                        progress_epoch=native_turn.compaction_epoch() if step_tool in {"vrcforge_progress_update", "vrcforge_progress_replace"} else 0,
                    ), todo_gate_hooks.bind_completion_receipts(self.progress, step_tool, todo_receipts, user_inputs), (
                        bind_memory_tool_context(project_root, memory_request_text, tuple(memory_user_texts)) if step_tool in MEMORY_TOOL_NAMES else nullcontext()
                    ), (
                        result_context(session_id, turn_id, project_root, [*model_context_steps, *steps], self.tool_results,
                                       turn_recovery, window.history, native_binding) if step_tool == RESULT_READER_TOOL else nullcontext()
                    ), (bind_attachment_inspection_chat(attachment_owners) if step_tool == "vrcforge_inspect_chat_attachment" else nullcontext()):
                        def refresh_visual_checkpoint():
                            nonlocal visual_feedback
                            visual_feedback = self._runtime_visual_feedback(session_id, project_root)
                            self._prepare_runtime_visual_checkpoint(step_params, session_id, project_root, steps, visual_feedback,
                                                                    client_turn_id=client_turn_id, chat_id=chat_id)

                        dispatched = dispatch.execute_skill(
                            self._runtime_skill_executor, step_tool, step_params, action_arguments=action_arguments,
                            planned_definition=planned_definition, read_continuation_allowed=read_continuation_allowed,
                            wait_for_retry=wait_for_retry, job_poll_state=job_poll_state,
                            run_read_batch=read_batch.run,
                            call_trace=call_trace, refresh_visual_checkpoint=refresh_visual_checkpoint,
                            restored_absent_paths=restored_absent_paths, read_scope=read_scope,
                        )
                        step_payload = dispatched.payload
                        dispatched_trace = dispatched.trace
                        tool_wait_timed_out = dispatched.wait_timed_out
                        tool_wait_target = dispatched.wait_target
                finally:
                    requested_selection = self._selection_recorded.get()
                    self._selection_recorded.reset(selection_token)
                    if material_capture_token is not None:
                        self.tool_results.material_capture.reset(material_capture_token)
                skill_payload = step_payload
                if stop.returned_tool(step_payload, kind=action_kind, tool=step_tool):
                    if step_tool in SUB_AGENT_TASK_TOOLS:
                        # Stop may have signalled just before the registry admitted the child.
                        self.cancellation.cancel_runtime_subagents(**stop.identity)
                    last_plan = runtime_stop.cancelled_runtime_plan()
                    break
                if dispatched.unconfirmed:
                    last_plan = settlement.observation_unconfirmed(plan, "tool_observation_unavailable", tool_wait_target)
                    break
                if tool_wait_timed_out:
                    step_payload["outcome"] = settlement.timed_out_tool_observation(ensure_dict(step_payload.get("outcome")))
                    if poll_route := owned_poll_route(tool_wait_target):
                        timed_out_owned_polls.add(canonical_action_id("skill", poll_route[0], poll_route[1]))
                if material_capture_state is not None:
                    candidate = material_capture_state.get("payload")
                    if isinstance(candidate, dict):
                        private_material_scan_result = candidate
                loop_step = turn_dispatch.skill_observation(
                    dispatch, step_tool, step_payload, planned_definition,
                    questions=self.questions, requested_selection=requested_selection,
                )
                if (
                    str(step_payload.get("status") or "").strip().casefold() == "loaded"
                    and not str(step_payload.get("entrypointTool") or "").strip()
                ):
                    activation_receipt_id, activation_instructions = turn_dispatch.activate_skill(
                        task_loop, loop_step, step_payload, turn_id=turn_id, steps=steps,
                        native_binding=native_binding, result_reader_tool=RESULT_READER_TOOL,
                    )
                    plan["continueLoop"] = True
                if step_tool == "vrcforge_agent_desktop_action":
                    query = str(ensure_dict(action_arguments.get("params")).get("visionQuery") or "").strip()
                    purpose = str(action_arguments.get("prompt") or "").strip()
                    desktop_vision = self._desktop.desktop_action_vision_analysis(
                        query or purpose or message, step_payload.get("result"),
                    )
                    turn_dispatch.record_desktop_vision(loop_step, steps, desktop_vision)
                loop_state.append(loop_step)

            if todo_warning:
                todo_gate_hooks.attach_pointer_warning(step_payload, loop_state[-1], todo_warning)
            attach_inspection_request(loop_state[-1], step_tool, action_arguments)
            todo_gate_hooks.attach_install_history(step_payload, loop_state[-1], self.progress, native_turn,
                                                  session_id, project_root, action_arguments)

            instruction_scope_only = bool(
                action_kind == "skill"
                and (
                    (str(step_payload.get("status") or "").strip().casefold() == "loaded"
                     and not str(step_payload.get("entrypointTool") or "").strip())
                    or (step_tool == "vrcforge_exit_skill"
                        and ensure_dict(step_payload.get("result")).get("skillScopeStatus") == "exited")
                )
            )
            if instruction_scope_only:
                task_action = {
                    "actionId": "",
                    "status": "prepared",
                    "outcome": ensure_dict(step_payload.get("outcome")),
                }
            else:
                task_record_tool = (
                    str(step_payload.get("entrypointTool") or "").strip()
                    if action_kind == "skill"
                    else ""
                ) or step_tool
                # The receipt owns this attempt. Only the separately declared
                # completion requirement above is an acceptance condition.
                action_outcome = turn_receipts.registration_outcome(step_payload)
                task_action = task_loop.record_action(
                    kind=action_kind,
                    tool=task_record_tool,
                    arguments=action_arguments,
                    raw_result=step_payload,
                    outcome=action_outcome,
                    action_id=(
                        occurrence_id if task_record_tool != step_tool
                        else str(step_payload.get("taskActionId") or occurrence_id or planned_action_id)
                    ),
                    correction_for_action_id=(
                        str(plan.get("correctionForActionId") or "")
                    ),
                    native_read_identity=(
                        (loop_action_id, native_turn.receipt_call_id)
                        if ordinary_native_read and task_record_tool == step_tool else None
                    ),
                )
                child_results.track(pending_reads, task_action)
                if not task_record_tool.startswith("vrcforge_progress_") and action_outcome.get("status") != "not_executed":
                    substantive_progress = True
                turn_receipts.apply_recorded_action(
                    action_kind, step_payload, task_action, loop_state, completion_catalog, runtime_exposure_layer,
                )

            recorded = turn_receipts.ToolReceipt(
                turn_id, action_kind, step_tool, step_payload, task_action, planned_action_id,
            )
            step_timeline_outcome = recorded.append_step(steps, loop_state, plan, native_turn, activation_receipt_id)
            retained_result: dict[str, Any] = {}
            if step_payload.get("result") is not None:
                steps[-1]["result"] = step_payload.get("result")
                retain_handoff_job_receipt(steps[-1], loop_state[-1], action_arguments, session_id,
                                           self.write_handler, partial(owned_poll_route, status_only=True))
                retained_result = pages.retain_result(steps[-1], loop_state)
            if (step_timeline_outcome.get("status") == "ok"
                    and (step_tool == "vrcforge_create_goal" or step_tool == "vrcforge_update_goal"
                         and step_params.get("status") == "register_acceptance")):
                bound_goal = ensure_dict(ensure_dict(step_payload.get("result")).get("goal"))
                if bound_goal.get("acceptanceChecks") and bound_goal.get("status") == "active":
                    acceptance_goal_id = completion_goal_id = str(bound_goal["goalId"])
            if step_payload.get("error"):
                steps[-1]["error"] = str(step_payload.get("error"))

            visual_id = visual_receipt_id(step_payload.get("result"), turn_id, native_turn.active_call_id or str(steps[-1]["index"]))
            # The mode envelope is removed before dispatch. A registered preview is still a preview.
            receipt_id = visual_id or (task_action["actionId"] if native_binding else f"{turn_id}:{steps[-1]['index']}")
            receipt = None if planned_definition and planned_definition.preview_for else accepted_receipt(
                step_tool, action_kind, receipt_id,
                action_arguments,
                step_payload.get("result"), step_timeline_outcome, status=str(step_payload.get("status") or ""),
            )
            todo_gate_hooks.after_tool_result(self.progress, native_turn, session_id, project_root, steps[-1], receipt, action_arguments,
                utc_now_iso(), None if queued_native_action else planner_observe.get("activeTodo", ()),
                requested_arguments=planned_arguments, steps=steps)
            if receipt:
                if receipt.get("milestones"):
                    loop_state[-1]["capabilityFacts"] = receipt["milestones"]
                recorded.archive_acceptance(
                    steps[-1], receipt, visual_id, step_timeline_outcome, native_turn,
                    PROJECT_MEMORY_TOOLS, self.goal, acceptance_goal_id, acceptance_scope,
                )
                todo_receipt = todo_gate_hooks.project_completion_receipt(receipt, plan, partial(completion_catalog, runtime_exposure_layer))
            else:
                todo_receipt = todo_gate_hooks.preview_todo_receipt(
                    steps[-1], planned_definition, action_arguments, receipt_id, plan.get("skillDisplayTool"),
                ) if todo_tools and not native_turn.cancelled() else None
            if todo_receipt:
                todo_receipts.append(todo_receipt)
                if todo_tools.intersection(todo_receipt["completionTools"]):
                    self.progress.advance(session_id, project_root, [todo_receipt])
            if progress_delta and not native_turn.cancelled() and (receipt or step_timeline_outcome.get("status") == "ok"):
                delta_result = (self.settle_progress_delta(session_id, project_root, progress_delta, receipt)
                                if receipt else {"applied": False, "reason": "unconfirmed"})
                steps[-1]["progressDelta"] = loop_state[-1]["progressDelta"] = delta_result
            if step_tool == "vrcforge_visual_feedback" and step_params.get("status"):
                visual_feedback = self._runtime_visual_feedback(session_id, project_root)
            if step_tool in todo_gate_hooks.PROGRESS_MUTATIONS and step_timeline_outcome.get("status") == "ok":
                if visual_feedback and ("scopeChanges" in step_params or step_params.get("status") == "cancelled"):
                    visual_feedback = self._runtime_visual_feedback(session_id, project_root)
                self.progress.advance(session_id, project_root, todo_receipts, publish=True)
                todo_tools = self.progress.completion_tools(session_id, project_root)

            if native_binding:
                knowledge_cursor.pending.append(turn_dispatch.knowledge_step(
                    steps[-1], step_payload, action_arguments, progress_delta, partial(completion_catalog, runtime_exposure_layer)))
            if step_tool not in {
                RESULT_READER_TOOL, "vrcforge_capture_screenshot",
                "vrcforge_capture_multi_screenshot", "vrcforge_capture_multi_view",
            } and loop_state:
                pages.retain_projection(
                    steps[-1], loop_state[-1], self.runtime_planner, task_loop, planned_definition,
                    step_timeline_outcome, activation_text=activation_instructions if activation_receipt_id else None,
                    native_binding=native_binding, retained_read=bool(retained_result) and ordinary_native_read,
                )

            tool_definition = self.tool_for_name(step_tool)
            if (retained_result and is_scan_tool(step_tool) and tool_definition is not None
                    and not tool_definition.write and step_payload.get("status") == "executed"):
                pages.retain_scan(
                    steps[-1], loop_state[-1], self.tool_results,
                    execution_arguments, scan_generation, private_material_scan_result,
                )

            result_summary, result_status, result_trace = recorded.timeline_result(
                steps[-1], call_trace, dispatched_trace, native_turn, finished_native_calls,
            )
            append_timeline_event(
                "tool_result",
                label=step_tool or action_kind,
                summary=result_summary,
                status=result_status,
                tool=step_tool,
                action_id=task_action["actionId"] or planned_action_id,
                capture_result=steps[-1].get("result"),
                chat_tool_step={"callEventId": call_event_id, "index": len(steps) - 1},
                call_trace=result_trace,
                timing={"toolPhaseMs": round((time.perf_counter() - tool_phase_started) * 1000, 3),
                        **clock.tool_timing(), **read_batch.worker_timing(native_turn.active_call_id)},
            )

            from checkpoint_unity_evidence import restore_failure_replan, restore_failure_terminal_plan
            restore_terminal = restore_failure_terminal_plan(
                plan,
                step_tool or task_record_tool,
                step_payload,
            )
            if restore_terminal is not None:
                last_plan = restore_terminal
                break
            replan_after_restore = restore_failure_replan(step_tool or task_record_tool, step_payload)

            if checkpoint_policy.correction_block_reason and not checkpoint_policy.correction_retryable:
                last_plan = turn_receipts.blocked_correction_plan(plan, checkpoint_policy.correction_block_reason)
                break

            handoff_terminal = settlement.accept_user_adjustment_receipt(
                self._runtime_session_state, self.cancellation._cancel_runtime_owned_work,
                step_payload, ensure_dict(execution_arguments), session_id=session_id,
                project_root=project_root, turn_id=turn_id, client_turn_id=client_turn_id,
            )
            if handoff_terminal is not None:
                last_plan = handoff_terminal
                break

            recorded.mark_completion(plan, task_loop)

            step_approval = str(
                step_payload.get("approval_id") or step_payload.get("approvalId") or ""
            ).strip()
            with self._lock:
                approval_record = self.approval_record(step_approval) if step_approval else None
                step_waits_for_approval = recorded.waits_for_approval(approval_record, session_id)
            if step_waits_for_approval:
                approval_id = step_approval
                # Preserve the live approval boundary as the current terminal.
                # Older failures remain in the task ledger and must not replace
                # a real pending approval merely because they were recorded first.
                pending_approval_outcome = ensure_dict(step_payload.get("outcome"))

            decision = recorded.review(
                plan, unresolved_completion_outcomes, visual_correction_progress, recoverable_failure_refeeds,
                waits_for_approval=step_waits_for_approval, replan_after_restore=replan_after_restore,
                is_mcp_error_status=is_mcp_error_status,
                reportable_pre_mutation_write_failure=reportable_pre_mutation_write_failure,
            )
            recoverable_failure_refeeds = decision.recoverable_failure_refeeds
            step_failure_class = decision.failure_class
            step_outcome_status = decision.status
            visual_validation_failed = decision.visual_failure is not None
            if visual_validation_failed:
                progress = visual_correction_progress.record(step_payload.get("result"))
                knowledge_cursor.signal = "settled"
                if progress == "invalid":
                    last_plan = completion_gate_plan(plan, decision.visual_failure) or plan
                    break
                if progress == "stop":
                    last_plan = tool_loop_stop_plan(plan, step_tool)
                    break
                if progress == "remind":
                    loop_reminder_pending = "tool_loop_repeated"
                # Keep the failed receipt and completion obligation. Re-feed it
                # through the normal loop, including repeated-failure protection.
                plan["continueLoop"] = True
            elif decision.gate_outcome is not None:
                gated_plan = completion_gate_plan(plan, decision.gate_outcome)
                if gated_plan is not None:
                    last_plan = gated_plan
                    break
            if step_failure_class and not polling and action_kind in {"write", "shell"}:
                if action_kind == "shell":
                    failure_arguments: Any = {
                        "command": command,
                        "cwd": shell_step.options.get("cwd") or params.get("cwd"),
                        "workspaceRoot": params.get("workspace_root") or params.get("workspaceRoot"),
                        "shellParams": shell_step.options,
                    }
                else:
                    failure_arguments = action_arguments
                failure_plan = recorded.repeated_failure_plan(
                    plan, repeated_failure_guard, failure_arguments, step_failure_class, steps,
                )
                if failure_plan is not None:
                    last_plan = failure_plan
                    break
            elif not step_failure_class:
                repeated_failure_guard.record_success()

            if wait_for_result and not step_waits_for_approval and not stop.take():
                tool_calls_used += collect_results(writer, step_payload.get("result"), task_action["actionId"])
            # The tool receipt and its completion obligations are recorded.
            if stop.take():
                window.discard_for_cancel()
                last_plan = runtime_stop.cancelled_runtime_plan()
                break

            if step_waits_for_approval:
                runtime_events.emit_runtime_status(
                    self._runtime_session_state, self._runtime_status_changed, "waiting_for_approval",
                    session_id=session_id,
                    turn_id=turn_id,
                    client_turn_id=client_turn_id,
                )
                break  # 进入审批等待 → 本轮收尾。
            if task_action.get("status") == "running" and task_action.get("runtimeStatus") != "polling":
                if step_tool in SUB_AGENT_TASK_TOOLS and native_turn.subagent_batch_call_ids:
                    subagent_batch_started = True
                    if native_turn.has_queued_calls:
                        native_turn.park_subagent_call()
                        continue
                # Background Shell and supervised workers own the next decision
                # after their durable terminal event.  Never continue against
                # a seed that predates later tool calls.
                break
            if step_payload.get("pendingInteraction"):
                # A blocking handoff yields even if its separate answer turn is already queued.
                plan["continueLoop"] = False
            elif tool_wait_timed_out:
                # Preserve the completed read receipt and give the model the
                # next decision. Cancellation and live user input still win.
                native_turn.settle_tool_poll_timeout()
                continue
            if action_kind == "write" and not plan.get("continueLoop"):
                break
            if not plan.get("continueLoop"):
                break
            if str(plan.get("nextStep") or "") == "done":
                break
            result_value = step_payload.get("result")
            diagnostic_fields = tool_definition.progress_diagnostic_fields if tool_definition else ()
            is_polling_step = polling or task_action.get("runtimeStatus") == "polling"
            pause_plan = None if visual_validation_failed else detect_tool_loop(
                plan,
                tool=step_tool,
                arguments=execution_arguments,
                result=result_value if result_value is not None else (step_payload.get("error") or step_outcome_status),
                status=str(step_payload.get("status") or step_outcome_status or ""),
                polling=is_polling_step,
                diagnostic_fields=diagnostic_fields,
            )
            if pause_plan:
                last_plan = pause_plan
                break
            if not step_failure_class:
                # Only a confirmed effect answers an identical call with its receipt.
                cache_effect = not process_observation and step_outcome_status not in _NO_EFFECT_STATUSES and (
                    action_kind in {"write", "shell"} or (tool_definition and tool_definition.write)
                )
                last_effect_receipt = (planned_action_id, result_value) if cache_effect else None
    if stop.reason:
        window.discard_for_cancel()
    context_usage, usage_reconciliation = settlement.settle_context_usage(
        context_usage, prior_provider_request_count=prior_provider_request_count,
        prior_provider_usage=prior_provider_usage, continuation_context=continuation_context,
        task_id=task_loop.task_id, turn_id=turn_id,
    )
    top_plan, memory_usage, attributed_reply, actual_response_model = settlement.select_terminal_plan(
        first_plan, last_plan, handoff_terminal=handoff_terminal, iterations=iterations,
        budget_pause=budget_pause, steps=steps, failure_progress=params["_runtimeFailureProgress"],
        task_loop=task_loop, child_read_only=child_read_only,
    )
    pending_question = question_tasks.find_current_pending_question(steps, self.questions, session_id=session_id, project_root=project_root)
    top_plan = settlement.apply_completion_gates(
        top_plan, pending_question=pending_question, unresolved_completion_outcomes=unresolved_completion_outcomes,
        task_loop=task_loop,
        pending_approval_outcome=pending_approval_outcome, native_binding=native_binding, loop_state=loop_state,
    )
    if pending_question:
        if native_binding:
            self._runtime_session_state.settle_native_steers(session_id, confirmed=False)
        if pending_steers:
            # A later answer must resume the work that actually ran, without
            # inheriting the paused batch as history or write authority.
            current_request = pre_steer_request
            del task_loop.history[pre_steer_history_end:]
        self.questions.refresh_pending_runtime_tasks(session_id=session_id, client_turn_id=client_turn_id,
            task_seed=runtime_approval_seed(
                tool_calls_used=tool_calls_used, exposure_layer=runtime_exposure_layer,
                provider_request_count=prior_provider_request_count + int(context_usage.get("requestCount") or 0),
                provider_usage=task_seed_provider_usage(), continue_after_approval=True,
            ))
    if not stop.reason:
        runtime_events.emit_runtime_status(self._runtime_session_state, self._runtime_status_changed, "verifying",
            session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id)
    if stop.claim_completion():
        top_plan = last_plan = runtime_stop.cancelled_runtime_plan()
    top_plan, delegated_wait, user_action_wait = settlement.settle_public_reply(
        top_plan, handoff_terminal=handoff_terminal, task_loop=task_loop,
        assess_task_terminal=assess_task_terminal, native_binding=native_binding, last_plan=last_plan,
        params=params, native_turn=native_turn, turn_id=turn_id, model_messages=model_messages,
        iterations=iterations, budget_pause=budget_pause, vision_payload=vision_payload,
        publish_model_messages=turn_progress.publish_model_messages, append_timeline_event=append_timeline_event,
    )
    memory_attribution = {"memoryUsage": memory_usage} if attributed_reply and top_plan["reply"].strip() == attributed_reply else {}
    result = settlement.SettledTurn(
        agent_name=agent_name, session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
        project_root=project_root, goal_delivery_id=goal_delivery_id, identity=identity, now=now,
        message=message, observe=observe, top_plan=top_plan, memory_attribution=memory_attribution,
        actual_response_model=actual_response_model, attachments=attachments, vision_payload=vision_payload,
        steps=steps, timeline=timeline, context_usage=context_usage,
        runtime_compaction=window.result, shell_payload=shell_payload, skill_payload=skill_payload,
        write_payload=write_payload, approval_id=approval_id, runtime_exposure_layer=runtime_exposure_layer,
        mode=mode, continuation_source=continuation_source,
        resumed_approval_id=resumed_approval_id if continuation_context else "",
    )
    todos = self.progress.scoped_todos(session_id, project_root) if project_context_active and not is_child else ()
    payload = result.record(
        assignment_objective=assignment_objective if todo_gate_hooks.assignment_work(task_loop.task_id, todos) else "",
        state=self._runtime_session_state, runs=self._runtime_run_ledger, audit=self.audit,
        memory_access=self.memory_access, params=params, task_loop=task_loop,
        prior_task=prior_task if not replacement else None,
        delegated_wait=delegated_wait, user_action_wait=user_action_wait, consumed_steer_input_ids=consumed_steer_input_ids,
        child_read_only=child_read_only, usage_reconciliation=usage_reconciliation,
        cancellation_reason=stop.reason,
    )
    if knowledge_cursor.exposures and self.review_guidance:
        knowledge_cursor.settle_guidance(steps, interrupted=bool(stop.reason))
        self.review_guidance(session_id, turn_id, project_root, knowledge_cursor.exposures)
    return payload
