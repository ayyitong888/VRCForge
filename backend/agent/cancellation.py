"""Stop signal admission, terminal state readback, and turn-local cancellation."""
from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from typing import Callable, TYPE_CHECKING
from agent_shell_service import AgentShellService
from agent_task_loop import stopped_shell_receipt
from backend.agent.events import cancel_requested_event
from backend.desktop import shell as desktop_shell
from agent_question_service import AgentQuestionService
from desktop_computer_use_service import DesktopComputerUseService
from agent_runtime_session_state import AgentRuntimeSessionState
from backend.sessions.queue import AgentRuntimeFollowupQueue
from backend.sessions.runs import AgentRuntimeRunLedger
from backend.sessions.turn_history import without_dialogue
from typing import Any

from agent_runtime_native_turn import NativeRuntimeTurn
from agent_runtime_event_projection import project_runtime_turn_event
from backend.common.values import ensure_dict
from backend.tools.contracts import AgentGatewayError
from backend.unity.build import stop_build_test

if TYPE_CHECKING:
    from backend.approval.transactions import AgentApprovalTransactionService


def terminal_cancel_response(
    state_lock, sessions, runs, *, session_id: str, turn_id: str, client_turn_id: str,
) -> dict[str, Any] | None:
    target_id = turn_id or client_turn_id
    terminal_statuses = {"completed", "cancelled", "failed", "denied", "interrupted"}
    live_turn = False
    terminal_payload: dict[str, Any] | None = None
    with state_lock:
        if target_id:
            live_turn = sessions.has_live_turn(
                session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
            )
            if not live_turn and session_id and client_turn_id:
                final = sessions.final_response(
                    session_id=session_id, client_turn_id=client_turn_id,
                )
                if final.get("status") == "missing" and not turn_id:
                    saved = runs.read_terminal_continuation(session_id=session_id, client_turn_id=client_turn_id)
                    if saved and ensure_dict(saved.get("plan")).get("nextStep") == "cancelled":
                        final = {"status": "completed", "response": saved}
                if final.get("status") in {"completed", "failed"}:
                    resp = ensure_dict(final.get("response"))
                    resp_turn_id = str(resp.get("turnId") or resp.get("turn_id") or "").strip()
                    if not turn_id or (resp_turn_id and resp_turn_id == turn_id):
                        resp_status = str(resp.get("status") or "").strip().lower()
                        next_step = str(ensure_dict(resp.get("plan")).get("nextStep") or "").strip().lower()
                        blocked_or_parked = (
                            resp_status in {"blocked", "parked"}
                            or next_step in {"waiting_for_tool", "pending_approval", "needs_user_action"}
                        )
                        if not blocked_or_parked:
                            terminal_status = (
                                "cancelled" if next_step == "cancelled"
                                else resp_status if resp_status in terminal_statuses
                                else str(final["status"])
                            )
                            terminal_payload = {
                                "ok": True,
                                "status": terminal_status,
                                "alreadyTerminal": True,
                                "dispatchStopped": True,
                                "unityWriteMayHaveExecuted": bool(resp.get("unityWriteMayHaveExecuted")),
                                "sessionId": session_id,
                                "turnId": resp_turn_id or turn_id,
                                "clientTurnId": client_turn_id,
                            }
    if terminal_payload is not None:
        return terminal_payload
    if target_id and not live_turn and session_id and client_turn_id and turn_id:
        try:
            detail = runs.read_run_detail(
                session_id=session_id, client_turn_id=client_turn_id, turn_id=turn_id,
            )
        except AgentGatewayError:
            detail = None
        run = ensure_dict(ensure_dict(detail).get("run"))
        run_status = str(run.get("status") or "").strip().lower()
        if run.get("event") == "runtime_turn_completed" and run_status in terminal_statuses:
            return {
                "ok": True,
                "status": run_status,
                "alreadyTerminal": True,
                "dispatchStopped": True,
                "unityWriteMayHaveExecuted": bool(run.get("unityWriteMayHaveExecuted")),
                "sessionId": session_id,
                "turnId": turn_id,
                "clientTurnId": client_turn_id,
            }
    return None


def mark_runtime_stop(
    state_lock, sessions, approvals, followups, *, session_id: str, turn_id: str, client_turn_id: str, reason: str,
) -> tuple[tuple[str, str, str] | None, bool, bool, bool]:
    with state_lock:
        already_stopped = sessions.dispatch_stopped(session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id)
        target = sessions.mark_cancel_requested(
            session_id=session_id,
            turn_id=turn_id,
            client_turn_id=client_turn_id,
            reason=reason,
        )
        if target and not already_stopped:
            approvals.cancel_queued_session(*target)
        exact_turn = bool(target and all(target) and sessions.dispatch_stopped(
            session_id=target[0], turn_id=target[1], client_turn_id=target[2],
        ))
        if exact_turn and not already_stopped:
            try:
                followups.transition_steers(
                    session_id=target[0], turn_id=target[1], client_turn_id=target[2], stopping=True,
                )
            except OSError:
                # Stop remains authoritative in the current process. The
                # terminal handoff retries the durable queue transition.
                pass
        unity_write_may_have_executed = bool(exact_turn and sessions.core_write_admitted(
            session_id=target[0], turn_id=target[1], client_turn_id=target[2],
        ))
    return target, exact_turn, unity_write_may_have_executed, already_stopped and exact_turn


def cancel_turn_questions_at_pause(questions, sessions, session_id: str, turn_id: str, client_turn_id: str) -> None:
    """Close unanswered cards at the budget limit. Saved answers keep their own handoff."""
    try:
        cancelled = questions.cancel_runtime_questions(
            session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id, pending_only=True,
        )
    except Exception:
        return
    for seed in cancelled:
        try:
            NativeRuntimeTurn.cancel_question(sessions, seed)
        except Exception:
            continue


def cancelled_runtime_plan(*, task_id: str = "") -> dict[str, Any]:
    plan = {
        "businessStatus": {"code": "cancelled", "message": "Request cancelled."},
        "planner": "runtime",
        "shellNeeded": False,
        "nextStep": "cancelled",
    }
    if task_id:
        plan.update(reply="", summary="", task={"taskId": task_id, "status": "cancelled"})
    return plan


@dataclass
class RuntimeLoopStop:
    sessions: AgentRuntimeSessionState
    identity: dict[str, str]
    parent_reason: str | None
    steps: list
    observations: list
    reason: str | None = None

    def take(self) -> bool:
        if self.reason is None:
            self.reason = self.sessions.consume_cancel_reason(**self.identity) or self.parent_reason
        return self.reason is not None

    def returned_tool(self, payload: dict[str, Any], *, kind: str, tool: str) -> bool:
        if not self.sessions.cancel_requested(**self.identity) or not self.take():
            return False
        # Settle dispatched calls using their actual receipt without applying
        # the late result to the task, result snapshots, or live timeline.
        receipt = {"kind": kind, "tool": tool, **{
            key: payload[key] for key in ("status", "result", "outcome", "error") if key in payload
        }}
        self.steps.append({"index": len(self.steps), **receipt})
        self.observations.append(receipt)
        return True

    def claim_completion(self) -> bool:
        reason = self.sessions.close_turn_dispatch(**self.identity)
        if reason and self.reason is None:
            self.reason = reason
            return True
        return False


@dataclass(kw_only=True)
class TurnCancellation:
    _lock: threading.RLock
    _runtime_session_state: AgentRuntimeSessionState
    _runtime_run_ledger: AgentRuntimeRunLedger
    _runtime_followup_queue: AgentRuntimeFollowupQueue
    _runtime_continuation_condition: threading.Condition
    _desktop: DesktopComputerUseService
    questions: AgentQuestionService
    approval_transactions: AgentApprovalTransactionService
    shell: AgentShellService
    _runtime_subagent_active_parent_task_ids: Callable | None
    _runtime_subagent_cancel_task: Callable | None
    publish_question_update: Callable[[str], None]

    def require_parent_continuation_open(self, parent: tuple[str, str, str] | None) -> None:
        if parent is None:
            return
        session_id, turn_id, client_turn_id = parent
        receipt = self._runtime_run_ledger.read_terminal_continuation(
            session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id, include_parked=True,
        )
        if receipt and receipt.get("status") == "interrupted" and receipt.get("dispatchStopped"):
            raise AgentGatewayError(
                "This continuation belongs to a stopped turn.", status_code=409,
                cause_code="runtime_parent_interrupted",
            )

    def settle_before_execution(
        self, session_id: str, turn_id: str, client_turn_id: str, lineage: dict[str, str],
        reason: str = "", task_id: str = "",
    ) -> dict[str, Any]:
        plan = cancelled_runtime_plan(task_id=task_id)
        response = {
            "sessionId": session_id, "clientTurnId": client_turn_id, "turnId": turn_id,
            "continuationSource": "foreground_completed", **lineage,
            "status": "cancelled", "dispatchStopped": True, "unityWriteMayHaveExecuted": False,
            **({"cancellationReason": reason} if reason else {}),
            "plan": plan, **({"task": plan["task"]} if task_id else {}),
        }
        self._runtime_run_ledger.append({
            **response, "event": "runtime_turn_completed", "stepCount": 0,
            "continuationEvent": project_runtime_turn_event(response),
        })
        return {"ok": True, "observe": {}, "steps": [], "timeline": [], **response}

    def _interrupt_waiting_turn(
        self, session_id: str, turn_id: str, client_turn_id: str, reason: str,
    ) -> dict[str, Any] | None:
        if not all((session_id, turn_id, client_turn_id)) or self._runtime_session_state.owns_turn(
            session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
        ):
            return None
        try:
            detail = self._runtime_run_ledger.read_run_detail(
                session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
            )
        except AgentGatewayError as exc:
            if exc.status_code != 404:
                raise
            return None
        run = ensure_dict(detail.get("run"))
        receipt = ensure_dict(run.get("continuationEvent"))
        plan = ensure_dict(receipt.get("plan"))
        code = ensure_dict(plan.get("businessStatus")).get("code")
        if run.get("status") not in {"blocked", "parked"} or (
            plan.get("nextStep") != "waiting_for_tool" and code not in {
                "write_readback_pending", "tool_poll_required", "tool_observation_unavailable", "tool_poll_timeout",
            }
        ):
            return None
        write_may_have_executed = bool(run.get("unityWriteMayHaveExecuted")) or code == "write_readback_pending"
        response = {
            **receipt, "sessionId": session_id, "turnId": turn_id, "clientTurnId": client_turn_id,
            "continuationSource": "foreground_interrupted", "status": "interrupted",
            "timeline": without_dialogue(receipt.get("timeline") or []),
            "dispatchStopped": True, "unityWriteMayHaveExecuted": write_may_have_executed,
            "plan": {
                "planner": "runtime", "nextStep": "interrupted",
                "businessStatus": {"code": "interrupted", "message": "The turn was stopped."},
                "taskCompletion": {"status": "interrupted"},
            },
        }
        event = self._runtime_run_ledger.append({
            "event": "runtime_turn_completed", "status": "interrupted", "dispatchStopped": True,
            "unityWriteMayHaveExecuted": write_may_have_executed, "reason": reason, "cancellationReason": reason,
            "sessionId": session_id, "turnId": turn_id, "clientTurnId": client_turn_id,
            "continuationEvent": project_runtime_turn_event(response),
        })
        self._runtime_session_state.stop_child_continuations((session_id, turn_id, client_turn_id), reason)
        self.approval_transactions.cancel_queued_session(session_id, turn_id, client_turn_id)
        self._runtime_session_state.record_final_response(
            session_id=session_id, client_turn_id=client_turn_id, status="completed", response=response,
        )
        return event

    def try_signal_owned_stop(self, params: dict[str, Any], *, defer_cleanup: Callable[..., Any]) -> dict[str, Any] | None:
        session_id, turn_id, client_turn_id, reason = self._stop_identity(params)
        if not (session_id and client_turn_id):
            return None
        stopped = self._runtime_session_state.signal_owned_stop(
            session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id, reason=reason,
        )
        if stopped is None:
            return None
        turn_id, first, write_may_have_executed, waiting_for_step = stopped
        event = cancel_requested_event(session_id, turn_id, client_turn_id, reason, write_admitted=write_may_have_executed)
        if waiting_for_step:
            event["waitingForStep"] = True
        if first:
            defer_cleanup(self._finish_owned_stop, event)
        return {
            "ok": True, "status": "cancel_requested", "dispatchStopped": True,
            "sessionId": session_id, "turnId": turn_id, "clientTurnId": client_turn_id,
            "unityWriteMayHaveExecuted": write_may_have_executed,
            "waitingForStep": waiting_for_step,
        }

    def _finish_owned_stop(self, event: dict[str, Any]) -> None:
        session_id, turn_id, client_turn_id = event["sessionId"], event["turnId"], event["clientTurnId"]
        self._runtime_run_ledger.append(event)
        self.approval_transactions.cancel_queued_session(session_id, turn_id, client_turn_id)
        try:
            self._runtime_followup_queue.transition_steers(
                session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id, stopping=True,
            )
        except OSError:
            # The cancelled turn also finalizes its own accepted steers.
            pass
        with self._runtime_continuation_condition:
            self._runtime_continuation_condition.notify_all()
        self._cancel_runtime_owned_work(session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
                                        reason=event["reason"], stop_event=event)

    @staticmethod
    def _stop_identity(params: dict[str, Any]) -> tuple[str, str, str, str]:
        return (
            str(params.get("session_id") or params.get("sessionId") or "").strip(),
            str(params.get("turn_id") or params.get("turnId") or "").strip(),
            str(params.get("client_turn_id") or params.get("clientTurnId") or "").strip(),
            str(params.get("reason") or "user_stop").strip()[:200] or "user_stop",
        )

    def request_runtime_cancel(
        self, params: dict[str, Any] | None = None, *, defer_cleanup: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        params = params or {}
        session_id, turn_id, client_turn_id, reason = self._stop_identity(params)
        target_id = turn_id or client_turn_id
        if not target_id and not session_id:
            raise AgentGatewayError("turnId, clientTurnId, or sessionId is required.", status_code=400)
        if not turn_id and session_id and ":question:" in client_turn_id and self.questions.cancel_queued_runtime_continuation(
            session_id=session_id, client_turn_id=client_turn_id,
        ):
            question_id = self.questions.find_continuation_question_id(
                session_id=session_id, client_turn_id=client_turn_id,
            )
            if question_id:
                self.publish_question_update(question_id)
            with self._runtime_continuation_condition:
                self._runtime_continuation_condition.notify_all()
            return {"ok": True, "status": "cancelled", "sessionId": session_id,
                    "clientTurnId": client_turn_id, "dispatchStopped": True}
        event = None
        interrupted = None
        with self._runtime_continuation_condition:
            terminal = terminal_cancel_response(
                self._lock, self._runtime_session_state, self._runtime_run_ledger,
                session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
            )
            if terminal is None:
                interrupted = self._interrupt_waiting_turn(session_id, turn_id, client_turn_id, reason)
            if terminal is None and interrupted is None:
                target, exact_turn, unity_write_may_have_executed, already_stopped = mark_runtime_stop(
                    self._lock, self._runtime_session_state, self.approval_transactions, self._runtime_followup_queue,
                    session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id, reason=reason,
                )
                if target is None:
                    raise AgentGatewayError("The runtime cancellation identity does not match one active turn.", status_code=409)
                session_id, turn_id, client_turn_id = target
                if already_stopped:
                    return {"ok": True, "status": "cancel_requested", "dispatchStopped": True,
                            "unityWriteMayHaveExecuted": unity_write_may_have_executed}
                if exact_turn:
                    event = self._runtime_run_ledger.append(cancel_requested_event(
                        session_id, turn_id, client_turn_id, reason, write_admitted=unity_write_may_have_executed,
                    ))
            self._runtime_continuation_condition.notify_all()
        if terminal is not None:
            # A background read can outlive a successful reply. Stop only
            # descendants of the resolved turn, outside the admission lock.
            if session_id and terminal["turnId"] and client_turn_id:
                terminal.update(self.cancel_runtime_subagents(
                    session_id=session_id, turn_id=terminal["turnId"], client_turn_id=client_turn_id,
                ))
            return terminal
        if interrupted is not None:
            continuation = ensure_dict(interrupted.get("continuationEvent"))
            project_root = continuation.get("projectRoot")
            unity_stop = (stop_build_test(project_root, session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id)
                          if project_root and interrupted.get("unityWriteMayHaveExecuted") else {"unityStopRequested": False})
            cleanup = defer_cleanup or (lambda work, **kwargs: work(**kwargs))
            receipt = cleanup(self._cancel_runtime_owned_work, session_id=session_id, turn_id=turn_id,
                              client_turn_id=client_turn_id, reason=reason, stop_event=interrupted)
            return {**(receipt if defer_cleanup is None else {}),
                    "ok": True, "status": "interrupted", "dispatchStopped": True,
                    "unityWriteMayHaveExecuted": interrupted.get("unityWriteMayHaveExecuted"),
                    **unity_stop,
                    "sessionId": session_id, "turnId": turn_id, "clientTurnId": client_turn_id,
                    "continuationEvent": continuation}
        # Before admission the client identity reserves only its own stop.
        # There is no worker or tool result to clean up at this point.
        if defer_cleanup is not None and session_id and client_turn_id and not turn_id:
            return {"ok": True, "status": "cancel_requested", "dispatchStopped": True,
                    "unityWriteMayHaveExecuted": False}
        if event is not None and defer_cleanup is not None:
            defer_cleanup(self._cancel_runtime_owned_work, session_id=session_id, turn_id=turn_id,
                          client_turn_id=client_turn_id, reason=reason, stop_event=event)
            return {"ok": True, "status": "cancel_requested", "event": event, "dispatchStopped": True,
                    "unityWriteMayHaveExecuted": unity_write_may_have_executed}
        return self._cancel_runtime_owned_work(
            session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id, reason=reason, stop_event=event,
        )

    def settle_stopped_shell(self, row: dict[str, Any]) -> None:
        seed = ensure_dict(row.get("continuationTaskSeed"))
        event = ensure_dict(row.get("continuationTerminalEvent"))
        call_id = seed.get("_nativeCallId")
        session_id = seed.get("sessionId")
        if not call_id or not session_id or session_id != row.get("sessionId"):
            return
        snapshot = ensure_dict(seed.get("_nativeConversation"))
        if ref := ensure_dict(seed.get("_nativeConversationRef")):
            snapshot = self._runtime_session_state.frozen_native_conversation(ref) or {}
        if not snapshot or not event:
            return
        self._runtime_session_state.settle_stopped_dispatch(
            session_id, binding=snapshot["binding"], turn_id=snapshot["turnId"], call_id=call_id,
            content=json.dumps(stopped_shell_receipt(event), ensure_ascii=False),
        )

    def _cancel_runtime_owned_work(
        self, *, session_id: str, turn_id: str, client_turn_id: str, reason: str,
        stop_event: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # Internal task cleanup also owns resources after its runtime turn ended.
        # Public Stop must first validate the active identity in request_runtime_cancel.
        session_wide = bool(session_id and not (turn_id or client_turn_id))
        resolved_session_id, resolved_turn_id, resolved_client_turn_id = session_id, turn_id, client_turn_id
        if not session_wide and not (session_id and turn_id and client_turn_id):
            matching = [
                run for run in self._runtime_run_ledger.list_runs(limit=200, session_id=session_id,
                                                                 client_turn_id=client_turn_id).get("runs", [])
                if run.get("sessionId") and run.get("turnId") and run.get("clientTurnId")
                and (not session_id or run["sessionId"] == session_id)
                and (not turn_id or run["turnId"] == turn_id)
                and (not client_turn_id or run["clientTurnId"] == client_turn_id)
            ]
            if len(matching) == 1:
                owner = matching[0]
                resolved_session_id, resolved_turn_id, resolved_client_turn_id = (
                    owner["sessionId"], owner["turnId"], owner["clientTurnId"],
                )
        runtime_scope_known = session_wide or bool(resolved_session_id and resolved_turn_id and resolved_client_turn_id)
        unity_stop = {}
        if (stop_event and stop_event.get("event") == "runtime_turn_cancel_requested"
                and stop_event.get("unityWriteMayHaveExecuted") and all((session_id, turn_id, client_turn_id))):
            # Stop was acknowledged before this deferred cleanup. The Core checks the active job owner.
            starts = self._runtime_run_ledger.read_events(
                session_id=session_id, client_turn_id=client_turn_id, limit=1, contains="runtime_turn_started",
                predicate=lambda row: row.get("event") == "runtime_turn_started" and row.get("turnId") == turn_id,
            )
            if starts and starts[0].get("projectRoot"):
                unity_stop = stop_build_test(starts[0]["projectRoot"], session_id=session_id,
                                             turn_id=turn_id, client_turn_id=client_turn_id)
        if runtime_scope_known:
            for continuation in self._runtime_run_ledger.shell_continuation_states(limit=0):
                if continuation.get("shellContinuationState") != "pending":
                    continue
                if (continuation.get("sessionId") != resolved_session_id
                        or (not session_wide and (continuation.get("turnId") != resolved_turn_id
                            or continuation.get("clientTurnId") != resolved_client_turn_id))):
                    continue
                if self._runtime_run_ledger.cancel_pending_shell_continuation(continuation["shellSessionId"], reason="user_stop"):
                    self.settle_stopped_shell(continuation)
            cancelled_question_seeds = self.questions.cancel_runtime_questions(
                session_id=resolved_session_id, turn_id=resolved_turn_id, client_turn_id=resolved_client_turn_id,
            )
            for seed in cancelled_question_seeds:
                NativeRuntimeTurn.cancel_question(self._runtime_session_state, seed)
        event = cancel_requested_event(resolved_session_id, resolved_turn_id, resolved_client_turn_id, reason)
        if stop_event is not None:
            event.update({key: stop_event[key] for key in ("dispatchStopped", "unityWriteMayHaveExecuted") if key in stop_event})
        cancelled_desktop_action_ids: list[str] = []
        cancelled_shell_session_ids: list[str] = []
        shell_owner_ids: set[str] = set()
        if runtime_scope_known and resolved_turn_id:
            shell_owner_ids.add(
                desktop_shell.runtime_shell_owner(resolved_turn_id, resolved_client_turn_id, resolved_session_id)
            )
        elif session_wide:
            shell_owner_ids.add(resolved_session_id)
            shell_owner_ids.add(desktop_shell.runtime_shell_owner("", "", resolved_session_id))
            for run in self._runtime_run_ledger.list_runs(limit=200).get("runs", []):
                if str(run.get("sessionId") or "") != resolved_session_id:
                    continue
                run_turn_id = str(run.get("turnId") or "")
                run_client_turn_id = str(run.get("clientTurnId") or "")
                shell_owner_ids.add(
                    desktop_shell.runtime_shell_owner(run_turn_id, run_client_turn_id, resolved_session_id)
                )
        for shell_owner_id in shell_owner_ids:
            cancelled_shell_session_ids.extend(self.shell.cancel_owner(shell_owner_id))
        actions = self._desktop.list_active_desktop_actions(limit=32).get("actions", [])
        desktop_turn_actions = [
            action for action in actions
            if resolved_client_turn_id and str(action.get("clientTurnId") or "") == resolved_client_turn_id
            and (not resolved_session_id or str(action.get("sessionId") or "") == resolved_session_id)
            and (not resolved_turn_id or str(action.get("turnId") or "") == resolved_turn_id)
        ]
        # A legacy client-only Stop may reach a standalone action with no
        # runtime row. Require a single ownership scope before cancelling it.
        if not runtime_scope_known and len({
            (str(action.get("sessionId") or ""), str(action.get("turnId") or ""))
            for action in actions if str(action.get("clientTurnId") or "") == resolved_client_turn_id
        }) > 1:
            desktop_turn_actions = []
        desktop_turn_action_ids = {str(action.get("actionId") or "") for action in desktop_turn_actions}
        for action in actions:
            action_id = str(action.get("actionId") or "")
            same_turn = action_id in desktop_turn_action_ids
            same_session = session_wide and str(action.get("sessionId") or "") == session_id
            if not action_id or not (same_turn or same_session):
                continue
            try:
                self._desktop.request_desktop_action_cancel(action_id, {"reason": reason})
                cancelled_desktop_action_ids.append(action_id)
            except AgentGatewayError:
                continue
        subagent_cancel_result = self.cancel_runtime_subagents(
            session_id=resolved_session_id if runtime_scope_known else "",
            turn_id=resolved_turn_id,
            client_turn_id=resolved_client_turn_id,
        )
        # An idle browser can wait for its owned process to exit. Signal the
        # rest of the turn's work before doing that synchronous teardown.
        if runtime_scope_known and resolved_session_id and resolved_client_turn_id:
            self._desktop.browser.cancel_owner(resolved_session_id, resolved_client_turn_id)
        if cancelled_desktop_action_ids:
            event["cancelledDesktopActionIds"] = cancelled_desktop_action_ids
        if cancelled_shell_session_ids:
            event["cancelledShellSessionIds"] = cancelled_shell_session_ids
        event.update({key: value for key, value in subagent_cancel_result.items() if value})
        if subagent_cancel_result["cancelledSubAgentTaskIds"] and not subagent_cancel_result["subAgentCancelPartialFailure"]:
            event.setdefault("dispatchStopped", True)
        event.update(unity_stop)
        if stop_event is None or unity_stop or any(key.endswith("Ids") or key.startswith("subAgent") for key in event):
            self._runtime_run_ledger.append(event)
        return {
            "ok": True,
            "status": "cancel_requested",
            "event": event, **unity_stop,
            **{key: event[key] for key in ("dispatchStopped", "unityWriteMayHaveExecuted") if key in event},
            "cancelledDesktopActionIds": cancelled_desktop_action_ids,
            "cancelledShellSessionIds": cancelled_shell_session_ids,
            **subagent_cancel_result,
        }

    def cancel_runtime_subagents(
        self,
        *,
        session_id: str,
        turn_id: str,
        client_turn_id: str,
    ) -> dict[str, Any]:
        active_parent_task_ids = self._runtime_subagent_active_parent_task_ids
        cancel_task = self._runtime_subagent_cancel_task
        result: dict[str, Any] = {
            "cancelledSubAgentTaskIds": [],
            "failedSubAgentTaskIds": [],
            "subAgentLookupFailed": False, "subAgentCancelPartialFailure": False,
        }
        if not session_id or not callable(active_parent_task_ids) or not callable(cancel_task):
            return result
        try:
            task_ids = active_parent_task_ids(
                session_id, parent_turn_id=turn_id, parent_client_turn_id=client_turn_id,
            )
        except Exception:
            result["subAgentLookupFailed"] = result["subAgentCancelPartialFailure"] = True
            return result
        if not isinstance(task_ids, list):
            result["subAgentLookupFailed"] = result["subAgentCancelPartialFailure"] = True
            return result
        for task_id in task_ids:
            try:
                cancel_result = cancel_task(task_id)
            except Exception:
                result["failedSubAgentTaskIds"].append(task_id)
                continue
            if isinstance(cancel_result, dict) and cancel_result.get("ok") is False:
                result["failedSubAgentTaskIds"].append(task_id)
                continue
            result["cancelledSubAgentTaskIds"].append(task_id)
        result["subAgentCancelPartialFailure"] = bool(result["failedSubAgentTaskIds"])
        return result
