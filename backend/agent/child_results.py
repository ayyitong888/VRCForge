"""Reconcile supervised child continuations and report independent reads at sampling boundaries."""
from __future__ import annotations

import json

from agent_tool_result_contract import normalize_agent_tool_result
from backend.common.values import ensure_dict, summarize_text
from backend.context.page_progress import published_coordinates


SUB_AGENT_TASK_TOOLS = frozenset({"vrcforge_delegate_subagent", "vrcforge_resume_subagent"})
READ = "vrcforge_read_subagent"
_TERMINAL_CHILD_STATUSES = frozenset({"completed", "failed", "paused", "interrupted"})
_PENDING_CHILD_DELIVERY = frozenset({"pending", "dispatching"})
PENDING_READ = frozenset({"queued", "running", "cancelling"})


def finding_status(receipt):
    """Keep the worker's delivery status separate from its business result."""
    task = ensure_dict(receipt.get("task")) or receipt
    if task.get("status") != "completed":
        return task.get("status")
    coverage = ensure_dict(ensure_dict(task.get("plannerEvidence")).get("evidenceCoverage"))
    if coverage.get("sourceIncomplete") or not str(task.get("summary") or "").strip():
        return "partial"
    return coverage.get("taskStatus") or "completed"


def query_receipt(task):
    # A successful lookup must not present a pending or unsuccessful finding
    # as a usable summary, or interrupt other independent lookups.
    if not task.get("ok") or finding_status(task) == "completed":
        return task
    details = dict(task)
    return {"ok": details.pop("ok"), "taskId": details.pop("taskId"), "verified": False, "task": details}


def reference_facts(receipt, *, for_write):
    """A lookup confirms the task and its progress even when its report is only a lead."""
    if not isinstance(receipt, dict) or receipt.get("verified") is not False or not isinstance(receipt.get("task"), dict):
        return receipt
    task = receipt["task"]
    facts = {}
    if isinstance(receipt.get("taskId"), str):
        facts["taskId"] = receipt["taskId"]
    if not for_write:
        progress = {}
        if isinstance(task.get("status"), str):
            progress["status"] = task["status"]
        progress.update(published_coordinates(task))
        facts["task"] = progress
    return facts


def observe(actions, record, payload, arguments):
    """A successful control operation is distinct from the finding it requested."""
    tool = record["tool"]
    if tool not in SUB_AGENT_TASK_TOOLS and tool != READ:
        return
    payload = ensure_dict(payload)
    receipt = ensure_dict(payload.get("result")) or payload
    task_id = receipt.get("taskId") or ensure_dict(receipt.get("task")).get("id")
    if tool in SUB_AGENT_TASK_TOOLS:
        if record["status"] == "completed":
            record["childReceipt"] = {"taskId": task_id, "status": "dispatched"}
        return
    status = finding_status(receipt)
    expected = ensure_dict(arguments).get("taskId")
    if not task_id or task_id != expected or receipt.get("ok") is not True:
        status = "unavailable"
    record["childReceipt"] = {"taskId": expected, "status": status}
    if status in PENDING_READ or not expected:
        return
    for prior in actions.values():
        if (prior.get("tool") in SUB_AGENT_TASK_TOOLS
                and ensure_dict(prior.get("childReceipt")).get("taskId") == expected):
            previous = actions.get(prior.get("completionReadActionId"), {})
            if previous.get("childReceipt", {}).get("status") != "completed":
                prior["completionReadActionId"] = record["actionId"]


def missing_evidence(actions, claim, confirmed):
    """Reject cited control receipts, without waiting for unrelated investigations."""
    claim = ensure_dict(claim)
    if claim.get("satisfied") is not True:
        return None
    controls = [row for row in actions if row.get("childReceipt") and not confirmed(row)]
    if not controls:
        return None
    cited = claim.get("evidenceActionIds") or claim.get("evidence_action_ids") or []
    invalid = next((row for row in controls if row["actionId"] in cited), None)
    if invalid is None and any(
        confirmed(row) and not row["tool"].startswith("vrcforge_progress_")
        and (not cited or row["actionId"] in cited) for row in actions
    ):
        return None
    control = invalid or controls[-1]
    return {**control["childReceipt"], "actionId": control["actionId"],
            "completionReadActionId": control.get("completionReadActionId")}


def pending_reads(actions):
    return {row["childReceipt"]["taskId"] for row in actions
            if row.get("tool") in SUB_AGENT_TASK_TOOLS and row.get("childReceipt", {}).get("taskId")
            and not row.get("completionReadActionId")}


def track(pending, action):
    receipt = action.get("childReceipt")
    if not receipt or not (task_id := receipt.get("taskId")):
        return
    if receipt["status"] == "dispatched":
        pending.add(task_id)
    elif receipt["status"] not in PENDING_READ:
        pending.discard(task_id)


def drain(pending, task_loop, read, session_id, project_root):
    """Surface only this turn's completed inquiries as runtime data, once."""
    for task_id in sorted(pending):
        report = read(task_id, session_id=session_id, project_path=project_root)
        if report.get("status") in PENDING_READ:
            continue
        summary = report.get("summary", "")
        if len(summary) > 1000:
            report = {**report, "summary": summary[:1000], "previewTruncated": True,
                      "textTotalChars": len(summary), "nextRequest": {"tool": READ, "arguments": {"taskId": task_id}}}
        action = task_loop.record_action(
            kind="skill", tool=READ, arguments={"taskId": task_id}, raw_result=report,
            outcome=normalize_agent_tool_result(report, fallback_summary="Background inquiry", write=False),
        )
        pending.remove(task_id)
        yield {"inputId": "subagent-result:" + task_id,
               "message": json.dumps({**report, "actionId": action["actionId"]},
                                     ensure_ascii=False, separators=(",", ":"))}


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
