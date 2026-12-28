"""Reconcile supervised child continuations and report independent reads at sampling boundaries."""
from __future__ import annotations

import json

from agent_task_loop import SUB_AGENT_TASK_TOOLS
from backend.common.values import ensure_dict, summarize_text


_TERMINAL_CHILD_STATUSES = frozenset({"completed", "failed", "paused", "interrupted"})
_PENDING_CHILD_DELIVERY = frozenset({"pending", "dispatching"})
PENDING_READ = frozenset({"queued", "running", "cancelling"})


def track(pending, tool, payload):
    if tool not in SUB_AGENT_TASK_TOOLS and tool != "vrcforge_read_subagent":
        return
    receipt = ensure_dict(payload.get("result"))
    if not (task_id := receipt.get("taskId")):
        return
    if tool in SUB_AGENT_TASK_TOOLS and receipt.get("background"):
        pending.add(task_id)
    elif tool == "vrcforge_read_subagent" and receipt.get("status") not in PENDING_READ:
        pending.discard(task_id)


def drain(pending, read, session_id, project_root):
    """Surface only this turn's completed inquiries as runtime data, once."""
    for task_id in sorted(pending):
        report = read(task_id, session_id=session_id, project_path=project_root)
        if report.get("status") in PENDING_READ:
            continue
        pending.remove(task_id)
        yield {"inputId": "subagent-result:" + task_id,
               "message": json.dumps(report, ensure_ascii=False, separators=(",", ":"))}


def restore_child(action, session_id, get_task, runs):
    outcome = ensure_dict(action.get("outcome"))
    refs = ensure_dict(outcome.get("references"))
    ref = ensure_dict(refs.get("task"))
    task_id = ref.get("id") or refs.get("taskId")
    if task_id and ref.get("parentSessionId") == session_id:
        # Stop ends the parent's wait even when the child finished
        # before cancellation reached it. Never infer child success.
        parent, client = ref.get("parentTurnId"), ref.get("parentClientTurnId")
        if parent and client and runs.read_events(
            session_id=session_id, client_turn_id=client, limit=1,
            predicate=lambda row: row.get("turnId") == parent and row.get("dispatchStopped")
            and row.get("event") == "runtime_turn_completed" and row.get("status") == "interrupted",
        ):
            return {**action, "status": "superseded", "outcome": {
                **outcome, "status": "interrupted", "summary": "The parent stopped waiting for this child."}}
        task = ensure_dict(get_task(task_id).get("task")) if get_task else {}
        task_status = str(task.get("status") or "").strip().lower()
        delivery_status = str(task.get("parentContinuationStatus") or "").strip().lower()
        if task.get("parentSessionId") == session_id and (
            task_status == "cancelled"
            or (task_status in _TERMINAL_CHILD_STATUSES and delivery_status not in _PENDING_CHILD_DELIVERY)
        ):
            # Retain the settled child as history, never as proof of success or a live wait.
            summary = (
                (task.get("error") or "Child task cancelled.")
                if task_status == "cancelled"
                else (task.get("error") or task.get("summary") or f"Child task {task_status}.")
            )
            action = {**action, "status": "superseded", "outcome": {
                **outcome, "status": task_status, "summary": summarize_text(str(summary), 600),
                "references": {**refs, "task": {**ref, "status": task_status}},
            }}
    return action
