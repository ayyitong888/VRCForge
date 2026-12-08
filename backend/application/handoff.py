"""App-level conversation forks and handoff reads."""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from backend.application.cross_session import CrossSessionDelivery
from backend.application import projects as projects_application
from backend.sessions import handoff, project_index
from backend.workspace import projects as workspace_projects
from dashboard_api_models import SessionHandoffSendRequest
from session_handoff import SessionHandoffError
from cross_session_conversation_service import CrossSessionConversationError
from session_handoff_chat_port import ChatPortConflict


if TYPE_CHECKING:
    from backend.memory.instructions import UserInstructions


class HandoffForkConflict(RuntimeError):
    pass


def conversation_context(source: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "chatId": source["id"], "sessionId": source.get("sessionId") or "",
        "clientTurnId": secrets.token_hex(12), "actionId": "app-conversation",
        "projectRoot": source.get("projectPath") or "", "projectType": source.get("projectType"),
        "handoffSource": "user",
    }


class HandoffUnavailable(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code


@dataclass
class HandoffActions:
    instructions: UserInstructions
    delivery: CrossSessionDelivery

    def fork(self, source_chat_id: str, params: Mapping[str, Any]) -> dict[str, Any] | None:
        source = handoff._load_handoff_chat(source_chat_id, "")
        if not isinstance(source, Mapping):
            return None
        try:
            return self.delivery.service().fork_conversation({**params, "_trustedConversationContext": conversation_context(source)})
        except (CrossSessionConversationError, ChatPortConflict) as exc:
            raise HandoffForkConflict(str(exc)) from exc

    def destination(self, source: Mapping[str, Any], project_path: str) -> tuple[str, str]:
        if not project_path.strip():
            return "", "general"
        key = project_index.normalize_chat_project_key(project_path)
        source_path = str(source.get("projectPath") or "")
        if key and source_path and key == project_index.normalize_chat_project_key(source_path):
            return source_path, str(source.get("projectType") or "unity")
        for entry in workspace_projects.load_project_prefs(workspace_projects.project_prefs_path(self.instructions.path)).get("customProjects", []):
            if key and key == project_index.normalize_chat_project_key(entry["path"]):
                return entry["path"], entry["projectType"]
        for path in projects_application.registered_project_paths():
            if key and key == project_index.normalize_chat_project_key(path):
                return path, "unity" if workspace_projects.is_unity_project_path(Path(path)) else "general"
        raise HandoffUnavailable(status_code=404, detail="The selected project is unavailable for handoff.")

    def send(self, body: SessionHandoffSendRequest) -> dict[str, Any]:
        source = handoff._load_handoff_chat(body.source_chat_id, "")
        if not isinstance(source, Mapping):
            raise HandoffUnavailable(status_code=404, detail="Chat is unavailable for handoff.")
        if body.target_chat_id is None:
            context = conversation_context(source)
            if body.project_path is not None:
                destination, project_type = self.destination(source, body.project_path)
                context.update(targetProjectRoot=destination, targetProjectType=project_type)
            try:
                return self.delivery.service().create_conversation({
                    "title": body.title, "handoff": body.payload,
                    **({"projectPath": body.project_path} if body.project_path is not None else {}),
                    "_trustedConversationContext": context,
                })
            except (CrossSessionConversationError, ChatPortConflict) as exc:
                raise HandoffUnavailable(status_code=409, detail=str(exc)) from exc
        target = handoff._load_handoff_chat(body.target_chat_id, "")
        if not isinstance(source, Mapping) or not isinstance(target, Mapping):
            raise HandoffUnavailable(status_code=404, detail="Chat is unavailable for handoff.")
        source_session, target_session = str(source.get("sessionId") or ""), str(target.get("sessionId") or "")
        source_scope = project_index.normalize_chat_project_key(str(source.get("projectPath") or "")) if source.get("projectPath") else ""
        target_scope = project_index.normalize_chat_project_key(str(target.get("projectPath") or "")) if target.get("projectPath") else ""
        if not source_session or source_scope != target_scope or not target_session:
            raise HandoffUnavailable(status_code=409, detail="Chat owner/session/scope binding is unavailable.")
        service = self.delivery.handoff()
        try:
            value = service.send(owner_id=handoff._session_handoff_principal_digest(), source_session_id=source_session, source_chat_id=body.source_chat_id, target_session_id=target_session, target_chat_id=body.target_chat_id, scope=source_scope, payload=body.payload, kind=body.kind, reply_to=body.reply_to)
        except (PermissionError, ValueError, ChatPortConflict) as exc:
            raise HandoffUnavailable(status_code=409, detail="Handoff source/target snapshot is not valid.") from exc
        return {"ok": True, "handoff": handoff._public_session_handoff(value)}

    def action(self, handoff_id: str, action: str) -> dict[str, Any]:
        service = self.delivery.handoff()
        principal = handoff._session_handoff_principal_digest()
        if action not in {"deliver", "accept", "dismiss", "cancel", "pause", "resume"}:
            raise HandoffUnavailable(status_code=404, detail="Unknown handoff action.")
        try:
            row = service.store.binding(handoff_id=handoff_id, owner_id=principal)
        except (KeyError, PermissionError, ValueError, SessionHandoffError) as exc:
            raise HandoffUnavailable(status_code=404, detail="Handoff unavailable.") from exc
        side = "source" if action == "cancel" else "target"
        chat_id = str(row[f"{side}_chat_id"])
        session_id = str(row[f"{side}_session_id"])
        scope = str(row[f"{side}_scope"])
        chat = handoff._load_handoff_chat(chat_id, scope)
        chat_scope_value = str((chat.get("handoffScope") or chat.get("projectPath") or "") if isinstance(chat, Mapping) else "")
        chat_scope = project_index.normalize_chat_project_key(chat_scope_value) if chat_scope_value else ""
        if (
            not isinstance(chat, Mapping)
            or str(chat.get("id") or "") != chat_id
            or str(chat.get("sessionId") or "") != session_id
            or chat_scope != scope
        ):
            raise HandoffUnavailable(status_code=409, detail="Handoff chat binding is unavailable.")
        expected_revision = int(row["revision"])
        try:
            if action in {"deliver", "accept"}:
                value = service.deliver(handoff_id=handoff_id, owner_id=principal, target_session_id=session_id, scope=scope)
            elif action == "dismiss":
                value = service.dismiss(handoff_id=handoff_id, owner_id=principal, session_id=session_id, scope=scope, expected_revision=expected_revision)
            elif action == "cancel":
                value = service.cancel(handoff_id=handoff_id, owner_id=principal, session_id=session_id, scope=scope, expected_revision=expected_revision)
            elif action == "pause":
                value = service.pause(handoff_id=handoff_id, owner_id=principal, target_session_id=session_id, scope=scope, expected_revision=expected_revision)
            else:
                value = service.resume(handoff_id=handoff_id, owner_id=principal, target_session_id=session_id, scope=scope, expected_revision=expected_revision)
        except (KeyError, PermissionError, ValueError, RuntimeError, SessionHandoffError, ChatPortConflict) as exc:
            raise HandoffUnavailable(status_code=409, detail="Handoff action binding changed.") from exc
        return {"ok": True, "handoff": handoff._public_session_handoff(value.get("handoff", value) if isinstance(value, Mapping) else {})}
