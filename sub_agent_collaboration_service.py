from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

from sub_agent_roles import SubAgentRole
from background_goal_runtime import RuntimeLaneBudget
from sub_agent_tasks import (
    SUB_AGENT_LOG_SCHEMA,
    SUB_AGENT_RESULT_SCHEMA,
    SubAgentHandler,
    SubAgentTaskRegistry,
)


@dataclass(frozen=True)
class SubAgentExecutionPorts:
    """Existing read-skill and model-runtime capabilities used by role handlers."""

    execute: Callable[..., dict[str, Any]]
    run_sub_agent_llm: Callable[..., dict[str, Any]]
    wait_runtime_session_idle: Callable[..., bool] | None = None


@dataclass(frozen=True)
class SubAgentCollaborationPorts:
    """Frozen dependencies for the durable sub-agent collaboration boundary."""

    artifact_dir: Path
    gateway: Any
    lane_budget: RuntimeLaneBudget
    build_roles: Callable[[], list[SubAgentRole]]
    build_handlers: Callable[[Any], dict[str, SubAgentHandler]]
    task_finished: Callable[[dict[str, Any]], None] = lambda _event: None
    defer_projection_load: bool = False
    failure_handoff: Callable[[str, str, str], str] | None = None
    recover_blocked_worker: Callable[[str, str], dict[str, Any] | None] | None = None
    task_status_changed: Callable[[dict[str, Any]], None] | None = None
    parent_delivery_settled: Callable[[], None] | None = None
    child_steering: Any = None
    cancel_child_runtime: Callable[..., dict[str, Any]] | None = None
    defer_cancelled_parent_delivery: Callable[[Callable[[], None]], None] | None = None
    resolve_model_route: Callable[[str, str, str | None, bool], tuple[str, str, str]] | None = None
    parent_receipt: Callable[[str, dict[str, Any], str], bool] | None = None


@dataclass(frozen=True)
class SubAgentMaintenanceTargets:
    """Stable app-owned persistence paths for integrity and support consumers."""

    event_log_path: Path
    artifact_dir: Path
    result_dir: Path
    log_schema: str = SUB_AGENT_LOG_SCHEMA
    result_schema: str = SUB_AGENT_RESULT_SCHEMA


class SubAgentCollaborationService:
    """Own the existing durable sub-agent registry and its collaboration API.

    The registry continues to own its daemon workers, cancellation events,
    lifecycle JSONL, result sidecars and concurrency behavior. The Dashboard
    composition root keeps routes, authentication, EventBus broadcasts and the
    backend-owner decision; it supplies the shared runtime lane budget only.
    """

    __slots__ = ("_registry",)

    def __init__(self, ports: SubAgentCollaborationPorts) -> None:
        self._registry = SubAgentTaskRegistry(
            artifact_dir=ports.artifact_dir,
            roles=ports.build_roles(),
            handlers=ports.build_handlers(ports.gateway),
            max_concurrent=5,
            reconcile_on_init=False,
            lane_budget=ports.lane_budget,
            task_finished=ports.task_finished,
            parent_receipt=ports.parent_receipt,
            task_status_changed=ports.task_status_changed,
            parent_delivery_settled=ports.parent_delivery_settled,
            wait_parent_idle=getattr(ports.gateway, "wait_runtime_session_idle", None),
            cancel_child_runtime=ports.cancel_child_runtime,
            child_steering=ports.child_steering,
            defer_cancelled_parent_delivery=ports.defer_cancelled_parent_delivery,
            defer_projection_load=ports.defer_projection_load,
            failure_handoff=ports.failure_handoff,
            recover_blocked_worker=ports.recover_blocked_worker,
            resolve_model_route=ports.resolve_model_route,
        )

    @classmethod
    def from_registry_for_testing(cls, registry: SubAgentTaskRegistry) -> "SubAgentCollaborationService":
        """Inject one already-created registry without creating a second runtime."""

        service = cls.__new__(cls)
        service._registry = registry
        return service

    def reconcile_startup(
        self,
        *,
        refresh_from_disk: bool = False,
        replay_parent_continuations: bool = True,
    ) -> bool:
        return self._registry.reconcile_startup(
            refresh_from_disk=refresh_from_disk,
            replay_parent_continuations=replay_parent_continuations,
        )

    def settle_worker_turn(self, task_id: str, payload: dict[str, Any]) -> None:
        self._registry.settle_worker_turn(task_id, payload)

    def replay_parent_continuations(self) -> int:
        return self._registry.replay_parent_continuations()

    def interrupted_parent_continuations(self) -> list[dict[str, Any]]:
        return self._registry.interrupted_parent_continuations()

    def start(self) -> None:
        self._registry.start()

    def shutdown(self, timeout_seconds: float = 5.0) -> dict[str, Any]:
        return self._registry.shutdown(timeout_seconds)

    def list_tasks(
        self, *, include_events: bool = False, limit: int = 50, parent_chat_id: str | None = None
    ) -> dict[str, Any]:
        return self._registry.list_tasks(include_events=include_events, limit=limit, parent_chat_id=parent_chat_id)

    def read_background_task(self, task_id: str, *, session_id: str, project_path: str) -> dict[str, Any]:
        return self._registry.read_background_task(task_id, session_id=session_id, project_path=project_path)

    def read_task_metadata(self, task_id: str, *, session_id: str, project_path: str) -> dict[str, Any]:
        return self._registry.read_task_metadata(task_id, session_id=session_id, project_path=project_path)

    def has_unfinished_tasks(self, project_path: str) -> bool:
        return self._registry.has_unfinished_tasks(project_path)

    def child_turn_sessions(self, chat_id: str, session_id: str, project_path: str) -> dict[str, str]:
        return self._registry.child_turn_sessions(chat_id, session_id, project_path)

    def list_desktop_tasks(
        self, *, include_events: bool = False, limit: int = 50, parent_chat_id: str | None = None
    ) -> dict[str, Any]:
        return self._registry.list_tasks(
            include_events=include_events, limit=limit, parent_chat_id=parent_chat_id, desktop=True,
        )

    def active_parent_task_ids(
        self, parent_session_id: str, *, parent_turn_id: str = "", parent_client_turn_id: str = "",
    ) -> list[str]:
        return self._registry.active_parent_task_ids(
            parent_session_id, parent_turn_id=parent_turn_id, parent_client_turn_id=parent_client_turn_id,
        )

    def parent_delivery_pending(self, session_id: str) -> bool:
        return self._registry.parent_delivery_pending(session_id)

    def get_task(self, task_id: str, *, include_events: bool = True) -> dict[str, Any]:
        return self._registry.get_task(task_id, include_events=include_events)

    def create_task(
        self,
        *,
        role: str,
        task: str,
        display_name: str,
        parent_chat_id: str = "",
        parent_session_id: str = "",
        project_path: str = "",
        params: dict[str, Any] | None = None,
        general_read_roots: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        return self._registry.create_task(
            role=role,
            task=task,
            display_name=display_name,
            parent_chat_id=parent_chat_id,
            parent_session_id=parent_session_id,
            project_path=project_path,
            params=params,
            general_read_roots=general_read_roots,
        )

    def cancel_task(self, task_id: str) -> dict[str, Any]:
        return self._registry.cancel_task(task_id)

    def retry_task(self, task_id: str) -> dict[str, Any]:
        return self._registry.retry_task(task_id)

    def resume_task(
        self,
        task_id: str,
        *,
        task: str,
        display_name: str | None = None,
        task_seed: dict[str, Any] | None = None,
        thinking_level: str | None = None,
        general_read_roots: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        return self._registry.resume_task(
            task_id, task=task, display_name=display_name, task_seed=task_seed, thinking_level=thinking_level,
            general_read_roots=general_read_roots,
        )

    def merge_task(
        self,
        task_id: str,
        *,
        decision: str = "adopted",
        chat_id: str = "",
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        return self._registry.merge_task(
            task_id,
            decision=decision,
            chat_id=chat_id,
            expected_revision=expected_revision,
        )

    def acknowledge_handoff(
        self,
        task_id: str,
        *,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        return self._registry.acknowledge_handoff(
            task_id,
            expected_revision=expected_revision,
        )

    def recent_events(self, *, limit: int = 200) -> list[dict[str, Any]]:
        return self._registry.recent_events(limit=limit)

    def archive_old_records(self, **kwargs: Any) -> dict[str, Any]:
        return self._registry.archive_old_records(**kwargs)

    def maintenance_targets(self) -> SubAgentMaintenanceTargets:
        artifact_dir = self._registry.artifact_dir
        return SubAgentMaintenanceTargets(
            event_log_path=self._registry._event_log_path(),
            artifact_dir=artifact_dir,
            result_dir=artifact_dir / "results",
        )

    def source_commit_lock(self) -> Any:
        """Return the registry lock for the existing multi-store commit order."""

        return self._registry._lock

    @contextmanager
    def maintenance_lock(self) -> Iterator[None]:
        """Serialize app-owned session repair with registry lifecycle writes."""

        with self._registry._lock:
            yield
