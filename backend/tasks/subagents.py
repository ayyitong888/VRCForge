"""Read-only projections of the durable sub-agent registry."""
from __future__ import annotations

import copy
from typing import Any

from agent_command_safety import normalize_filesystem_path
from backend.agent.completion_feedback import issue_description
from backend.common.values import summarize_text
from background_goal_runtime import classify_runtime_step_failure
from context_compaction import redact_context_text
from credential_redaction import redact_persistence_text
from diagnostic_privacy import redact_public_evidence
from runtime_error_schema import runtime_error


RUNNING_STATUSES = {"queued", "running", "cancelling"}
WAITING_STATUSES = {"waiting_for_approval", "waiting_for_continuation"}
SUB_AGENT_LIST_SCHEMA = "vrcforge.sub_agent_tasks.v2"


def configure_background_read(params: dict[str, Any], role: Any, seed: dict, source: Any) -> None:
    """Only the admitted parent or a resumed child lineage can set these flags."""
    params.pop("_backgroundRead", None)
    params.pop("_keepAlive", None)
    if not role.read_only or role.handler == "llm_worker":
        return
    prior = source.params if source is not None else {}
    if seed.get("_backgroundRead") is True or prior.get("_backgroundRead") is True:
        params["_backgroundRead"] = True
        if seed.get("keepAlive") is True or prior.get("_keepAlive") is True:
            params["_keepAlive"] = True


def is_background_read(task: Any, roles: dict[str, Any]) -> bool:
    role = roles.get(task.role)
    return bool(task.params.get("_backgroundRead") is True and role and role.read_only and task.handler != "llm_worker")


def compact_background_read_seed(task: Any) -> bool:
    if task.params.get("_backgroundRead") is not True or task.status not in {
        "completed", "failed", "paused", "cancelled", "interrupted",
    }:
        return False
    task.params.pop("_taskSeed", None)
    return True


class SubAgentTaskReads:
    """Reads share the registry's lock, live records and archive readers."""

    def active_parent_task_ids(
        self, parent_session_id: str, *, parent_turn_id: str = "", parent_client_turn_id: str = "",
    ) -> list[str]:
        if not parent_session_id:
            return []
        with self._lock:
            active_ids = []
            for task in self._tasks.values():
                if task.parent_session_id != parent_session_id or (
                    task.status not in (RUNNING_STATUSES | WAITING_STATUSES)
                    and task.parent_continuation_status != "pending"
                ):
                    continue
                seed = task.params.get("_taskSeed")
                seed = seed if isinstance(seed, dict) else {}
                if parent_turn_id and str(seed.get("usageParentTurnId") or seed.get("turnId") or "") != parent_turn_id:
                    continue
                if parent_client_turn_id and str(seed.get("clientTurnId") or "") != parent_client_turn_id:
                    continue
                active_ids.append(task.id)
            return active_ids

    def parent_delivery_pending(self, session_id: str) -> bool:
        with self._lock:
            for task in self._tasks.values():
                if (task.parent_session_id != session_id or is_background_read(task, self.roles)
                        or not isinstance(task.params.get("_taskSeed"), dict)):
                    continue
                if task.status in RUNNING_STATUSES or task.parent_continuation_status == "dispatching":
                    return True
                if task.parent_continuation_status == "pending":
                    batch = self._parent_batch_locked(task)
                    if not batch or batch[-1].parent_continuation_status not in {"delivered", "interrupted"}:
                        return True
            return False

    def has_unfinished_tasks(self, project_path: str) -> bool:
        project = normalize_filesystem_path(project_path)
        with self._lock:
            return any(
                (task.status in RUNNING_STATUSES or task.status in {"waiting_for_approval", "waiting_for_continuation"}
                 or task.parent_continuation_status in {"pending", "dispatching"})
                and task.project_path and normalize_filesystem_path(task.project_path) == project
                for task in self._tasks.values()
            )

    def _failed_worker_summary(self, task: Any, result: dict | None = None, summary: str = "") -> str:
        if result is not None and result.get("status") not in {"failed", "interrupted"} and result.get("ok") is not False:
            return summary
        if not self._failure_handoff or not task.child_session_id:
            return summary
        try:
            text = self._failure_handoff(task.child_session_id, task.id, task.project_path)
            text = redact_persistence_text(redact_context_text(text)[0])[:1600]
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            text = "子任务失败，无法读取交接记录。写入状态未确认，不可直接重放。"
        return (text + "\n" + summary).strip()

    @staticmethod
    def _root_chat_id_for_task(task: Any, by_session: dict[str, Any]) -> str:
        seen: set[str] = set()
        current = task
        while current is not None:
            if current.parent_chat_id:
                return current.parent_chat_id
            parent_session = getattr(current, "parent_session_id", "") or ""
            if not parent_session or parent_session in seen:
                return ""
            seen.add(parent_session)
            current = by_session.get(parent_session)
        return ""

    def child_turn_sessions(self, chat_id: str, session_id: str, project_path: str) -> dict[str, str]:
        """Map each delegated turn (including nested children) to its session without loading results."""
        if not chat_id or not session_id or not project_path:
            return {}
        with self._lock:
            all_tasks = list(self._tasks.values())
            by_session = {t.child_session_id: t for t in all_tasks if t.child_session_id}
            allowed_parents = {session_id}
            grew = True
            while grew:
                grew = False
                for task in all_tasks:
                    root_chat = self._root_chat_id_for_task(task, by_session)
                    if (root_chat == chat_id and task.parent_session_id in allowed_parents
                            and task.child_session_id and task.child_session_id not in allowed_parents):
                        allowed_parents.add(task.child_session_id)
                        grew = True
            candidates = [(task.id, task.child_session_id, task.project_path) for task in all_tasks
                          if self._root_chat_id_for_task(task, by_session) == chat_id
                          and task.parent_session_id in allowed_parents
                          and task.child_session_id and task.project_path]
        project = normalize_filesystem_path(project_path)
        return {turn: child for turn, child, path in candidates
                if path == project_path or normalize_filesystem_path(path) == project}

    def _owned_task_locked(self, task_id: str, session_id: str, project_path: str):
        task = self._tasks.get(str(task_id or "").strip())
        if task is None or task.parent_session_id != session_id:
            return None
        if task.project_path == project_path or (
            project_path and task.project_path
            and normalize_filesystem_path(task.project_path) == normalize_filesystem_path(project_path)
        ):
            return task
        return None

    def read_background_task(
        self, task_id: str, *, session_id: str, project_path: str,
    ) -> dict[str, Any]:
        """Read the owned public report. The turn result reader handles long text."""
        with self._lock:
            task = self._owned_task_locked(task_id, session_id, project_path)
            if task is None or not is_background_read(task, self.roles):
                return {"ok": False, "error": "Background task was not found."}
            task = self._task_with_result_locked(task)
            result = task.result if isinstance(task.result, dict) else {}
            planner_evidence = result.get("plannerEvidence")
            # The display summary may describe only the worker's lifecycle.
            summary = result.get("summaryText", "") if task.status == "completed" else task.summary
            summary = result.get("finalReport") or summary or ""
            return {
                "ok": True,
                "taskId": task.id,
                "status": task.status,
                "summary": redact_persistence_text(str(summary)),
                **({"resultUnavailable": True} if task.result_unavailable else {}),
                "plannerEvidence": copy.deepcopy(planner_evidence) if isinstance(planner_evidence, dict) else {},
                "error": redact_persistence_text(task.error)[:500],
                "errorCode": task.error_code,
                "reason": task.reason,
                "canResume": self._can_resume(task),
                "updatedAt": task.updated_at,
            }

    def read_task_metadata(
        self, task_id: str, *, session_id: str, project_path: str,
    ) -> dict[str, Any]:
        """Read owner-scoped resume metadata without loading a result sidecar."""
        with self._lock:
            task = self._owned_task_locked(task_id, session_id, project_path)
            if task is None:
                return {"ok": False, "error": "Sub-agent task was not found."}
            role = self.roles.get(task.role)
            return {
                "ok": True,
                "taskId": task.id,
                "role": task.role,
                "readOnly": bool(role and role.read_only and task.handler != "llm_worker"),
                "status": task.status,
                "canResume": self._can_resume(task),
            }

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
            by_session = {t.child_session_id: t for t in task_map.values() if t.child_session_id}
            resolved_chats = {t.id: self._root_chat_id_for_task(t, by_session) for t in tasks}
            page_size = max(1, min(int(limit), 200))
            if parent_chat_id is None:
                tasks = tasks[:page_size]
            else:
                scoped = [task for task in tasks if resolved_chats.get(task.id) == parent_chat_id]
                # Keep work that still needs attention reachable after the history page fills.
                tasks = scoped[:page_size] + [
                    task for task in scoped[page_size:]
                    if task.status in RUNNING_STATUSES or task.status in {"waiting_for_approval", "waiting_for_continuation"}
                    or task.parent_continuation_status in {"pending", "dispatching"}
                    or (task.status in {"completed", "failed", "paused"}
                        and not task.merge_decision and not task.parent_continuation_status)
                ]
            payloads = []
            for task in tasks:
                payload = self._serialize_task(task, desktop=desktop)
                if not payload.get("parentChatId") and resolved_chats.get(task.id):
                    payload["parentChatId"] = resolved_chats[task.id]
                payloads.append(payload)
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
            by_session = {t.child_session_id: t for t in self._tasks.values() if t.child_session_id}
            task = self._tasks.get(task_id)
            if task:
                payload = self._serialize_task(task, include_events=include_events)
                if not payload.get("parentChatId"):
                    resolved = self._root_chat_id_for_task(task, by_session)
                    if resolved:
                        payload["parentChatId"] = resolved
                return {"ok": True, "task": payload}
            archived_task, archived_events = self._load_archived_task_locked(task_id, include_events=include_events)
            if not archived_task:
                return {"ok": False, "error": "sub-agent task was not found."}
            payload = self._serialize_task(archived_task, include_events=False)
            if not payload.get("parentChatId"):
                resolved = self._root_chat_id_for_task(archived_task, by_session)
                if resolved:
                    payload["parentChatId"] = resolved
            if include_events:
                payload["events"] = archived_events
            return {"ok": True, "task": payload}


def child_terminal_result(raw: dict[str, Any], plan: dict[str, Any], run_status: str, *, execution_worker: bool = False) -> dict[str, Any]:
    if execution_worker:
        if run_status == "parked" or (run_status == "blocked" and
                (plan.get("completionGate") or {}).get("reason") in {"question_pending", "visual_checkpoint_pending"}):
            return {"ok": True, "status": "waiting_for_continuation", "finalReport": "", "summaryText": "Awaiting continuation."}
        if (run_status == "blocked" and raw.get("approvalId")
                and (plan.get("completionGate") or {}).get("reason") == "approval_pending"):
            return {"ok": True, "status": "waiting_for_approval", "finalReport": "", "summaryText": "Awaiting approval."}
    report = str(plan.get("reply") or "")
    notice = plan.get("hardError") or plan.get("businessStatus") or {}
    gate = plan.get("completionGate") or {}
    next_step = plan.get("nextStep")
    reason = str(plan.get("reason") or notice.get("code") or gate.get("reason") or "")
    actions = [row for row in (raw.get("steps") or []) if isinstance(row, dict)]
    made_progress = any((row.get("outcome") or {}).get("status") in {"ok", "truncated"} for row in actions)
    failure = next((row for row in reversed(actions) if classify_runtime_step_failure(row)), {})
    # A read-only investigation delivers a report even when its coverage is
    # partial. Keep the provider's claim and all failed receipts in rawResult.
    reported_reads = (
        not execution_worker and made_progress and not notice
        and not plan.get("scopeDenied") and next_step == "done"
    )
    # The settled task already accounts for corrected actions and exploratory
    # reads. A failed probe in the immutable step log cannot undo that decision.
    settled = (plan.get("task") or {}).get("actions") or []
    settled_worker = execution_worker and settled and (
        (plan.get("task") or {}).get("status") in {"completed", "reported", "unconfirmed"}
        or all(action.get("status") in {"completed", "superseded"} for action in settled)
    )
    claim = plan.get("completionClaim") or plan.get("completion_claim")
    claim_satisfied = not (isinstance(claim, dict) and claim.get("satisfied") is False)
    if (execution_worker and report.strip() and run_status in {"completed", "failed"}
            and next_step == "done" and not claim_satisfied
            and not notice and not gate and not plan.get("scopeDenied")):
        message = "The child returned a report but marked its completion claim unsatisfied. Parent review or continuation is required."
        return {"ok": False, "status": "paused", "reason": "completion_claim_unsatisfied",
                "finalReport": report, "summaryText": report, "error": message,
                "errorCode": "completion_claim_unsatisfied", "completionClaim": claim}
    ordinary_final = (next_step == "done" and run_status == "completed" and not notice
                      and not plan.get("scopeDenied") and not gate and claim_satisfied
                      and (not failure or settled_worker))
    if report.strip() and (ordinary_final or reported_reads):
        result = {"ok": True, "status": "completed", "finalReport": report, "summaryText": report[:1000]}
        if not claim_satisfied:
            result["evidenceCoverage"] = {
                "sourceIncomplete": True,
                "reason": "completion_claim_unsatisfied",
            }
        elif (task_status := (plan.get("task") or {}).get("status")) in {"reported", "unconfirmed"}:
            result["evidenceCoverage"] = {"taskStatus": task_status}
        return result

    error = str(issue_description(notice) or notice.get("message") or gate.get("why") or failure.get("error")
                or ("The child submitted a report without confirming completion." if report.strip() else "")
                or "The child Agent stopped without a report that could be delivered.")
    runtime_failure = runtime_error(
        str(reason or next_step or "sub_agent_task_failed"), message=redact_public_evidence(error),
        detail=redact_public_evidence(notice.get("detail")), retryable=notice.get("retryable"),
    )
    # An older tool error may have won the completion gate before a pending
    # write. Keep both facts. A child report is not verification of the write.
    if execution_worker and run_status in {"blocked", "failed"} and reason in {"tool_failed", "write_readback_pending"}:
        if reason == "write_readback_pending" or any(
            action.get("status") == "pending" and (action.get("outcome") or {}).get("safeToRetry") is False
            and (action.get("outcome") or {}).get("persistenceState") == "unknown" for action in settled
        ):
            return {"ok": False, "status": "paused", "reason": "write_readback_pending",
                    "finalReport": report, "summaryText": report or runtime_failure["message"],
                    "error": runtime_failure["message"], "errorCode": runtime_failure["code"],
                    "runtimeError": runtime_failure}
    delivered_blocker_report = report if run_status == "blocked" or (
        run_status in {"failed", "completed"} and not plan.get("hardError") and not plan.get("scopeDenied")
    ) else ""
    return {"ok": False, "status": "failed" if run_status == "completed" else run_status,
            "finalReport": delivered_blocker_report,
            "summaryText": delivered_blocker_report or runtime_failure["message"], "error": runtime_failure["message"],
            "errorCode": runtime_failure["code"], "runtimeError": runtime_failure,
            **({"reason": runtime_failure["code"]} if reason else {})}


def child_failure_notes(raw):
    notes = []
    for row in raw.get("steps") or ():
        if not isinstance(row, dict):
            continue
        if row.get("tool") == "vrcforge_shell_process":
            result = row.get("result")
            session = result.get("session") if isinstance(result, dict) else None
            if isinstance(session, dict) and session.get("status") == "killed":
                notes.append(f"Shell stopped by request (exit code {session.get('exitCode')}).")
        if not (reason := classify_runtime_step_failure(row)):
            continue
        detail = row.get("error") or (row.get("outcome") or {}).get("summary") or row.get("summary") or reason
        notes.append(f"{row.get('tool')}: {summarize_text(redact_public_evidence(str(detail)), 240)}")
    return list(dict.fromkeys(notes))
