"""Join scoped runtime receipts, question feedback and accepted memory to a progress mutation."""
from __future__ import annotations

import hashlib
import json
import ntpath
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import cache
from threading import RLock
from typing import Any

from agent_native_history_store import project_native_binding
from agent_receipt_facts import extract_receipt_facts
from agent_question_service import AgentQuestionServiceError
from backend.common.values import ensure_dict
from backend.providers.configuration_service import ProviderApiConfig
from backend.tasks.progress import AgentProgressDomain, ProgressEvidence, _step_refs, cited_progress_refs, progress_investigation_uses
from backend.tasks import todo_milestones
from backend.tasks.todo_gates import UNCHECKED_TODO_STATUSES
from backend.tools.contracts import AgentGatewayError
from execution_target import project_root_key


@dataclass
class ProgressWrites:
    progress: AgentProgressDomain
    state_lock: RLock
    read_run_events: Callable
    diagnostic_records: Callable
    get_question: Callable
    prepare_history: Callable
    read_graph: Callable
    active_config: Callable[[], ProviderApiConfig] | None
    read_epoch: Callable[..., int] | None = None

    def requirement_graph(self, session_id: str, project_root: str) -> dict[str, Any] | None:
        if not session_id:
            return None
        turn = self.progress.turn.get()
        if turn is not None:
            binding = turn.binding_for(session_id, project_root)
            graph = self.read_graph(session_id, binding=binding) if binding else None
            return graph or turn.legacy_graph
        if self.active_config is None:
            return None
        config = self.active_config()
        route = config.native_binding()
        if not route:
            return None
        binding = project_native_binding(project_root)
        legacy = hashlib.sha256((route + "\n" + ntpath.normcase(ntpath.normpath(project_root or ""))).encode()).hexdigest()
        self.prepare_history(session_id, binding, legacy, replace(config, thinking_level="").native_binding())
        return self.read_graph(session_id, binding=binding)

    def _scope(self, params, progress_id):
        previous = self.progress.find(progress_id, params) if progress_id else {}
        session = params.get("sessionId") or params.get("session_id") or previous.get("sessionId") or ""
        project = params.get("projectRoot") or params.get("projectPath") or params.get("project_root") or previous.get("projectRoot") or ""
        return str(session).strip(), str(project).strip()

    def _cited_steps(self, refs, session, project):
        turn = self.progress.turn.get()
        steps = ([s for s in turn.steps if s.get("actionId") in refs]
                 if turn and turn.session_id == session and turn.project_root and project_root_key(turn.project_root) == project_root_key(project) else [])
        if session:
            needles = tuple(json.dumps(ref, ensure_ascii=False) for ref in refs)
            try:
                for row in self.read_run_events(session, "", contains=needles, translate_io_error=False):
                    if row.get("projectRoot") and project_root_key(row["projectRoot"]) == project_root_key(project):
                        steps.extend(s for s in row.get("steps", ()) if not s.get("historical") and refs.intersection(_step_refs(s)))
            except OSError:
                pass  # Cited receipts can be unavailable while the work item itself remains editable.
        return steps

    def _harness_receipts(self, session, project):
        turn = self.progress.turn.get()
        exact = turn and turn.session_id == session and project_root_key(turn.project_root) == project_root_key(project)
        steps = []
        if session:
            for row in self.read_run_events(session, "", contains='"harnessObservedAt"', translate_io_error=False):
                if project_root_key(row.get("projectRoot") or "") == project_root_key(project):
                    steps.extend(step for step in row.get("steps", ()) if step.get("harnessObservedAt"))
        if exact:
            steps.extend(step for step in turn.steps if step.get("harnessObservedAt"))
        epoch = turn.compaction_epoch if exact else (
            self.read_epoch(session, binding=project_native_binding(project)) if session and self.read_epoch else 0
        )
        # A resumed step can be retained in more than one run boundary.
        ordered = {(step["harnessObservedAt"], step.get("receiptId"), step.get("actionId")): step for step in steps}
        return sorted(ordered.values(), key=lambda step: step["harnessObservedAt"]), epoch

    @contextmanager
    def _transaction(self, params, progress_id=""):
        params = params or {}
        rows = params.get("items") or params.get("plan") or [params]
        rows = [row for row in rows if isinstance(row, Mapping)] if isinstance(rows, list) else []
        uses = progress_investigation_uses(params)
        refs = cited_progress_refs(uses)
        refs.update(todo_milestones.cited_refs(params))
        settling = params.get("checkObservation") is not None or any(
            str(row.get("status") or "").strip().lower() == "completed" for row in rows
        )
        if settling:
            for row in rows:
                item_id = str(row.get("progressId") or row.get("id") or progress_id or "")
                if not item_id:
                    continue
                try:
                    previous = self.progress.find(item_id, params, include_retained=True)
                except AgentGatewayError as exc:
                    if exc.status_code == 404:
                        continue
                    raise
                refs.update(todo_milestones.cited_refs({"investigation": previous.get("investigation") or {}}))
                refs.update(ref for ref in ensure_dict(previous.get("completionEvidence")).values() if isinstance(ref, str))
                refs.update(check["evidenceRef"] for check in previous.get("harnessChecks", ())
                            if check.get("status") == "verified" and isinstance(check.get("evidenceRef"), str))
        evidence = ProgressEvidence()
        if settling:
            evidence.harness = cache(lambda: self._harness_receipts(*self._scope(params, progress_id)))
        if refs:
            evidence.steps = self._cited_steps(refs, *self._scope(params, progress_id))
            evidence.receipt_facts = extract_receipt_facts(evidence.steps)
        with self.state_lock:
            linked = any(row.get("requirementIds") for row in rows)
            if linked or uses:
                session, project = self._scope(params, progress_id)
                if linked:
                    evidence.graph = self.requirement_graph(session, project)
                if uses:
                    try:
                        evidence.experiences = {row["memoryId"] for row in self.diagnostic_records(project)}
                    except (OSError, ValueError):
                        pass
                    for ref in {use.get("observationRef") for use in uses if isinstance(use.get("observationRef"), str)}:
                        try:
                            evidence.questions[ref] = self.get_question(ref, session_id=session, project_root=project)
                        except (AgentQuestionServiceError, OSError):
                            pass
            yield evidence

    def replace(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._transaction(params) as evidence:
            return self.progress.replace(params, evidence)

    def unfinished_handoff(self, session_id: str, project_root: str) -> list[dict[str, Any]]:
        rows = self.progress.list(limit=None, session_id=session_id, project_root=project_root, exact_scope=True)["items"]
        return [
            {key: item[key] for key in ("progressId", "title", "summary", "status", "order") if key in item}
            for item in rows if item.get("status") in UNCHECKED_TODO_STATUSES
        ]

    def seed_handoff(self, session_id: str, project_root: str, items: list[dict[str, Any]]) -> None:
        unchecked = [item for item in items if isinstance(item, dict) and item.get("status") in UNCHECKED_TODO_STATUSES]
        if not unchecked:
            return
        with self.state_lock:
            # A cleared or completed receiving rail is also owned state. The
            # one-time handoff must not reopen it after a retry or restart.
            projected = self.progress.project(include_deleted=True, include_replacement_tombstones=True, include_retained=True)
            if self.progress.scoped_todos(session_id, project_root, projected=list(projected.values())):
                return
            self.progress.replace({"sessionId": session_id, "projectRoot": project_root, "items": unchecked}, ProgressEvidence())
        self.progress.publish(session_id, project_root)

    def create(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._transaction(params) as evidence:
            return self.progress.create(params, evidence)

    def update(self, progress_id: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._transaction(params, progress_id) as evidence:
            return self.progress.update(progress_id, params, evidence)

    def delete(self, progress_id: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.update(progress_id, {**(params or {}), "status": "deleted"})

    def accept_visual(self, question: Mapping[str, Any], goal, questions) -> None:
        seed = ensure_dict(question.get("runtimeTaskSeed"))
        question_id = str(question.get("questionId") or "")
        tool = str(seed.get("requestedTool") or "")
        settles = str(question.get("rechecksQuestionId") or "")
        if question_id and question.get("reviewedActionIds") and question.get("reviewedTodoIds"):
            self.progress.settle_trial(str(question.get("sessionId") or ""), str(question.get("projectRoot") or ""),
                                       question=question)
        if not question_id or not (tool or settles):
            return
        receipt = {"id": question_id, "tool": tool, "source": "authenticated_question_answer",
                   "arguments": ensure_dict(seed.get("requestedArguments")),
                   "result": {"questionId": question_id, "question": question.get("question"),
                              "resolution": "pass", "answer": question.get("answer")}}
        milestone_facts = {}
        if question.get("resolution") == "pass":
            from backend.common.values import utc_now_iso
            for todo_id in question.get("reviewedTodoIds", ()):
                item = next((row for row in self.progress.scoped_todos(
                    str(question.get("sessionId") or ""), str(question.get("projectRoot") or "")
                ) if row["progressId"] == todo_id), None)
                if item:
                    fact = todo_milestones.visual_review_fact(
                        todo_id=todo_id, target=todo_milestones.target_for_todo(item), question_id=question_id,
                        status="completed", observed_at=str(question.get("answeredAt") or utc_now_iso()),
                        rechecks_question_id=str(question.get("rechecksQuestionId") or ""),
                    )
                    if fact:
                        milestone_facts.setdefault(todo_id, []).append(fact)
        if tool:
            goal.record_acceptance(str(seed.get("acceptanceGoalId") or ""), {
                "chatId": seed.get("parentChatId"), "sessionId": question.get("sessionId"),
                "projectRoot": question.get("projectRoot"),
            }, receipt)
        self.progress.advance(
            str(question.get("sessionId") or ""), str(question.get("projectRoot") or ""),
            [{**receipt, "visualAcceptance": True, "reviewedTodoIds": question.get("reviewedTodoIds", [])}],
            settles_visual_question_id=settles, rechecked_questions=questions.rechecked_questions(settles),
            milestone_facts=milestone_facts,
        )

    def reopen_visual(self, question: Mapping[str, Any], questions) -> None:
        session_id = str(question.get("sessionId") or "")
        project_root = str(question.get("projectRoot") or "")
        question_id = str(question.get("questionId") or "")
        if not session_id or not question_id:
            return
        with self.state_lock:
            if question_id not in {issue["questionId"] for issue in questions.unresolved_visual_feedback(
                    session_id=session_id, project_root=project_root)}:
                return
            changed = self.progress.reopen_visual_feedback(question)
        if changed:
            self.progress.publish(session_id, project_root)
