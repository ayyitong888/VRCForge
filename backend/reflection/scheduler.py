"""Scheduling boundaries for bounded background Memory Review work."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from backend.common.values import ensure_dict
from backend.tasks.todo_gates import UNCHECKED_TODO_STATUSES


def _signal_background_activity(callback: Callable[[str], Any] | None, reason: str) -> None:
    """Notify the idle gate without allowing optional cancellation to fail work."""

    if callback is None:
        return
    try:
        callback(str(reason or "activity"))
    except Exception:
        pass


def memory_review_background_blocker(
    *,
    backend_owner_lease: Any,
    approval_transactions: Any,
    checkpoint_recovery: Any,
    desktop: Any,
    runtime_lane_budget: Any,
    runtime_sessions: Any,
) -> str:
    """Return the first reason the background review lane is busy."""
    if not backend_owner_lease.owned:
        return "not_backend_owner"
    if any(
        str(item.get("status") or "") == "pending"
        for item in approval_transactions.list_approvals(include_expired=False)
        if isinstance(item, dict)
    ):
        return "pending_approval"
    if approval_transactions.has_in_flight_project_write():
        return "active_project_write"
    if any(
        recovery.get("needsUserAttention") is not False
        or ensure_dict(recovery.get("lastRecheck")).get("status") != "verified"
        for recovery in checkpoint_recovery._active_apply_recoveries()
    ):
        return "active_project_recovery"
    active_desktop = desktop.list_active_desktop_actions(limit=1)
    if int(active_desktop.get("count") or len(active_desktop.get("actions") or [])) > 0:
        return "active_desktop_action"
    if int(runtime_lane_budget.snapshot().get("interactive") or 0) > 0:
        return "interactive_lane_active"
    if runtime_sessions.session_busy():
        return "interactive_run_active"
    return ""


def diagnostic_dreaming_blocker(project_root, *, questions, progress, runtime_sessions, unfinished_children):
    """A paused conversation can still own unresolved work after releasing its turn."""
    if questions.list(project_root=project_root, limit=1)["questions"]:
        return "pending_question"
    if runtime_sessions.has_pending_task(project_root):
        return "unfinished_task"
    if unfinished_children(project_root):
        return "unfinished_subagent"
    if any(row.get("status") in UNCHECKED_TODO_STATUSES
           for row in progress.list(project_root=project_root, limit=None)["items"]):
        return "unfinished_todo"
    return ""
