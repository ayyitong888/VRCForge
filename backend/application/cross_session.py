"""Durable cross-session delivery using the shared queue, handoff store and turn entry."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from threading import RLock
from typing import TYPE_CHECKING, Any

from backend.sessions import handoff as storage, history, project_index, transcripts
from cross_session_conversation_service import CrossSessionConversationError, CrossSessionConversationService
from dashboard_api_models import AgentRuntimeMessageRequest
from runtime_error_schema import runtime_error_from_exception
from session_handoff_chat_port import SessionHandoffChatPort
from session_handoff_service import SessionHandoffService


if TYPE_CHECKING:
    from agent_question_service import AgentQuestionService
    from backend.approval.recovery import AgentCheckpointRecoveryService
    from backend.approval.transactions import AgentApprovalTransactionService
    from backend.sessions.runs import AgentRuntimeRunLedger
    from runtime_queue_port import RuntimeQueuePort


@dataclass
class CrossSessionDelivery:
    runs: AgentRuntimeRunLedger
    approvals: AgentApprovalTransactionService
    questions: AgentQuestionService
    checkpoints: AgentCheckpointRecoveryService
    queue: RuntimeQueuePort
    read_session: Callable[..., dict[str, Any]]
    event_loop: Callable[[], asyncio.AbstractEventLoop | None]
    broadcast: Callable[[str, Any], None]
    unfinished_handoff: Callable[[str, str], list[dict[str, Any]]]
    execute: Callable[..., Any] = field(init=False)
    _service: CrossSessionConversationService | None = field(default=None, init=False)
    _lock: RLock = field(default_factory=RLock, init=False)

    def notify_available(self) -> None:
        if self._service is not None:
            self._service.notify_runtime_available()

    def snapshot(self, chat_id: str, session_id: str, scope: str) -> Mapping[str, Any]:
        try:
            runs = self.runs.list_runs(limit=100, session_id=session_id, project_root=scope).get("runs", [])
            approvals = self.approvals.list_approvals(include_expired=False, project_root=scope)
            questions = self.questions._project(include_answered=False).values()
        except Exception:
            return {"active_stream": True, "pending_approval": True, "pending_question": True}
        active_run = next((
            run for run in runs
            if str(run.get("status") or "").lower() in {"running", "queued", "active", "waiting_for_model", "waiting_for_approval"}
            and str(run.get("chatId") or "") in {"", chat_id}
        ), {})
        pending_approval = any(str(item.get("sessionId") or "") == session_id for item in approvals)
        pending_question = any(str(item.get("sessionId") or "") == session_id and str(item.get("status") or "pending") == "pending" for item in questions if isinstance(item, Mapping))
        return {
            "active_stream": bool(active_run),
            "active_client_turn_id": str(active_run.get("clientTurnId") or ""),
            "pending_approval": pending_approval,
            "pending_question": pending_question,
        }

    def target_busy(self, chat_id: str, session_id: str, scope: str) -> bool:
        snapshot = self.snapshot(chat_id, session_id, scope)
        return any(snapshot.get(key) for key in ("active_stream", "pending_approval", "pending_question"))

    def fork_project_checkpoint(self, chat: Mapping[str, Any], scope: str) -> str:
        if not scope or chat.get("projectType") != "unity":
            return ""
        result = self.checkpoints.list_checkpoints({"projectRoot": chat["projectPath"], "limit": 1})
        return next((str(item.get("id") or "") for item in result.get("checkpoints", [])), "")

    def service(self) -> CrossSessionConversationService:
        with self._lock:
            if self._service is None:
                self._service = CrossSessionConversationService(
                    load_chat=storage._load_handoff_chat,
                    restore_dialogue_item=history._restore_public_chat_item,
                    list_chats=storage._list_handoff_chats,
                    create_chat=storage._create_handoff_chat,
                    create_with_handoff=storage._create_chat_with_initial_handoff,
                    unfinished_handoff=self.unfinished_handoff,
                    fork_checkpoint_id=self.fork_project_checkpoint,
                    save_chat=storage._save_handoff_chat,
                    enqueue_followup=lambda params: self.queue.enqueue_runtime_followup(dict(params)),
                    list_followups=self.queue.list_runtime_followups,
                    claim_followup=self.queue.claim_runtime_followups,
                    release_followup=self.queue.release_runtime_followup,
                    target_busy=self.target_busy,
                    active_client_turn=lambda chat_id, session_id, scope: str(
                        self.snapshot(chat_id, session_id, scope).get("active_client_turn_id") or ""
                    ),
                    submit_steer=lambda params: self.queue.submit_runtime_steer(dict(params)),
                    dispatch_runtime=self.dispatch,
                    read_runtime_result=lambda session_id, client_turn_id: self.read_session(
                        session_id, client_turn_id=client_turn_id,
                    ),
                    publish_runtime=lambda _result: None,
                    notify_chat_changed=lambda: self.broadcast(
                        "chatStorageChanged", {"source": "app", "originId": "cross-session-agent"},
                    ),
                    normalize_scope=lambda value: project_index.normalize_chat_project_key(value) or str(value or "").strip().casefold(),
                )
            return self._service

    def start(self) -> None:
        self.service().start()

    def close(self) -> dict[str, Any]:
        service = self._service
        return service.shutdown(3.0) if service is not None else {"ok": True, "workerAlive": False}

    def invoke(
        self, operation: Callable[[CrossSessionConversationService, Mapping[str, Any]], dict[str, Any]],
        params: Mapping[str, Any],
    ) -> dict[str, Any]:
        try:
            return operation(self.service(), params)
        except CrossSessionConversationError as exc:
            return {"ok": False, "status": "failed",
                    "error": runtime_error_from_exception("cross_session_conversation_failed", exc, message=str(exc))}

    def dispatch(self, params: dict[str, Any]) -> Mapping[str, Any]:
        loop = self.event_loop()
        if loop is None or loop.is_closed() or not loop.is_running():
            raise CrossSessionConversationError("Dashboard runtime is not available to dispatch this message.")
        request = AgentRuntimeMessageRequest.model_validate(params)
        future = asyncio.run_coroutine_threadsafe(
            self.execute(request, human_user_message=False), loop,
        )
        return future.result()

    def handoff(self) -> SessionHandoffService:
        def make_chat_port() -> SessionHandoffChatPort:
            return SessionHandoffChatPort(
                principal_digest=storage._session_handoff_principal_digest(),
                lock=transcripts.CHAT_TRANSCRIPTS_LOCK,
                load_chat=storage._load_handoff_chat,
                save_chat=storage._save_handoff_chat,
                runtime_snapshot=self.snapshot,
                enqueue_context=storage._enqueue_handoff_context,
            )

        return storage.get_or_create_service(make_chat_port)
