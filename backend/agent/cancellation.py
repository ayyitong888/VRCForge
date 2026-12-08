"""Stop signal admission, terminal state readback, and turn-local cancellation."""
from __future__ import annotations

from typing import Any

from agent_runtime_native_turn import NativeRuntimeTurn
from backend.common.values import ensure_dict
from backend.tools.contracts import AgentGatewayError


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
) -> tuple[tuple[str, str, str] | None, bool, bool]:
    with state_lock:
        target = sessions.mark_cancel_requested(
            session_id=session_id,
            turn_id=turn_id,
            client_turn_id=client_turn_id,
            reason=reason,
        )
        if target:
            approvals.cancel_queued_session(*target)
        exact_turn = bool(target and all(target) and sessions.dispatch_stopped(
            session_id=target[0], turn_id=target[1], client_turn_id=target[2],
        ))
        if exact_turn:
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
    return target, exact_turn, unity_write_may_have_executed


def cancel_turn_questions_at_pause(questions, sessions, session_id: str, turn_id: str, client_turn_id: str) -> None:
    """Budget pause is terminal for this turn; settle its waiting questions."""
    try:
        cancelled = questions.cancel_runtime_questions(
            session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id
        )
    except Exception:
        return
    for seed in cancelled:
        try:
            NativeRuntimeTurn.cancel_question(sessions, seed)
        except Exception:
            continue


def cancelled_runtime_plan() -> dict[str, Any]:
    return {
        "businessStatus": {"code": "cancelled", "message": "Request cancelled."},
        "planner": "runtime",
        "shellNeeded": False,
        "nextStep": "cancelled",
    }
