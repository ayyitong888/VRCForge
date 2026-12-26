"""Coordinate chat persistence, runtime session cleanup and change notifications."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from backend.diagnostics.logs import DashboardLogs
from backend.external.resource_contract import McpResourceError
from backend.sessions import handoff, project_index, transcripts
from backend.tools.contracts import AgentGatewayError
from chat_resource_image import read_chat_scene_image_resource
from dashboard_api_models import ChatTranscriptsRequest, SingleChatTranscriptRequest
from memory_consolidation_sources import MemoryScope, project_scope_key
from session_handoff_chat_port import ChatPortConflict
from session_store_integrity import SessionStoreTarget


def read_request_details(query, diagnostics):
    """Resolve the durable chat before looking up its private per-request records."""
    from backend.sessions.request_details import request_details

    if not diagnostics.settings.developer_options_enabled_for_diagnostics():
        raise HTTPException(status_code=403, detail="Developer Options are required.")
    try:
        chat = handoff._load_packed_handoff_chat(query.chatId, query.projectPath)
    except ChatPortConflict as exc:
        raise HTTPException(status_code=409, detail="Chat history is not currently readable.") from exc
    if (not chat or not query.sessionId or chat.get("sessionId") != query.sessionId
            or chat.get("handoffScope") != project_index.normalize_chat_project_key(query.projectPath)
            or (query.projectPath and not chat.get("handoffScope"))):
        raise HTTPException(status_code=404, detail="Chat unavailable in this project.")
    rows = request_details(diagnostics.runtime_run_path().parent / "native-history", query.sessionId,
                           query.projectPath, query.chatId, query.clientTurnId, query.localDispatchId)
    if query.localDispatchId and not rows:
        raise HTTPException(status_code=404, detail="Request unavailable.")
    if query.export:
        if not query.localDispatchId:
            raise HTTPException(status_code=422, detail="Select a request to export.")
        rows = diagnostics.archive.redact_support_payload(rows)
    return {"requests": rows}


def read_resource_image(request, registry, read_timeline, child_turn_sessions) -> dict[str, Any]:
    if registry is None:
        raise HTTPException(status_code=503, detail="Chat image Resources are unavailable.")
    try:
        chat = handoff._load_packed_handoff_chat(request.chat_id, request.project_path)
    except ChatPortConflict as exc:
        raise HTTPException(status_code=409, detail="Chat history is not currently readable.") from exc
    if not isinstance(chat, Mapping):
        raise HTTPException(status_code=404, detail="Chat image Resource was not found in this project.")
    try:
        image = read_chat_scene_image_resource(
            registry,
            uri=request.uri,
            session_id=request.session_id,
            client_turn_id=request.client_turn_id,
            project_path=request.project_path,
            chat=chat,
            runtime_timeline_reader=read_timeline,
            child_turn_sessions=child_turn_sessions,
            load_full_chat=lambda: handoff._load_handoff_chat(request.chat_id, request.project_path),
        )
    except ChatPortConflict as exc:
        raise HTTPException(status_code=409, detail="Chat history is not currently readable.") from exc
    except (ValueError, McpResourceError) as exc:
        raise HTTPException(status_code=404, detail="Chat image Resource is unavailable.") from exc
    return {"ok": True, **image}


def read_resource_file(request, artifact_root: Callable[[], Path]) -> dict[str, Any]:
    from chat_resource_file import authorize_chat_resource_file
    try:
        chat = handoff._load_handoff_chat(request.chat_id, request.project_path)
    except ChatPortConflict as exc:
        raise HTTPException(status_code=409, detail="Chat history is not currently readable.") from exc
    if not isinstance(chat, Mapping):
        raise HTTPException(status_code=404, detail="Chat file was not found in this project.")
    try:
        result = authorize_chat_resource_file(
            path=request.path, session_id=request.session_id, client_turn_id=request.client_turn_id,
            project_path=request.project_path, chat=chat, artifact_root=artifact_root(),
        )
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=404, detail="Chat file is unavailable.") from exc
    return {"ok": True, **result}


class ChatActions:
    def __init__(self, *, sessions: Callable, cancel: Callable, idle_guard: Callable,
                 broadcast: Callable, logs: DashboardLogs, capture_memory: Callable, notify_review_changed: Callable):
        self.sessions = sessions
        self.cancel = cancel
        self.idle_guard = idle_guard
        self.broadcast = broadcast
        self.logs = logs
        self.capture_memory = capture_memory
        self.notify_review_changed = notify_review_changed

    async def discard_runtime_session(self, chat_id: str) -> dict[str, Any]:
        """Discard a runtime session after the last durable chat reference is removed."""

        session_id = chat_id.strip()
        if not session_id:
            raise HTTPException(status_code=400, detail="Runtime session id is required.")

        def has_chat_reference() -> bool:
            def referenced(target: SessionStoreTarget, *, scope: str) -> bool:
                chats, _, recovery = transcripts.load_chat_transcript_file(target, scope=scope)
                if recovery:
                    raise AgentGatewayError("Chat storage is unavailable; runtime history was kept.", status_code=409)
                return any(str(chat.get("sessionId") or "").strip() == session_id for chat in chats)

            if referenced(transcripts.chat_store_target(project_index.chat_transcripts_path(), scope="app"), scope="app"):
                return True
            _, recovery, project_paths = transcripts._scan_chat_project_index()
            if recovery:
                raise AgentGatewayError("Chat project index is unavailable; runtime history was kept.", status_code=409)
            unmounted_project = False
            for project_path in project_paths:
                try:
                    target, scope, _ = transcripts._chat_scope_target(project_path)
                except HTTPException as exc:
                    reason = exc.detail.get("reason")
                    if reason == "project_missing":
                        continue
                    if reason == "project_unmounted":
                        unmounted_project = True
                        continue
                    raise AgentGatewayError("Chat project storage is unsafe; runtime history was kept.", status_code=409) from exc
                if referenced(target, scope=scope):
                    return True
            return unmounted_project

        sessions = self.sessions()
        if sessions is not None:
            def stop_and_discard_runtime_session() -> bool:
                with transcripts.CHAT_TRANSCRIPTS_LOCK:
                    if has_chat_reference():
                        return False
                    self.cancel({"sessionId": session_id, "reason": "chat_deleted"})
                with self.idle_guard(session_id, timeout_seconds=15.0):
                    pass
                with transcripts.CHAT_TRANSCRIPTS_LOCK:
                    if has_chat_reference():
                        return False
                    with self.idle_guard(session_id, timeout_seconds=0.0):
                        sessions.discard_session(session_id)
                return True

            return {"ok": True, "removed": await asyncio.to_thread(stop_and_discard_runtime_session)}
        return {"ok": True, "removed": True}

    async def write_chat_transcripts(self, request: ChatTranscriptsRequest, defer: Callable) -> dict[str, Any]:
        async def publish(automatic_groups: list[tuple[MemoryScope, str, list[dict[str, Any]]]]) -> dict[str, int]:
            try:
                await self.broadcast("chatStorageChanged", {"source": "app", "originId": request.chat_origin_id})
            except Exception as exc:
                self.logs.emit_log("warn", "socket", "Could not broadcast committed chat storage change.", {"error": str(exc)})
            try:
                automatic_capture = await asyncio.to_thread(self.capture_memory, automatic_groups)
                if automatic_capture.get("acceptedCount") or automatic_capture.get("conflictCount"):
                    await self.notify_review_changed()
                return automatic_capture
            except Exception:
                return {}

        receipt, automatic_groups, defer_publish = await asyncio.to_thread(transcripts.commit_chat_transcripts, request)
        if automatic_groups is None:
            return receipt
        if defer_publish:
            defer(publish, automatic_groups)
            return receipt
        return {**receipt, "automaticCapture": await publish(automatic_groups)}

    async def write_single_chat(self, request: SingleChatTranscriptRequest, defer: Callable) -> dict[str, Any]:
        async def publish(chat: dict[str, Any] | None, project_path: str) -> dict[str, int]:
            try:
                await self.broadcast("chatStorageChanged", {"source": "app", "originId": request.chat_origin_id, "chatId": request.chat_id})
            except Exception as exc:
                self.logs.emit_log("warn", "socket", "Could not broadcast committed chat storage change.", {"error": str(exc)})
            if chat is None:
                return {}
            scope = MemoryScope("project", project_scope_key(project_path)) if project_path else MemoryScope("user", "user")
            try:
                automatic_capture = await asyncio.to_thread(self.capture_memory, [(scope, project_path, [chat])])
                if automatic_capture.get("acceptedCount") or automatic_capture.get("conflictCount"):
                    await self.notify_review_changed()
                return automatic_capture
            except Exception:
                return {}

        receipt, notification, defer_publish = await asyncio.to_thread(transcripts.commit_single_chat, request)
        if notification is None:
            return receipt
        if defer_publish:
            defer(publish, *notification)
            return receipt
        return {**receipt, "automaticCapture": await publish(*notification)}
