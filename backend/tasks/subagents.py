"""Read-only projections of the durable sub-agent registry."""
from __future__ import annotations

from typing import Any

from agent_command_safety import normalize_filesystem_path
from backend.common.values import summarize_text


RUNNING_STATUSES = {"queued", "running", "cancelling"}
SUB_AGENT_LIST_SCHEMA = "vrcforge.sub_agent_tasks.v2"


class SubAgentTaskReads:
    """Reads share the registry's lock, live records and archive readers."""

    def recent_resumable_tasks(self, session_id: str, project_path: str) -> list[dict[str, str]]:
        """Project only live lineage tips the parent can address, without loading reports."""
        if not session_id:
            return []
        with self._lock:
            candidates = [task for task in self._tasks.values()
                          if task.parent_session_id == session_id and self._can_resume(task)
                          and task.role in self.handlers and task.role in self.roles]
        rows = []
        for task in sorted(candidates, key=lambda item: item.created_at, reverse=True):
            if task.project_path != project_path and (
                not task.project_path or not project_path
                or normalize_filesystem_path(task.project_path) != normalize_filesystem_path(project_path)
            ):
                continue
            rows.append({"taskId": task.id, "status": task.status, "role": task.role,
                         "task": summarize_text(task.task, 100), "summary": summarize_text(task.summary, 100)})
            if len(rows) == 5:
                break
        return rows

    def list_tasks(
        self,
        include_events: bool = False,
        limit: int = 50,
        *,
        parent_chat_id: str | None = None,
        include_archived: bool = False,
        desktop: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            task_map = dict(self._tasks)
            if include_archived:
                archived_tasks, _archived_events = self._load_archived_tasks_locked()
                for task_id, archived_task in archived_tasks.items():
                    task_map.setdefault(task_id, archived_task)
            tasks = sorted(task_map.values(), key=lambda item: item.created_at, reverse=True)
            page_size = max(1, min(int(limit), 200))
            if parent_chat_id is None:
                tasks = tasks[:page_size]
            else:
                scoped = [task for task in tasks if task.parent_chat_id == parent_chat_id]
                # Keep work that still needs attention reachable after the history page fills.
                tasks = scoped[:page_size] + [
                    task for task in scoped[page_size:]
                    if task.status in RUNNING_STATUSES
                    or task.parent_continuation_status in {"pending", "dispatching"}
                    or (task.status in {"completed", "failed", "paused"}
                        and not task.merge_decision and not task.parent_continuation_status)
                ]
            payloads = [self._serialize_task(task, desktop=desktop) for task in tasks]
            if include_events and payloads:
                events_by_task: dict[str, list[dict[str, Any]]] = {task.id: [] for task in tasks}
                for event in self.recent_events(limit=500):
                    task_id = event.get("taskId")
                    if isinstance(task_id, str) and task_id in events_by_task:
                        events_by_task[task_id].append(event)
                for payload in payloads:
                    payload["events"] = events_by_task[payload["id"]]
            return {
                "ok": True,
                "schema": SUB_AGENT_LIST_SCHEMA,
                "tasks": payloads,
                "count": len(tasks),
                "roles": self.list_roles(),
                "maxConcurrent": self.max_concurrent,
                "runningCount": self._running_count_locked(),
            }

    def get_task(self, task_id: str, include_events: bool = True) -> dict[str, Any]:
        with self._lock:
            task = self._tasks.get(task_id)
            if task:
                return {"ok": True, "task": self._serialize_task(task, include_events=include_events)}
            archived_task, archived_events = self._load_archived_task_locked(task_id, include_events=include_events)
            if not archived_task:
                return {"ok": False, "error": "sub-agent task was not found."}
            payload = self._serialize_task(archived_task, include_events=False)
            if include_events:
                payload["events"] = archived_events
            return {"ok": True, "task": payload}
