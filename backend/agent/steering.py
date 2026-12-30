"""Project steering inputs into legacy conversation history."""
import threading
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from backend.context import attachments as runtime_attachments
from backend.common.values import ensure_list
from agent_runtime_session_state import AgentRuntimeSessionState
from backend.sessions.queue import (
    AGENT_RELAY_INPUT_PREFIX,
    AgentRuntimeFollowupQueue,
    cross_session_wake_chain,
)
from typing import Any, Mapping

from agent_runtime_input import classify_steer
from agent_runtime_turn_identity import dispatch_turn_id
from backend.common.values import ensure_dict, utc_now_iso


def legacy_runtime_steer_history(item: Mapping[str, Any]) -> list[dict[str, str]]:
    source = classify_steer(str(item.get("inputId") or ""))
    now = utc_now_iso()
    entries = [{
        "role": "user" if source.is_human else "runtime",
        "text": str(item.get("message") or ""),
        **({"authorRole": source.value} if not source.is_human else {}),
        "createdAt": now,
    }]
    if answer := str(item.get("authenticatedAnswer") or ""):
        entries.append({"role": "user", "text": answer, "createdAt": now})
    return entries


def question_input_owner(
    input_id: str, read_questions, *, session_id: str, client_turn_id: str, turn_id: str = "",
) -> Mapping[str, object] | None:
    if not str(input_id).startswith("question-answer:"):
        return None
    question_id = str(input_id)[len("question-answer:"):]
    question = read_questions(include_answered=True).get(question_id, {})
    seed = ensure_dict(question.get("runtimeTaskSeed"))
    if (turn_id and question.get("runtimeContinuationStatus") == "claimed" and question.get("sessionId") == session_id
            and question.get("runtimeContinuationTurnId") == turn_id
            and question.get("runtimeContinuationClientTurnId") == client_turn_id):
        return question
    if ((question.get("blocking", True) is False or question.get("kind") == "visual_checkpoint")
            and question.get("status") == "answered"
            and seed.get("sessionId") == session_id and seed.get("clientTurnId") == client_turn_id
            and (not turn_id or dispatch_turn_id(seed) == turn_id)):
        return question
    return None


@dataclass(kw_only=True)
class RuntimeSteering:
    _lock: threading.RLock
    _runtime_followup_queue: AgentRuntimeFollowupQueue
    _runtime_session_state: AgentRuntimeSessionState

    @contextmanager
    def child_input_boundary(self):
        """Serialize mailbox handoff with turn admission, before the child registry lock."""
        with self._lock:
            yield

    def submit_runtime_steer(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = dict(params or {})
        session_id = str(params.get("session_id") or params.get("sessionId") or "").strip()
        chat_id = str(params.get("chat_id") or params.get("chatId") or "").strip()
        target_client_turn_id = str(
            params.get("target_client_turn_id")
            or params.get("targetClientTurnId")
            or ""
        ).strip()
        input_id = str(params.get("client_turn_id") or params.get("clientTurnId") or "").strip()
        message = str(params.get("message") or "").strip()
        followup_lane_id = str(params.get("lane_id") or params.get("laneId") or params.get("followupLaneId") or "").strip()
        if input_id.startswith("question-answer:"):
            result = {"accepted": False, "mode": "followup", "reason": "reserved_input_id"}
        else:
            result = self._runtime_session_state.submit_steer(
                session_id=session_id,
                chat_id=chat_id,
                target_client_turn_id=target_client_turn_id,
                input_id=input_id,
                message=message,
                plan_mode=params.get("planMode") is True,
                agent_mode=params.get("agentMode"),
                planner_route=params if params.get("agentMode") == "orchestrator" else None,
                sub_agent_route=params.get("subAgentRoute") if isinstance(params.get("subAgentRoute"), Mapping) else None,
                followup_lane_id=followup_lane_id,
                attachments=runtime_attachments.normalize_runtime_attachments(params.get("attachments")),
                reserve=lambda turn_id: self._runtime_followup_queue.enqueue(
                    session_id=followup_lane_id or session_id,
                    client_turn_id=input_id,
                    target_client_turn_id=target_client_turn_id,
                    message=message,
                    attachments=ensure_list(params.get("attachments")),
                    envelope=self._runtime_followup_envelope({**params, "runtimeSessionId": session_id}),
                    steer_turn_id=turn_id,
                ),
            )
        return {
            "ok": result.get("accepted") is True,
            **result,
            "sessionId": session_id,
            "targetClientTurnId": target_client_turn_id,
            "clientTurnId": input_id,
        }

    def _drain_runtime_steers(self, session_id: str, turn_id: str, client_turn_id: str) -> list[dict[str, Any]]:
        with self._lock:
            if self._runtime_session_state.cancel_requested(
                session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
            ):
                return []
            items = self._runtime_session_state.drain_steer(session_id=session_id, client_turn_id=client_turn_id)
            if items:
                self._runtime_followup_queue.transition_steers(
                    session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
                    draining={item["inputId"] for item in items},
                )
            return items

    def list_runtime_followups(self, *, session_id: str = "", include_terminal: bool = True) -> list[dict[str, Any]]:
        return [
            item for item in self._runtime_followup_queue.list(session_id=session_id, include_terminal=include_terminal)
            if item["status"] not in AgentRuntimeFollowupQueue.LIVE_STEER_STATES
            and (not self._is_question_followup(item) or item["status"] in {"acked", "cancelled"})
        ]

    @staticmethod
    def _runtime_followup_envelope(params: Mapping[str, Any]) -> dict[str, Any]:
        envelope = {key: params.get(key) for key in (
            "chatId", "runtimeSessionId", "provider", "model", "projectPath", "projectRoot", "projectType", "providerLabel",
        )}
        envelope.update({key: deepcopy(params[key]) for key in ("agentMode", "subAgentRoute", "thinkingLevel") if key in params})
        envelope["planMode"] = params.get("planMode") is True
        if (params.get("deliveryMode") == "trigger_turn"
                and str(params.get("clientTurnId") or "").startswith(AGENT_RELAY_INPUT_PREFIX)
                and (chain := cross_session_wake_chain(params.get("crossSessionWakeChain"),
                                                       str(envelope.get("runtimeSessionId") or "")))):
            envelope.update(crossSessionWakeChain=list(chain), deliveryMode="trigger_turn")
        return envelope

    def enqueue_runtime_followup(self, params: dict[str, Any]) -> dict[str, Any]:
        lane_id = str(params.get("sessionId") or params.get("session_id") or "")
        with self._lock:
            return self._runtime_followup_queue.enqueue(
                session_id=lane_id,
                client_turn_id=str(params.get("clientTurnId") or params.get("client_turn_id") or ""),
                target_client_turn_id=str(params.get("targetClientTurnId") or params.get("target_client_turn_id") or ""),
                message=str(params.get("message") or ""),
                attachments=params.get("attachments") if isinstance(params.get("attachments"), list) else [],
                envelope=self._runtime_followup_envelope(params),
            )

    def claim_runtime_followups(self, *, session_id: str = "", owner_id: str = "", limit: int = 8, queue_id: str = "") -> list[dict[str, Any]]:
        if not session_id:
            return []
        with self._lock:
            for item in self._runtime_followup_queue.list(session_id=session_id, include_terminal=False):
                if not self._is_question_followup(item):
                    continue
                if item["status"] == "claimed":
                    # Do not revoke a lease already held by an active caller.
                    reclaimed = self._runtime_followup_queue.claim(
                        session_id=session_id, owner_id=owner_id, queue_id=item["queueId"],
                    )
                    if not reclaimed:
                        continue
                    item = reclaimed[0]
                self._runtime_followup_queue.cancel(
                    queue_id=item["queueId"], session_id=session_id, claim_token=str(item.get("claimToken") or ""),
                )
            return self._runtime_followup_queue.claim(session_id=session_id, owner_id=owner_id, limit=limit, queue_id=queue_id)

    @staticmethod
    def _is_question_followup(item: Mapping[str, Any]) -> bool:
        return bool(item.get("questionId") or item.get("continuationSource") == "question_answered"
                    or str(item.get("clientTurnId") or "").startswith("question-answer:"))

    def release_runtime_followup(
        self, queue_id: str, session_id: str = "", claim_token: str = "", *, keep_pending: bool = False,
    ) -> bool:
        return self._runtime_followup_queue.release(
            queue_id=queue_id, session_id=session_id, claim_token=claim_token, keep_pending=keep_pending,
        )

    def ack_runtime_followup(self, queue_id: str, session_id: str = "", claim_token: str = "") -> bool:
        return self._runtime_followup_queue.ack(queue_id=queue_id, session_id=session_id, claim_token=claim_token)

    def cancel_runtime_followup(self, queue_id: str, session_id: str = "", claim_token: str = "") -> bool:
        return self._runtime_followup_queue.cancel(queue_id=queue_id, session_id=session_id, claim_token=claim_token)
