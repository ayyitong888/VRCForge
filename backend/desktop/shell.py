"""Bind Shell tool requests to the authenticated caller and their process owner."""

from __future__ import annotations

import os
from pathlib import Path

import hashlib
import json
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from backend.common.values import ensure_dict
from backend.desktop.agent_shell_process_supervisor import UnsupportedShellAction
from backend.tools.contracts import AgentGatewayError

if TYPE_CHECKING:
    from agent_shell_service import AgentShellService



def default_workspace_root() -> Path:
    app_dir = os.environ.get("VRCFORGE_APP_DIR", "").strip()
    return Path(app_dir).resolve() if app_dir else Path.cwd().resolve()

def runtime_shell_owner(turn_id: str, client_turn_id: str, session_id: str) -> str:
    scope = session_id or client_turn_id or turn_id or "runtime"
    origin = turn_id or (f"client:{client_turn_id}" if client_turn_id else "session")
    scope_bytes = json.dumps(scope, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    origin_bytes = json.dumps(origin, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    scope_digest = hashlib.sha256(scope_bytes).hexdigest()
    origin_digest = hashlib.sha256(origin_bytes).hexdigest()
    return f"runtime-session:{scope_digest}|origin:{origin_digest}"


class ShellTools:
    def __init__(self, shell: AgentShellService, agent_context: ContextVar[str], owner_context: ContextVar[str]) -> None:
        self._shell = shell
        self._agent_context = agent_context
        self._owner_context = owner_context

    def _trusted_request(self, params: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        agent_name = self._agent_context.get() or "external-agent"
        owner_id = self._owner_context.get() or f"agent:{agent_name}"
        trusted = dict(params or {})
        for key in (
            "agent_name", "agentName", "agent_id", "agentId",
            "runtime_session_id", "runtimeSessionId", "owner_session_id", "ownerSessionId",
            "_trusted_owner_id", "_trustedOwnerId",
        ):
            trusted.pop(key, None)
        trusted["_trusted_owner_id"] = owner_id
        return agent_name, trusted

    def execute_approved_process(self, params: dict[str, Any], **lifecycle: Any) -> dict[str, Any]:
        context = ensure_dict(lifecycle.get("task_context"))
        turn, client, session = (str(context.get(key) or "") for key in ("turnId", "clientTurnId", "sessionId"))
        owner = runtime_shell_owner(turn, client, session) if turn or client or session else str(params.get("_shellOwner") or "")
        return self._shell.execute_payload(params, owner_id=owner, **lifecycle)

    def execute(self, params: dict[str, Any], *, unity_project_access: bool = False) -> dict[str, Any]:
        agent_name, trusted = self._trusted_request(params)
        trusted.pop("unity_project_access", None)
        trusted.pop("_unityProjectAccess", None)
        classification = self._shell.classify(trusted)
        if classification.get("protectionScope") == "host" and classification.get("risk") == "low":
            trusted.setdefault("yieldMs", 10_000)
            trusted.setdefault("timeout", 30 * 60)
        return self._shell.execute(trusted, agent_name=agent_name, unity_project_access=unity_project_access)

    def control(self, params: dict[str, Any]) -> dict[str, Any]:
        agent_name, trusted = self._trusted_request(params)
        try:
            return self._shell.process(trusted, agent_name=agent_name)
        except AgentGatewayError as exc:
            if isinstance(exc.__cause__, UnsupportedShellAction):
                raise AgentGatewayError(
                    str(exc), status_code=exc.status_code, operation_kind="write", status="not_executed",
                    failure_phase="preflight", tool_routing_started=False, mutation_started=False,
                    committed=False, commit_state="not_started",
                ) from exc
            if exc.status_code != 404:
                raise
            raise AgentGatewayError(
                str(exc), status_code=exc.status_code, operation_kind="write",
                mutation_started=False, committed=False, commit_state="not_started",
            ) from exc
