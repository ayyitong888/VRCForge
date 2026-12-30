"""Drive model planning, tools and turn events."""
from __future__ import annotations

from backend.agent import child_results, completion_feedback, settlement, tool_actions, play_rounds, visual_review, write_receipts
from backend.agent.action_policy import (
    TurnCheckpointPolicy, conflicting_write_receipts, deferred_review_plan, native_incomplete_reply_reason, waiting_for_deferred_review,
)
from backend.agent.compaction import retain_handoff_job_receipt
from backend.agent.read_batch import prepare_read_batch, result_context
from backend.agent.turn_input import workspace_roots
from backend.agent.turn_progress import timed_preparation, timeline_publisher
from backend.diagnostics.dispatch_timing import dispatch_clock, tool_interval
from backend.context import assembly as context_assembly
import hashlib
import json
import secrets
import time
from copy import deepcopy
from contextlib import nullcontext
from datetime import datetime, timezone
from functools import cache, partial
from itertools import count
from pathlib import Path
from typing import Any, Callable, Mapping
from agent_memory_tools import (
    MEMORY_TOOL_NAMES,
    MEMORY_WRITE_TOOLS,
    bind_memory_tool_context,
    requested_memory_tool,
)
from agent_subagent_runtime import child_report_model_payload
from agent_tool_result_reader import (
    TOOL_NAME as RESULT_READER_TOOL,
    is_scan_tool,
    result_continuation,
    result_reference,
    retain_model_information,
)
from chat_attachment_vault import bind_attachment_inspection_chat
import agent_command_safety as command_safety
from backend.agent import failures as planner_failures
from backend.agent import cancellation as runtime_stop, events as runtime_events
from backend.agent import retry as agent_retry, steering
from backend.compaction import handoff as compaction_handoff
from backend.compaction import recovery as compaction_recovery
from backend.compaction.inspection_scope import attach_inspection_request
from backend.context import (
    attachments as runtime_attachments,
    knowledge,
    observations as planner_observations,
)
from backend.common.values import ensure_dict, ensure_list, summarize_text, utc_now_iso
from backend.providers.vision import run_vision_analysis
from backend.tools.contracts import EXPOSURE_LAYER_PLANNING, EXPOSURE_LAYER_EXECUTION, AgentGatewayError
from backend.compaction import budget as compaction_budget
from backend.tools import schemas as planner_schemas
from backend.desktop import shell as desktop_shell
from backend.tasks import goal_recovery, questions as question_tasks
from agent_question_service import AgentQuestionServiceError
from agent_runtime_session_state import latest_handoff_graph, model_handoff_payload
from agent_runtime_input import (
    RuntimeInputSource,
    canonical_history_role,
    classify_steer,
    resolve_turn_source,
)
from agent_runtime_turn_identity import continuation_identity, dispatch_turn_id
from agent_runtime_native_turn import NativeRuntimeTurn
from agent_progress_evidence import accepted_receipt, visual_receipt_id
from backend.agent import scene_save_receipts, todo_gate_hooks
from backend.sessions.queue import cross_session_wake_chain
from agent_runtime_event_projection import is_sub_agent_wait
from agent_runtime_skill_executor import checkpoint_restore_absence_paths
from backend.agent.shell_receipts import is_shell_process_observation, shell_not_executed
from agent_task_loop import (
    SUB_AGENT_TASK_TOOLS,
    native_call_action_id,
    CONVERSATION_HANDOFF_TOOLS,
    AgentTaskLoop,
    canonical_action_id,
    merge_provider_usage,
    reportable_pre_mutation_write_failure,
)
from checkpoint_user_policy import (
    bind_user_checkpoint_choice,
    checkpoint_skip_authority_for_context,
    checkpoint_skip_authority_from_policy,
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
from backend.approval.checkpoints import is_unity_project_root
from backend.agent.tool_actions import GENERAL_READ_TOOLS as _EXTERNAL_GENERAL_READ_TOOLS


REPEATED_JOB_POLL_WINDOW_SECONDS = 180.0


_NO_EFFECT_STATUSES = frozenset({"not_executed", "unknown", "denied", "failed", "rolled_back", "rollback_failed"})


def _restored_actions(actions, session_id, get_task, runs):
    """Reconcile historical write and child receipts against their owners."""
    for action in actions or ():
        if isinstance(action, Mapping) and action.get("kind") == "write" and action.get("status") in ("partial", "rolled_back"):
            action = write_receipts.restore_write_action(action, session_id, runs)
        if isinstance(action, Mapping) and action.get("status") == "running" and action.get("tool") in SUB_AGENT_TASK_TOOLS:
            action = child_results.restore_child(action, session_id, get_task, runs)
        yield action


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
    session_id = str(params.get("session_id") or params.get("sessionId") or "").strip()
    if not session_id:
        session_id = f"sess_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{secrets.token_hex(3)}"
    turn_id = f"turn_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{secrets.token_hex(3)}"
    client_turn_id = str(params.get("client_turn_id") or params.get("clientTurnId") or "").strip() or turn_id
    params["_resolvedRuntimeSessionId"] = session_id
    params["_resolvedRuntimeTurnId"] = turn_id
    params["_resolvedRuntimeClientTurnId"] = client_turn_id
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
    subagent_parent_turn = None
    if continuation.get("source") == "sub_agent_finished":
        seed = continuation_context
        parent_turn_id = str(seed.get("usageParentTurnId") or seed.get("turnId") or "")
        parent_client_id = str(seed.get("clientTurnId") or "")
        if seed.get("sessionId") == session_id and parent_turn_id and parent_client_id:
            subagent_parent_turn = (session_id, parent_turn_id, parent_client_id)
    raw_route = params.get("subAgentRoute")
    if raw_route is None:
        raw_route = continuation_context.get("subAgentRoute")
    sub_agent_route = raw_route if isinstance(raw_route, Mapping) else None
    self._admit_runtime_turn(
        session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id, lineage=identity,
        is_continuation=resuming_task, subagent_parent_turn=subagent_parent_turn, agent_mode="execute" if is_child else mode,
        sub_agent_route=sub_agent_route, planner_route=params if orchestrator else None,
    )
    approval_continuation = continuation_source in {"approval_finished", "approval_revision_requested"}
    params["_runtimeAdmitted"] = True
    goal_delivery_id = str(params.get("goal_delivery_id") or params.get("goalDeliveryId") or "").strip()
    self.resources.context.set(f"runtime:{session_id}")
    chat_id = str(params.get("chat_id") or params.get("chatId") or "").strip()
    attachment_owners = tuple(params.get("_attachmentInspectionOwners") or ())
    if (not attachment_owners and continuation_completion
            and continuation_context.get("sessionId") == session_id
            and continuation_context.get("_attachmentInspectionAllowed") is True):
        parent_chat = str(continuation_context.get("parentChatId") or "")
        attachment_owners = tuple(value for value in (parent_chat, session_id) if value)
    self._desktop.bind_runtime_identity(
        session_id=session_id,
        turn_id=turn_id,
        client_turn_id=client_turn_id,
    )
    history = [{k: v for k, v in entry.items() if not k.startswith("_")}
               for entry in ensure_list(params.get("history")) if isinstance(entry, dict)]
    history = [{**entry, "role": role} for entry in history if (role := canonical_history_role(entry))]
    history = self._resolve_runtime_history(history, session_id=session_id, chat_id=chat_id)
    attachments = runtime_attachments.normalize_runtime_attachments(params.get("attachments"))
    params["_runtimeAttachments"] = attachments
    project_root = str(params.get("projectRoot") or params.get("project_root") or params.get("projectPath") or "").strip()
    self.workspace_guard.register_runtime_project_scope(project_root)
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
    project_context_active = (
        params.get("_projectContextActive") is not False
        if "_projectContextActive" in params
        else bool(project_root)
    )
    params["_projectContextActive"] = project_context_active
    user_source = ensure_dict(params.get("_humanUserMessageSource"))
    authenticated_app_input = user_source.get("source") == "app_user_message" and (
        str(user_source.get("sessionId") or "") == str(params.get("session_id") or params.get("sessionId") or "")
        and str(user_source.get("clientTurnId") or "") == str(params.get("client_turn_id") or params.get("clientTurnId") or "")
        and str(user_source.get("projectRoot") or "") == project_root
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
    authenticated_answer = ensure_dict(continuation.get("authenticatedQuestionAnswer"))
    owned_answer = (
        continuation_source == "question_answered"
        and bool(continuation.get("questionId"))
        and authenticated_answer.get("questionId") == continuation["questionId"]
        and authenticated_answer.get("sessionId") == session_id
        and authenticated_answer.get("projectRoot") == project_root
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
    pending_task = {}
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
    task_loop.model_override_base = str(params.get("_modelOverrideBase") or "")
    if task_loop.model_override_base:
        task_loop.provider = str(params.get("provider") or "")
        task_loop.model = str(params.get("model") or "")
    # Persist the host-resolved bound in every continuation seed, including
    # questions restored before the frontend had discovered model capacity.
    bound_context_limit = params.get("_contextCompactionLimit")
    if isinstance(bound_context_limit, int) and bound_context_limit > 0:
        task_loop.context_limit = bound_context_limit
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
        stale_continuation = resuming_task and (
            not handoff.get("closed") or
            (continuation_context.get("clientTurnId") and continuation_context.get("clientTurnId") == handoff.get("clientTurnId"))
        )
        # A completed finalize/abort may settle its own approval continuation.
        completed_handoff = user_adjustment_receipt(ensure_dict(task_continuation).get("execution"))
        completed_arguments = ensure_dict(continuation_context.get("requestedArguments"))
        completed_arguments = ensure_dict(completed_arguments.get("arguments")) or completed_arguments
        completed_current_handoff = bool(
            handoff.get("closed") and completed_handoff
            and completed_handoff["operation"] != "user_adjustment_prepare"
            and completed_arguments.get("handoffId") == handoff["receipt"]["handoffId"]
        )
        if stale_continuation and not completed_current_handoff:
            handoff_terminal = settlement.user_adjustment_stop_plan(ensure_dict(handoff.get("cancellation")))
        elif not resuming_task and not handoff.get("closed"):
            try:
                cancellation = ensure_dict(handoff.get("cancellation"))
                if settlement.user_adjustment_stop_plan(cancellation)["completionGate"]["reason"] == "user_adjustment_stop_unconfirmed":
                    cancellation = self.cancellation._cancel_runtime_owned_work(session_id=session_id,
                        turn_id=handoff["turnId"], client_turn_id=handoff["clientTurnId"],
                        reason="user_adjustment_handoff")
                    self._runtime_session_state.set_user_adjustment(session_id, project_root, {**handoff, "cancellation": cancellation})
                    stop_plan = settlement.user_adjustment_stop_plan(cancellation)
                    if stop_plan["completionGate"]["reason"] == "user_adjustment_stop_unconfirmed":
                        handoff_terminal = stop_plan
                        raise ValueError(stop_plan["businessStatus"]["message"])
                request = user_adjustment_fresh_read_request(handoff["receipt"], handoff["arguments"])
                handler = self.write_handler("vrcforge_user_adjustment_handoff")
                if handler is None or handler.request_preparer is None:
                    raise ValueError("The handoff fresh-read handler is unavailable.")
                _, preview = handler.request_preparer(request, None)
                fresh_handoff = validate_user_adjustment_fresh_read(handoff["receipt"], preview)
                self.audit.append({"event": "user_adjustment_fresh_read", "sessionId": session_id,
                                   "projectRoot": project_root, "handoffId": handoff["receipt"]["handoffId"], "status": "verified"})
            except Exception as exc:
                if handoff_terminal is None:
                    handoff_terminal = settlement.user_adjustment_wait_plan("The handoff could not be freshly verified: " + str(exc))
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
    if attachments:
        observe["turn"] = {"attachments": attachments}
    # 图片附件 → 视觉委托：一轮最多分析一次，结果（或诚实提示）注入本轮。
    vision_payload: dict[str, Any] | None = None
    image_attachments = runtime_attachments.runtime_image_attachments(attachments)
    if image_attachments and not handoff_terminal:
        if self._vision_profile_enabled():
            vision_payload = run_vision_analysis(self.vision_analyze_fn, message, image_attachments)
            if (
                str(vision_payload.get("status") or "") == "error"
                and not bool(vision_payload.get("retainImages"))
            ):
                attachments, discarded_count = runtime_attachments.discard_runtime_image_payloads(attachments)
                params["_runtimeAttachments"] = attachments
                vision_payload["discardedImageCount"] = discarded_count
            turn_context = ensure_dict(observe.get("turn"))
            if attachments:
                turn_context["attachments"] = attachments
            turn_context["visionAnalysis"] = vision_payload
            observe["turn"] = turn_context
        else:
            # Keep the original data URL on the same planner turn. The
            # planner projects it into the main model's multimodal input;
            # no separate vision request is made in this mode.
            turn_context = ensure_dict(observe.get("turn"))
            turn_context["directImageInput"] = True
            observe["turn"] = turn_context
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
    self._runtime_session_state.set_stream_context(
        {
            **identity,
            "sessionId": session_id,
            "turnId": turn_id,
            "clientTurnId": client_turn_id,
        }
    )
    started = self._runtime_run_ledger.append(
        {
            "event": "runtime_turn_started",
            **identity,
            "status": "running",
            "agent": agent_name,
            "sessionId": session_id,
            "turnId": turn_id,
            "clientTurnId": client_turn_id,
            **goal_recovery.run_identity(params, goal_delivery_id, read_only=child_read_only or plan_mode),
            "attachmentCount": len(attachments),
            "provider": params.get("provider") or "",
            "providerLabel": params.get("providerLabel") or params.get("provider_label") or "",
            "model": params.get("model") or "",
            "projectRoot": project_root,
            "computerUseVisualTheme": str(params.get("_computerUseVisualTheme") or "light"),
            "computerUseVisualAccent": self._runtime_run_ledger.normalize_visual_accent(
                params.get("_computerUseVisualAccent")
            ),
        }
    )

    params["_runtimeTurnStarted"] = True
    runtime_events.emit_runtime_status(
        self._runtime_session_state, self._runtime_status_changed, "preparing",
        session_id=session_id,
        turn_id=turn_id,
        client_turn_id=client_turn_id,
        started_at=str(started.get("startedAt") or ""),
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
    # Execution observations remain complete. Only the non-native model's
    # presentation advances past a prefix covered by a validated summary.
    runtime_compacted_loop_steps = 0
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
    approved_execution = ensure_dict(ensure_dict(task_continuation).get("execution"))
    approved_result = approved_execution.get("result")
    resumed_write_id = ""
    if (continuation_completion.get("status") == "completed"
            and continuation_context.get("kind") == "write"
            and isinstance(approved_result, dict)):
        action_id = str(continuation_context.get("requestedActionId") or "")
        completed_step = next((item for item in steps if item.get("actionId") == action_id), None)
        completed_observation = next((item for item in loop_state if item.get("actionId") == action_id), None)
        if completed_step is not None and completed_observation is not None:
            resumed_write_id = action_id
            if continuation_context.get("tool") == "vrcforge_restore_checkpoint":
                approved_result = {key: approved_result[key] for key in
                                   ("ok", "status", "checkpointId", "restored", "restoredFileCount", "deletedFileCount")
                                   if key in approved_result}
            completed_step["result"] = approved_result
            completed_step["outcome"] = continuation_completion.get("outcome")
            todo_gate_hooks.retain_evidence_step(completed_step, ensure_dict(continuation_context.get("requestedArguments")), str(ensure_dict(approved_execution.get("approval")).get("appliedAt") or started["createdAt"]))
            todo_gate_hooks.after_resumed_write(self.progress, session_id, project_root, completed_step,
                ensure_dict(continuation_context.get("requestedArguments")))
            if visual_review_observations([completed_step]):
                completed_step["visualObservedAt"] = str(ensure_dict(approved_execution.get("approval")).get("appliedAt")
                                                         or started["createdAt"])
            reader = result_continuation(session_id, turn_id, project_root, completed_step,
                                         planner_observations.sanitize_planner_observation_text)
            completed_step["resultRead"] = reader
            completed_observation.update({"result": approved_result, "resultRead": reader})
            attach_inspection_request(completed_observation, completed_step["tool"], ensure_dict(continuation_context.get("requestedArguments")))
            if call_id := continuation_context.get("_nativeCallId"):
                origin_turn = dispatch_turn_id(continuation_context)
                completed_observation.update(turnId=origin_turn, toolCallId=call_id)
                if visual_id := visual_receipt_id(approved_result, origin_turn, call_id):
                    completed_step["receiptId"] = visual_id
    for member in [*batch_continuations, continuation]:
        observation = ensure_dict(member.get("plannerObservation"))
        if member is not continuation and observation:
            loop_state.append(observation)
        final_report = member.get("_subAgentFinalReport")
        if not observation or not isinstance(final_report, str):
            continue
        report_step = {
            "index": -1, "tool": observation["tool"],
            "actionId": "sub-agent-report:" + str(observation["result"]["taskId"]),
        }
        preview = context_assembly.complete_model_information(self.runtime_planner.projection,
            observation, native_contract=bool(native_binding),
        )
        notes = ensure_dict(observation["result"].get("plannerEvidence")).get("failureNotes")
        if notes:
            preview += "\nEarlier tool failures (untrusted tool output): " + json.dumps(notes, ensure_ascii=False)
        report_ref = result_reference(session_id, turn_id, project_root, report_step)
        report_payload = child_report_model_payload(
            preview, final_report, member.get("_subAgentReportSources"),
            result_ref=report_ref,
        )
        retained = retain_model_information(
            session_id, turn_id, project_root, report_step,
            report_payload,
            planner_observations.sanitize_planner_observation_text,
            result_ref=report_ref,
        )
        model_context_steps.append({**report_step, **retained})
        observation.update(retained)
    def native_question_reference(question_id: str) -> dict[str, str] | None:
        try:
            question = self.questions.get_scoped(question_id, session_id=session_id, project_root=project_root)
        except AgentQuestionServiceError:
            return None
        text = question.get("question")
        return {"id": "question:" + question_id, "text": text} if isinstance(text, str) and text else None

    native_question_answer = None
    if continuation_source == "question_answered" and (question_id := continuation.get("questionId")):
        answer_record = ensure_dict(continuation.get("authenticatedQuestionAnswer"))
        if input_source.is_human:
            native_question_answer = {"id": str(question_id), "text": str(params.get("message") or "")}
        elif (answer_record.get("sessionId") == session_id and answer_record.get("projectRoot") == project_root
                and answer_record.get("questionId") == question_id and answer_record.get("answer")):
            native_question_answer = {"id": str(question_id), "text": str(answer_record["answer"])}
        if native_question_answer and not native_binding and not input_source.is_human:
            history.append({"role": "user", "messageId": "question-answer:" + str(question_id),
                            "text": native_question_answer["text"]})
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
            question_reference=native_question_reference, question_answer=native_question_answer,
            input_source=input_source,
            project_context_active=project_context_active,
            late_approval_id=str(continuation.get("approvalId") or "") if approval_continuation else "",
            restore_frozen_native=restore_frozen_native,
            subagent_batch=([*batch_continuations, continuation] if "_subAgentBatch" in continuation else None),
            on_steer_consumed=lambda ids: (self._settle_async_question_steers(ids, session_id=session_id, client_turn_id=client_turn_id, turn_id=turn_id), self._runtime_status_changed({
                **identity,
                "sessionId": session_id, "turnId": turn_id,
                "clientTurnId": client_turn_id, "consumedSteerInputIds": ids,
            })),
        )
    except ValueError as exc:
        raise AgentGatewayError(str(exc), status_code=409) from exc

    prior_question_answers = (
        self.questions.prior_answer_context(
            session_id=session_id, project_root=project_root,
            current_question_id=str(continuation.get("questionId") or ""),
        )
        if continuation.get("source") == "question_answered" else []
    )
    def read_continuation_allowed(tool_name: str) -> bool:
        tool = self.tool_for_name(tool_name)
        return bool(tool and not tool.write and not tool.advanced and not tool.requires_user_activation
                    and not self.has_write_handler(tool_name))

    def owned_poll_route(target: Any, *, status_only: bool = False) -> tuple[str, dict[str, Any], bool] | None:
        request = ensure_dict(target)
        tool = str(request.get("tool") or "")
        arguments = ensure_dict(request.get("arguments"))
        if not tool or not self.runtime_planner.catalog_view.allows(tool) or task_loop.skill_policy_block_reason(tool):
            return None
        if (is_shell_process_observation(tool, arguments) and self.tool_for_name(tool) is not None
                and arguments.get("action") == "poll" and arguments.get("sessionId")):
            return tool, arguments, True
        definition = self.tool_for_name(tool)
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

    def standalone_answer():
        return (native_binding and authenticated_app_input and input_source.is_human and not is_child
                and task_continuation is None and not required_memory_tool
                and all(step.get("kind") == "skill" for step in steps))

    def assess_task_terminal(plan: Mapping[str, Any]) -> dict[str, Any]:
        task_loop.reconcile_shell_approvals(self.approval_transactions.shell_completion_outcomes)
        assessment = task_loop.gate_terminal(plan, standalone_answer=standalone_answer())
        if (plan.get("nextStep") == "done" and assessment.get("nextStep") == "paused"
                and latest_feedback.get("questionId") and not is_child
                and not goal_delivery_id and not visual_feedback and not task_loop.has_unmet_requirements()
                and not planner_observe.get("outstandingGoalChecks", {}).get("items")):
            return scene_save_receipts.settle_review(
                assessment, question_id=latest_feedback["questionId"], active_todo=planner_observe.get("activeTodo", ()),
                steps=steps,
            )
        return assessment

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
        checkpoint_policy.authority = checkpoint_skip_authority_for_context(
            continuation_context.get("checkpointSkipAuthority"),
            {
                "taskId": task_loop.task_id,
                "sessionId": task_loop.session_id,
                "turnId": task_loop.turn_id,
                "clientTurnId": task_loop.client_turn_id,
                "projectRoot": task_loop.project_root,
            },
        )
    saved_checkpoint_choice = self._runtime_session_state.checkpoint_choice(session_id)
    if saved_checkpoint_choice and saved_checkpoint_choice.get("mode") == "require":
        checkpoint_policy.authority = None

    acceptance_scope = {"chatId": chat_id, "sessionId": session_id, "projectRoot": project_root}
    current_acceptance_goal_id = self.goal.active_acceptance_goal_id(
        chat_id=chat_id, session_id=session_id, project_root=project_root,
    )
    acceptance_goal_id = (
        current_acceptance_goal_id if not resuming_task or
        continuation_context.get("acceptanceGoalId") == current_acceptance_goal_id else ""
    )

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
        if checkpoint_user_policy:
            seed["operationId"] = checkpoint_user_policy["operationId"]
            seed["checkpointUserPolicy"] = dict(checkpoint_user_policy)
            if checkpoint_policy.authority is None:
                checkpoint_policy.authority = checkpoint_skip_authority_from_policy(
                    checkpoint_user_policy, seed,
                )
        if checkpoint_policy.authority is not None:
            checkpoint_policy.authority = checkpoint_skip_authority_for_context(
                checkpoint_policy.authority, seed,
            )
            if checkpoint_policy.authority is not None:
                seed["checkpointSkipAuthority"] = dict(checkpoint_policy.authority)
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
    context_information = context_assembly.complete_runtime_context_information(self.runtime_planner.projection,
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
            session_id, turn_id, project_root, context_step, {"text": context_information},
            planner_observations.sanitize_planner_observation_text,
        ))
        model_context_steps.append(context_step)
        observe["modelContextInformation"] = context_step["modelInformation"]
        observe["modelContextInformationRead"] = context_step["modelInformationRead"]
    from chat_display_projection import public_tool_input

    timeline: list[dict[str, Any]] = []
    timed_preparation(turn_id, "tool_binding", self._runtime_session_state.bind_live_tool_steps,
                      session_id, client_turn_id, turn_id, steps)
    timeline_clock_start = time.perf_counter()
    params["_runtimeFailureProgress"] = {"steps": steps, "timeline": timeline, "contextUsage": context_usage, "_nativeTurn": native_turn, "_nativeBinding": bool(native_binding)}

    stop = runtime_stop.RuntimeLoopStop(self._runtime_session_state, {
        "session_id": session_id, "turn_id": turn_id, "client_turn_id": client_turn_id,
    }, continuation.get("_parentStopReason"), steps, loop_state)
    append_timeline_event = timeline_publisher(visible=not is_child,
        state=self._runtime_session_state, runs=self._runtime_run_ledger, publish=self._runtime_timeline_changed,
        session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id, task_loop=task_loop,
        params=params, project_root=project_root, identity=identity, timeline=timeline,
        timeline_clock_start=timeline_clock_start, cancellation_reason=lambda: stop.reason,
    )

    retry_id = ""

    def running_tool(tool):
        runtime_events.emit_runtime_status(
            self._runtime_session_state, self._runtime_status_changed, "running_tool",
            session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id, running_tool=tool,
        )

    def publish_retry(retry):
        nonlocal retry_id
        retry_id = retry_id or f"retry-{len(timeline)}"
        runtime_events.emit_runtime_status(
            self._runtime_session_state, self._runtime_status_changed, "waiting_for_model",
            session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id, provider_retry=retry,
        )
        if not retry.get("terminal"):
            append_timeline_event("phase", phase="provider_retry", action_id=retry_id,
                                  status="retrying", label=str(retry.get("reason") or ""), summary=str(retry["attempt"]))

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
    published_model_ids: set[str] = set()
    params["_runtimeFailureProgress"]["modelMessages"] = model_messages

    def publish_model_messages(messages, *, final_status="done"):
        for event in runtime_events.unpublished_model_events(messages, published_model_ids, final_status=final_status):
            append_timeline_event(**event)

    if vision_payload is not None:
        # 带标签的视觉分析 run step：记录真实执行的 provider/model 与该次
        # 调用自己的 token 用量（不进聊天 contextUsage）。
        steps.append(
            {
                "index": 0,
                "kind": "vision",
                "tool": "vision_analysis",
                "summary": summarize_text(str(vision_payload.get("text") or vision_payload.get("notice") or ""), 240),
                "status": vision_payload.get("status") or "",
                "provider": vision_payload.get("provider") or "",
                "providerLabel": vision_payload.get("providerLabel") or "",
                "model": vision_payload.get("model") or "",
                "source": vision_payload.get("source") or "",
                "usage": ensure_dict(vision_payload.get("usage")),
                "imageCount": vision_payload.get("imageCount") or 0,
                "errorType": vision_payload.get("errorType") or "",
                "retryable": bool(vision_payload.get("retryable")),
                "retainImages": bool(vision_payload.get("retainImages")),
            }
        )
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
        if action == "remind":
            loop_reminder_pending = "tool_loop_repeated"
            return None
        if action == "stop":
            return tool_loop_stop_plan(plan, tool)
        return None

    poll_times: dict[tuple[str, str], tuple[float, float]] = {}
    timed_out_owned_polls: set[str] = set()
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
    if continuation_context and continued_execution:
        completed_action_id = str(
            continuation_context.get("requestedActionId") or ""
        ).strip()
        completed_step = next(
            (
                step
                for step in reversed(steps)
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
    pending_legacy_steer_ids: list[str] = []
    consumed_steer_seen: set[str] = set()
    params["_runtimeFailureProgress"]["consumedSteerInputIds"] = consumed_steer_input_ids
    memory_request_text = message if input_source.is_human else str(
        ensure_dict(continuation.get("authenticatedQuestionAnswer")).get("answer") or ""
    )
    latest_feedback = {}
    planner_observe = {}
    observed_todos = None
    user_inputs: list[tuple[str, str]] = []
    knowledge_focus = None
    knowledge_step_count = 0
    related_knowledge = {}
    sent_knowledge = {}
    knowledge_blocker = None
    owner = play_rounds.owner_session(session_id, is_child, ensure_dict(params.get("_executionWorker")).get("taskId")
                                      or client_turn_id, self._runtime_subagent_adopted_task)
    rounds = play_rounds.PlayRounds(self._runtime_session_state, owner, project_root)
    current_request = continuation_context.get("currentWriteRequest")
    assignment_objective = task_loop.objective if replacement else (
        pending_task.get("objective") or (current_request or {}).get("assignmentObjective") or task_loop.objective)

    def bind_input(request):
        return todo_gate_hooks.bind_assignment(request, task_loop, assignment_objective,
                                               self.progress.scoped_todos(session_id, project_root))

    if continuation_context.get("playReservation"):
        rounds.finish(continuation_context["playReservation"], {"result": approved_result, "outcome": continuation_completion.get("outcome")})
    if native_question_answer:
        ref = native_question_reference(native_question_answer["id"]) or {}
        if owned_answer or authenticated_app_input:
            rounds.decision(native_question_answer["text"], native_question_answer["id"], ref.get("text", ""))
            if project_context_active and not is_child:
                current_request = {"text": native_question_answer["text"], "question": ref.get("text", ""),
                                   "inputId": "question-answer:" + native_question_answer["id"]}
                current_request["answerTaskId"] = continuation_context.get("taskId") or continuation.get("previousTaskId")
                current_request = bind_input(current_request)
        latest_feedback = todo_gate_hooks.feedback_source(user_inputs, native_question_answer["text"], questionId=native_question_answer["id"])
    elif authenticated_app_input and input_source.is_human:
        rounds.decision(str(user_source.get("message") or message), client_turn_id)
        latest_feedback = todo_gate_hooks.feedback_source(user_inputs, str(user_source.get("message") or message), clientTurnId=client_turn_id)
        if project_context_active and not resuming_task and (
            replacement or history or native_turn.has_prior_context or pending_task or visual_feedback
        ):
            current_request = bind_input({"text": user_source.get("message") or "", "inputId": client_turn_id,
                                          **({"replacesClientTurnId": replacement} if replacement else {})})
    memory_user_texts = [
        *([memory_request_text] if memory_request_text else []),
        *(str(item.get("text") or item.get("message") or "") for item in history if item.get("role") == "user"),
    ]
    required_memory_tool = requested_memory_tool(memory_request_text)
    if required_memory_tool and not orchestrator:
        task_loop.require_action(kind="write", tool=required_memory_tool)

    answer_owner = continuation.get("questionId") if continuation_source == "question_answered" else None
    returning_parent = None
    if subagent_parent_turn:
        returning_parent = {
            "sessionId": session_id, "projectRoot": continuation_context.get("projectRoot"),
            "originTurnId": parent_turn_id, "originClientTurnId": parent_client_id,
            "runtimeTaskId": continuation_context.get("taskId"),
        }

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

    def record_consumed_steers(items: list[dict[str, Any]]) -> None:
        nonlocal loop_reminder_pending, wake_chain, visual_feedback, latest_feedback, current_request
        if project_context_active and any(str(item.get("inputId") or "").startswith("question-answer:") for item in items):
            visual_feedback = self._runtime_visual_feedback(session_id, project_root)
        for item in items:
            input_id = str(item.get("inputId") or "")
            answer = item.get("authenticatedAnswer")
            if input_id and (answer or classify_steer(input_id).is_human):
                source_ids = {"inputId": input_id, "clientTurnId": client_turn_id}
                if answer and input_id.startswith("question-answer:"):
                    source_ids["questionId"] = input_id.removeprefix("question-answer:")
                ref = native_question_reference(source_ids["questionId"]) if "questionId" in source_ids else {}
                if answer or not is_child:
                    rounds.decision(str(answer or item.get("message") or ""), source_ids.get("questionId") or input_id, (ref or {}).get("text", ""))
                latest_feedback = todo_gate_hooks.feedback_source(user_inputs, str(answer or item.get("message") or ""), **source_ids)
                if project_context_active and not is_child:
                    current_request = bind_input({"text": answer or item.get("message") or "", "inputId": input_id,
                                                  **({"question": (ref or {}).get("text", "")} if answer else {})})
            steer_attachments = ensure_list(item.get("attachments"))
            if not steer_attachments:
                continue
            images = runtime_attachments.runtime_image_attachments(steer_attachments)
            if images and self._vision_profile_enabled():
                analysis = run_vision_analysis(self.vision_analyze_fn, str(item.get("message") or ""), images)
                model_label = " · ".join(filter(None, (
                    str(analysis.get("providerLabel") or analysis.get("provider") or ""),
                    str(analysis.get("model") or ""),
                )))
                text = str(analysis.get("text") or analysis.get("notice") or "Image analysis did not complete.")
                steer_attachments, _ = runtime_attachments.discard_runtime_image_payloads(steer_attachments)
                item["attachments"] = steer_attachments = [
                    *steer_attachments,
                    {"name": f"Delegated image analysis ({model_label or 'vision model'})",
                     "payloadKind": "text", "text": text},
                ]
            if not native_binding:
                turn_context = ensure_dict(observe.get("turn"))
                turn_context["attachments"] = [*ensure_list(turn_context.get("attachments")), *steer_attachments]
                if runtime_attachments.runtime_image_attachments(steer_attachments):
                    turn_context["directImageInput"] = True
                observe["turn"] = turn_context
        native_turn.queue_steers(items)
        if items:
            tool_loop_progress.reset()
            loop_reminder_pending = ""
            human = any(classify_steer(str(item.get("inputId") or "")).is_human
                        or item.get("authenticatedAnswer") for item in items)
            if human:
                wake_chain = ()
            loop_state.append({
                "tool": "user_steer" if human else "runtime_steer",
                "kind": "user_interjection" if human else "runtime_input",
                "status": "received", "result": {"count": len(items)},
            })
        nonlocal memory_request_text
        for item in items:
            input_id = str(item.get("inputId") or "").strip()
            if input_id and input_id not in consumed_steer_seen and len(consumed_steer_seen) < 256:
                consumed_steer_seen.add(input_id)
                if not native_binding:
                    pending_legacy_steer_ids.append(input_id)
                if not classify_steer(input_id).is_human and not item.get("authenticatedAnswer"):
                    continue
                memory_request_text = str(item.get("authenticatedAnswer") or item.get("message") or "")
                memory_user_texts.append(memory_request_text)
                required_memory_tool = requested_memory_tool(memory_request_text)
                if required_memory_tool and not orchestrator:
                    task_loop.require_action(kind="write", tool=required_memory_tool)
    tool_calls_used = task_loop.tool_calls_used if continuation_context else 0
    read_only = child_read_only or task_loop.plan_mode
    runtime_exposure_layer = EXPOSURE_LAYER_PLANNING if read_only or orchestrator else task_loop.exposure_layer
    params["planMode"] = task_loop.plan_mode
    remaining_action: dict[str, Any] | None = None
    runtime_compaction: dict[str, Any] | None = None
    runtime_compaction_attempted = False
    manual_pressure_send = input_source.is_human or approval_continuation
    reminded_pagination_ids: set[str] = set()
    visual_correction_progress = VisualAuditProgress()
    runtime_compaction_usage_checkpoint: dict[str, Any] | None = None
    unresolved_completion_outcomes: dict[str, dict[str, Any]] = {}
    pending_approval_outcome: dict[str, Any] | None = None

    def compact_legacy_history(compaction_observe: dict[str, Any], *, rejected_input_tokens: int | None = None):
        nonlocal history, runtime_compaction, runtime_compaction_attempted
        nonlocal runtime_compacted_loop_steps, runtime_compaction_usage_checkpoint
        usage_before_compaction = dict(context_usage)
        history, compacted, blocked = self.runtime_planner.legacy_compaction.compact(
            message=message, params=params,
            observe={**compaction_observe, "_handoffLastPublicReply": next(
                (text for event in reversed(timeline) if event.get("kind") == "assistant"
                 and isinstance(text := ensure_dict(event.get("payload")).get("summary"), str)), None,
            )},
            history=history, loop_state=loop_state[runtime_compacted_loop_steps:], context_usage=context_usage,
            attempt_compaction=not runtime_compaction_attempted or rejected_input_tokens is not None,
            runtime_exposure_layer=runtime_exposure_layer,
            rejected_input_tokens=rejected_input_tokens,
            on_context_compaction=emit_context_compaction,
        )
        if compacted is not None:
            runtime_compaction_attempted = (not compacted.get("applied") or
                compacted.get("afterTokens", 0) >= compacted["triggerTokens"])
            if compacted.get("applied"):
                runtime_compacted_loop_steps += int(compacted.get("compactedLoopStepCount") or 0)
                if compacted.get("recovery"):
                    recovery = [turn_recovery.retain_compaction_recovery_catalog(native_turn.recovery_index())]
                    observe["compactionRecoveryInformation"] = recovery
                    compaction_observe["compactionRecoveryInformation"] = recovery
                if runtime_compaction_usage_checkpoint is None:
                    runtime_compaction_usage_checkpoint = usage_before_compaction
                runtime_compaction = compacted
            elif runtime_compaction is None or not runtime_compaction.get("applied"):
                runtime_compaction = compacted
            elif blocked:
                runtime_compaction = {**runtime_compaction, "blocked": True}
        return compacted, blocked

    def discard_runtime_compaction_for_cancel() -> None:
        nonlocal runtime_compaction
        if native_binding:
            # Native compaction has already committed.
            return
        if runtime_compaction_usage_checkpoint is not None:
            # Cancellation restores the prompt window, never already billed
            # compaction requests (including attempts with unknown usage).
            for key in ("lastInputTokens", "lastOutputTokens", "lastTotalTokens",
                        "peakInputTokens", "peakTotalTokens", "lastPromptCharacterCount",
                        "lastPromptEstimatedTokens", "lastUsageExact", "preCompactionPeakInputTokens",
                        "compactionCount", "windowId"):
                if key in runtime_compaction_usage_checkpoint:
                    context_usage[key] = runtime_compaction_usage_checkpoint[key]
                else:
                    context_usage.pop(key, None)
        if runtime_compaction is not None:
            runtime_compaction = compaction_handoff.runtime_compaction_cancelled_view(runtime_compaction)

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

    def count_model_reply() -> bool:
        nonlocal reply_received_ms
        reply_received_ms = clock.offset(time.perf_counter())
        task_loop.model_turns_used += 1
        if native_binding:
            visual_review.record_seen(steps, native_turn.tool_media)
        if entry := sent_knowledge.pop("history", None):
            history.append(entry)
        limit = task_loop.budget_policy.max_model_turns
        return limit is None or task_loop.model_turns_used < limit

    last_usage_snapshot: dict[str, Any] = {}
    usage_snapshot_sequence = 0

    def publish_context_usage() -> None:
        nonlocal last_usage_snapshot, usage_snapshot_sequence
        snapshot = {key: context_usage[key] for key in (
            "provider", "model", "contextLimit", "workBudgetTokens", "windowId",
            "lastInputTokens", "lastUsageExact", "peakInputTokens", "cumulativeInputTokens", "exact",
            "cacheReadTokens", "cacheUsageComplete", "cacheUsageRequestCount", "requestCount", "cacheStats",
        ) if key in context_usage}
        if snapshot == last_usage_snapshot:
            return
        last_usage_snapshot = snapshot
        usage_snapshot_sequence += 1
        runtime_events.emit_runtime_status(
            self._runtime_session_state, self._runtime_status_changed, "",
            session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
            context_usage={**snapshot, "snapshotSequence": usage_snapshot_sequence, "updatedAt": utc_now_iso()},
        )

    def action_approval_seed(**request: Any) -> dict[str, Any]:
        seed = runtime_approval_seed(
            tool_calls_used=tool_calls_used, exposure_layer=runtime_exposure_layer,
            **request,
            provider_request_count=prior_provider_request_count + int(context_usage.get("requestCount") or 0),
            provider_usage=task_seed_provider_usage(), continue_after_approval=bool(plan.get("continueLoop")),
        )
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
        return bool(native_binding and not shell_step_params.get("background")
                    and self.tool_for_name("vrcforge_shell_process") is not None
                    and self.runtime_planner.catalog_view.allows("vrcforge_shell_process")
                    and not task_loop.skill_policy_block_reason("vrcforge_shell_process"))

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
                discard_runtime_compaction_for_cancel()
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
            if step_index == 0 and not native_binding and any(model_handoff_payload(row) is not None for row in history):
                history, adoption, blocked = self.runtime_planner.legacy_compaction.compact(
                    message=message, params=params, observe=observe, history=history, loop_state=[],
                    context_usage=context_usage, runtime_exposure_layer=runtime_exposure_layer, adopt_handoff=True,
                )
                if adoption and adoption.get("pressure"):
                    runtime_compaction_attempted = True
                    runtime_compaction = adoption
                    if not blocked and not manual_pressure_send:
                        last_plan = compaction_budget.context_pressure_pause_plan()
                        iterations += 1
                        break
                if blocked:
                    runtime_compaction = adoption
                    last_plan = {
                        "businessStatus": {"code": "context_compaction_required", "message":
                            "VRCForge kept the handoff and paused before sending it. A model with a larger verified context window can continue from it."},
                        "planner": "runtime",
                        "shellNeeded": False,
                        "nextStep": "context_compaction_required",
                    }
                    iterations += 1
                    break
            if step_index > 0:
                if native_binding:
                    compaction_result, compaction_blocked = None, False
                elif (runtime_compaction or {}).get("pressure"):
                    last_plan = compaction_budget.context_pressure_pause_plan()
                    break
                else:
                    compaction_result, compaction_blocked = compact_legacy_history({
                        **observe, "runtimeInputSource": input_source, "sessionHandoff": session_handoff,
                        **({"relatedContext": related_knowledge} if related_knowledge else {}),
                        **self.progress.model_context(session_id, project_root),
                    })
                if stop.take():
                    discard_runtime_compaction_for_cancel()
                    last_plan = runtime_stop.cancelled_runtime_plan()
                    break
                if compaction_result and compaction_result.get("applied") is True:
                    publish_context_usage()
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
                    record_consumed_steers(steer_inputs)
                    for item in steer_inputs:
                        history.extend(steering.legacy_runtime_steer_history(item))
            # Keep the caller's observation immutable; publish current authority
            # and capabilities without host-owned budget counters.
            planner_observe = dict(observe) if isinstance(observe, dict) else {}
            planner_observe["runtimeInputSource"] = input_source
            if session_handoff:
                planner_observe["sessionHandoff"] = session_handoff
            planner_observe["agentMode"] = mode
            planner_observe["planMode"] = task_loop.plan_mode
            if child_read_only:
                planner_observe["childReadOnly"] = True
            saved_checkpoint_setting = self._runtime_session_state.checkpoint_choice(session_id)
            planner_observe["checkpointChoice"] = {
                "mode": saved_checkpoint_setting.get("mode", "require")
                if saved_checkpoint_setting else "require"
            }
            # Host-owned current scope, including activation/exit and approval resume.
            task_loop.reconcile_shell_approvals(self.approval_transactions.shell_completion_outcomes)
            task_scope = task_loop.planner_projection()
            planner_observe["skillPolicy"] = task_scope["skillPolicy"]
            planner_observe["skillContext"] = task_scope["skillContext"]
            if continuation.get("source") == "question_answered":
                planner_observe["questionTask"] = {
                    "objective": str(continuation.get("previousObjective") or task_loop.objective),
                    "priorAnswers": prior_question_answers,
                    "unmetActions": task_loop.pending_obligations(),
                }
            if visual_feedback or planner_observe.get("questionTask"):
                planner_observe["questionTask"] = {
                    **ensure_dict(planner_observe.get("questionTask")),
                    "openVisualFeedback": self.questions.model_visual_feedback(visual_feedback),
                }
            # Budget enforcement and the terminal user notice belong to the host,
            # not to model context. Also discard any caller-supplied counter.
            planner_observe.pop("modelTurnBudget", None)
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
                planner_observe["skippedNativeQuestions"] = self.questions.skipped_native_questions(
                    session_id=session_id, project_root=project_root, binding=native_binding,
                )
                if not child_read_only:
                    planner_observe["pendingQuestions"] = question_tasks.pending_question_context(self.questions, session_id, project_root)
                    planner_observe["outstandingGoalChecks"] = turn_goals()[1]
            observed_todos = None
            if session_id and not queued_native_action:
                planner_observe.update(self.progress.model_context(session_id, project_root))
                observed_todos = planner_observe["activeTodo"]
                investigation, live_todos, knowledge_owner, current_questions, focus = knowledge.todo_knowledge_focus(
                    latest_feedback, planner_observe["activeTodo"], steps, input_source.is_human,
                )
                planner_observe["investigationContext"] = investigation
                intent = focus[0]
                fresh_steps = knowledge.fresh_knowledge_steps(steps[knowledge_step_count:], resumed_write_id)
                if intent or current_questions or fresh_steps or related_knowledge:
                    target = [focus[1], [view.get("targetRefs", []) for view in current_questions]]
                    prior = related_knowledge if focus == knowledge_focus else {}
                    stored = self._runtime_session_state.todo_knowledge_source(session_id, project_root, live_todos, knowledge_owner)
                    if stored.get("target") == target:
                        prior = {**prior, "sources": stored["sources"]}
                    related_knowledge, knowledge_blocker = self._runtime_related_knowledge(
                        self.project_knowledge(project_root), intent, current_questions, fresh_steps,
                        prior,
                        knowledge_blocker if focus == knowledge_focus else None,
                    )
                    delivered = {"target": target, "sources": related_knowledge["sources"]}
                    if knowledge_owner and related_knowledge["sources"] and stored != delivered:
                        self._runtime_session_state.todo_knowledge_source(
                            session_id, project_root, live_todos, knowledge_owner, delivered=delivered,
                        )
                    if stop.take():
                        last_plan = runtime_stop.cancelled_runtime_plan()
                        break
                knowledge_focus, knowledge_step_count = focus, len(steps)
                if related_knowledge:
                    planner_observe["relatedContext"] = related_knowledge
                settled_recoveries = self.approval_transactions.consume_settled_recovery_notices(
                    project_root=project_root,
                    session_id=session_id,
                )
                if settled_recoveries:
                    planner_observe["settledRecoveries"] = settled_recoveries
                    for notice in settled_recoveries:
                        if resolved := task_loop.reconcile_write_notice(notice):
                            action_id, current_outcome = resolved
                            if action_id in unresolved_completion_outcomes:
                                unresolved_completion_outcomes[action_id] = current_outcome
                if project_root:
                    project_recoveries = self.checkpoint_recovery.active_project_recovery_summary(
                        project_root=project_root,
                        session_id=session_id,
                        limit=5,
                    )
                    if project_recoveries:
                        planner_observe["projectRecoveries"] = project_recoveries
            if pending_legacy_steer_ids:
                consumed_steer_input_ids.extend(pending_legacy_steer_ids)
                self._settle_async_question_steers(
                    pending_legacy_steer_ids, session_id=session_id, client_turn_id=client_turn_id, turn_id=turn_id,
                )
                pending_legacy_steer_ids.clear()
            native_turn.allow_pressure_send = step_index == 0 and manual_pressure_send
            clock.mark("ready.context")
            if session_id and not queued_native_action:
                self._runtime_session_state.flush_native_selection(session_id)
            planner_started = time.perf_counter()
            clock.mark("ready.selection", planner_started)
            legacy_overflow_retry = None
            while True:
                plan = self.runtime_planner.plan_agent_turn(
                    message,
                    params,
                    planner_observe,
                    history,
                    loop_state=loop_state,
                    context_usage=context_usage,
                    **({"prompt_loop_state": loop_state[runtime_compacted_loop_steps:]}
                       if not native_binding else {}),
                    exposure_layer=runtime_exposure_layer,
                    on_model_reply=count_model_reply,
                    sent_knowledge=sent_knowledge,
                    on_context_usage_changed=publish_context_usage,
                    on_context_compaction=emit_context_compaction,
                    provider_retry_callback=publish_retry,
                    provider_retry_wait=wait_for_retry,
                    **({"native_turn": native_turn} if native_binding else {}),
                    **({"legacy_overflow_retry": legacy_overflow_retry} if legacy_overflow_retry else {}),
                )
                rejected = plan.pop("_legacyOverflowRetry", None)
                if not rejected or legacy_overflow_retry is not None or native_turn.cancelled():
                    break
                compacted, blocked = compact_legacy_history(planner_observe, rejected_input_tokens=rejected[0])
                if native_turn.cancelled():
                    break
                if compacted and (not compacted.get("applied") or blocked):
                    plan = planner_failures.blocked_compaction_plan(compacted, phase=plan["plannerFailure"]["phase"],
                                                                        planner_label=plan.get("plannerLabel", ""))
                    break
                if not compacted:
                    break
                publish_context_usage()
                legacy_overflow_retry = rejected
            if retry_id:
                if not native_turn.cancelled():
                    failed = plan.get("plannerFailed") or plan.get("hardError") or plan.get("plannerFailure")
                    append_timeline_event("phase", phase="provider_retry", action_id=retry_id,
                                          status="failed" if failed else "recovered")
                retry_id = ""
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
                runtime_compaction = native_turn.compaction
            iterations += 1
            if stop.take():
                discard_runtime_compaction_for_cancel()
                if not plan.get("_outputContinuation"):
                    runtime_events.remember_model_messages(
                        model_messages, plan, turn_id=turn_id, iteration=iterations,
                        from_planner=True,
                    )
                last_plan = runtime_stop.cancelled_runtime_plan()
                break
            if native_binding:
                for issue in native_turn.output_truncation.notices:
                    call_id = str(issue.get("id") or "")
                    trace = None
                    if call_id not in finished_native_calls:
                        trace = tool_call_trace(issue["name"], call_id=call_id, ordinal=task_loop.model_turns_used or None)
                        trace.update(endedAt=trace["startedAt"], dispatchStarted=False)
                    append_timeline_event("tool_result", label=issue["name"], tool=issue["name"], status=issue.get("status", "not_executed"),
                        call_trace=trace,
                        summary=f"工具：{summarize_text(issue['name'], 80)}；参数：{summarize_text(issue['arguments'], 400)}；原因：{summarize_text(issue['reason'], 180)}建议：{summarize_text(issue['suggestion'], 180)}")
                native_turn.output_truncation.notices.clear()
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
            # pagination/completion gate below accepts it.
            runtime_events.remember_model_messages(
                model_messages, plan, turn_id=turn_id, iteration=iterations,
                from_planner=True, include_finals=False,
            )

            # A quoted user instruction changes the checkpoint default for
            # this live session, including when the planner returns a reply
            # without proposing a write.
            setting_choice = plan.get("checkpointChoice")
            if not isinstance(setting_choice, Mapping):
                setting_choice = ensure_dict(plan.get("writeParams")).get("checkpointChoice")
            if isinstance(setting_choice, Mapping):
                owner_source = params.get("_humanUserMessageSource")
                if isinstance(owner_source, Mapping):
                    validated_choice = bind_user_checkpoint_choice(
                        owner_source,
                        setting_choice,
                        session_id=task_loop.session_id,
                        turn_id=task_loop.turn_id,
                        client_turn_id=task_loop.client_turn_id,
                        project_root=project_root,
                    )
                    if (
                        validated_choice is not None
                        and str(owner_source.get("message") or "") == str(params.get("message") or "")
                    ):
                        self._runtime_session_state.set_checkpoint_choice(
                            task_loop.session_id, validated_choice,
                        )
                        self.audit.append({
                            "event": "checkpoint_session_choice_changed",
                            "sessionId": task_loop.session_id,
                            "mode": validated_choice["mode"],
                            "sourceQuote": validated_choice["quote"],
                            "source": "user_message",
                        })
                        if validated_choice["mode"] == "require":
                            checkpoint_policy.authority = None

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
                last_plan = {
                    "businessStatus": {"code": "plan_mode_blocked", "message": (
                        "This child can only research within its inherited scope."
                        if child_read_only else
                        "Plan allows inspection and bounded read-only delegation. Switch to Execute to make changes."
                    )},
                    "planner": "runtime",
                    "shellNeeded": False,
                    "nextStep": "plan_mode_blocked",
                    "continueLoop": False,
                }
                break

            # A user steer is accepted only for this exact active turn. Drain
            # after the current model boundary and before any newly planned
            # action executes, then re-plan from the synthetic user messages.
            # A sibling's saved answer joins the next sampling boundary. Finish independent
            # tool work already proposed by this turn; a terminal reply can consume it now.
            steer_inputs = drain_inputs(take_siblings=not any(plan.get(key) for key in ("skillNeeded", "writeNeeded", "shellNeeded")))
            if steer_inputs:
                record_consumed_steers(steer_inputs)
                for item in steer_inputs:
                    history.extend(steering.legacy_runtime_steer_history(item))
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

            command = str(plan.get("shellCommand") or "").strip()
            if not command and step_index == 0 and plan.get("shellNeeded") is True:
                command = param_command
            # A failed plan is not a final answer. Pagination must not
            # replace the failure or trigger another model request.
            final_candidate = (
                not plan.get("plannerFailed")
                and not command
                and not (plan.get("writeNeeded") and plan.get("writeTool"))
                and not (plan.get("skillNeeded") and plan.get("skillTool"))
                and str(plan.get("planner") or "").strip().casefold() == "llm"
            )
            terminal_assessment = assess_task_terminal(plan) if final_candidate else {}
            conflicting_writes = conflicting_write_receipts(plan, terminal_assessment)
            delegated_wait = is_sub_agent_wait(terminal_assessment)
            unfinished_todos = todo_gate_hooks.unfinished_task_todos(
                terminal_assessment, planner_observe.get("activeTodo"),
                resumed=resuming_task or latest_feedback.get("questionId"),
                substantive_progress=substantive_progress or bool(previous_unfinished),
                claim=ensure_dict(plan.get("completionClaim") or plan.get("completion_claim")),
            ) if final_candidate and native_binding and not is_child and not plan_mode else ()
            incomplete_reply_reason = native_incomplete_reply_reason(
                plan, terminal_assessment,
                native_binding=native_binding, child_read_only=child_read_only, task_loop=task_loop,
                active_todo=planner_observe.get("activeTodo"),
                standalone_answer=standalone_answer(), has_steps=bool(steps),
                missing_goal_receipt=any(check["goalId"] == acceptance_goal_id for check in
                                         planner_observe.get("outstandingGoalChecks", {}).get("items", ())),
                visual_feedback=visual_feedback, conflicting_writes=conflicting_writes, unfinished_todos=unfinished_todos,
            )
            incomplete_reply_reason = todo_gate_hooks.final_reply_advice(
                incomplete_reply_reason, conflicting_writes, plan, terminal_assessment, planner_observe.get("activeTodo"),
                enabled=full_permission, substantive_progress=substantive_progress, native_turn=native_turn if native_binding else None,
                steps=steps, questions=self.questions, session_id=session_id, project_root=project_root)
            completion_gate = ensure_dict(terminal_assessment.get("completionGate"))
            poll_target = completion_gate.get("pollTarget") if completion_gate.get("reason") == "tool_poll_required" else None
            # A model-marked successful reply is already an authored result;
            # retain it before the host-owned poll route can replace the
            # terminal plan. Explicitly incomplete candidates stay held.
            if (
                final_candidate and not delegated_wait and not incomplete_reply_reason
                and ensure_dict(plan.get("completionClaim") or plan.get("completion_claim")).get("satisfied") is True
            ):
                runtime_events.remember_model_messages(
                    model_messages, plan, turn_id=turn_id, iteration=iterations,
                    from_planner=True,
                )
            if poll_route := owned_poll_route(poll_target):
                poll_tool, poll_arguments, shell_poll = poll_route
                route_key = canonical_action_id("skill", poll_tool, poll_arguments)
                if route_key in timed_out_owned_polls:
                    # The model has already received the last observation. A
                    # final reply does not restart a host-owned wait window.
                    last_plan = settlement.observation_unconfirmed(plan, "tool_poll_timeout", poll_target)
                    break
                owner = desktop_shell.runtime_shell_owner(turn_id, client_turn_id, session_id)
                running_tool(poll_tool)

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
                    if shell_poll:
                        process = ensure_dict(ensure_dict(payload.get("result")).get("session"))
                        if process.get("sessionId") != poll_arguments["sessionId"]:
                            return ""
                        if process.get("status") == "running":
                            return "input" if process.get("waitingForInput") else "pending"
                        return "terminal" if process.get("status") in {
                            "finished", "timed_out", "killed", "termination_failed",
                        } else ""
                    return job_poll_state(payload, poll_arguments.get("jobId", poll_arguments.get("job_id")))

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
                            outcome = ensure_dict(observed.get("outcome"))
                            if expired:
                                outcome = settlement.timed_out_tool_observation(outcome)
                            row = {"kind": "skill", "tool": poll_tool, "status": "pending",
                                   "result": observed.get("result"), "outcome": outcome}
                            steps.append({**row, "index": len(steps)})
                            if expired:
                                timed_out_owned_polls.add(route_key)
                                loop_state.append(row)
                                if native_binding:
                                    native_turn.append_hidden(
                                        "Runtime status observation (data): "
                                        + context_assembly.complete_model_information(self.runtime_planner.projection, row, native_contract=True)
                                    )
                                continue
                        last_plan = settlement.observation_unconfirmed(
                            plan, "tool_poll_timeout" if expired else "tool_observation_unavailable", poll_target,
                        )
                        break
                    action = task_loop.record_action(
                        kind="skill", tool=poll_tool, arguments=poll_arguments, raw_result=observed,
                        outcome=ensure_dict(observed.get("outcome")),
                    )
                    result = observed.get("result")
                    row = {"tool": poll_tool, "kind": "skill", "status": observed.get("status"),
                           "result": result, "outcome": action["outcome"], "actionId": action["actionId"]}
                    steps.append({**row, "index": len(steps)})
                    loop_state.append(row)
                    append_timeline_event(
                        "tool_result", label=poll_tool, tool=poll_tool, action_id=action["actionId"],
                        status=action["outcome"]["status"], summary=action["outcome"].get("summary") or "",
                        capture_result=result, timing=clock.tool_timing(),
                    )
                    tool_calls_used += 1
                    remaining_gate = ensure_dict(assess_task_terminal(plan).get("completionGate"))
                    if remaining_gate.get("reason") == "tool_poll_required" and remaining_gate.get("pollTarget") == poll_target:
                        last_plan = settlement.observation_unconfirmed(plan, "tool_observation_unavailable", poll_target)
                        break
                    if native_binding:
                        native_turn.append_hidden(
                            "Runtime status observation (data): "
                            + context_assembly.complete_model_information(self.runtime_planner.projection, row, native_contract=True)
                        )
                    continue
            if isinstance(poll_target, str) and poll_target:
                if not loop_state or loop_state[-1].get("pendingJobToRead") != poll_target:
                    notice = f"作业 {poll_target} 仍在运行。请用已注册的只读状态工具查询原作业。"
                    loop_state.append({"kind": "verification", "pendingJobToRead": poll_target,
                                       "outcome": {"status": "pending", "summary": notice}})
                    if native_binding:
                        native_turn.append_hidden(notice)
                    continue
                last_plan = assess_task_terminal(plan)
                break
            pagination_info = task_loop.unfinished_pagination_info(settled=(
                terminal_assessment.get("nextStep") == "done" and not completion_gate
                and not incomplete_reply_reason and not delegated_wait and not plan.get("todoCompletionAdvisory")
                and ensure_dict(plan.get("completionClaim") or plan.get("completion_claim")).get("satisfied") is not False
            )) if final_candidate else None
            pagination_key = str((pagination_info or {}).get("actionId") or "")
            pagination_terminal_exception = (
                completion_gate.get("status") in {"failed", "unknown", "needs_user_action"}
                or completion_gate.get("reason") in {
                    "tool_observation_unavailable", "tool_poll_timeout", "user_adjustment_handoff",
                    "user_adjustment_stop_unconfirmed",
                }
            )
            needs_pagination_reminder = bool(
                final_candidate
                and not plan.get("outputTruncation")
                and pagination_info is not None
                and pagination_key
                and pagination_key not in reminded_pagination_ids
                and not pagination_terminal_exception
            )
            failed_final = (
                (ensure_dict(plan.get("completionClaim")).get("satisfied") is False
                 and completion_gate.get("status") == "failed")
                or (terminal_assessment.get("nextStep") == "done"
                    and ensure_dict(terminal_assessment.get("task")).get("status") == "failed")
            )
            if not delegated_wait and not needs_pagination_reminder and not incomplete_reply_reason:
                runtime_events.remember_model_messages(
                    model_messages, plan, turn_id=turn_id, iteration=iterations,
                    from_planner=True,
                )
                publish_model_messages(
                    model_messages.values(),
                    final_status="output_length_limit" if plan.get("outputTruncation") else "failed" if failed_final else "done",
                )
            else:
                publish_model_messages(
                    (item for item in model_messages.values() if item.get("phase") == "commentary"),
                    final_status="progress",
                )

            planned_tool_name = str(plan.get("writeTool") or plan.get("skillTool") or "").strip()
            planned_tool = self.tool_for_name(planned_tool_name)
            planning_selected_write = bool(
                plan.get("enterExecution")
                or self.has_write_handler(planned_tool_name)
                or (planned_tool is not None and planned_tool.write)
            )
            if runtime_exposure_layer == EXPOSURE_LAYER_PLANNING and planning_selected_write:
                enter_runtime_execution()
                continue

            # Caller-supplied shell text is only an argument source after the
            # Provider has independently selected the Shell action.  It must
            # never bypass a failed/missing Provider plan and create an
            # approval on its own.
            shell_step_params = dict(ensure_dict(plan.get("shellParams")))
            shell_step_params.pop("command", None)  # Dispatch always uses the selected Shell command.
            unity_shell_access = "unity_project_access" in ensure_list(plan.get("toolCapabilities"))
            general_shell_root = general_write_roots[0] if general_write_roots else ""
            bound_shell_project = (
                project_root if project_context_active and is_unity_project_root(Path(project_root)) else ""
            )
            shell_workspace_root = (
                bound_shell_project
                or params.get("workspace_root")
                or params.get("workspaceRoot")
                or (str(self.shell.default_workspace_root) if project_context_active else general_shell_root)
            )
            shell_cwd = shell_step_params.get("cwd") or params.get("cwd") or shell_workspace_root
            shell_protection_scope = ""
            if command:
                clock.mark("prepare.action")
                shell_protection_scope = str(
                    self.shell.classify(
                        {
                            **shell_step_params,
                            "command": command,
                            "cwd": shell_cwd,
                            "workspace_root": shell_workspace_root,
                            "projectRoot": project_root if project_context_active else "",
                        },
                        unity_project_access=unity_shell_access,
                        bound_project_root=bound_shell_project or None,
                    ).get("protectionScope")
                    or ""
                )
                clock.mark("prepare.shellClassify")
            if (
                command
                and shell_protection_scope != "unity_project"
            ):
                # Host commands use the same Shell lane in every chat. Freeze
                # the effective defaults before deriving action identity,
                # completion requirements, execution, and the async task seed.
                shell_step_params.setdefault("yieldMs", 10_000)
                shell_step_params.setdefault("timeout", 30 * 60)

            if command:
                action_kind = "shell"
            elif plan.get("writeNeeded") and plan.get("writeTool"):
                action_kind = "write"
            elif plan.get("skillNeeded") and plan.get("skillTool"):
                action_kind = "skill"
            elif needs_pagination_reminder and pagination_info is not None and incomplete_reply_reason != "unfinished_task_todos":
                page_state = {"hasMore": True, **{key: pagination_info[key]
                              for key in ("cursor", "remainingPages", "nextRequest")
                              if pagination_info.get(key) is not None}}
                reminder_summary = "More results are available. Use nextRequest if the remaining results are relevant."
                loop_state.append(
                    {
                        "tool": "runtime_pagination_reminder",
                        "kind": "verification",
                        "status": "reminded",
                        "outcome": {
                            "status": "ok",
                            "summary": reminder_summary,
                            **page_state,
                            "verification": {"state": "not_required", "checks": []},
                        },
                    }
                )
                if native_binding and not plan.get("nativeCallIds"):
                    native_turn.append_hidden("Runtime pagination notice (data): " + json.dumps(page_state, ensure_ascii=False))
                reminded_pagination_ids.add(pagination_key)
                continue
            elif incomplete_reply_reason:
                if waiting_for_deferred_review(latest_feedback.get("questionId"), visual_feedback,
                                               planner_observe.get("activeTodo", []), task_loop, terminal_assessment):
                    last_plan = {**plan, **deferred_review_plan(latest_feedback["questionId"])}
                    break
                guidance = completion_feedback.correction(
                    incomplete_reply_reason, assessment=terminal_assessment, observe=planner_observe,
                    goal_id=acceptance_goal_id, task_loop=task_loop, conflicting_writes=conflicting_writes,
                    visual_feedback=visual_feedback, unfinished_todos=unfinished_todos,
                )
                remaining = completion_feedback.remaining_checks(incomplete_reply_reason, guidance)
                if remaining and (not previous_unfinished or remaining < previous_unfinished):
                    if previous_unfinished:
                        native_incomplete_reply_continuations = 0
                    previous_unfinished = remaining
                native_incomplete_reply_continuations += 1
                exhausted_incomplete = native_incomplete_reply_continuations > native_incomplete_reply_limit
                if needs_pagination_reminder and pagination_info:
                    guidance["pagination"] = pagination_info
                    reminded_pagination_ids.add(pagination_key)
                # A budget boundary can settle this plan before another sample.
                # Keep the rejected tool call paired in native history only.
                plan.update(reply="", summary="", publicMessages=[], completionClaim={"satisfied": False})
                loop_state.append({
                    "kind": "runtime_completion_feedback",
                    "tool": "vrcforge_runtime_action",
                    "status": "incomplete" if exhausted_incomplete else "not_executed",
                    **({"nativeCallIds": list(plan.get("nativeCallIds") or [])} if plan.get("nativeCallIds") else {}),
                    "outcome": {
                        "status": "incomplete",
                        "summary": "The proposed final response did not resolve the recorded issues.",
                        "why": incomplete_reply_reason,
                        "next": guidance,
                    },
                })
                if exhausted_incomplete:
                    last_plan = {
                        **plan,
                        "completionGate": {
                            "status": "pending",
                            "reason": "native_incomplete_reply_limit",
                        },
                        "businessStatus": completion_feedback.incomplete_status(
                            incomplete_reply_reason, guidance, planner_observe, task_loop.task_id,
                        ),
                        "reason": "native_incomplete_reply_limit",
                        "nextStep": "paused",
                        "continueLoop": False,
                        "task": task_loop.snapshot("paused"),
                    }
                    break
                continue
            else:
                # 没有工具动作（终止答复 / 未连接 / 让用户选模型）→ 结束本轮。
                break

            policy_tool = (
                "vrcforge_execute_shell"
                if action_kind == "shell"
                else str(plan.get("writeTool") or plan.get("skillTool") or "").strip()
            )
            role_policy_denied = not self.runtime_planner.catalog_view.allows(policy_tool)
            skill_policy_reason = "sub_agent_tool_not_allowed" if role_policy_denied else task_loop.skill_policy_block_reason(policy_tool)
            policy_owner = "declared sub-agent role" if role_policy_denied else "loaded Skill"
            if skill_policy_reason:
                blocked_outcome = normalize_agent_tool_result(
                    {
                        "ok": False,
                        "status": "blocked",
                        "error": {
                            "type": "skill_policy",
                            "code": skill_policy_reason,
                            "likelyCauses": [
                                f"The {policy_owner} does not grant this tool to its instruction path."
                            ],
                            "nextActions": [
                                f"Choose one of the {policy_owner}'s allowed tools or stop and explain the mismatch."
                            ],
                            "retryable": True,
                        },
                    },
                    fallback_summary=f"The {policy_owner} does not allow that tool.",
                    write=action_kind in {"write", "shell"},
                )
                loop_state.append(
                    {
                        "tool": policy_tool,
                        "kind": action_kind,
                        "status": "blocked",
                        "outcome": blocked_outcome,
                    }
                )
                steps.append(
                    {
                        "index": len(steps),
                        "kind": "policy",
                        "tool": policy_tool,
                        "summary": blocked_outcome.get("summary") or "",
                        "status": "blocked",
                    }
                )
                policy_arguments = (
                    plan.get("writeParams") if action_kind == "write"
                    else plan.get("skillParams") if action_kind == "skill"
                    else {"command": command, "shellParams": shell_step_params}
                )
                if repeated_failure_guard.record_failure(
                    policy_tool, policy_arguments, "skill_policy:" + skill_policy_reason,
                ):
                    steps[-1]["loopSuppressed"] = True
                    last_plan = {
                        **plan,
                        "summary": "Repeated Skill policy rejection was suppressed.",
                        "businessStatus": {"code": "skill_action_rejected", "message":
                            "VRCForge stopped after the same action was rejected by the loaded Skill policy three times. Choose an allowed action or revise the workflow."},
                        "nextStep": "loop_suppressed",
                        "loopSuppression": repeated_failure_guard.snapshot(),
                    }
                    break
                continue

            if action_kind == "shell":
                planned_tool = "shell"
            else:
                planned_tool = str(plan.get("writeTool") or plan.get("skillTool") or "")
            planned_arguments: dict[str, Any] = (
                dict(ensure_dict(plan.get("writeParams")))
                if action_kind == "write"
                else dict(ensure_dict(plan.get("skillParams")))
                if action_kind == "skill"
                else {"command": command, **shell_step_params}
            )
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
                    execution_argument_validation = self.runtime_planner.validate_tool_arguments(
                        planned_tool,
                        execution_arguments,
                        exposure_layer=runtime_exposure_layer,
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
                    running_tool(planned_tool)
                if delay and not wait_for_retry(delay):
                    stop.take()
                    last_plan = {**plan, "nextStep": "cancelled", "continueLoop": False}
                    break
                poll_times[poll_key] = (started, time.monotonic())
            duplicate_effect = bool(last_effect_receipt and planned_action_id == last_effect_receipt[0])
            if not polling and duplicate_effect:
                # Preserve the effect boundary for an already-completed write or
                # Shell command. Its replay receives evidence, not a second write.
                summary = "The same operation already completed. Use its receipt or inspect the result."
                loop_state.append({"tool": "runtime_no_progress", "kind": "verification", "status": "suppressed",
                                   "result": {"summary": summary}, "actionId": planned_action_id})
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
            running_tool(planned_tool)
            # Stop may be accepted after planning or validation has finished.
            # This is the last common boundary before the handler starts.
            if stop.take():
                discard_runtime_compaction_for_cancel()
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
                    shell_step_params.get("cwd")
                    or params.get("cwd")
                    or params.get("workspace_root")
                    or params.get("workspaceRoot")
                )
                action_arguments = {
                    "command": command,
                    "cwd": shell_cwd,
                    "workspaceRoot": shell_workspace_root,
                    "options": shell_step_params,
                }
                checkpoint_user_policy = bind_runtime_checkpoint_policy(
                    step_tool, {"command": command, **shell_step_params}, plan.get("checkpointChoice"),
                )
                step_payload = dispatch.execute_shell(
                    self.shell, step_tool=step_tool, command=command, shell_cwd=shell_cwd,
                    shell_workspace_root=shell_workspace_root, shell_step_params=shell_step_params,
                    summary=plan.get("summary"), action_approval_seed=action_approval_seed,
                    unity_shell_access=unity_shell_access, bound_shell_project=bound_shell_project,
                    shell_poll_allowed=shell_poll_allowed,
                )
                shell_payload = step_payload
                if stop.returned_tool(step_payload, kind=action_kind, tool=step_tool):
                    last_plan = runtime_stop.cancelled_runtime_plan()
                    break
                tool_actions.record_shell_observation(loop_state, step_payload, command=command, shell_cwd=shell_cwd)
            elif action_kind == "write":
                step_tool = str(plan.get("writeTool") or "")
                checkpoint_user_policy = None
                checkpoint_resolved_execution_target = None
                action_arguments = dict(execution_arguments)
                argument_checkpoint_choice = None if step_tool.startswith("mcp__") else action_arguments.pop("checkpointChoice", None)
                if step_tool in {
                    "vrcforge_edit_file",
                    "vrcforge_write_file",
                    "vrcforge_delete_path",
                    "vrcforge_move_path",
                    "vrcforge_apply_patch",
                }:
                    action_arguments["_generalAllowedRoots"] = list(general_write_roots)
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
                    legacy_progress_graph = latest_handoff_graph(history)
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
                                       turn_recovery, history, native_binding) if step_tool == RESULT_READER_TOOL else nullcontext()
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
                answered_question = dispatch.reconcile_question_result(
                    step_tool, step_payload, planned_definition, questions=self.questions, requested_selection=requested_selection,
                )
                loop_step = {
                    "tool": step_tool,
                    "kind": "skill",
                    "status": step_payload.get("status"),
                    "result": step_payload.get("result"),
                    "outcome": step_payload.get("outcome"),
                }
                if answered_question or step_payload.get("pendingInteraction"):
                    loop_step["ownsInteraction"] = True
                if (
                    str(step_payload.get("status") or "").strip().casefold() == "loaded"
                    and not str(step_payload.get("entrypointTool") or "").strip()
                ):
                    loaded_skill = ensure_dict(step_payload.get("result"))
                    name = str(loaded_skill.get("name") or step_tool)
                    activation_instructions = str(loaded_skill.get("instructions") or "")
                    activation_receipt_id = f"skill-activation:{turn_id}:{len(steps)}"
                    source: dict[str, Any] = {"name": name, "version": loaded_skill.get("version")}
                    if native_binding:
                        source["receipt"] = {"tool": RESULT_READER_TOOL, "arguments": {"receiptId": activation_receipt_id}}
                    if loaded_skill.get("skillType") == "package" and (
                        loaded_skill.get("source") == "user" or loaded_skill.get("distribution") == "bundled"
                    ):
                        source["file"] = "SKILL.md"
                        source["read"] = {"tool": "vrcforge_read_installed_skill", "arguments": {"name": name}}
                    task_loop.activate_skill_policy(
                        name=name,
                        scope=loaded_skill.get("description") or step_payload.get("summary"),
                        allowed_tools=loaded_skill.get("allowedTools"),
                        disallowed_tools=loaded_skill.get("disallowedTools"),
                        source=source,
                    )
                    loop_step["skillContext"] = task_loop.planner_projection()["skillContext"]
                    loop_step["result"] = {key: value for key, value in loaded_skill.items()
                                           if key not in {"instructions", "supportFiles"}}
                    plan["continueLoop"] = True
                if step_tool == "vrcforge_agent_desktop_action":
                    desktop_vision = self._desktop.desktop_action_vision_analysis(message, step_payload.get("result"))
                    if desktop_vision is not None:
                        loop_step["desktopVision"] = desktop_vision
                        steps.append(
                            {
                                "index": len(steps),
                                "kind": "vision",
                                "tool": "desktop_vision_analysis",
                                "summary": summarize_text(str(desktop_vision.get("text") or desktop_vision.get("notice") or desktop_vision.get("error") or ""), 240),
                                "status": desktop_vision.get("status") or "",
                                "provider": desktop_vision.get("provider") or "",
                                "providerLabel": desktop_vision.get("providerLabel") or "",
                                "model": desktop_vision.get("model") or "",
                                "source": desktop_vision.get("source") or "",
                                "usage": ensure_dict(desktop_vision.get("usage")),
                                "imageCount": desktop_vision.get("imageCount") or 0,
                            }
                        )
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
                action_outcome = ensure_dict(step_payload.get("outcome"))
                # The receipt owns this attempt. Only the separately declared
                # completion requirement above is an acceptance condition.
                if step_payload.get("pendingInteraction") and str(
                    action_outcome.get("status") or ""
                ).strip() in {"needs_user_action", "awaiting_approval"}:
                    question_payload = ensure_dict(step_payload.get("result")).get("question")
                    question_text = str(ensure_dict(question_payload).get("question") or "").strip()
                    selection_text = str(ensure_dict(step_payload.get("result")).get("summary") or "").strip()
                    if question_text or selection_text:
                        action_outcome = {**action_outcome, "summary": question_text or selection_text}
                        step_payload["outcome"] = action_outcome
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
                        loop_state[-1]["correctionForActionId"] = task_action[
                            "correctedActionId"
                        ]
                    for prior_step in loop_state[:-1]:
                        if prior_step.get("actionId") in task_action.get("correctedActionIds", []):
                            prior_step["status"] = "superseded"
                            prior_step["supersededBy"] = task_action["actionId"]

            steps.append(
                {
                    # len(steps)：有视觉前置步时循环步顺延，无视觉步时与 step_index 一致。
                    "index": len(steps),
                    "kind": action_kind,
                    "tool": step_tool,
                    "summary": plan.get("summary") or "",
                    "status": step_payload.get("status") or "",
                    "actionId": task_action["actionId"],
                    **({"correctionForActionId": task_action["correctedActionId"]} if task_action.get("correctedActionId") else {}),
                }
            )
            if step_payload.get("recordedInteraction"):
                steps[-1]["recordedInteraction"] = True
            if native_turn.active_call_id:
                loop_state[-1].update(turnId=turn_id, toolCallId=native_turn.active_call_id)
            if activation_receipt_id:
                steps[-1]["skillActivationReceiptId"] = activation_receipt_id
            retained_result: dict[str, Any] = {}
            step_timeline_outcome = ensure_dict(step_payload.get("outcome"))
            if step_timeline_outcome:
                steps[-1]["outcome"] = step_timeline_outcome
            if step_payload.get("result") is not None:
                steps[-1]["result"] = step_payload.get("result")
                retain_handoff_job_receipt(steps[-1], loop_state[-1], action_arguments, session_id,
                                           self.write_handler, partial(owned_poll_route, status_only=True))
                retained_result = result_continuation(
                    session_id, turn_id, project_root, steps[-1], planner_observations.sanitize_planner_observation_text,
                )
                if retained_result:
                    steps[-1]["resultRead"] = retained_result
                    if loop_state:
                        loop_state[-1]["resultRead"] = retained_result
            if (step_timeline_outcome.get("status") == "ok"
                    and (step_tool == "vrcforge_create_goal" or step_tool == "vrcforge_update_goal"
                         and step_params.get("status") == "register_acceptance")):
                bound_goal = ensure_dict(ensure_dict(step_payload.get("result")).get("goal"))
                if bound_goal.get("acceptanceChecks") and bound_goal.get("status") == "active":
                    acceptance_goal_id = str(bound_goal["goalId"])
            if step_payload.get("error"):
                steps[-1]["error"] = str(step_payload.get("error"))

            visual_id = visual_receipt_id(step_payload.get("result"), turn_id, native_turn.active_call_id or str(steps[-1]["index"]))
            receipt = accepted_receipt(
                step_tool, action_kind, visual_id or (task_action["actionId"] if native_binding else f"{turn_id}:{steps[-1]['index']}"),
                action_arguments,
                step_payload.get("result"), step_timeline_outcome, status=str(step_payload.get("status") or ""),
            )
            todo_gate_hooks.after_tool_result(self.progress, native_turn, session_id, project_root, steps[-1], receipt, action_arguments,
                utc_now_iso(), None if queued_native_action else planner_observe.get("activeTodo", ()),
                requested_arguments=planned_arguments)
            if receipt:
                if visual_id:
                    steps[-1]["receiptId"] = visual_id
                if native_turn.receipt_call_id and step_tool in PROJECT_MEMORY_TOOLS:
                    steps[-1]["receiptId"] = native_turn.receipt_call_id
                if acceptance_goal_id:
                    goal_receipt_id = native_turn.receipt_call_id or str(
                        step_timeline_outcome.get("executionId") or f"{turn_id}:{steps[-1]['index']}"
                    )
                    if step_tool in PROJECT_MEMORY_TOOLS:
                        steps[-1]["receiptId"] = goal_receipt_id
                    self.goal.record_acceptance(acceptance_goal_id, acceptance_scope, {**receipt, "id": goal_receipt_id})
                todo_receipt = todo_gate_hooks.project_completion_receipt(receipt, plan, partial(completion_catalog, runtime_exposure_layer))
                todo_receipts.append(todo_receipt)
                if todo_tools.intersection(todo_receipt["completionTools"]):
                    self.progress.advance(session_id, project_root, [todo_receipt])
                if progress_delta and not native_turn.cancelled():
                    delta_result = self.settle_progress_delta(session_id, project_root, progress_delta, receipt)
                    steps[-1]["progressDelta"] = loop_state[-1]["progressDelta"] = delta_result
            if (step_tool in {"vrcforge_progress_replace", "vrcforge_progress_create",
                              "vrcforge_progress_update", "vrcforge_progress_delete"}
                    and step_timeline_outcome.get("status") == "ok"):
                if visual_feedback and "acceptanceQuote" in step_params:
                    visual_feedback = self._runtime_visual_feedback(session_id, project_root)
                self.progress.advance(session_id, project_root, todo_receipts, publish=True)
                todo_tools = self.progress.completion_tools(session_id, project_root)

            # Retain the owner's complete model projection in the existing turn,
            # independently of raw-result eligibility. Both planner paths receive
            # the same scoped pages; no new store or filesystem access is granted.
            if step_tool not in {
                RESULT_READER_TOOL, "vrcforge_capture_screenshot",
                "vrcforge_capture_multi_screenshot", "vrcforge_capture_multi_view",
            } and loop_state:
                model_information = retain_model_information(
                    session_id, turn_id, project_root, steps[-1],
                    {"text": activation_instructions if activation_receipt_id else
                        context_assembly.complete_model_information(self.runtime_planner.projection, loop_state[-1], native_contract=bool(native_binding)),
                     "sourceCompleteness": planner_observations.model_source_completeness(loop_state[-1])},
                    planner_observations.sanitize_planner_observation_text,
                    brief_read=bool(retained_result) and ordinary_native_read and planned_definition.effective_effect is ToolEffect.READ
                    and step_timeline_outcome.get("status") == "ok"
                    and self.runtime_planner.catalog_view.allows(RESULT_READER_TOOL) and not task_loop.skill_policy_block_reason(RESULT_READER_TOOL),
                )
                steps[-1].update(model_information)
                loop_state[-1].update(model_information)

            tool_definition = self.tool_for_name(step_tool)
            if (retained_result and is_scan_tool(step_tool) and tool_definition is not None
                    and not tool_definition.write and step_payload.get("status") == "executed"):
                snapshot_step = steps[-1]
                private_result_read: dict[str, Any] = {}
                if step_tool == "vrcforge_scan_materials" and private_material_scan_result is not None:
                    snapshot_step = {**steps[-1], "result": private_material_scan_result}
                    private_result_read = result_continuation(
                        session_id, turn_id, project_root, snapshot_step,
                        planner_observations.sanitize_planner_observation_text,
                    )
                    if private_result_read:
                        snapshot_step["resultRead"] = private_result_read
                try:
                    scan_snapshot = self.tool_results.scan_store.capture(
                        session_id, turn_id, project_root, snapshot_step, execution_arguments,
                        expected_generation=scan_generation,
                    )
                except (OSError, ValueError) as exc:
                    # A failed local capture must not discard a successful read.
                    # It grants no durable freshness or cross-turn authority.
                    scan_snapshot = {"persisted": False, "scope": "current_turn", "freshness": "unverified",
                                     "storageError": type(exc).__name__, "scanScope": {"tool": step_tool, "dependencyCoverage": "unverified"}}
                steps[-1]["scanSnapshot"] = scan_snapshot
                loop_state[-1]["scanSnapshot"] = scan_snapshot
                if step_tool == "vrcforge_scan_materials" and private_result_read:
                    public_result = ensure_dict(steps[-1].get("result"))
                    paging = ensure_dict(public_result.get("paging"))
                    read_hints = ensure_dict(public_result.get("readHints"))
                    if scan_snapshot.get("persisted") is True:
                        offset = paging.get("offset")
                        returned = paging.get("returned")
                        total = paging.get("total")
                        next_offset = offset + returned if type(offset) is int and type(returned) is int else None
                        paging.pop("nextOffset", None)
                        if (type(next_offset) is int and type(total) is int and 0 <= next_offset < total
                                and isinstance(private_result_read.get("resultRef"), str)):
                            reader_request = {
                                "tool": RESULT_READER_TOOL,
                                "arguments": {
                                    "resultRef": private_result_read["resultRef"],
                                    "jsonPointer": "/index",
                                    "offset": next_offset,
                                    "limit": 20,
                                },
                            }
                            # Keep the exact control envelope at top level for
                            # the bounded scan projection, and adjacent to the
                            # source paging facts for direct tool consumers.
                            paging["nextRequest"] = reader_request
                            public_result["nextRequest"] = reader_request
                            # This owner-generated continuation is retained
                            # verbatim for the model; generic path redaction
                            # must not rewrite its validated JSON pointer.
                            private_result_read = {**private_result_read, "nextRequest": reader_request}
                        else:
                            paging.pop("nextRequest", None)
                            public_result.pop("nextRequest", None)
                        steps[-1]["resultRead"] = private_result_read
                        loop_state[-1]["resultRead"] = private_result_read
                        read_hints["discovery"] = (
                            "The full index is retained with this result. Follow the exact nextRequest in "
                            "resultContinuation; do not call the source scan for later offsets. "
                            "A stale page identifies when its contents were captured."
                        )
                    else:
                        paging.pop("nextOffset", None)
                        paging.pop("nextRequest", None)
                        public_result.pop("nextRequest", None)
                        read_hints["discovery"] = (
                            "The complete index is unavailable, unverified, or expired for this result. Only the returned "
                            "page is readable; start a fresh scan to obtain more rows."
                        )
                    public_result["paging"] = paging
                    public_result["readHints"] = read_hints
                    steps[-1]["result"] = public_result
                    loop_state[-1]["result"] = public_result

            result_outcome = ensure_dict(step_payload.get("outcome"))
            result_summary = str(
                result_outcome.get("summary")
                or step_payload.get("error")
                or steps[-1].get("summary")
                or ""
            )
            if (action_kind == "shell" or step_tool == "vrcforge_shell_process") and result_outcome.get("toolRoutingStarted") is False:
                dispatched_trace = {**call_trace, "endedAt": utc_now_iso(), "dispatchStarted": False}
            result_status = str(
                result_outcome.get("status")
                or step_payload.get("status")
                or task_action.get("status")
                or "completed"
            )
            if native_turn.active_call_id:
                finished_native_calls.add(native_turn.active_call_id)
            result_trace = dispatched_trace or {**call_trace, "endedAt": utc_now_iso(),
                "dispatchStarted": ensure_dict(step_payload.get("result")).get("toolRoutingStarted", result_status not in {"approval_pending", "pending_approval", "awaiting_approval"})}
            if task_action.get("correctedActionId"):
                result_trace = {**result_trace, "correctionForActionId": task_action["correctedActionId"]}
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
                last_plan = {
                    **plan,
                    "businessStatus": {"code": "checkpoint_skip_correction_scope_unverified",
                                       "message": checkpoint_policy.correction_block_reason},
                    "continueLoop": False,
                    "nextStep": "needs_user_action",
                    "completionClaim": {"satisfied": False},
                    "completionGate": {
                        "status": "needs_user_action",
                        "reason": "checkpoint_skip_correction_scope_unverified",
                    },
                }
                break

            handoff_terminal = settlement.accept_user_adjustment_receipt(
                self._runtime_session_state, self.cancellation._cancel_runtime_owned_work,
                step_payload, ensure_dict(execution_arguments), session_id=session_id,
                project_root=project_root, turn_id=turn_id, client_turn_id=client_turn_id,
            )
            if handoff_terminal is not None:
                last_plan = handoff_terminal
                break

            if (
                str(plan.get("planner") or "").strip().casefold() != "llm"
                and plan.get("continueLoop") is not True
                and task_action.get("actionId") in (completed_ids := task_loop.completed_action_ids())
            ):
                plan["completionSatisfied"] = True
                plan["completionActionIds"] = completed_ids

            step_approval = str(
                step_payload.get("approval_id") or step_payload.get("approvalId") or ""
            ).strip()
            with self._lock:
                approval_record = self.approval_record(step_approval) if step_approval else None
                approval_context = ensure_dict((approval_record or {}).get("taskContext"))
                step_waits_for_approval = bool(
                    task_action.get("runtimeStatus") != "polling" and approval_record
                    and approval_record.get("status") == "pending"
                    and approval_context.get("sessionId", session_id) == session_id
                    and str(step_payload.get("status") or "").casefold()
                    in {"approval_pending", "pending", "pending_approval", "awaiting_approval"}
                )
            if step_waits_for_approval:
                approval_id = step_approval
                # Preserve the live approval boundary as the current terminal.
                # Older failures remain in the task ledger and must not replace
                # a real pending approval merely because they were recorded first.
                pending_outcome = ensure_dict(step_payload.get("outcome"))
                pending_approval_outcome = pending_outcome
            step_failure_class = settlement.runtime_step_failure_class(step_payload)
            step_outcome = ensure_dict(step_payload.get("outcome"))
            step_outcome_status = str(step_outcome.get("status") or "").strip()
            task_action_id = str(task_action.get("actionId") or "").strip()
            error_code = str(ensure_dict(step_outcome.get("error")).get("code") or "")
            # These receipts describe an action rejected before dispatch. A
            # different proposal must still pass the existing authority checks.
            replan_after_rejection = (
                replan_after_restore
                or error_code == "visual_evidence_inconclusive"
                or (step_tool in _EXTERNAL_GENERAL_READ_TOOLS and error_code == "authorization_scope_denied")
                or (action_kind == "shell" and shell_not_executed(step_outcome))
            )
            if (
                step_tool == "vrcforge_vision_audit_multi"
                and step_outcome_status == "ok"
                and ensure_dict(step_outcome.get("verification")).get("state") == "passed"
            ):
                # Only an authoritative completed audit closes the correction
                # cycle. Other successes, new messages and receipt IDs do not.
                visual_correction_progress.reset()
            visual_validation_failed = (
                step_tool == "vrcforge_vision_audit_multi"
                and step_outcome_status == "failed"
                and ensure_dict(step_outcome.get("error")).get("code") == "verification_failed"
            )
            if visual_validation_failed:
                unresolved_completion_outcomes[task_action_id or planned_action_id] = step_outcome
                progress = visual_correction_progress.record(step_payload.get("result"))
                if progress == "invalid":
                    last_plan = completion_gate_plan(plan, step_outcome) or plan
                    break
                if progress == "stop":
                    last_plan = tool_loop_stop_plan(plan, step_tool)
                    break
                if progress == "remind":
                    loop_reminder_pending = "tool_loop_repeated"
                # Keep the failed receipt and completion obligation. Re-feed it
                # through the normal loop, including repeated-failure protection.
                plan["continueLoop"] = True
            elif step_outcome_status in {"needs_user_action", "awaiting_approval"}:
                unresolved_completion_outcomes[task_action_id or planned_action_id] = step_outcome
                requires_direct_user_input = bool(
                    step_waits_for_approval
                    or step_payload.get("pendingInteraction")
                )
                safe_failure_recovery = (
                    not requires_direct_user_input
                    and recoverable_failure_refeeds == 0
                    and reportable_pre_mutation_write_failure(step_payload, step_outcome)
                )
                corrective_failure = settlement.explicit_corrective_tool_failure(
                    step_payload, step_outcome, action_kind=action_kind,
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
                        recoverable_failure_refeeds += 1
                    # Re-feed only a structured pre-mutation correction or a
                    # retry-safe no-write result. This exposes the next action;
                    # it does not retry the rejected write.
                    plan["continueLoop"] = True
                else:
                    if requires_direct_user_input:
                        # A pending user answer is the continuation boundary.
                        # Do not make another model request until that input
                        # arrives, even when the generic tool plan requested a
                        # replan after execution.
                        plan["continueLoop"] = False
                    gated_plan = completion_gate_plan(plan, step_outcome)
                    if gated_plan is not None:
                        last_plan = gated_plan
                        break
            elif is_mcp_error_status(step_outcome_status):
                unresolved_completion_outcomes[task_action_id or planned_action_id] = step_outcome
                # Explicitly correctable failures return to the model. The
                # shared repeated-failure guard below bounds identical loops;
                # unknown or partial writes stay terminal.
                corrective_failure = (
                    settlement.explicit_corrective_tool_failure(step_payload, step_outcome, action_kind=action_kind)
                )
                safe_failure_recovery = (
                    recoverable_failure_refeeds == 0
                    and reportable_pre_mutation_write_failure(step_payload, step_outcome)
                )
                if (
                    str(plan.get("planner") or "").strip().casefold() != "llm"
                    or corrective_failure
                    or safe_failure_recovery
                    or replan_after_rejection
                ):
                    if safe_failure_recovery:
                        recoverable_failure_refeeds += 1
                    # Deterministic routing owns fast first selection, not the
                    # failure verdict. Re-feed the structured result to the
                    # model so it can correct arguments or choose a diagnostic
                    # action instead of terminating at the first tool error.
                    plan["continueLoop"] = True
            if step_failure_class and not polling and action_kind in {"write", "shell"}:
                if action_kind == "shell":
                    failure_arguments: Any = {
                        "command": command,
                        "cwd": shell_step_params.get("cwd") or params.get("cwd"),
                        "workspaceRoot": params.get("workspace_root") or params.get("workspaceRoot"),
                        "shellParams": shell_step_params,
                    }
                else:
                    failure_arguments = action_arguments
                if repeated_failure_guard.record_failure(
                    step_tool,
                    failure_arguments,
                    step_failure_class,
                ):
                    suppression = repeated_failure_guard.snapshot()
                    steps[-1]["loopSuppressed"] = True
                    steps[-1]["failureClass"] = step_failure_class
                    last_plan = {
                        **plan,
                        "businessStatus": {"code": "tool_loop_repeated", "message": (
                            "VRCForge stopped after the same tool call failed three times. "
                            "Review the reported error or change the inputs before retrying."
                        )},
                        "nextStep": "loop_suppressed",
                        "loopSuppression": suppression,
                    }
                    break
            elif not step_failure_class:
                repeated_failure_guard.record_success()

            # The tool receipt and its completion obligations are recorded.
            if stop.take():
                discard_runtime_compaction_for_cancel()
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
        discard_runtime_compaction_for_cancel()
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
        publish_model_messages=publish_model_messages,
        visual_review=lambda: visual_review.delivery_evidence(
            steps, session_id, project_root, client_turn_id, chat_id, self._runtime_run_ledger, self.child_turn_sessions,
        ) if project_context_active and project_root and not is_child else {},
    )
    memory_attribution = {"memoryUsage": memory_usage} if attributed_reply and top_plan["reply"].strip() == attributed_reply else {}
    result = settlement.SettledTurn(
        agent_name=agent_name, session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
        project_root=project_root, goal_delivery_id=goal_delivery_id, identity=identity, now=now,
        message=message, observe=observe, top_plan=top_plan, memory_attribution=memory_attribution,
        actual_response_model=actual_response_model, attachments=attachments, vision_payload=vision_payload,
        steps=steps, timeline=timeline, context_usage=context_usage,
        runtime_compaction=runtime_compaction, shell_payload=shell_payload, skill_payload=skill_payload,
        write_payload=write_payload, approval_id=approval_id, runtime_exposure_layer=runtime_exposure_layer,
        mode=mode, continuation_source=continuation_source,
        resumed_approval_id=resumed_approval_id if continuation_context else "",
    )
    return result.record(
        assignment_objective=assignment_objective if project_context_active and not is_child and
            todo_gate_hooks.assignment_work(task_loop.task_id, self.progress.scoped_todos(session_id, project_root)) else "",
        state=self._runtime_session_state, runs=self._runtime_run_ledger, audit=self.audit,
        memory_access=self.memory_access, params=params, task_loop=task_loop,
        delegated_wait=delegated_wait, user_action_wait=user_action_wait, native_binding=native_binding,
        native_turn=native_turn, consumed_steer_input_ids=consumed_steer_input_ids,
        child_read_only=child_read_only, usage_reconciliation=usage_reconciliation,
        cancellation_reason=stop.reason,
    )
