"""Authenticated chat snapshots, saves and session deletion."""
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request

from backend.application import chats
from backend.sessions import transcripts
from backend.tools.contracts import AgentGatewayError
from backend.transport.errors import runtime_http_error
from chat_snapshot_transport import cached_snapshot_page, snapshot_principal_hash, snapshot_response as chat_snapshot_response
from dashboard_api_models import ChatTranscriptsRequest, SingleChatTranscriptRequest

deletion = APIRouter()
documents = APIRouter()
actions: chats.ChatActions


@deletion.delete("/api/app/agent/chats/{chat_id}")
async def app_delete_agent_chat(chat_id: str) -> dict[str, Any]:
    """Discard a runtime session after the last durable chat reference is removed."""
    try:
        return await actions.discard_runtime_session(chat_id)
    except AgentGatewayError as exc:
        raise runtime_http_error("agent_runtime_request_failed", exc.status_code, exc) from exc


@documents.get("/api/app/chats")
def read_chat_transcripts(request: Request) -> dict[str, Any]:
    # Continuations may reuse only the immutable page-0 bytes for this
    # authenticated principal and requested project scope. A miss deliberately
    # falls through to the existing full read/build path, preserving its 409
    # digest-change behavior and avoiding any cache dependency for ordinary GETs.
    requested_project_paths = request.query_params.getlist("projectPath")
    raw_headers = request.scope.get("headers") or []
    authorization = ""
    for raw_name, raw_value in raw_headers:
        if bytes(raw_name).lower() == b"authorization":
            authorization = bytes(raw_value).decode("latin-1")
            break
    catalog = request.query_params.get("catalog") == "1"
    selected_chat_id = request.query_params.get("chatId", "")
    selected_project_path = request.query_params.get("chatProjectPath", "")
    before = request.query_params.get("before")
    full = request.query_params.get("full") == "1"
    owner = request.query_params.get("owner") == "1"
    owner_items = ()
    if owner and request.query_params.get("ownerItems"):
        try:
            ids = json.loads(request.query_params["ownerItems"])
            if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
                raise ValueError
            owner_items = tuple(ids)
        except (ValueError, RecursionError) as exc:
            raise HTTPException(status_code=422, detail={"code": "invalid_chat_item_ids"}) from exc
    context = request.query_params.get("context") == "1"
    principal_hash = snapshot_principal_hash(
        json.dumps([authorization, catalog, selected_chat_id, selected_project_path, before, full, owner, context, owner_items])
        if catalog or selected_chat_id else authorization
    )
    cache_context = (principal_hash, requested_project_paths)
    if request.query_params.get("snapshotPage") == "1":
        try:
            continuation_offset = int(request.query_params.get("textOffset", "0"))
        except (TypeError, ValueError):
            continuation_offset = 0
        if continuation_offset > 0 and request.query_params.get("snapshotDigest"):
            cached_page = cached_snapshot_page(
                text_offset=continuation_offset,
                snapshot_digest=request.query_params.get("snapshotDigest", ""),
                principal_hash=principal_hash,
                project_paths=requested_project_paths,
            )
            if cached_page is not None:
                return cached_page

    if catalog or selected_chat_id:
        with transcripts.CHAT_TRANSCRIPTS_LOCK:
            snapshot = transcripts.read_chat_catalog(requested_project_paths) if catalog else transcripts.read_single_chat(
                selected_chat_id, selected_project_path, before=before, full=full, owner=owner, context=context,
                owner_items=owner_items,
            )
        return chat_snapshot_response(snapshot, request.query_params, cache_context=cache_context)

    snapshot = transcripts.read_full_snapshot(requested_project_paths)
    return chat_snapshot_response(snapshot, request.query_params, cache_context=cache_context)


@documents.post("/api/app/chats")
async def write_chat_transcripts(request: ChatTranscriptsRequest, background_tasks: BackgroundTasks) -> dict[str, Any]:
    return await actions.write_chat_transcripts(request, background_tasks.add_task)


@documents.post("/api/app/chats/single")
async def write_single_chat(request: SingleChatTranscriptRequest, background_tasks: BackgroundTasks) -> dict[str, Any]:
    return await actions.write_single_chat(request, background_tasks.add_task)
