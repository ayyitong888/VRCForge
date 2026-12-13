"""Durable progress transactions, receipt settlement and scoped read projections."""
from __future__ import annotations

import secrets
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any

import agent_command_safety as command_safety
from agent_investigation_context import todo_investigation
from agent_progress_evidence import matched_checks, step_refs as _step_refs
from atomic_file_replace import iter_jsonl_generations
from backend.common.records import EventJournal
from backend.common.redaction import redact_sensitive
from backend.common.values import ensure_dict, ensure_list, summarize_text
from backend.compaction.completion_facts import RUNTIME_READ
from backend.tasks import asset_trials, todo_gates, todo_milestones, todo_pointer, todo_progress_state
from backend.tools.contracts import AgentGatewayError
from execution_target import project_root_key
from external_tool_result_contract import INCOMPLETE_OPERATION_STATES, is_mcp_error_status, receipt_operation_status


@dataclass(frozen=True)
class ProgressTurn:
    session_id: str
    project_root: str
    native_binding: str
    legacy_graph: dict[str, Any] | None
    steps: tuple[dict[str, Any], ...]
    compaction_epoch: int = 0
    completion_receipts: tuple[dict[str, Any], ...] = ()
    user_inputs: tuple[tuple[str, str], ...] = ()

    def binding_for(self, session_id: str, project_root: str) -> str:
        if bool(project_root) != bool(self.project_root):
            raise AgentGatewayError("Requirement graph does not belong to this project.", status_code=404)
        require_agent_item_scope(
            {"sessionId": self.session_id, "projectRoot": self.project_root},
            {"sessionId": session_id, "projectRoot": project_root}, label="Requirement graph",
        )
        return self.native_binding


@dataclass
class ProgressEvidence:
    graph: dict[str, Any] | None = None
    steps: list[dict[str, Any]] = field(default_factory=list)
    questions: dict[str, dict[str, Any]] = field(default_factory=dict)
    experiences: set[str] = field(default_factory=set)
    receipt_facts: list[dict[str, Any]] = field(default_factory=list)


def require_agent_item_scope(existing: dict[str, Any], params: dict[str, Any], *, label: str) -> None:
    requested_session = str(params.get("sessionId") or params.get("session_id") or "").strip()
    existing_session = str(existing.get("sessionId") or "").strip()
    if requested_session and requested_session != existing_session:
        raise AgentGatewayError(f"{label} does not belong to this session.", status_code=404)
    requested_project = str(params.get("projectRoot") or params.get("project_root") or params.get("projectPath") or "").strip()
    existing_project = str(existing.get("projectRoot") or "").strip()
    if requested_project and command_safety.normalize_filesystem_path(
        requested_project
    ) != command_safety.normalize_filesystem_path(existing_project):
        raise AgentGatewayError(f"{label} does not belong to this project.", status_code=404)


def progress_investigation_uses(params: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    rows = params.get("items") or params.get("plan") or [params]
    if not isinstance(rows, list):
        return []
    return [
        use for row in rows if isinstance(row, Mapping) and isinstance(row.get("investigation"), Mapping)
        if isinstance(uses := row["investigation"].get("useOutcomes"), list)
        for use in uses if isinstance(use, Mapping)
    ]


def cited_progress_refs(uses: list[Mapping[str, Any]]) -> set[str]:
    return {use[key] for use in uses for key in ("actionRef", "observationRef") if isinstance(use.get(key), str)}


def _unsuccessful(receipt):
    if receipt.get("failure"):
        return True
    for data in (receipt, receipt.get("outcome"), receipt.get("result")):
        if isinstance(data, Mapping):
            status = data.get("status")
            if (data.get("ok") is False or data.get("error") or data.get("isError") is True
                    or is_mcp_error_status(status) or status in INCOMPLETE_OPERATION_STATES
                    or status in {"blocked", "pending", "running", "queued"}
                    or (status and receipt_operation_status(data, write=True) == "awaiting_approval")):
                return True
    return False


def _use_attribution(use, experiences, work_refs, actions, observations):
    action = actions.get(use.get("actionRef"))
    observation = observations.get(use.get("observationRef"))
    if action is not None:
        outcome = action.get("outcome")
        outcome = outcome if isinstance(outcome, Mapping) else {}
        use["actionStatus"] = outcome.get("status") or action.get("status") or ("failed" if _unsuccessful(action) else "unknown")
    if observation is not None:
        use["observationStatus"] = observation.get("resolution") or observation.get("status") or "unknown"
    linked = use.get("workItemRef") in work_refs and use.get("experienceId") in experiences
    if linked and ((action is not None and observation is not None) or use.get("attribution") == "attributed"):
        use["attribution"] = "attributed"
    else:
        use["attribution"] = "unresolved"


def attribute_todo_uses(investigation, item, evidence: ProgressEvidence, previous):
    links, feedback = set(), set()
    def link(summary):
        links.update(summary.get("deliveryRefs", ()))
        links.add((summary.get("lastAttempt") or {}).get("actionRef"))
        feedback.update(summary.get("feedbackRefs", ()))
    link(investigation)
    link(previous.get("investigation") or {})
    links.update((previous.get("completionEvidence") or {}).values())
    feedback.update(previous.get("pendingVisualReviewIds") or [])
    actions, observations = {}, {}
    for step in evidence.steps:
        action = step.get("actionId")
        refs = _step_refs(step)
        if action and not refs.isdisjoint(links):
            actions[action] = step
            observations.update(dict.fromkeys(refs, step))
    for use in investigation["useOutcomes"]:
        ref = use.get("observationRef")
        if ref and ref not in observations and ref in feedback:
            question = evidence.questions.get(ref, {})
            if question.get("status") == "answered" and (not question.get("reviewedTodoIds") or item in question["reviewedTodoIds"]):
                observations[ref] = question
    for use in investigation["useOutcomes"]:
        use["reportKnown"] = bool(use.get("outcome"))
        _use_attribution(use, evidence.experiences, {item}, actions, observations)


class AgentProgressDomain:
    def __init__(self, lock: RLock, journal: EventJournal, log_path: Path,
                 changed: Callable[[dict[str, Any]], None]) -> None:
        self._lock = lock
        self.journal = journal
        self.log_path = log_path
        self.changed = changed
        self.turn: ContextVar[ProgressTurn | None] = ContextVar("progress_turn", default=None)

    def scene_save_deferred(self, session_id: str, project_root: str) -> bool:
        return bool(session_id and project_root and any(
            item.get("deferSceneSave") is True and item.get("status") in {"pending", "running", "in_progress", "blocked"}
            for item in self.scoped_todos(session_id, project_root)
        ))

    def _completion_turn(self, session_id, project_root):
        turn = self.turn.get()
        if not session_id or not turn or turn.session_id != session_id:
            return None
        if not project_root or not turn.project_root:
            return turn if not (project_root or turn.project_root) else None
        return turn if project_root_key(turn.project_root) == project_root_key(project_root) else None

    def replace(self, params: dict[str, Any] | None, evidence: ProgressEvidence) -> dict[str, Any]:
        params = params or {}
        todo_gates.require_model_editable(params)
        raw_items = params.get("items") or params.get("plan")
        if raw_items is None and params.get("items") == []:
            raw_items = []
        if not isinstance(raw_items, list):
            raise AgentGatewayError("Progress replacement requires an items or plan array; use [] to clear explicitly.", status_code=400)
        project_root = str(params.get("projectRoot") or params.get("project_root") or params.get("projectPath") or "").strip()
        session_id = str(params.get("sessionId") or params.get("session_id") or "").strip()
        existing = {item["progressId"]: item for item in self._write_scope(session_id, project_root)}
        normalized_items: list[dict[str, Any]] = []
        inputs: dict[str, dict] = {}
        completion_pending: list[dict[str, str]] = []
        requested_requirements: dict[str, set[str]] = {}
        turn = self._completion_turn(session_id, project_root)
        for index, item in enumerate(raw_items):
            if not isinstance(item, dict):
                continue
            todo_gates.require_model_editable(item)
            title = summarize_text(str(item.get("title") or item.get("step") or item.get("content") or "").strip(), 240)
            if not title:
                continue
            supplied_id = item.get("progressId") or item.get("id")
            progress_id = summarize_text(str(supplied_id), 120) if supplied_id else self._new_progress_id()
            previous = existing.get(progress_id, {})
            status = str(item.get("status") or previous.get("status") or "pending").strip().lower()
            if status not in {"pending", "in_progress", "running", "completed", "cancelled", "blocked", "deleted"}:
                status = "pending"
            entry = {
                "progressId": progress_id,
                "instanceId": previous.get("instanceId") if previous else "todo:" + (self._new_progress_id() if supplied_id else progress_id),
                "title": title,
                "summary": summarize_text(str(item.get("summary", item.get("description", previous.get("summary"))) or ""), 1000),
                "status": status,
                "order": int(item.get("order") if isinstance(item.get("order"), int) else index),
                "owner": summarize_text(str(item.get("owner") or "agent"), 80),
            }
            if progress_id in inputs:
                raise AgentGatewayError(f"Progress replacement contains duplicate progressId: {progress_id}.", status_code=400)
            inputs[progress_id] = item
            todo_gates.retain_progress_state(entry, previous)
            self._bind_todo_investigation(entry, item, evidence, previous, scope=(session_id, project_root))
            todo_progress_state.bind_checks(entry, item, previous, turn, evidence.graph)
            if links := todo_progress_state.bind_requirements(entry, item, previous):
                requested_requirements[entry["progressId"]] = links
            normalized_items.append(entry)
        if raw_items and not normalized_items:
            raise AgentGatewayError("Nonempty progress replacement must contain at least one titled item; use [] to clear explicitly.", status_code=400)
        routed = todo_progress_state.scoped_completion_receipts(turn.completion_receipts, [
            {**existing.get(row["progressId"], {}), **row, "status": existing.get(row["progressId"], {}).get("status")}
            for row in normalized_items
        ]) if turn and turn.completion_receipts else {}
        for entry in normalized_items:
            key = entry["progressId"]
            if pending := todo_progress_state.bind_completion(
                entry, inputs[key], existing.get(key, {}), evidence, routed.get(key, ()),
            ):
                completion_pending.append(pending)
            todo_gates.require_no_open_terminal(entry)
        todo_progress_state.validate_requirements(requested_requirements, session_id, evidence.graph)
        changes = todo_progress_state.require_retained_completion_checks(existing.values(), normalized_items, params, turn)
        event = {
            "event": "progress_replaced",
            "projectRoot": project_root,
            "sessionId": session_id,
            "items": normalized_items,
        }
        self.journal.append(self.log_path, "vrcforge.agent_progress.v1", event)
        scoped, omitted = asset_trials.scoped_projection(self, session_id, project_root, tombstones=True)
        active = [row for row in scoped if row.get("status") != "deleted"]
        snapshot = self._agent_progress_page(active, limit=50, project_root=project_root, session_id=session_id)
        asset_trials.report_detached(snapshot, scoped, omitted)
        snapshot.update(todo_progress_state.removed_completion_checks(existing.values(), active, changes))
        expected = {row["progressId"]: redact_sensitive(row) for row in normalized_items}
        observed = {
            row["progressId"]: redact_sensitive(row)
            for row in scoped
        }
        if (len(expected) == len(normalized_items)
                and observed.keys() == expected.keys()
                and all(all(observed[item_id].get(key) == value for key, value in row.items())
                        for item_id, row in expected.items())):
            snapshot["readbackVerified"] = True
        if completion_pending:
            snapshot["completionPending"] = completion_pending
        return snapshot

    @staticmethod
    def _new_progress_id() -> str:
        return f"progress_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{secrets.token_hex(3)}"

    def create(self, params: dict[str, Any] | None, evidence: ProgressEvidence) -> dict[str, Any]:
        params = params or {}
        todo_gates.require_model_editable(params)
        title = summarize_text(str(params.get("title") or params.get("step") or params.get("content") or "").strip(), 240)
        if not title:
            raise AgentGatewayError("Progress title is required.", status_code=400)
        progress_id = self._new_progress_id()
        event = {
            "event": "progress_created",
            "status": str(params.get("status") or "pending").strip().lower() or "pending",
            "progressId": progress_id,
            "instanceId": "todo:" + progress_id,
            "title": title,
            "summary": summarize_text(str(params.get("summary") or params.get("description") or ""), 1000),
            "projectRoot": str(params.get("projectRoot") or params.get("project_root") or params.get("projectPath") or "").strip(),
            "sessionId": str(params.get("sessionId") or params.get("session_id") or "").strip(),
            "owner": summarize_text(str(params.get("owner") or "agent"), 80),
            "order": int(params.get("order")) if isinstance(params.get("order"), int) else 0,
        }
        self._bind_todo_investigation(event, params, evidence, {})
        turn = self._completion_turn(event["sessionId"], event["projectRoot"])
        pending = self._bind_completion(event, params, {}, evidence, turn)
        requested_requirements = todo_progress_state.bind_requirements(event, params, {})
        if requested_requirements:
            todo_progress_state.validate_requirements({progress_id: requested_requirements}, event["sessionId"], evidence.graph)
        todo_gates.require_no_open_terminal(event)
        self.journal.append(self.log_path, "vrcforge.agent_progress.v1", event)
        progress = self.find(progress_id, event)
        return {"ok": True, "progress": progress,
                "readbackVerified": all(progress.get(key) == value for key, value in event.items()),
                **({"completionPending": [pending]} if pending else {})}

    def update(self, progress_id: str, params: dict[str, Any] | None, evidence: ProgressEvidence) -> dict[str, Any]:
        params = params or {}
        todo_gates.require_model_editable(params)
        progress_id = str(progress_id or "").strip()
        if not progress_id:
            raise AgentGatewayError("progressId is required.", status_code=400)
        existing = self.find(progress_id, params, include_retained=True, mark_unlisted=True)
        was_listed = not existing.pop("_unlisted", False)
        require_agent_item_scope(existing, params, label="Progress item")
        status = str(params.get("status") or existing.get("status") or "pending").strip().lower()
        if status not in {"pending", "in_progress", "running", "completed", "cancelled", "blocked", "deleted"}:
            raise AgentGatewayError("Progress status must be pending, in_progress, running, completed, cancelled, blocked, or deleted.", status_code=400)
        event = {
            "event": "progress_updated",
            "status": status,
            "progressId": progress_id,
            "instanceId": existing.get("instanceId"),
            "title": summarize_text(str(params.get("title") or existing.get("title") or ""), 240),
            "summary": summarize_text(str(params.get("summary") or params.get("description") or existing.get("summary") or ""), 1000),
            "projectRoot": str(params.get("projectRoot") or existing.get("projectRoot") or ""),
            "sessionId": str(params.get("sessionId") or existing.get("sessionId") or ""),
            "owner": summarize_text(str(params.get("owner") or existing.get("owner") or "agent"), 80),
            "order": int(params.get("order")) if isinstance(params.get("order"), int) else int(existing.get("order") or 0),
        }
        todo_gates.retain_progress_state(event, existing)
        self._bind_todo_investigation(event, params, evidence, existing)
        turn = self._completion_turn(event["sessionId"], event["projectRoot"])
        pending = self._bind_completion(event, params, existing, evidence, turn)
        requested_requirements = todo_progress_state.bind_requirements(event, params, existing)
        if requested_requirements:
            todo_progress_state.validate_requirements({progress_id: requested_requirements}, event["sessionId"], evidence.graph)
        todo_gates.require_no_open_terminal(event)
        before = [existing] if was_listed else []
        changes = todo_progress_state.require_retained_completion_checks(before, [event], params, turn, progress_id)
        self.journal.append(self.log_path, "vrcforge.agent_progress.v1", event)
        progress = self.find(progress_id, event)
        return {"ok": True, "progress": progress,
                "readbackVerified": all(progress.get(key) == value for key, value in event.items()),
                **({"completionPending": [pending]} if pending else {}),
                **todo_progress_state.removed_completion_checks(before, [progress], changes)}

    def _write_scope(self, session_id: str, project_root: str) -> list[dict[str, Any]]:
        return self.scoped_todos(session_id, project_root, projected=list(self.project(include_retained=True).values()))

    def _bind_completion(self, entry, values, previous, evidence, turn):
        todo_progress_state.bind_checks(entry, values, previous, turn, evidence.graph)
        receipts = ()
        if turn and turn.completion_receipts and "completionChecks" in values:
            items = {row["progressId"]: row for row in self.scoped_todos(entry["sessionId"], entry["projectRoot"])}
            key = entry["progressId"]
            items[key] = {**previous, **entry, "status": previous.get("status")}
            receipts = todo_progress_state.scoped_completion_receipts(turn.completion_receipts, items.values())[key]
        return todo_progress_state.bind_completion(entry, values, previous, evidence, receipts)

    def _bind_todo_investigation(self, entry: dict[str, Any], values: dict[str, Any], evidence: ProgressEvidence,
                                 previous, scope=None) -> None:
        if "investigation" in values and values["investigation"] is None:
            entry["investigation"] = None
        elif isinstance(summary := values.get("investigation"), dict):
            investigation = todo_investigation(summary)
            if investigation and investigation.get("useOutcomes"):
                attribute_todo_uses(investigation, entry["progressId"], evidence, previous)
            entry["investigation"] = todo_pointer.retain_wardrobe_avatar(investigation, previous)
            asset_trials.bind_attempt(entry, self.turn.get(), scope)
        todo_pointer.invalidate_changed_wardrobe_read(entry, previous)

    def scoped_todos(
        self, session_id: str, project_root: str, *, projected: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        def project_key(path: str) -> str:
            return command_safety.normalize_filesystem_path(path) if path else ""

        normalized_root = project_key(project_root)
        return [
            item for item in (self.project().values() if projected is None else projected)
            if item.get("sessionId") == session_id
            and project_key(str(item.get("projectRoot") or "")) == normalized_root
        ]

    def settle_trial(self, session_id, project_root, receipt=None, *, question=None):
        with self._lock:
            return asset_trials.settle_scoped(self, session_id, project_root, receipt, question)

    def completion_tools(self, session_id: str, project_root: str) -> set[str]:
        return {
            check.get("tool", RUNTIME_READ) for item in self.scoped_todos(session_id, project_root)
            if item.get("status") in {"pending", "in_progress", "running", "blocked"}
            for check in item.get("completionChecks", [])
        }

    def note_wardrobe_target(self, session_id: str, project_root: str, avatar: str, epoch: int) -> None:
        with self._lock:
            binding = todo_gates.wardrobe_pointer_binding(self.scoped_todos(session_id, project_root), avatar, epoch)
            if not binding:
                return
            self.journal.append(self.log_path, "vrcforge.agent_progress.v1", {
                "event": "progress_updated", "sessionId": session_id, "projectRoot": project_root, **binding,
            })
        self.publish(session_id, project_root)

    def note_harness_pointer_read(self, session_id: str, project_root: str, epoch, consumed, *, observed_avatar="") -> None:
        with self._lock:
            for item in self.scoped_todos(session_id, project_root):
                if item["status"] not in todo_gates.ACTIVE_STATUSES or not item.get("pointerId"):
                    continue
                if not (update := todo_pointer.read_pointer_update(item, epoch, consumed, observed_avatar)):
                    continue
                self.journal.append(self.log_path, "vrcforge.agent_progress.v1", {
                    "event": "progress_updated", "progressId": item["progressId"],
                    "sessionId": session_id, "projectRoot": item["projectRoot"], **update,
                })

    def advance(
        self, session_id: str, project_root: str, receipts: list[dict[str, Any]], *, publish: bool = False,
        settles_visual_question_id: str = "", rechecked_questions: tuple[dict[str, str], ...] = (),
        milestone_facts: Mapping[str, list[dict[str, Any]]] | None = None,
    ) -> None:
        if not session_id:
            return
        with self._lock:
            items = self.scoped_todos(session_id, project_root)
            routed = todo_progress_state.scoped_completion_receipts(receipts, items, settles_visual_question_id)
            for item in items:
                scoped_receipts = routed[item["progressId"]]
                if not scoped_receipts:
                    continue
                checks = item.get("completionChecks") or []
                pending_reviews = ensure_list(item.get("pendingVisualReviewIds"))
                remaining_reviews = [review for review in pending_reviews if review != settles_visual_question_id]
                review_settled = remaining_reviews != pending_reviews
                stale_ids = set(ensure_list(item.get("rejectedVisualActionIds")))
                fresh_receipts = todo_gates.eligible_completion_receipts(
                    scoped_receipts, stale_ids, pending_reviews and not review_settled)
                facts = [*(milestone_facts or {}).get(item["progressId"], ()),
                         *todo_milestones.matching_receipt_facts(checks, fresh_receipts)]
                added_milestones = todo_milestones.append_receipt_facts(
                    item.get("milestones"), facts, {receipt["id"] for receipt in fresh_receipts},
                )
                milestones_changed = added_milestones != item.get("milestones", [])
                if ((not checks and not review_settled and not milestones_changed)
                        or item.get("status") not in {"pending", "in_progress", "running", "blocked"}):
                    continue
                previous = ensure_dict(item.get("completionEvidence"))
                previous_pages = ensure_dict(item.get("completionPages"))
                pages = dict(previous_pages)
                evidence = matched_checks(checks, previous, fresh_receipts, page_coverage=pages,
                                          rechecked_questions=rechecked_questions if review_settled else ())
                todo_milestones.settle_checks(checks, evidence, added_milestones)
                if evidence == previous and pages == previous_pages and not review_settled and not milestones_changed:
                    continue
                complete = checks and len(evidence) == len(checks) and not remaining_reviews
                self.journal.append(self.log_path, "vrcforge.agent_progress.v1", {
                    "event": "progress_updated",
                    "progressId": item["progressId"],
                    "instanceId": item.get("instanceId"),
                    "sessionId": session_id,
                    "projectRoot": item["projectRoot"],
                    "status": "completed" if complete else item["status"],
                    "completionEvidence": evidence,
                    "completionPages": pages,
                    "milestones": added_milestones,
                    **({"pendingVisualReviewIds": remaining_reviews} if review_settled else {}),
                    **({"rejectedVisualActionIds": []} if stale_ids and not item.get("harnessChecks")
                       and (complete or not checks and not remaining_reviews) else {}),
                })
                publish = True
        if publish:
            self.publish(session_id, project_root)

    def publish(self, session_id: str, project_root: str) -> None:
        try:
            self.changed(self.list(session_id=session_id, project_root=project_root,
                                                                    exact_scope=True))
        except Exception:
            # The existing progress endpoint can recover the durable update.
            pass

    def reopen_visual_feedback(self, question: Mapping[str, Any]) -> bool:
        session_id = str(question.get("sessionId") or "")
        project_root = str(question.get("projectRoot") or "")
        question_id = str(question.get("questionId") or "")
        if not session_id or not question_id:
            return False
        seed = ensure_dict(question.get("runtimeTaskSeed"))
        reviewed_action_ids = ensure_list(question.get("reviewedActionIds"))
        visual_actions = set(question.get("reviewedVisualReceiptIds", (
            question.get("reviewedVisualActionIds") if reviewed_action_ids else seed.get("managedVisualCaptureActionIds")
        )) or ())
        review_todos = set(ensure_list(question.get("reviewedTodoIds")))
        rechecks = question.get("rechecksQuestionId")
        unassessed = question.get("resolution") in {"later", "uncertain"}
        question_ref = {"question": question.get("question"), "questionId": question_id}
        # Select the checks that this question actually requested. The hypothetical
        # pass is used solely for selector matching and cannot complete a TODO.
        asked = {"id": question_id, "tool": seed.get("requestedTool"),
                 "arguments": {**ensure_dict(seed.get("requestedArguments")), **question_ref},
                 "result": {**question_ref, "resolution": "pass"}}
        publish = False
        with self._lock:
            items = self.scoped_todos(session_id, project_root)
            for item in items:
                if item.get("status") in {"cancelled", "deleted"} or (review_todos and item["progressId"] not in review_todos):
                    continue
                checks = item.get("completionChecks") or []
                evidence = ensure_dict(item.get("completionEvidence"))
                pending_reviews = ensure_list(item.get("pendingVisualReviewIds"))
                if question_id in pending_reviews:
                    continue
                question_checks = {
                    str(index) for index, check in enumerate(checks)
                    if "tool" in check and (set(question_ref) & (check["arguments"].keys() | check["result"].keys()))
                    and matched_checks([check], {}, [asked])
                }
                visual_refs = visual_actions | set(reviewed_action_ids)
                harness = None if unassessed else todo_gates.revoke_harness_visual_checks(item, visual_refs)
                if not (
                    item["progressId"] in review_todos
                    or rechecks in pending_reviews
                    or (question_checks and item.get("status") == "completed")
                    or question_checks.intersection(evidence)
                    or visual_refs.intersection(evidence.values()) or harness is not None
                ):
                    continue
                revoked = set() if unassessed else question_checks | {slot for slot, action in evidence.items() if action in visual_actions}
                if item.get("status") == "completed" and (unassessed or checks and not revoked and harness is None):
                    # This answer raises a new discrepancy. The receipts that
                    # completed the original operation still stand.
                    continue
                stale = set(ensure_list(item.get("rejectedVisualActionIds")))
                if not unassessed:
                    stale.update(visual_refs if item.get("harnessChecks") else visual_actions)
                    stale.update(action for slot, action in evidence.items() if slot in revoked)
                status = item["status"] if unassessed else "in_progress"
                self.journal.append(self.log_path, "vrcforge.agent_progress.v1", {
                    "event": "progress_updated", "progressId": item["progressId"],
                    "instanceId": item.get("instanceId"),
                    "sessionId": session_id, "projectRoot": item["projectRoot"],
                    "status": status, "completionEvidence": {k: v for k, v in evidence.items() if k not in revoked},
                    "completionPages": {k: v for k, v in ensure_dict(item.get("completionPages")).items() if k not in revoked},
                    "pendingVisualReviewIds": [review for review in (*pending_reviews, question_id) if review != rechecks],
                    "rejectedVisualActionIds": sorted(stale),
                    "milestones": todo_milestones.invalidate_visual_reviews(
                        item.get("milestones"), question_id, item, question,
                    ) if not unassessed else item.get("milestones", []),
                    **({"harnessChecks": harness} if harness is not None else {}),
                })
                publish = True
        return publish

    def _has_progress_history(self) -> bool:
        return any(path.exists() for path in iter_jsonl_generations(self.log_path)[1:])

    def find(self, progress_id: str, params: dict[str, Any], *, include_retained=False, mark_unlisted=False) -> dict[str, Any]:
        matches = [
            item
            for item in self.project(include_deleted=True, include_retained=include_retained, mark_unlisted=mark_unlisted).values()
            if str(item.get("progressId") or "") == progress_id
        ]
        requested_session = str(params.get("sessionId") or params.get("session_id") or "").strip()
        requested_project = str(params.get("projectRoot") or params.get("project_root") or params.get("projectPath") or "").strip()
        if requested_session:
            matches = [item for item in matches if str(item.get("sessionId") or "") == requested_session]
        explicit_project = self.turn.get() is not None and "projectRoot" in params
        if requested_project or explicit_project:
            normalized_project = command_safety.normalize_filesystem_path(requested_project) if requested_project else ""
            matches = [
                item
                for item in matches
                if (command_safety.normalize_filesystem_path(str(item["projectRoot"])) if item.get("projectRoot") else "")
                == normalized_project
            ]
        if (not include_retained and (not matches or any(not item.get("instanceId") for item in matches))
                and self._has_progress_history()):
            return self.find(progress_id, params, include_retained=True, mark_unlisted=mark_unlisted)
        if not matches:
            raise AgentGatewayError(f"Progress item was not found: {progress_id}", status_code=404)
        if len(matches) > 1:
            raise AgentGatewayError("Progress item id is ambiguous; include sessionId and projectRoot.", status_code=409)
        return matches[0]

    def delete(self, progress_id: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        with self._lock:
            return self.update(progress_id, {**params, "status": "deleted"}, ProgressEvidence())

    def model_context(self, session_id, project_root):
        page = self.list(limit=None, session_id=session_id, project_root=project_root, exact_scope=True)
        return {"activeTodo": page["items"], **{k: page[k] for k in ("trialFacts", "trialFactsOmittedCount") if k in page}}

    def list(self, *, limit: int | None = 50, project_root: str = "", session_id: str = "",
                            exact_scope: bool = False) -> dict[str, Any]:
        if exact_scope or self.turn.get() is not None:
            progress, omitted = asset_trials.scoped_projection(self, session_id, project_root)
        else:
            return self._agent_progress_page(list(self.project().values()), limit=limit,
                                             project_root=project_root, session_id=session_id)
        page = self._agent_progress_page(progress, limit=limit, project_root=project_root, session_id=session_id)
        asset_trials.report_detached(page, progress, omitted)
        return page

    @staticmethod
    def _agent_progress_page(
        progress: list[dict[str, Any]], *, limit: int | None, project_root: str, session_id: str,
    ) -> dict[str, Any]:
        if project_root:
            normalized_project_root = command_safety.normalize_filesystem_path(project_root)
            progress = [
                item
                for item in progress
                if command_safety.normalize_filesystem_path(str(item.get("projectRoot") or ""))
                == normalized_project_root
            ]
        if session_id:
            progress = [item for item in progress if str(item.get("sessionId") or "") == session_id]
        page = sorted(progress, key=lambda item: (int(item.get("order") or 0), str(item.get("createdAt") or "")))
        if limit is not None:
            page = page[:max(1, limit)]
        return {"ok": True, "schema": "vrcforge.agent_progress.v1", "items": [redact_sensitive(item) for item in page], "count": len(page)}

    def project(
        self, *, include_deleted: bool = False, include_replacement_tombstones: bool = False,
        include_retained: bool = False, omitted_trials: dict | None = None, mark_unlisted: bool = False,
    ) -> dict[str, dict[str, Any]]:
        progress: dict[str, dict[str, Any]] = {}
        deleted: set[str] = set()

        def projection_key(progress_id: str, session_id: str, project_root: str) -> str:
            normalized_root = (
                command_safety.normalize_filesystem_path(project_root) if project_root else ""
            )
            return f"{session_id}\0{normalized_root}\0{progress_id}"

        paths = reversed(iter_jsonl_generations(self.log_path)) if include_retained else (self.log_path,)
        progress_events = (event for path in paths for event in self.journal.read(path, limit=0))
        for event in progress_events:
            event_name = str(event.get("event") or "")
            if event_name == "progress_replaced":
                session_id = str(event.get("sessionId") or "")
                project_root = str(event.get("projectRoot") or "")
                normalized_project_root = (
                    command_safety.normalize_filesystem_path(project_root) if project_root else ""
                )
                active_before = {}
                for existing_key, existing in progress.items():
                    existing_project = str(existing.get("projectRoot") or "")
                    same_session = str(existing.get("sessionId") or "") == session_id
                    same_project = (
                        command_safety.normalize_filesystem_path(existing_project)
                        == normalized_project_root
                        if normalized_project_root and existing_project
                        else existing_project == project_root
                    )
                    if same_session and same_project:
                        if existing_key not in deleted and existing.get("status") != "deleted":
                            active_before[existing_key] = existing
                        deleted.add(existing_key)
                for item in ensure_list(event.get("items")):
                    if not isinstance(item, dict):
                        continue
                    progress_id = str(item.get("progressId") or item.get("id") or "").strip()
                    if not progress_id:
                        continue
                    item_key = projection_key(progress_id, session_id, project_root)
                    deleted.discard(item_key)
                    previous = active_before.get(item_key, {})
                    progress[item_key] = {
                        **previous,
                        **item,
                        "id": progress_id,
                        "progressId": progress_id,
                        "projectRoot": project_root,
                        "sessionId": session_id,
                        "createdAt": previous.get("createdAt") or event.get("createdAt"),
                        "updatedAt": event.get("updatedAt") or event.get("createdAt") or previous.get("updatedAt"),
                    }
                    if omitted_trials is not None and item.get("status") == "deleted" and item.get("pendingTrial"):
                        omitted_trials[item_key, item.get("instanceId")] = progress[item_key]
                if omitted_trials is not None:
                    for key, old in active_before.items():
                        if key in deleted and old.get("pendingTrial"):
                            omitted_trials[key, old.get("instanceId")] = old
                continue
            progress_id = str(event.get("progressId") or "").strip()
            if not progress_id:
                continue
            event_session = str(event.get("sessionId") or "")
            event_project = str(event.get("projectRoot") or "")
            item_key = projection_key(progress_id, event_session, event_project)
            if str(event.get("status") or "") == "deleted" or event_name == "progress_deleted":
                deleted.add(item_key)
            previous = progress.get(item_key, {})
            if event_name == "trial_updated":
                if previous and item_key not in deleted and previous.get("instanceId") == event.get("instanceId"):
                    previous["pendingTrial"] = event.get("pendingTrial")
                elif omitted_trials is not None:
                    omitted_trials[item_key, event.get("instanceId")] = event
                continue
            progress[item_key] = {
                **previous,
                **event,
                # Preserve the already-published identity of a provable legacy creation.
                "instanceId": event.get("instanceId") or previous.get("instanceId") or (
                    "todo:" + event["id"] + ":0" if event_name == "progress_created" and event.get("id") else None),
                "id": progress_id,
                "progressId": progress_id,
                "createdAt": previous.get("createdAt") or event.get("createdAt"),
                "updatedAt": event.get("updatedAt") or event.get("createdAt") or previous.get("updatedAt"),
            }
            if omitted_trials is not None and item_key in deleted and progress[item_key].get("pendingTrial"):
                omitted_trials[item_key, progress[item_key].get("instanceId")] = progress[item_key]
        for key, item in progress.items():
            if mark_unlisted and key in deleted:
                item["_unlisted"] = True
            todo_gates.discard_retired_checks(item)
            todo_pointer.discard_legacy_wardrobe_pointer(item)
            if item.get("investigation") is None:
                item.pop("investigation", None)
            if "visualFeedbackHistory" in item:
                todo_progress_state.project_legacy_visual_feedback(item)
        if include_deleted:
            return progress
        return {
            item_key: item for item_key, item in progress.items()
            if item_key not in deleted and (include_replacement_tombstones or item.get("status") != "deleted")
        }
