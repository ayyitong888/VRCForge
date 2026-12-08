"""App and bearer runtime HTTP entry points."""
from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request

from agent_harness_journey import JourneyReceiptError
from backend.application.compaction import ManualCompaction
from backend.application.turns import AppTurns, TurnRequestError, agent_runtime_request_payload
from backend.sessions import timeline as run_timeline
from backend.tools.contracts import AgentGatewayError
from backend.transport.errors import runtime_http_error
from dashboard_api_models import (
    AgentCompactRequest,
    AgentHarnessJourneyReceiptRequest,
    AgentRuntimeCancelRequest,
    AgentRuntimeMessageRequest,
)


continuations = APIRouter()
messages = APIRouter()
compaction = APIRouter()
cancellation = APIRouter()
external = APIRouter()

turns: AppTurns
manual_compaction: ManualCompaction
authenticate_agent_request: Callable



@continuations.get("/api/app/runtime/continuations")
def read_app_runtime_continuations() -> list[dict[str, Any]]:
    return [run_timeline._desktop_turn(turn) for turn in turns.runs.list_runtime_continuations(limit=64)]


@messages.post("/api/app/agent/message")
async def app_agent_runtime_message(runtime_request: AgentRuntimeMessageRequest) -> dict[str, Any]:
    try:
        payload = await turns.execute(
            runtime_request, human_user_message=True, browser_available=True, desktop_foreground=True,
        )
    except TurnRequestError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    return run_timeline._desktop_turn(payload)


@messages.post("/api/app/agent/harness/journey")
async def issue_agent_harness_journey(
    runtime_request: AgentRuntimeMessageRequest,
) -> dict[str, Any]:
    """Run one explicit App-owned task and return only a short-lived safe receipt."""

    try:
        return await turns.issue_journey(runtime_request)
    except TurnRequestError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@messages.post("/api/app/agent/harness/journey/verify")
def verify_agent_harness_journey(
    request: AgentHarnessJourneyReceiptRequest,
) -> dict[str, Any]:
    """Consume one process-owned journey receipt and return its safe projection."""

    try:
        journey = turns.completion.authority.verify(request.receipt)
    except JourneyReceiptError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    return {"ok": True, "journey": journey}


@compaction.post("/api/app/agent/compact")
def app_agent_compact(request: AgentCompactRequest) -> dict[str, Any]:
    try:
        return manual_compaction.compact(request)
    except TurnRequestError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@cancellation.post("/api/app/agent/runs/cancel")
async def app_agent_runtime_cancel(
    cancel_request: AgentRuntimeCancelRequest, background_tasks: BackgroundTasks,
) -> dict[str, Any]:
    try:
        return await turns.cancel(cancel_request, background_tasks.add_task)
    except TurnRequestError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@external.post("/api/agent/runtime/message")
def agent_runtime_message(request: Request, runtime_request: AgentRuntimeMessageRequest) -> dict[str, Any]:
    authenticate_agent_request(request, allow_disabled=False)
    try:
        return turns.engine.run_turn(
            {**agent_runtime_request_payload(runtime_request), "_runtimeExternalAgent": True},
            agent_name=runtime_request.agent_name,
        )
    except AgentGatewayError as exc:
        raise runtime_http_error("agent_runtime_request_failed", exc.status_code, exc) from exc


@external.get("/api/agent/runtime/session/{session_id}")
def agent_runtime_session(session_id: str, request: Request) -> dict[str, Any]:
    authenticate_agent_request(request, allow_disabled=False)
    try:
        return turns.read_session(session_id)
    except AgentGatewayError as exc:
        raise runtime_http_error("agent_runtime_request_failed", exc.status_code, exc) from exc
