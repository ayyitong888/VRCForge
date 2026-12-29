"""Call-scoped Skill, progress and task-link bindings."""
from __future__ import annotations

import contextvars
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator
from backend.tasks.progress import AgentProgressDomain, ProgressTurn
from agent_task_loop import AgentTaskLoop



_RUNTIME_TASK_LINK_AUTHORITY = object()


@dataclass(kw_only=True)
class TurnScope:
    _runtime_skill_scope: contextvars.ContextVar
    _runtime_subagent_read_scope: contextvars.ContextVar
    _runtime_legacy_progress_graph: contextvars.ContextVar
    progress: AgentProgressDomain

    @contextmanager
    def _bind_runtime_skill_scope(
        self, loop: AgentTaskLoop, *, subagent_read_roots: tuple[str, ...] = (),
        legacy_progress_graph: dict[str, Any] | None = None,
        progress_binding: str = "", progress_steps: tuple[dict[str, Any], ...] = (),
        progress_epoch: int = 0,
    ) -> Iterator[None]:
        token = self._runtime_skill_scope.set(loop)
        scope_token = self._runtime_subagent_read_scope.set(subagent_read_roots)
        graph_token = self._runtime_legacy_progress_graph.set(legacy_progress_graph)
        progress_token = self.progress.turn.set(ProgressTurn(
            loop.session_id, loop.project_root, progress_binding, legacy_progress_graph, progress_steps, progress_epoch,
            task_id=loop.task_id,
        ))
        try:
            yield
        finally:
            self.progress.turn.reset(progress_token)
            self._runtime_legacy_progress_graph.reset(graph_token)
            self._runtime_subagent_read_scope.reset(scope_token)
            self._runtime_skill_scope.reset(token)

    def subagent_read_owner(self) -> tuple[str, str]:
        loop = self._runtime_skill_scope.get()
        if loop is None:
            raise ValueError("Reading a sub-agent requires its parent turn.")
        return loop.session_id, loop.project_root

    def runtime_subagent_read_roots(self) -> tuple[str, ...]:
        return self._runtime_subagent_read_scope.get()

    def _exit_runtime_skill(self, params: dict[str, Any]) -> dict[str, Any]:
        loop = self._runtime_skill_scope.get()
        if loop is None:
            raise ValueError("Skill exit requires the current internal Agent runtime turn.")
        return loop.exit_skill(name=str(params.get("name") or ""), reason=str(params.get("reason") or ""))

    @staticmethod
    def consume_runtime_task_link(
        params: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, str]:
        """Consume a task link injected only by the in-process runtime loop."""

        trusted = params.pop("_runtimeTaskLinkAuthority", None) is _RUNTIME_TASK_LINK_AUTHORITY
        task_seed = params.pop("_taskSeed", None)
        runtime_session_id = str(params.pop("_runtimeSessionId", "") or "").strip()
        params.pop("_runtimeClientTurnId", None)
        if not trusted:
            return None, ""
        return (dict(task_seed) if isinstance(task_seed, dict) and task_seed else None), runtime_session_id
