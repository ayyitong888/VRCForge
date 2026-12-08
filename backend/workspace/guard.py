"""Verified session and connected-project inputs for execution target guards."""

from __future__ import annotations

import os
from contextlib import AbstractContextManager
from contextvars import ContextVar
from typing import Any, Callable, Mapping, Sequence

from agent_command_safety import normalize_filesystem_path
from agent_unity_path_guard import UnityPathGuard, path_is_within
from backend.common.values import ensure_dict
from backend.tools.contracts import AgentGatewayError
from execution_target import normalize_project_root, project_root_key


PROJECT_PATH_KEYS = ("projectPath", "project_path", "projectRoot", "project_root")
UNITY_PROJECT_PATH_GUARD = UnityPathGuard()


class WorkspaceGuard:
    def __init__(
        self, context: ContextVar, connected_roots: Callable[[], Sequence[str]],
        lock: AbstractContextManager,
    ) -> None:
        self._lock = lock
        self._known_project_paths: set[str] = set()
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

    def register_runtime_project_scope(self, project_root: str) -> None:
        raw_project = str(project_root or "").strip()
        if not raw_project:
            return
        try:
            project_key = project_root_key(raw_project)
        except ValueError:
            return
        with self._lock:
            self._known_project_paths.add(project_key)

    def known_project_paths(self) -> list[str]:
        with self._lock:
            return sorted(self._known_project_paths, key=str.casefold)

    def has_project_key(self, key: str) -> bool:
        with self._lock:
            return key in self._known_project_paths


def bind_runtime_unity_project(
    schema: Mapping[str, Any],
    arguments: Mapping[str, Any],
    project_root: str,
    *,
    child_scope: bool = False,
    allow_projectless: bool = False,
) -> dict[str, Any]:
    """Bind a Unity project's tool arguments to the owning runtime."""

    bound = dict(arguments)
    root = str(project_root or "").strip()
    properties = ensure_dict(schema.get("properties"))
    project_key = next((key for key in PROJECT_PATH_KEYS if key in properties), "")
    if not project_key:
        return bound
    submitted_paths = [str(bound.get(key) or "").strip() for key in PROJECT_PATH_KEYS]
    if not root:
        if child_scope and (not allow_projectless or any(submitted_paths)):
            raise AgentGatewayError("This tool requires a parent project scope.", status_code=409)
        return bound
    for submitted in filter(None, submitted_paths):
        try:
            submitted_key = normalize_filesystem_path(submitted)
            bound_key = normalize_filesystem_path(root)
        except (OSError, ValueError):
            submitted_key = submitted.casefold()
            bound_key = root.casefold()
        if submitted_key != bound_key:
            raise AgentGatewayError(
                "projectPath does not match the runtime-bound projectRoot.",
                status_code=409,
            )
    if child_scope:
        for key in PROJECT_PATH_KEYS:
            bound.pop(key, None)
    bound[project_key] = root
    return bound


def refresh_unity_project_path_guard() -> UnityPathGuard:
    """Refresh cooperative write boundaries from the cached project registry."""

    from backend.workspace import selection

    try:
        payload = selection.PROJECT_SNAPSHOT_SELECTION.project_snapshot_payload(
            use_cache=True,
            refresh_async=False,
        )
    except Exception:  # noqa: BLE001 - keep the selected root protected if the cache is stale.
        payload = {}
    projects = payload.get("projects") if isinstance(payload, dict) else []
    roots = [
        str(project.get("path") or "").strip()
        for project in projects or []
        if isinstance(project, dict)
        and str(project.get("projectType") or "unity").strip().casefold() != "general"
        and str(project.get("path") or "").strip()
    ]
    selected = str(getattr(selection.DASHBOARD_STATE, "selected_project_path", "") or "").strip()
    UNITY_PROJECT_PATH_GUARD.replace_roots(roots)
    UNITY_PROJECT_PATH_GUARD.clear_current_root()
    if selected and any(
        path_is_within(selected, root) and path_is_within(root, selected)
        for root in UNITY_PROJECT_PATH_GUARD.registered_roots
    ):
        UNITY_PROJECT_PATH_GUARD.set_current_root(selected)
    return UNITY_PROJECT_PATH_GUARD
