"""Project-bound obligations and Play accounting owned by the runtime session."""
from __future__ import annotations

import copy
from typing import Any

from agent_native_history_store import project_native_binding


class SessionTaskRecords:
    """Use the session owner's lock and current history store, including after a store switch."""

    __slots__ = ()

    def _task_record(self, session_id, binding, change=None):
        with self._session_lock(session_id):
            store = self._ports.native_history_store
            if store:
                task = store.load_pending_task(session_id, binding)
            else:
                projects = self._sessions.setdefault(session_id, {"id": session_id, "turns": []}).setdefault("pendingTasks", {})
                task = copy.deepcopy(projects.get(binding, {}))
            if change is None:
                return task
            result = change(task)
            if store:
                store.save_pending_task(session_id, binding, task)
            elif task:
                projects[binding] = copy.deepcopy(task)
            else:
                projects.pop(binding, None)
            return result

    def play_rounds(self, session_id, project_root, **event):
        from backend.agent.play_rounds import update
        return self._task_record(session_id, "play:" + project_native_binding(project_root), lambda task: update(task, **event))

    def pending_task(self, session_id: str, project_root: str) -> dict[str, Any]:
        return self._task_record(session_id, project_native_binding(project_root))

    def has_pending_task(self, project_root: str) -> bool:
        binding = project_native_binding(project_root)
        if store := self._ports.native_history_store:
            return store.has_pending_task(binding)
        with self._ports.shared_state_lock:
            sessions = tuple(self._sessions)
        for session in sessions:
            with self._session_lock(session):
                if self._sessions.get(session, {}).get("pendingTasks", {}).get(binding):
                    return True
        return False

    def set_pending_obligations(self, session_id: str, obligations: list[dict[str, Any]], *,
                                project_root: str = "", task_id: str = "", receipts=(), objective: str = "") -> None:
        def replace(task):
            task.clear()
            if task_id or obligations or receipts:
                task.update(taskId=task_id, obligations=obligations, receipts=list(receipts))
                if objective:
                    task["objective"] = objective
        self._task_record(session_id, project_native_binding(project_root), replace)
