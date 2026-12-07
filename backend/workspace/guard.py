"""Verified session and connected-project inputs for execution target guards."""

from __future__ import annotations

import os
from contextvars import ContextVar
from typing import Callable, Sequence

from backend.tools.contracts import AgentGatewayError
from execution_target import normalize_project_root


class WorkspaceGuard:
    def __init__(self, context: ContextVar, connected_roots: Callable[[], Sequence[str]]) -> None:
        self._context = context
        self._default_connected_roots = connected_roots
        self._connected_roots = connected_roots

    def execution_target_session_context(self) -> str:
        """Return the Gateway-owned current session identity, never a Tool argument."""

        context = self._context.get()
        if not isinstance(context, str) or not context.strip():
            raise AgentGatewayError(
                "ExecutionTarget binding requires the current authenticated Agent session.",
                status_code=409,
                cause_code="execution_target_session_missing",
                failure_layer="execution_target",
                failure_phase="before_unity_core_call",
            )
        return context

    def set_connected_projects_provider(self, provider: Callable[[], Sequence[str]] | None) -> None:
        self._connected_roots = self._default_connected_roots if provider is None else provider

    def connected_unity_projects(self) -> list[str]:
        raw = self._connected_roots()
        deduped: dict[str, str] = {}
        for item in raw or ():
            path = str(item or "").strip()
            if not path:
                continue
            try:
                normalized = normalize_project_root(path)
                deduped.setdefault(os.path.normcase(normalized), normalized)
            except ValueError:
                continue
        return sorted(deduped.values(), key=str.casefold)
