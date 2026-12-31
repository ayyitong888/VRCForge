"""Admit, claim and settle runtime continuations against the shared turn and session state."""
from __future__ import annotations
import json
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping
from backend.context import observations as planner_observations
from backend.agent import todo_gate_hooks
from backend.common.values import ensure_dict, ensure_list, parse_iso_datetime, summarize_text
from backend.tools.contracts import AgentGatewayError
from agent_subagent_runtime import child_report_sources
from agent_shell_service import summarize_shell_result as summarize_owned_shell_result
from backend.tasks.goals import AgentGoalService
from backend.tasks.questions import answer_dispatch_ready
from agent_question_service import AgentQuestionService
from backend.tasks.progress import AgentProgressDomain
from desktop_computer_use_service import DesktopComputerUseService
from desktop_worker import DesktopActionBrokerError
from agent_runtime_session_state import AgentRuntimeSessionState
from agent_runtime_turn_identity import continuation_client_turn_id, continuation_identity, dispatch_turn_id
from agent_native_history_store import project_native_binding
from agent_runtime_native_turn import NativeRuntimeTurn
from agent_progress_evidence import accepted_receipt, visual_receipt_id
from channel_project_selection import TOOL_NAME as PROJECT_SELECTION_TOOL
from backend.sessions.queue import AgentRuntimeFollowupQueue
from backend.sessions import admission as session_admission, runs as session_runs
from backend.sessions.runs import AgentRuntimeRunLedger
from agent_runtime_event_projection import project_runtime_turn_event
from agent_task_loop import repair_legacy_subagent_batch_identities, prepare_approval_task_continuation, prepare_shell_task_continuation, prepare_sub_agent_task_continuation
from backend.agent.cancellation import cancelled_runtime_plan
from backend.agent.turns import TurnEngine
from backend.agent.question_continuations import build_question_continuation_dispatch, question_dispatch_result
from backend.agent.turn_scope import _RUNTIME_TASK_LINK_AUTHORITY
from backend.agent.events import QuestionUpdates
from backend.approval.audit import AuditService
from backend.approval.transaction_steps import batch_write_step_ids


if TYPE_CHECKING:
    from backend.approval.transactions import AgentApprovalTransactionService


@dataclass
class RuntimeContinuations:
    turns: TurnEngine
    _lock: threading.RLock
    _runtime_continuation_condition: threading.Condition
    _runtime_session_state: AgentRuntimeSessionState
    _runtime_run_ledger: AgentRuntimeRunLedger
    _runtime_followup_queue: AgentRuntimeFollowupQueue
    _desktop: DesktopComputerUseService
    questions: AgentQuestionService
    question_updates: QuestionUpdates
    progress: AgentProgressDomain
    goal: AgentGoalService
    approval_transactions: AgentApprovalTransactionService
    audit: AuditService
    signal_background_activity: Callable[[str], Any]
    _project_selection_request: Callable | None
    _runtime_shell_completion_ids: set[str] = field(default_factory=set)
    _runtime_shell_completion_order: list[str] = field(default_factory=list)
    _runtime_continuations_inflight: set[str] = field(default_factory=set)
    _question_continuations_inflight: set[str] = field(default_factory=set)

    def create_runtime_question(self, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Create a Question with a task seed supplied only by the runtime loop."""
        values = dict(params or {})
        if self.turns.scope._runtime_skill_scope.get() is None:
            values.pop("_validatedVisualEvidence", None)
        # Reserved continuation fields are never accepted from callers,
        # including when the authority marker is absent or forged.
        seed, runtime_session_id = self.turns.scope.consume_runtime_task_link(values)
        for key in ("_runtimeTaskSeed", "_runtimeTaskId", "_runtimeSessionId", "_runtimeClientTurnId"):
            values.pop(key, None)
        if isinstance(seed, Mapping) and seed:
            # The runtime snapshot is the sole source of continuation scope;
            # model or external params cannot relabel the owning session,
            # project, client turn, or task.
            values["sessionId"] = str(seed.get("sessionId") or runtime_session_id or "").strip()
            values["projectRoot"] = str(seed.get("projectRoot") or values.get("projectRoot") or "").strip()
            values["_runtimeTaskSeed"] = dict(seed)
            values["_runtimeSessionId"] = runtime_session_id
            values["_runtimeClientTurnId"] = str(seed.get("clientTurnId") or "")
        result = self.questions.create(values)
        question = ensure_dict(result.get("question"))
        if seed and question.get("blocking") is False and not result.get("deduplicated"):
            try:
                self.question_updates.notify(question)
            except Exception:
                # The durable question can still be loaded if notification fails.
                pass
        return result

    def run_browser_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        params = dict(params)
        seed, runtime_session_id = self.turns.scope.consume_runtime_task_link(params)
        result = self._desktop.run_browser_tool(params)
        if seed is None:
            return result
        if result.get("code") == "browser_open_confirmation_required":
            seed["_browserOpenRequest"] = {"operation": "open", "url": params["url"]}
            if params.get("browser"):
                seed["_browserOpenRequest"]["browser"] = params["browser"]
            if self._desktop.browser_adult_confirmed():
                seed["_browserOpenRequest"]["adultConfirmed"] = True
            header = "Open a website"
            prompt = f'Allow the Agent to open {result["site"]} to read the page? The website will receive a visit.'
            approve, deny = "Open this page", "Do not open it"
        elif result.get("code") == "browser_click_confirmation_required":
            seed["_browserClickTarget"] = result["target"]
            if result.get("ageConfirmation"):
                header = "Confirm your age"
                prompt = f'{result["site"]} asks if you are 18 or older. If you are, allow the Agent to select “{result["label"]}” once.'
                approve = "I am 18 or older. Continue"
            else:
                header = "Confirm a browser click"
                prompt = f'The page on {result["site"]} has a “{result["label"]}” control. Allow the Agent to select it once? This sends that choice to the website.'
                approve = "Send this choice once"
            deny = "Leave the page as it is"
        else:
            return result
        question = self.create_runtime_question({
            "sourceTool": "browser",
            "header": header,
            "question": prompt,
            "options": [{"id": "approve", "label": approve}, {"id": "deny", "label": deny}],
            "_runtimeTaskLinkAuthority": _RUNTIME_TASK_LINK_AUTHORITY,
            "_runtimeSessionId": runtime_session_id,
            "_taskSeed": seed,
        })
        return {**result, "ok": True, "status": "awaiting_approval", "question": question["question"]}

    def call_user(self, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Create a scope-bound user checkpoint through the existing Question service.

        The closing handoff is validated by the Question service. Internal
        and external callers share persistence, answer gating, and replay
        with the ordinary ``vrcforge_ask_user`` decision tool.
        Runtime continuation fields are accepted only through the same trusted
        task-link authority as the legacy entry point.
        """
        values = dict(params or {})
        external_authority = values.pop("_externalQuestionAuthority", None)
        if external_authority is not None:
            if not isinstance(external_authority, Mapping):
                raise AgentGatewayError("External Question authority is invalid.", status_code=409)
            trusted_session = str(external_authority.get("sessionId") or "").strip()
            trusted_project = str(external_authority.get("projectRoot") or "").strip()
            supplied_session = str(values.get("sessionId") or "").strip()
            supplied_project = str(values.get("projectRoot") or values.get("projectPath") or "").strip()
            if not trusted_session or not trusted_project:
                raise AgentGatewayError("External Question authority is incomplete.", status_code=409)
            if supplied_session and supplied_session != trusted_session:
                raise AgentGatewayError("Question session does not match the authenticated MCP session.", status_code=409)
            if supplied_project and os.path.normcase(os.path.abspath(supplied_project)) != os.path.normcase(os.path.abspath(trusted_project)):
                raise AgentGatewayError("Question project does not match the authenticated MCP project.", status_code=409)
            values["sessionId"] = trusted_session
            values["projectRoot"] = trusted_project
        values["sourceTool"] = "call_user"
        return self.create_runtime_question(values)

    def request_runtime_project_selection(
        self,
        params: Mapping[str, Any] | None = None,
        request_selection: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Forward only an in-process runtime's trusted selection scope."""
        values = dict(params or {})
        seed, runtime_session_id = self.turns.scope.consume_runtime_task_link(values)
        if not isinstance(seed, Mapping) or not runtime_session_id:
            return {"status": "failed", "errorCode": "runtime_scope_untrusted", "retryable": False}
        session_id = str(seed.get("sessionId") or seed.get("session_id") or runtime_session_id).strip()
        client_turn_id = str(seed.get("clientTurnId") or seed.get("client_turn_id") or "").strip()
        project_root = str(seed.get("projectRoot") or seed.get("project_path") or "").strip()
        chat_id = str(values.get("chatId") or values.get("chat_id") or "").strip()
        if session_id != runtime_session_id or not session_id or not client_turn_id or not chat_id:
            return {"status": "failed", "errorCode": "runtime_scope_invalid", "retryable": False}
        scope = {"sessionId": session_id, "chatId": chat_id, "clientTurnId": client_turn_id,
                 "projectRoot": project_root, "requestText": str(values.get("requestText") or "")}
        callback = request_selection or self._project_selection_request
        if callback is None:
            return {"status": "failed", "errorCode": "project_selection_unavailable", "retryable": False}
        result = callback(scope)
        if isinstance(result, Mapping) and result.get("ok") is True and result.get("projectSelectionRequested") is True:
            self.turns._selection_recorded.set(True)
        return dict(result) if isinstance(result, Mapping) else {
            "status": "failed", "errorCode": "project_selection_invalid_response", "retryable": False,
        }

    @staticmethod
    def _question_continuation_client_turn_id(question_id: str, seed: Mapping[str, Any]) -> str:
        prefix = str(seed.get("clientTurnId") or "")
        try:
            feedback_revision = int(seed.get("_questionFeedbackRevision") or 0)
        except (TypeError, ValueError):
            feedback_revision = 0
        if str(seed.get("_questionKind") or seed.get("requestedKind") or "") != "visual_checkpoint":
            feedback_revision = 0
        return continuation_client_turn_id(prefix, "question", question_id, feedback_revision=feedback_revision)

    def _resume_runtime_task_after_question(
        self,
        question_id: str,
        task_seed: Mapping[str, Any],
        continuation_prompt: str,
    ) -> Mapping[str, Any] | None:
        """Queue one scope-bound continuation; app shutdown owns and drains it.

        The authenticated answer owns the dispatch. An open task can resume;
        a finished task's answer starts a new turn in its original session.
        """
        stable_id = str(question_id or "").strip()
        async_answer = task_seed.get("_questionBlocking") is False or task_seed.get("_questionKind") == "visual_checkpoint"
        pause = task_seed.get("_visualClarification") or (
            task_seed.get("_questionBlocking") and task_seed.get("_questionResolution") == "later")
        if async_answer and not pause:
            routed = self._route_async_question_answer(stable_id, task_seed, continuation_prompt)
            if routed is not None:
                return routed
        session_id = str(task_seed.get("sessionId") or "")
        client_turn_id = self._question_continuation_client_turn_id(stable_id, task_seed)
        with self._lock:
            if not self.turns._runtime_continuation_accepting or stable_id in self._question_continuations_inflight:
                return {"ok": False, "status": "deferred", "questionId": stable_id}
            saved = self.questions.get_public(stable_id) or {}
            if saved.get("runtimeContinuationStatus") != "queued":
                return {"ok": False, "status": saved.get("runtimeContinuationStatus") or "interrupted", "questionId": stable_id}
            self.questions.record_runtime_continuation(stable_id, "queued",
                runtimeContinuationClientTurnId=client_turn_id, runtimeContinuationTurnId="")
            self._question_continuations_inflight.add(stable_id)
        def run() -> None:
            new_turn = True
            claimed = False
            try:
                with self._runtime_continuation_condition:
                    self._runtime_continuation_condition.wait_for(lambda: (
                        not self.turns._runtime_continuation_accepting
                        or (self.turns.question_slot_available(session_id)
                            and answer_dispatch_ready(self.questions, stable_id, self._question_continuations_inflight))
                        or (self.questions.get_public(stable_id) or {}).get("runtimeContinuationStatus") in {"cancelled", "delivered", "interrupted"}
                    ))
                    if not self.turns._runtime_continuation_accepting:
                        return
                    saved = self.questions.get_public(stable_id) or {}
                    if saved.get("runtimeContinuationStatus") == "claimed" and saved.get("runtimeContinuationTurnId"):
                        self.questions.record_runtime_continuation(stable_id, "interrupted", error="The receiving turn ended before confirming delivery.")
                        self.turns.publish_question_update(stable_id)
                        return
                new_turn = async_answer or self._blocking_question_turn_closed(task_seed)
                if not self.questions.claim_runtime_continuation(stable_id, client_turn_id=client_turn_id, continues_parent=not new_turn):
                    return
                claimed = True
                if not new_turn and self._runtime_session_state.cancel_requested(
                    session_id=session_id,
                    turn_id=dispatch_turn_id(task_seed),
                    client_turn_id=str(task_seed.get("clientTurnId") or ""),
                ):
                    raise AgentGatewayError("The original task was stopped; the answer was saved.", status_code=409)
                if new_turn:
                    NativeRuntimeTurn.cancel_question(self._runtime_session_state, task_seed, answer_saved=True)
                    result = self._dispatch_runtime_task_after_question(stable_id, task_seed, continuation_prompt, new_turn=True)
                else:
                    result = self._dispatch_runtime_task_after_question(stable_id, task_seed, continuation_prompt)
                if result is None:
                    raise AgentGatewayError("The Question has no resumable task context.", status_code=409)
                handled, result = question_dispatch_result(result, task_seed, new_turn=new_turn, local_pause=bool(pause))
                self.questions.settle_answer_dispatch(stable_id, client_turn_id, handled=handled)
                if handled and not new_turn and not pause:
                    for earlier in task_seed.get("_pendingQuestionAnswerIds", ()):
                        self.turns.confirm_question_delivery(earlier)
                self.turns.publish_question_update(stable_id)
                try:
                    self.turns._runtime_turn_completed(result)
                except Exception:  # noqa: BLE001 - the durable turn is replayed on reconnect.
                    pass
            except Exception as exc:  # noqa: BLE001 - durable failure marker for bounded recovery.
                if isinstance(exc, AgentGatewayError) and exc.cause_code == "sub_agent_parent_delivery_pending":
                    self.questions.record_runtime_continuation(stable_id, "queued", runtimeContinuationTurnId="")
                    return
                current = self.questions.get_public(stable_id) or {}
                if claimed and current.get("runtimeContinuationStatus") != "claimed":
                    return
                if current.get("runtimeContinuationStatus") == "claimed" and not current.get("runtimeContinuationTurnId"):
                    self.interrupt_question(stable_id, {
                        **current, "runtimeTaskSeed": dict(task_seed), "runtimeContinuesParent": not new_turn,
                    }, summarize_text(str(exc), 500))
                    self.turns.publish_question_update(stable_id)
                    return
                self.questions.record_runtime_continuation(stable_id, "interrupted", error=summarize_text(str(exc), 500))
                self.turns.publish_question_update(stable_id)
                self.record_interrupted_runtime_task(
                    task_seed=dict(task_seed), continuation_source="question_answered", owned_id=stable_id,
                    summary="Your answer was saved, but the task continuation stopped. " + summarize_text(str(exc), 500),
                    continues_parent=not new_turn,
                )
            finally:
                retry_queued_question = False
                with self._lock:
                    self._question_continuations_inflight.discard(stable_id)
                    self._runtime_continuation_condition.notify_all()
                    retry_queued_question = self.turns._runtime_continuation_accepting
                # Drain a deferred answer or newer visual feedback only after releasing ownership.
                if retry_queued_question:
                    try:
                        self.questions.reconcile_runtime_continuation(stable_id)
                    except Exception:  # noqa: BLE001 - durable marker remains for startup recovery.
                        pass
        try:
            threading.Thread(target=run, name="vrcforge-question-continuation", daemon=True).start()
        except Exception:
            with self._lock:
                self._question_continuations_inflight.discard(stable_id)
                self._runtime_continuation_condition.notify_all()
            raise
        return {
            "ok": True, "status": "queued", "questionId": stable_id,
            "sessionId": str(task_seed.get("sessionId") or ""), "clientTurnId": client_turn_id, "turnId": "",
        }

    def _settle_saved_question_answer(
        self, question_id: str, task_seed: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        status = "settled_without_dispatch"
        with self._lock:
            if task_seed is not None:
                NativeRuntimeTurn.cancel_question(
                    self._runtime_session_state, task_seed, answer_saved=True,
                    settle_following_calls=not self._question_origin_active(task_seed),
                )
            self.questions.record_runtime_continuation(
                question_id, status, runtimeContinuationClientTurnId="", runtimeContinuationTurnId="",
                runtimeQuestionFeedbackPending=False,
            )
        self.turns.publish_question_update(question_id)
        return {"ok": True, "status": status, "questionId": question_id}

    def _question_origin_active(self, seed: Mapping[str, Any]) -> bool:
        session_id = str(seed.get("sessionId") or "")
        turn_id = dispatch_turn_id(seed)
        client_turn_id = str(seed.get("clientTurnId") or "")
        return bool(session_id and turn_id and client_turn_id) and self._runtime_session_state.owns_turn(
            session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
        )

    def _blocking_question_turn_closed(self, seed: Mapping[str, Any]) -> bool:
        """Only a genuinely suspended turn can reuse its pending tool call."""
        visual = seed.get("_questionKind") == "visual_checkpoint"
        session_id = str(seed.get("sessionId") or "")
        turn_id = dispatch_turn_id(seed)
        client_turn_id = str(seed.get("clientTurnId") or "")
        snapshot = ensure_dict(seed.get("_nativeConversation"))
        binding = str(snapshot.get("binding") or "")
        if session_id and binding and seed.get("_toolLoopPause") is not True:
            current = self._runtime_session_state.native_conversation(
                session_id, binding=project_native_binding(str(seed.get("projectRoot") or "")),
            ) or self._runtime_session_state.native_conversation(session_id, binding=binding)
            if current is not None:
                if current["turnId"] != snapshot.get("turnId"):
                    return True
                call_id = str(seed.get("_nativeCallId") or "")
                waiting_calls = self._runtime_session_state._native_pending(current)
                if call_id and call_id not in waiting_calls:
                    return True
                if not call_id and not waiting_calls & self._runtime_session_state._native_pending(snapshot):
                    return True
        # Reuse the exact terminal projection, including after a restart.
        if session_id and turn_id and client_turn_id:
            state = self.get_runtime_session(session_id, client_turn_id=client_turn_id)
            response = ensure_dict(state.get("response"))
            if str(response.get("turnId") or response.get("turn_id") or "") != turn_id:
                # The durable final may land before the in-process owner releases the slot.
                response = ensure_dict(self._runtime_run_ledger.read_terminal_continuation(
                    session_id=session_id, client_turn_id=client_turn_id, turn_id=turn_id,
                ))
            if str(response.get("turnId") or response.get("turn_id") or "") == turn_id:
                if visual:
                    return True
                step = ensure_dict(response.get("plan")).get("nextStep")
                if step and step not in {"needs_user_action", "paused"}:
                    return True
                if (seed.get("_toolLoopPause") is not True and not seed.get("_browserOpenRequest")
                        and not seed.get("_browserClickTarget") and seed.get("requestedTool") != PROJECT_SELECTION_TOOL):
                    # Synthetic final lines for pending tool calls carry no provider message ID.
                    return any(
                        item.get("kind") == "assistant"
                        and (payload := ensure_dict(item.get("payload"))).get("phase") == "final_answer"
                        and payload.get("messageId")
                        for item in ensure_list(response.get("timeline")) if isinstance(item, dict)
                    )
        return visual and not self._question_origin_active(seed)

    def _route_async_question_answer(self, question_id: str, seed: Mapping[str, Any], prompt: str) -> dict[str, Any] | None:
        session_id = str(seed.get("sessionId") or "")
        turn_id = dispatch_turn_id(seed)
        origin = str(seed.get("clientTurnId") or "")
        input_id = "question-answer:" + question_id
        lane = str(seed.get("followupLaneId") or session_id)
        attachments = seed.get("_authenticatedUserAttachments")
        with self._lock:
            if not self.turns._runtime_continuation_accepting:
                return {"ok": False, "status": "deferred", "questionId": question_id}
            # Earlier builds could spill an answer into the next-turn queue.
            # Its original turn is the only owner; keep the saved answer.
            existing = next((item for item in self._runtime_followup_queue.list(session_id=lane)
                             if item.get("clientTurnId") == input_id), None)
            if existing:
                if existing.get("status") in {"acked", "cancelled"}:
                    return self._settle_saved_question_answer(question_id)
                if existing.get("questionId") != question_id or existing.get("continuationSource") != "question_answered":
                    return {"ok": False, "status": "backpressure", "reason": "answer_queue_identity_mismatch", "questionId": question_id}
                if existing.get("status") in {"pending", "paused"}:
                    self._runtime_followup_queue.cancel(queue_id=existing["queueId"], session_id=lane)
                return self._settle_saved_question_answer(question_id)
            receipt = self._runtime_run_ledger.read_terminal_continuation(
                session_id=session_id, client_turn_id=origin, turn_id=turn_id, include_parked=True,
            ) if turn_id and origin else None
            if receipt and input_id in receipt.get("consumedSteerInputIds", ()):
                # The exact receiving turn can outlive a failed question-journal append.
                self.turns.confirm_question_delivery(question_id)
                return {"ok": True, "status": "delivered", "questionId": question_id}
            if receipt or not self._question_origin_active(seed):
                return None
            result = self._runtime_session_state.submit_steer(
                session_id=session_id, chat_id=str(seed.get("parentChatId") or ""), target_client_turn_id=origin,
                input_id=input_id, message=prompt, followup_lane_id=lane,
                attachments=attachments,
                authenticated_answer=str(seed.get("_authenticatedUserAnswer") or ""),
            )
            if result.get("accepted") is True:
                if seed.get("_questionKind") == "visual_checkpoint":
                    NativeRuntimeTurn.cancel_question(
                        self._runtime_session_state, seed, answer_saved=True, settle_following_calls=False,
                    )
                self.questions.record_runtime_continuation(question_id, "queued",
                    runtimeContinuationClientTurnId=origin, runtimeContinuationTurnId=turn_id)
                return {"ok": True, "mode": "steer", "status": "steered", "questionId": question_id,
                        "sessionId": session_id, "clientTurnId": origin, "turnId": turn_id, "inputId": input_id}
            return None

    def _dispatch_runtime_task_after_question(
        self,
        question_id: str,
        task_seed: Mapping[str, Any],
        continuation_prompt: str,
        *,
        new_turn: bool = False,
    ) -> Mapping[str, Any] | None:
        """Resume one foreground task through the existing planner continuation path."""
        client_turn_id = self._question_continuation_client_turn_id(question_id, task_seed)
        built = build_question_continuation_dispatch(
            question_id,
            task_seed,
            continuation_prompt,
            client_turn_id=client_turn_id,
            new_turn=new_turn,
            read_parked_origin=lambda sid, cid, tid: self._runtime_run_ledger.read_terminal_continuation(
                session_id=sid, client_turn_id=cid, turn_id=tid, include_parked=True,
            ),
        )
        if built is None:
            return None
        params = built["params"]
        continuation = built["continuation"]
        self.signal_background_activity("question_task_continuation")
        try:
            with self.turns.runtime_planner.turn_scope.bind_runtime_model(params):
                with self._desktop.runtime_turn_context(params, **built["desktopContext"]):
                    return self.turns.execute(
                        params,
                        agent_name=built["agentName"],
                        task_continuation=continuation,
                        continuation_shutdown_guard=True,
                    )
        except DesktopActionBrokerError as exc:
            raise AgentGatewayError(str(exc), status_code=exc.status_code) from exc

    def reconcile_runtime_shell_continuations(self) -> dict[str, Any]:
        """Reconcile claimed Shell callbacks without replaying them; dispatch only pending work."""

        with self._lock:
            accepting = self.turns._runtime_continuation_accepting
        if not accepting:
            return {
                "ok": False,
                "schema": "vrcforge.runtime_shell_continuation_reconcile.v1",
                "pendingDispatched": 0,
                "delivered": 0,
                "interrupted": 0,
            }
        states = self._runtime_run_ledger.shell_continuation_states(limit=0)
        interrupted = 0
        dispatched = 0
        delivered = 0
        for state in states:
            if str(state.get("shellContinuationState") or "") != "dispatching":
                continue
            result = self._reconcile_shell_claim(state, "process_restart_after_dispatch_claim")
            delivered += result == "delivered"
            interrupted += result == "interrupted"
        for state in states:
            if str(state.get("shellContinuationState") or "") != "pending":
                continue
            shell_session_id = str(state.get("shellSessionId") or "").strip()
            dispatched += 1
            if self._dispatch_runtime_shell_continuation(shell_session_id):
                delivered += 1
            else:
                interrupted += 1
        return {
            "ok": True,
            "schema": "vrcforge.runtime_shell_continuation_reconcile.v1",
            "pendingDispatched": dispatched,
            "delivered": delivered,
            "interrupted": interrupted,
        }

    def start_runtime_continuations(self) -> None:
        """Open continuation admission for one app-owned backend lifecycle."""

        with self._lock:
            if self._runtime_continuations_inflight or self._question_continuations_inflight:
                raise RuntimeError("Cannot restart runtime continuations while work is active.")
            self.turns._runtime_continuation_accepting = True

    def shutdown_runtime_continuations(self, timeout_seconds: float = 5.0) -> dict[str, Any]:
        """Stop new continuation dispatch and boundedly drain real callback owners."""

        try:
            timeout = float(timeout_seconds)
        except (TypeError, ValueError) as exc:
            raise ValueError("continuation shutdown timeout must be non-negative") from exc
        if timeout != timeout or timeout < 0:
            raise ValueError("continuation shutdown timeout must be non-negative")
        deadline = time.monotonic() + min(timeout, 30.0)
        with self._lock:
            self.turns._runtime_continuation_accepting = False
            self._runtime_continuation_condition.notify_all()
            while self._runtime_continuations_inflight or self._question_continuations_inflight:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._runtime_continuation_condition.wait(remaining)
            timed_out = sorted(self._runtime_continuations_inflight | self._question_continuations_inflight)
        return {
            "ok": not timed_out,
            "shutdown": True,
            "timedOutShellSessionIds": timed_out,
        }

    def run_sub_agent_llm(self, *, task: str, child_session_id: str, model: str = "",
                          system_prompt: str = "", max_steps: int | None = None,
                          project_path: str = "", selected_materials: list[dict] | None = None,
                          cancel_event: threading.Event, client_turn_id: str = "", is_resume: bool = False,
                          task_source: str = "parent_agent", thinking_level: str = "", execution_worker: bool = False,
                          allowed_tools: list[str] | tuple[str, ...] | None = None, provider: str = "",
                          general_read_roots: tuple[str, ...] | None = None,
                          parent_chat_id: str = "") -> dict[str, Any]:
        from agent_subagent_runtime import run_child_runtime
        return run_child_runtime(self.turns, task=task, child_session_id=child_session_id, model=model,
                                 system_prompt=system_prompt, max_steps=max_steps, project_path=project_path,
                                 selected_materials=selected_materials or [], cancel_event=cancel_event,
                                 client_turn_id=client_turn_id, is_resume=is_resume,
                                 task_source=task_source,
                                 allowed_tools=allowed_tools, provider=provider,
                                 thinking_level=thinking_level, execution_worker=execution_worker,
                                 general_read_roots=general_read_roots, parent_chat_id=parent_chat_id)

    def _restore_approval_history(self, trusted_context: dict[str, Any]):
        native_ref = trusted_context.get("_nativeConversationRef")
        if isinstance(native_ref, dict):
            session_id = str(native_ref.get("sessionId") or trusted_context.get("sessionId") or "").strip()
            binding = str(native_ref.get("binding") or "").strip()
            if not session_id or not binding or session_id != trusted_context.get("sessionId"):
                raise AgentGatewayError(
                    "Private approval continuation reference is invalid; inspect the operation before retrying.",
                    status_code=409,
                )
            native_snapshot = self._runtime_session_state.frozen_native_conversation(native_ref)
            if native_snapshot is None:
                raise AgentGatewayError(
                    "Private approval continuation history is unavailable; inspect the operation before retrying.",
                    status_code=409,
                )
            trusted_context["_nativeConversation"] = native_snapshot
            trusted_context.pop("_nativeConversationRef", None)
            return self._runtime_session_state._restore_frozen_native_conversation
        return None

    def resume_runtime_task_after_approval(
        self,
        approval: dict[str, Any] | None,
        execution: dict[str, Any] | None = None,
        *,
        rejected: bool = False,
        revision_requested: bool = False,
    ) -> dict[str, Any] | None:
        """Resume only a task-linked approval, after its transaction is terminal.

        Approval owns the write transaction.  This method owns the subsequent
        task decision and never calls the approved handler again.
        """

        approval = dict(approval or {})
        if ensure_dict(execution).get("status") == "running":
            return None
        restore_frozen_native = None
        trusted_context = self.approval_transactions.get_trusted_task_context(str(approval.get("id") or ""))
        if trusted_context is not None:
            approval["taskContext"] = trusted_context
            restore_frozen_native = self._restore_approval_history(trusted_context)
        elif "_nativeConversation" in ensure_dict(approval.get("taskContext")):
            raise AgentGatewayError("Private approval continuation is unavailable; inspect the operation before retrying.", status_code=409)
        prepared = prepare_approval_task_continuation(
            approval,
            execution,
            rejected=rejected,
            revision_requested=revision_requested,
        )
        if not rejected and not revision_requested:
            context = ensure_dict(approval.get("taskContext"))
            applied = ensure_dict(execution)
            visual_id = visual_receipt_id(applied.get("result"), dispatch_turn_id(context), context.get("_nativeCallId"))
            receipt = accepted_receipt(
                str(context.get("tool") or ""), "write", visual_id or str(context.get("actionId") or ""),
                ensure_dict(context.get("requestedArguments")), applied.get("result"),
                ensure_dict(applied.get("outcome")), status=str(applied.get("status") or ""),
            )
            if receipt:
                goal_receipt_id = str(context.get("_nativeCallId") or applied.get("executionId") or "")
                goal_receipt = {**receipt, "id": goal_receipt_id}
                if group := context.get("_batchWrites"):
                    goal_receipt["stepIds"] = batch_write_step_ids(group)
                self.goal.record_acceptance(str(context.get("acceptanceGoalId") or ""), {
                    **context, "chatId": context.get("parentChatId"),
                }, goal_receipt)
                self.progress.advance(
                    str(context.get("sessionId") or ""), str(context.get("projectRoot") or ""), [receipt],
                )
                if delta := context.get("_progressDelta"):
                    self.turns.settle_progress_delta(context["sessionId"], context.get("projectRoot", ""), delta, receipt)
        if prepared is None:
            return None
        params = ensure_dict(prepared.get("params"))
        continuation = ensure_dict(prepared.get("taskContinuation"))
        session_id = str(params.get("session_id") or "")
        if revision_requested:
            context = continuation["context"]
            request = context["currentWriteRequest"]
            if "openWork" not in request:
                request["openWork"] = todo_gate_hooks.assignment_work(
                    context.get("taskId"), self.progress.scoped_todos(session_id, context.get("projectRoot") or ""),
                    context.get("priorActions", ()),
                )
        client_turn_id = str(params.get("clientTurnId") or "")
        if self._runtime_session_state.final_response(
            session_id=session_id, client_turn_id=client_turn_id,
        )["status"] != "missing" or self._runtime_run_ledger.read_terminal_continuation(
            session_id=session_id, client_turn_id=client_turn_id,
        ) is not None:
            # This exact approval already delivered its callback.
            return None
        self.signal_background_activity("approval_task_continuation")
        agent_name = str(prepared.get("agentName") or "desktop-agent")
        resume_unity_desktop = (
            approval.get("targetTool") == "vrcforge_apply_unity_desktop_input"
            and trusted_context is not None and not rejected and not revision_requested
        )
        if resume_unity_desktop:
            params["_projectType"] = "unity"
        try:
            with self.turns.runtime_planner.turn_scope.bind_runtime_model(params) as metadata:
                with self._desktop.runtime_turn_context(
                    params, desktop_foreground=resume_unity_desktop, resumed_task=trusted_context,
                    desktop_user_instruction=str(ensure_dict(approval.get("arguments")).get("userInstruction") or "")
                    if resume_unity_desktop else "",
                ):
                    return self.turns.execute(
                        params,
                        agent_name=agent_name,
                        task_continuation=continuation,
                        restore_frozen_native=restore_frozen_native,
                    )
        except DesktopActionBrokerError as exc:
            raise AgentGatewayError(str(exc), status_code=exc.status_code) from exc
        except AgentGatewayError as exc:
            if exc.cause_code == "duplicate_runtime_turn":
                return None
            raise

    def resume_runtime_task_after_shell(
        self,
        event: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """Resume a task once from a terminal background Shell event."""

        event = event if isinstance(event, dict) else {}
        shell_session_id = str(event.get("shellSessionId") or "").strip()
        if not shell_session_id:
            return None
        seed = dict(ensure_dict(event.get("taskSeed")))
        restore_frozen_native = self._restore_approval_history(seed)
        prepared = prepare_shell_task_continuation(seed, event)
        if prepared is None:
            return None
        with self._lock:
            if shell_session_id in self._runtime_shell_completion_ids:
                return None
            self._runtime_shell_completion_ids.add(shell_session_id)
            self._runtime_shell_completion_order.append(shell_session_id)
            while len(self._runtime_shell_completion_order) > 512:
                expired = self._runtime_shell_completion_order.pop(0)
                self._runtime_shell_completion_ids.discard(expired)
        params = ensure_dict(prepared.get("params"))
        continuation = ensure_dict(prepared.get("taskContinuation"))
        terminal_result = ensure_dict(event.get("result"))
        if terminal_result:
            terminal_result_summary = (
                dict(terminal_result)
                if "stdoutSummary" in terminal_result or "stderrSummary" in terminal_result
                else summarize_owned_shell_result(terminal_result)
            )
            if "readEvidence" not in terminal_result_summary:
                terminal_result_summary["readEvidence"] = planner_observations.planner_read_output_evidence("shell", terminal_result)
            continuation["plannerObservation"] = {
                "tool": "shell",
                "kind": "shell",
                "status": str(event.get("status") or ""),
                "result": terminal_result_summary,
                "outcome": ensure_dict(ensure_dict(continuation.get("completion")).get("outcome")),
            }
        self.signal_background_activity("shell_task_continuation")
        agent_name = str(prepared.get("agentName") or "desktop-agent")
        try:
            with self.turns.runtime_planner.turn_scope.bind_runtime_model(params) as metadata:
                with self._desktop.runtime_turn_context(params, resumed_task=continuation.get("context")):
                    return self.turns.execute(
                        params,
                        agent_name=agent_name,
                        task_continuation=continuation,
                        restore_frozen_native=restore_frozen_native,
                        continuation_shutdown_guard=True,
                    )
        except DesktopActionBrokerError as exc:
            raise AgentGatewayError(str(exc), status_code=exc.status_code) from exc

    def has_sub_agent_receipt(self, task_id: str, seed: dict[str, Any], claimed_at: str) -> bool:
        client = continuation_client_turn_id(str(seed.get("clientTurnId") or ""), "subagent", task_id)
        return self._has_dispatch_receipt(seed, client, continuation_identity("sub_agent_finished", seed), claimed_at)

    def _has_dispatch_receipt(self, seed, client_id, identity, claimed_at=None, *, previous_replies=None) -> bool:
        """Bind the latest public receipt to its actual start and settlement, not just the client ID."""
        session = str(seed.get("sessionId") or "")
        runs = self._runtime_run_ledger
        receipt = runs.read_terminal_continuation(session_id=session, client_turn_id=client_id, include_parked=True)
        if (not receipt or not dispatch_turn_id(seed) or not seed.get("clientTurnId")
                or receipt["turnId"] == dispatch_turn_id(seed) or receipt["turnId"].startswith("interrupted:")):
            return False
        boundaries = runs.read_events(
            session_id=session, client_turn_id=client_id, limit=2,
            predicate=lambda row: row.get("turnId") == receipt["turnId"] and row.get("event") in {
                "runtime_turn_started", "runtime_turn_completed", "runtime_turn_interrupted",
                "runtime_turn_parked", "runtime_turn_waiting_user"},
        )
        if len(boundaries) != 2 or boundaries[0]["event"] != "runtime_turn_started":
            return False
        start, end = boundaries
        started = parse_iso_datetime(str(start.get("createdAt") or ""))
        ended = parse_iso_datetime(str(end.get("createdAt") or ""))
        if not started or not ended or started > ended:
            return False
        if claimed_at is not None:
            claimed = parse_iso_datetime(str(claimed_at))
            if not claimed or claimed > started:
                return False
        if any(row.get("continuationSource") != identity["continuationSource"] for row in boundaries):
            return False
        if any(row.get(key) != identity.get(key) for row in (start, end, receipt)
               for key in ("parentTurnId", "parentClientTurnId")):
            return False
        # A parked sub-agent wait is projected under the wait source; its outer rows retain the trigger.
        step = receipt["plan"].get("nextStep")
        if (previous_replies is not None and end.get("modelReplyCount", 0) <= previous_replies
                and end["event"] != "runtime_turn_waiting_user"):
            return False
        if end["event"] == "runtime_turn_parked":
            return end.get("status") == "parked" and receipt.get("continuationSource") == "sub_agent_waiting"
        if receipt.get("continuationSource") != identity["continuationSource"] or not step:
            return False
        if end["event"] == "runtime_turn_waiting_user":
            return end.get("status") == "blocked" and step == "needs_user_action"
        if (step == "cancelled") != (end.get("status") == "cancelled"):
            return False
        if step == "done" and end.get("status") != "completed":
            return False
        return end["event"] == "runtime_turn_completed" and end.get("status") in {
            "completed", "failed", "cancelled", "denied", "blocked"}

    def _reconcile_shell_claim(self, state, reason):
        shell_id = state["shellSessionId"]
        seed = ensure_dict(state.get("continuationTaskSeed"))
        identity = continuation_identity("shell_process_finished", seed)
        client = continuation_client_turn_id(str(seed.get("clientTurnId") or ""), "shell", shell_id)
        if (state.get("sessionId") == seed.get("sessionId") and state.get("turnId") == dispatch_turn_id(seed)
                and state.get("clientTurnId") == seed.get("clientTurnId")
                and self._has_dispatch_receipt(seed, client, identity, state.get("createdAt") or "")):
            return "delivered" if self._runtime_run_ledger.deliver_shell_continuation(shell_id) else None
        if self._runtime_run_ledger.interrupt_shell_continuation(shell_id, reason=reason):
            self._append_interrupted_task(seed, identity, "shell", shell_id, client,
                "The background Shell continuation was interrupted after dispatch began. "
                "The command result may already exist; inspect it before retrying.")
            return "interrupted"

    def interrupt_question(self, question_id: str, question: Mapping[str, Any], summary: str) -> bool:
        seed = dict(ensure_dict(question.get("runtimeTaskSeed")))
        seed["_questionKind"] = question.get("kind", seed.get("_questionKind"))
        seed["_questionFeedbackRevision"] = question.get("questionFeedbackRevision", seed.get("_questionFeedbackRevision"))
        parent = question.get("runtimeContinuesParent") is True
        # A new answer turn can retain the round of a parent parked on a child.
        linked = parent
        if not parent and seed["_questionKind"] != "visual_checkpoint" and dispatch_turn_id(seed):
            origin = self._runtime_run_ledger.read_terminal_continuation(
                session_id=seed.get("sessionId"), client_turn_id=seed.get("clientTurnId"),
                turn_id=dispatch_turn_id(seed), include_parked=True)
            linked = bool(origin and origin.get("continuationSource") == "sub_agent_waiting")
        identity = continuation_identity("question_answered", seed if linked else None)
        expected = self._question_continuation_client_turn_id(question_id, seed)
        client = str(question.get("runtimeContinuationClientTurnId") or expected)
        confirmed = (client == expected and question.get("sessionId", seed.get("sessionId")) == seed.get("sessionId")
                and question.get("originTurnId", dispatch_turn_id(seed)) == dispatch_turn_id(seed)
                and question.get("originClientTurnId", seed.get("clientTurnId")) == seed.get("clientTurnId")
                and self._has_dispatch_receipt(seed, client, identity, question.get("updatedAt") or "",
                                               previous_replies=int(seed.get("modelTurnsUsed") or 0) if parent else 0))
        with self._lock:
            current = self.questions.get_public(question_id) or {}
            if current.get("runtimeContinuationStatus") != "claimed" or current.get("updatedAt") != question.get("updatedAt"):
                return True  # A more recent decision already owns this question.
            if confirmed:
                self.questions.record_runtime_continuation(question_id, "delivered",
                    **({} if parent else {"runtimeQuestionFeedbackPending": False}))
                return True
            self.questions.record_runtime_continuation(question_id, "interrupted", error=summary)
        self._append_interrupted_task(seed, identity, "question", question_id, client, "Your answer was saved. " + summary)
        return False

    def record_interrupted_runtime_task(
        self,
        *,
        task_seed: dict[str, Any] | None,
        continuation_source: str,
        owned_id: str,
        summary: str,
        continues_parent: bool = True,
        registry_interrupted: bool = False,
    ) -> dict[str, Any] | None:
        """Persist a UI-only ambiguous terminal without resampling or executing tools."""

        seed = task_seed if isinstance(task_seed, dict) else {}
        source = str(continuation_source or "").strip()
        if source not in {"shell_process_finished", "sub_agent_finished", "question_answered"}:
            return None
        session_id = str(seed.get("sessionId") or "").strip()[:180]
        stable_id = str(owned_id or "").strip()[:100]
        if not session_id or not stable_id:
            return None
        original_client_turn_id = str(seed.get("clientTurnId") or "").strip()
        suffix = {"shell_process_finished": "shell", "sub_agent_finished": "subagent", "question_answered": "question"}[source]
        client_turn_id = continuation_client_turn_id(original_client_turn_id, suffix, stable_id)
        if source == "question_answered":
            client_turn_id = str(seed.get("_interruptedRuntimeClientTurnId") or "").strip() or (
                self._question_continuation_client_turn_id(stable_id, seed)
            )
        identity = continuation_identity(source, seed if continues_parent else None)
        if registry_interrupted:
            # Startup has already ruled out a receipt for this claim. Older invocations
            # cannot suppress its notice, but the same notice must not be published twice.
            prior = self._runtime_run_ledger.read_terminal_continuation(
                session_id=session_id, client_turn_id=client_turn_id, include_parked=True)
            if prior and prior["turnId"] == f"interrupted:{suffix}:{stable_id}":
                return None
        elif self._has_dispatch_receipt(seed, client_turn_id, identity):
            return None
        return self._append_interrupted_task(seed, identity, suffix, stable_id, client_turn_id, summary)

    def _append_interrupted_task(self, seed, identity, suffix, stable_id, client_turn_id, summary):
        session_id = str(seed.get("sessionId") or "").strip()[:180]
        notice = summarize_text(
            summary
            or (
                "The task continuation was interrupted after dispatch began. Its external result "
                "may already exist, so inspect the current state before retrying."
            ),
            1200,
        )
        requested_action_id = str(seed.get("requestedActionId") or "").strip()[:80]
        requested_kind = str(seed.get("requestedKind") or "").strip()[:32]
        requested_tool = str(seed.get("requestedTool") or "").strip()[:160]
        projected = project_runtime_turn_event(
            {
                **identity,
                "sessionId": session_id,
                "turnId": f"interrupted:{suffix}:{stable_id}"[:180],
                "clientTurnId": client_turn_id,
                "plan": {
                    "businessStatus": {"code": "runtime_continuation_interrupted", "message": notice},
                    "planner": "runtime",
                    "nextStep": "needs_user_action",
                    "taskCompletion": {
                        "status": "needs_user_action",
                        "taskId": str(seed.get("taskId") or "")[:80],
                        "actionId": requested_action_id,
                        "kind": requested_kind,
                        "tool": requested_tool,
                        "evidenceActionIds": [],
                    },
                },
            }
        )
        if projected is None:
            return None
        terminal_record = self._runtime_run_ledger.append(
            {
                "event": "runtime_turn_completed",
                "status": "needs_user_action",
                **identity,
                "sessionId": session_id,
                "turnId": projected["turnId"],
                "clientTurnId": client_turn_id,
                "actionId": requested_action_id,
                "kind": requested_kind,
                "tool": requested_tool,
                "continuationEvent": projected,
            }
        )
        projected = ensure_dict(terminal_record).get("continuationEvent") or projected
        try:
            self.turns._runtime_turn_completed(projected)
        except Exception:  # noqa: BLE001 - reconnect reads the durable UI-only projection.
            pass
        return projected

    def _dispatch_runtime_shell_continuation(self, shell_session_id: str) -> bool:
        """Claim, dispatch and terminally record one durable Shell continuation."""

        stable_id = str(shell_session_id or "").strip()[:100]
        if not stable_id:
            return False
        with self._lock:
            if (
                not self.turns._runtime_continuation_accepting
                or stable_id in self._runtime_continuations_inflight
            ):
                return False
            self._runtime_continuations_inflight.add(stable_id)
        try:
            return self._dispatch_runtime_shell_continuation_owned(stable_id)
        finally:
            with self._lock:
                self._runtime_continuations_inflight.discard(stable_id)
                self._runtime_continuation_condition.notify_all()

    def _dispatch_runtime_shell_continuation_owned(self, shell_session_id: str) -> bool:
        """Dispatch one continuation after its app-lifecycle ownership is reserved."""

        with self._runtime_continuation_condition:
            pending = self._runtime_run_ledger.read_shell_continuation_state(shell_session_id)
            if pending is None or pending.get("shellContinuationState") != "pending":
                return False
            session_id = str(pending.get("sessionId") or "")
            parent = {"session_id": session_id, "turn_id": str(pending.get("turnId") or ""),
                      "client_turn_id": str(pending.get("clientTurnId") or "")}
            while self._runtime_session_state.session_busy(session_id):
                if not self.turns._runtime_continuation_accepting:
                    return False
                if all(parent.values()) and self._runtime_session_state.cancel_requested(**parent):
                    self._runtime_run_ledger.cancel_pending_shell_continuation(shell_session_id, reason="user_stop")
                    break
                self._runtime_continuation_condition.wait()
            if not self.turns._runtime_continuation_accepting:
                return False
            claimed = self._runtime_run_ledger.claim_shell_continuation(shell_session_id)
        if claimed is None:
            state = self._runtime_run_ledger.read_shell_continuation_state(shell_session_id)
            if state and state.get("continuationInterruptedReason") == "user_stop":
                self.turns.cancellation.settle_stopped_shell(state)
            return False
        event = {
            **ensure_dict(claimed.get("terminalEvent")),
            "taskSeed": ensure_dict(claimed.get("taskSeed")),
        }
        try:
            continuation = self.resume_runtime_task_after_shell(event)
            if continuation is None:
                raise AgentGatewayError(
                    "The durable Shell continuation could not be reconstructed.",
                    status_code=409,
                )
            self.turns._runtime_turn_completed(continuation)
        except Exception as exc:  # noqa: BLE001 - never replay a claimed external action.
            status = "dispatching"
            try:
                state = self._runtime_run_ledger.read_shell_continuation_state(shell_session_id)
                if state is not None:
                    status = self._reconcile_shell_claim(state, f"dispatch_failed:{type(exc).__name__}")
                return status == "delivered"
            finally:
                self.audit.append(
                    {
                        "event": "runtime_shell_task_continuation_failed",
                        "shellSessionId": str(shell_session_id or "")[:100],
                        "status": status,
                        "failureClass": type(exc).__name__,
                    }
                )
        try:
            return self._runtime_run_ledger.deliver_shell_continuation(shell_session_id)
        except Exception as exc:  # noqa: BLE001 - dispatch already ran; restart must not replay it.
            self.audit.append(
                {
                    "event": "runtime_shell_task_continuation_delivery_record_failed",
                    "shellSessionId": str(shell_session_id or "")[:100],
                    "status": "dispatching",
                    "failureClass": type(exc).__name__,
                }
            )
            return False

    @staticmethod
    def _prepare_subagent_parent_result(event: dict[str, Any]) -> dict[str, Any] | None:
        prepared = prepare_sub_agent_task_continuation(ensure_dict(event.get("taskSeed")), event)
        if prepared is None:
            return None
        task_id = str(event.get("subAgentTaskId") or "").strip()
        continuation = ensure_dict(prepared.get("taskContinuation"))
        result = ensure_dict(event.get("result"))
        result_summary = result.get("summaryText") or result.get("summary") or event.get("summary")
        if isinstance(result_summary, dict):
            result_summary = json.dumps(result_summary, ensure_ascii=False, sort_keys=True, default=str)
        continuation["plannerObservation"] = {
            "tool": str(ensure_dict(event.get("taskSeed")).get("requestedTool") or "vrcforge_delegate_subagent"),
            "kind": "skill",
            "status": str(event.get("status") or ""),
            "result": {
                "taskId": task_id,
                "status": str(event.get("status") or ""),
                "summary": summarize_text(str(event.get("summary") or ""), 1000),
                "resultSummary": summarize_text(str(result_summary or ""), 1600),
            },
            "outcome": ensure_dict(ensure_dict(continuation.get("completion")).get("outcome")),
        }
        if isinstance(event.get("canResume"), bool):
            continuation["plannerObservation"]["result"]["canResume"] = event["canResume"]
        planner_evidence = result.get("plannerEvidence")
        if isinstance(planner_evidence, dict):
            continuation["plannerObservation"]["result"]["plannerEvidence"] = planner_evidence
        if event.get("status") == "paused":
            continuation["plannerObservation"]["result"].update({
                "reason": summarize_text(str(event.get("reason") or result.get("reason") or ""), 80),
                "resumable": result.get("resumable") is True,
                "remainingTask": summarize_text(str(result.get("remainingTask") or ""), 600),
            })
        elif event.get("status") in {"failed", "interrupted"}:
            error = event.get("error") or result.get("error")
            error_code = event.get("errorCode") or result.get("errorCode")
            if isinstance(error, str) and error:
                continuation["plannerObservation"]["result"]["error"] = summarize_text(error, 600)
            if isinstance(error_code, str) and error_code:
                continuation["plannerObservation"]["result"]["errorCode"] = error_code
        final_report = result.get("finalReport")
        if isinstance(final_report, str) and final_report.strip():
            continuation["_subAgentFinalReport"] = final_report
            if event.get("status") == "completed" and (sources := child_report_sources(result)):
                continuation["_subAgentReportSources"] = sources
        return prepared

    def resume_runtime_task_after_sub_agent(
        self,
        event: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """Resume the original task once with all of its dispatched child receipts."""

        event = ensure_dict(event)
        task_id = str(event.get("subAgentTaskId") or "").strip()
        if not task_id:
            return None
        batch = event.get("batchResults")
        if isinstance(batch, list):
            prepared_members = [self._prepare_subagent_parent_result(member) for member in batch]
            if not prepared_members or any(member is None for member in prepared_members):
                return None
            prepared = prepared_members[-1]
            continuation = ensure_dict(prepared.get("taskContinuation"))
            continuation["_subAgentBatch"] = [
                ensure_dict(member.get("taskContinuation")) for member in prepared_members[:-1]
            ]
            repair_legacy_subagent_batch_identities([*continuation["_subAgentBatch"], continuation])
            # A child cancelled on its own is independent evidence. If the
            # parent already consumed Stop while launching children, recover
            # that disposition from its original durable turn.
            continuation["terminalPlan"] = None
            context = continuation["context"]
            parent_turn_id = context.get("usageParentTurnId") or context["turnId"]
            parent_session_id = context.get("sessionId")
            parent_client_turn_id = context.get("clientTurnId")
            stopped = self._runtime_run_ledger.read_events(
                limit=1, contains=parent_turn_id,
                session_id=parent_session_id or "",
                client_turn_id=parent_client_turn_id or "",
                predicate=lambda row: (
                    row.get("turnId") == parent_turn_id
                    and (parent_session_id or row.get("sessionId") == parent_session_id)
                    and (parent_client_turn_id or row.get("clientTurnId") == parent_client_turn_id)
                    and (row.get("event") == "runtime_turn_cancel_requested"
                         or (row.get("event") == "runtime_turn_completed" and row.get("status") == "cancelled"))
                ),
            )
            if stopped:
                continuation["_parentStopReason"] = stopped[0].get("cancellationReason") or "user_stop"
        else:
            prepared = self._prepare_subagent_parent_result(event)
            if prepared is None:
                return None
            continuation = ensure_dict(prepared.get("taskContinuation"))
        completion_key = f"subagent:{task_id}"
        with self._lock:
            if completion_key in self._runtime_shell_completion_ids:
                return None
            self._runtime_shell_completion_ids.add(completion_key)
            self._runtime_shell_completion_order.append(completion_key)
            while len(self._runtime_shell_completion_order) > 512:
                expired = self._runtime_shell_completion_order.pop(0)
                self._runtime_shell_completion_ids.discard(expired)
        params = ensure_dict(prepared.get("params"))
        self.signal_background_activity("sub_agent_task_continuation")
        agent_name = str(prepared.get("agentName") or "desktop-agent")
        try:
            with self.turns.runtime_planner.turn_scope.bind_runtime_model(params) as metadata:
                with self._desktop.runtime_turn_context(params, resumed_task=continuation.get("context")):
                    return self.turns.execute(
                        params,
                        agent_name=agent_name,
                        task_continuation=continuation,
                        continuation_shutdown_guard=True,
                    )
        except DesktopActionBrokerError as exc:
            raise AgentGatewayError(str(exc), status_code=exc.status_code) from exc
        except AgentGatewayError as exc:
            if exc.cause_code == "runtime_parent_interrupted":
                return {"dispatchStopped": True, "plan": cancelled_runtime_plan()}
            raise

    def runtime_session_idle_guard(self, session_id: str, timeout_seconds: float | None = None):
        return session_admission.runtime_session_idle_guard(
            self._runtime_continuation_condition, self._runtime_session_state.session_busy,
            session_id, timeout_seconds,
        )

    def wait_runtime_session_idle(self, session_id: str, *, cancelled: Callable[[], bool] | None = None) -> bool:
        return session_admission.wait_runtime_session_idle(
            self._runtime_continuation_condition, self._runtime_session_state.session_busy,
            lambda: self.turns._runtime_continuation_accepting, session_id, cancelled=cancelled,
        )

    def get_runtime_session(self, session_id: str, *, client_turn_id: str = "") -> dict[str, Any]:
        return session_runs.get_runtime_session(
            session_id, client_turn_id=client_turn_id, read_session=self._runtime_session_state.get_session,
            read_final_response=self._runtime_session_state.final_response, ledger=self._runtime_run_ledger,
        )

    def shell_session_finished(self, event: dict[str, Any]) -> None:
        result = ensure_dict(event.get("result"))
        safe_event = {
            "event": "shell_process_finished",
            "shellSessionId": str(event.get("shellSessionId") or ""),
            "status": str(event.get("status") or "unknown"),
            "exitCode": event.get("exitCode"),
            "timedOut": bool(event.get("timedOut")),
            "cancelled": bool(event.get("cancelled")),
            "terminationFailed": bool(event.get("terminationFailed")),
        }
        self.audit.append(safe_event)
        runtime_session_id = str(event.get("runtimeSessionId") or "")
        turn_id = str(event.get("turnId") or "")
        client_turn_id = str(event.get("clientTurnId") or "")
        if not (runtime_session_id or turn_id or client_turn_id):
            return
        status = (
            "cancelled"
            if safe_event["cancelled"]
            else "completed"
            if safe_event["status"] == "finished" and safe_event["exitCode"] == 0 and result.get("ok") is not False
            else "failed"
        )
        runtime_terminal_event = {
            **safe_event,
            "event": "runtime_shell_process_finished",
            "status": status,
            "sessionId": runtime_session_id,
            "turnId": turn_id,
            "clientTurnId": client_turn_id,
            **({"checkpointId": result["checkpointId"]} if result.get("checkpointId") else {}),
        }
        if isinstance(event.get("taskSeed"), dict):
            try:
                durable_terminal_event = {
                    **safe_event,
                    "runtimeSessionId": runtime_session_id,
                    **{key: event[key] for key in ("taskCompletion", "executionId") if key in event},
                    "turnId": turn_id,
                    "clientTurnId": client_turn_id,
                    "result": (
                        {
                            **summarize_owned_shell_result(result),
                            **{key: result[key] for key in (
                                "status", "commitState", "mutationStarted", "mutationApplied", "readbackVerified",
                                "readbackScope", "persistenceState", "error",
                            ) if key in result},
                            "readEvidence": planner_observations.planner_read_output_evidence("shell", event["result"]),
                        }
                        if isinstance(event.get("result"), dict)
                        else {}
                    ),
                }
                staged = self._runtime_run_ledger.stage_shell_continuation(
                    shell_session_id=safe_event["shellSessionId"],
                    task_seed=dict(event["taskSeed"]),
                    terminal_event=durable_terminal_event,
                )
                # Persist the recoverable result before publishing completion:
                # restart can dispatch pending work if either following step fails.
                self._runtime_run_ledger.append(runtime_terminal_event)
                if staged:
                    self._dispatch_runtime_shell_continuation(safe_event["shellSessionId"])
            except Exception:  # noqa: BLE001 - process completion is already terminal.
                self.audit.append(
                    {
                        "event": "runtime_shell_task_continuation_failed",
                        "shellSessionId": safe_event["shellSessionId"],
                        "status": "failed",
                    }
                )
        else:
            self._runtime_run_ledger.append(runtime_terminal_event)
