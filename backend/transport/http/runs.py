"""Desktop session, run, timeline and follow-up queue endpoints."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from fastapi import APIRouter, HTTPException

from backend.application import runtime_queue as runtime_queue_application, runtime_timeline
from backend.sessions import timeline
from backend.sessions.runs import AgentRuntimeRunLedger
from backend.tools.contracts import AgentGatewayError
from backend.transport.errors import runtime_http_error
from backend.transport.ws import DashboardEventBus
from dashboard_api_models import (
    AgentRuntimeQueueAckRequest,
    AgentRuntimeQueueCancelRequest,
    AgentRuntimeQueueClaimRequest,
    AgentRuntimeQueueRequest,
)
from runtime_queue_port import RuntimeQueuePort


@dataclass(frozen=True, slots=True)
class RuntimeRunHttpRoutes:
    session: APIRouter
    reads: APIRouter
    queue: APIRouter


def build_runs_http_routes(
    *,
    read_runtime_session: Callable[..., dict[str, Any]],
    runtime_ledger: Callable[[], AgentRuntimeRunLedger],
    live_tool_step: Callable[[], Callable[..., Any] | None],
    runtime_queue: Callable[[], RuntimeQueuePort],
    events: DashboardEventBus,
) -> RuntimeRunHttpRoutes:
    session = APIRouter()
    reads = APIRouter()
    queue = APIRouter()

    @session.get("/api/app/agent/session/{session_id}")
    def app_agent_runtime_session(session_id: str, clientTurnId: str = "") -> dict[str, Any]:
        try:
            payload = read_runtime_session(session_id, client_turn_id=clientTurnId)
            if isinstance(payload.get("response"), dict):
                return {**payload, "response": timeline._desktop_turn(payload["response"])}
            return payload
        except AgentGatewayError as exc:
            raise runtime_http_error("agent_runtime_request_failed", exc.status_code, exc) from exc

    @reads.get("/api/app/agent/runs")
    def app_agent_runtime_runs(
        limit: int = 50,
        sessionId: str = "",
        projectRoot: str = "",
        clientTurnId: str = "",
        scope: Literal["notifications"] | None = None,
    ) -> dict[str, Any]:
        return runtime_ledger().list_runs(
            limit=limit,
            session_id=sessionId,
            project_root=projectRoot,
            client_turn_id=clientTurnId,
            notification_only=scope == "notifications",
            include_details=False,
        )

    @reads.post("/api/app/agent/tool-detail")
    def app_chat_tool_detail(request: dict[str, Any]) -> dict[str, Any]:
        try:
            return runtime_timeline.read_tool_detail(
                request, runtime_ledger=runtime_ledger, live_tool_step=live_tool_step,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="Chat tool invocation is unavailable.") from exc

    @reads.get("/api/app/agent/runs/timeline")
    def app_agent_runtime_timeline(
        sessionId: str = "", clientTurnId: str = "", afterSequence: int = 0, limit: int = 200,
        chatId: str = "", itemId: str = "", projectPath: str = "", turnId: str = "",
    ) -> dict[str, Any]:
        try:
            return runtime_timeline.read_timeline(
                runtime_ledger=runtime_ledger, session_id=sessionId, client_turn_id=clientTurnId,
                after_sequence=afterSequence, limit=limit, chat_id=chatId, item_id=itemId,
                project_path=projectPath, turn_id=turnId,
            )
        except runtime_timeline.ChatTimelineNotFound as exc:
            raise runtime_http_error("agent_runtime_request_failed", 404, exc) from exc
        except AgentGatewayError as exc:
            raise runtime_http_error("agent_runtime_request_failed", exc.status_code, exc) from exc

    @reads.get("/api/app/agent/runs/detail")
    def app_agent_runtime_detail(
        sessionId: str = "", clientTurnId: str = "", turnId: str = "", runId: str = "",
    ) -> dict[str, Any]:
        try:
            return runtime_ledger().read_run_detail(
                session_id=sessionId, client_turn_id=clientTurnId, turn_id=turnId, run_id=runId,
            )
        except AgentGatewayError as exc:
            raise runtime_http_error("agent_runtime_request_failed", exc.status_code, exc) from exc

    @queue.post("/api/app/agent/runs/queue")
    async def app_agent_runtime_queue(queue_request: AgentRuntimeQueueRequest) -> dict[str, Any]:
        if not (queue_request.lane_id or queue_request.session_id):
            raise HTTPException(status_code=422, detail={"code": "queue_lane_required"})
        payload = await runtime_queue_application.submit_queue(
            queue_request, queue=runtime_queue,
            notify_queue=lambda entry: events.broadcast("agentRuntimeQueue", entry),
        )
        if payload is None:
            raise HTTPException(status_code=409, detail={"code": "queue_submission_failed"})
        return payload

    @queue.get("/api/app/agent/runs/queue")
    def app_agent_runtime_queue_list(sessionId: str = "", includeTerminal: bool = True) -> dict[str, Any]:
        items = runtime_queue().list_runtime_followups(session_id=sessionId, include_terminal=includeTerminal)
        return {"ok": True, "items": [{key: value for key, value in item.items() if key != "crossSessionWakeChain"}
                                      for item in items]}

    @queue.post("/api/app/agent/runs/queue/claim")
    def app_agent_runtime_queue_claim(request: AgentRuntimeQueueClaimRequest) -> dict[str, Any]:
        items = runtime_queue().claim_runtime_followups(session_id=request.session_id, owner_id=request.owner_id,
                                                          limit=request.limit, queue_id=request.queue_id or "")
        return {"ok": True, "items": [{key: value for key, value in item.items() if key != "crossSessionWakeChain"}
                                      for item in items]}

    @queue.post("/api/app/agent/runs/queue/{queue_id}/ack")
    def app_agent_runtime_queue_ack(queue_id: str, request: AgentRuntimeQueueAckRequest) -> dict[str, Any]:
        ok = runtime_queue().ack_runtime_followup(queue_id, request.session_id, request.claim_token)
        return {"ok": ok, "queueId": queue_id, "status": "acked" if ok else "unchanged"}

    @queue.post("/api/app/agent/runs/queue/{queue_id}/cancel")
    def app_agent_runtime_queue_cancel(queue_id: str, request: AgentRuntimeQueueCancelRequest) -> dict[str, Any]:
        ok = runtime_queue().cancel_runtime_followup(queue_id, request.session_id, request.claim_token or "")
        return {"ok": ok, "queueId": queue_id, "status": "cancelled" if ok else "unchanged"}

    return RuntimeRunHttpRoutes(session=session, reads=reads, queue=queue)
