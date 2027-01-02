"""Assemble turn observations and retry a rejected legacy planning request."""
from __future__ import annotations

from dataclasses import dataclass, field

from backend.agent import completion_feedback, failures as planner_failures
from backend.common.values import ensure_dict, summarize_text
from backend.context import knowledge
from backend.context.skill_auto_expand import append_knowledge
from backend.tasks import questions as question_tasks


def add_task_context(
    observe, task_loop, checkpoint_choice, approvals, questions,
    continuation, prior_question_answers, visual_feedback,
):
    observe["checkpointChoice"] = {
        "mode": checkpoint_choice.get("mode", "require") if checkpoint_choice else "require"
    }
    # Host-owned current scope, including activation/exit and approval resume.
    task_loop.reconcile_shell_approvals(approvals.shell_completion_outcomes)
    task_scope = task_loop.planner_projection()
    observe["skillPolicy"] = task_scope["skillPolicy"]
    observe["skillContext"] = task_scope["skillContext"]
    # Only the running task can supply these references. Do not recover requirements from a summary.
    pending = task_loop.pending_obligations() if task_scope["requirements"] or task_scope["actions"] else []
    if pending:
        observe["handoffTaskChecks"] = {
            "taskId": task_scope["taskId"], "outstandingChecks": completion_feedback.project_checks(pending),
        }
    if continuation.get("source") == "question_answered":
        observe["questionTask"] = {
            "objective": str(continuation.get("previousObjective") or task_loop.objective),
            "priorAnswers": prior_question_answers,
            "unmetActions": pending,
        }
    if visual_feedback or observe.get("questionTask"):
        observe["questionTask"] = {
            **ensure_dict(observe.get("questionTask")),
            "openVisualFeedback": questions.model_visual_feedback(visual_feedback),
        }
    # Budget enforcement and the terminal user notice belong to the host.
    observe.pop("modelTurnBudget", None)


def add_native_questions(observe, questions, scope, binding, child_read_only, turn_goals):
    observe["skippedNativeQuestions"] = questions.skipped_native_questions(
        session_id=scope.session_id, project_root=scope.project_root, binding=binding,
    )
    if not child_read_only:
        observe["pendingQuestions"] = question_tasks.pending_question_context(
            questions, scope.session_id, scope.project_root,
        )
        observe["outstandingGoalChecks"] = turn_goals()[1]


@dataclass
class KnowledgeCursor:
    """Remember the context delivered for the current task and the last observed step."""

    focus: tuple | None = None
    step_count: int = 0
    related: dict = field(default_factory=dict)
    blocker: dict | None = None
    level: int = 0
    signal: str = ""
    exposures: list[dict] = field(default_factory=list)
    pending: list[dict] = field(default_factory=list)

    def settle_guidance(self, steps, *, interrupted=False):
        """Link an exposure to just the next decision, without retaining input or tool bodies."""
        if not self.exposures or "effect" in self.exposures[-1]:
            return
        use = self.exposures[-1]
        use["effect"] = {}
        if interrupted or self.signal == "waiting" or len(steps) != self.step_count + 1:
            return
        step = steps[-1]
        outcome = ensure_dict(step.get("outcome"))
        use["effect"] = {
            "actionId": step.get("actionId"), "tool": step.get("tool"),
            "corrects": step.get("correctionForActionId"), "status": outcome.get("status"),
            "verification": ensure_dict(outcome.get("verification")).get("state"),
            "mutationStarted": outcome.get("mutationStarted") is True, "signal": self.signal,
        }

    def _guide(self, service, intent, fresh_steps, signal):
        if not fresh_steps:
            return
        last = fresh_steps[-1]
        if (not signal or signal == "waiting" or last.get("historical") or not last.get("actionId")
                or (not self.blocker and signal != "unchanged")):
            self.level = 0
            return
        if self.level >= 4:
            return
        self.level += 1
        tool = str(last.get("tool") or "")
        hint = service.stalled(self.level, intent, tool, self.blocker, self.related)
        self.exposures.append({
            "track": "ephemeral_fault", "level": hint["level"], "tool": tool, "actionId": last["actionId"],
            "trigger": "blocked" if self.blocker else "unchanged",
            "verification": ensure_dict(ensure_dict(last.get("outcome")).get("verification")).get("state"),
            "references": [{k: item[k] for k in ("reference", "name", "file", "version") if k in item}
                           for item in hint["items"] if "reference" in item or "file" in item],
        })
        return hint

    def observe(
        self, observation, latest_feedback, steps, human_input, resumed_write_id,
        scope, sessions, project_knowledge, resolve_knowledge, stop, *, native_turn=None, binding=None, index=None,
        archive_lookup=None, audit=None,
    ) -> bool:
        investigation, live_todos, owner, questions, focus = knowledge.todo_knowledge_focus(
            latest_feedback, observation["activeTodo"], steps, human_input,
        )
        observation["investigationContext"] = investigation
        intent = focus[0]
        self.settle_guidance(steps, interrupted=focus != self.focus)
        signal, self.signal = self.signal, ""
        if focus != self.focus:
            self.level = 0
        fresh_steps = knowledge.fresh_knowledge_steps(steps[self.step_count:], resumed_write_id)
        domain_hits = set()
        if native_turn is not None:
            ledger = sessions.native_knowledge_ledger(scope.session_id, binding)
            events = self.pending or [s for s in fresh_steps if not s.get("historical") and s.get("tool")]
            if events or ledger.get("pins"):
                try:
                    entries = index() if events else []
                except (OSError, RuntimeError, ValueError):
                    entries = []
                append_knowledge(native_turn, ledger, entries, events, observation["activeTodo"],
                                 native_turn.compaction_epoch(), archive_lookup, domain_hits,
                                 append_audit=audit.append_tool_call if audit is not None else None,
                                 session_id=scope.session_id, turn_id=scope.turn_id)
            self.pending.clear()
        if intent or questions or fresh_steps or self.related:
            target = [focus[1], [view.get("targetRefs", []) for view in questions]]
            prior = self.related if focus == self.focus else {}
            stored = sessions.todo_knowledge_source(scope.session_id, scope.project_root, live_todos, owner)
            if stored.get("target") == target:
                prior = {**prior, "sources": stored["sources"]}
            service = project_knowledge(scope.project_root)
            related, blocker = resolve_knowledge(
                service, intent, questions, fresh_steps,
                prior, self.blocker if focus == self.focus else None,
            )
            delivered = {"target": target, "sources": related["sources"]}
            if owner and related["sources"] and stored != delivered:
                sessions.todo_knowledge_source(
                    scope.session_id, scope.project_root, live_todos, owner, delivered=delivered,
                )
            self.related, self.blocker = related, blocker
            if stop.take():
                return False
            domain_hit = fresh_steps and fresh_steps[-1].get("actionId") in domain_hits
            hint = None if domain_hit else self._guide(service, intent, fresh_steps, signal)
            if self.related or hint:
                observation["relatedContext"] = {**self.related, "stallGuidance": hint} if hint else self.related
        self.focus, self.step_count = focus, len(steps)
        return True


def add_recoveries(observe, scope, task_loop, approvals, recovery, unresolved_completion_outcomes):
    settled = approvals.consume_settled_recovery_notices(
        project_root=scope.project_root, session_id=scope.session_id,
    )
    if settled:
        observe["settledRecoveries"] = settled
        for notice in settled:
            if resolved := task_loop.reconcile_write_notice(notice):
                action_id, current_outcome = resolved
                if action_id in unresolved_completion_outcomes:
                    unresolved_completion_outcomes[action_id] = current_outcome
    if scope.project_root:
        project_recoveries = recovery.active_project_recovery_summary(
            project_root=scope.project_root, session_id=scope.session_id, limit=5,
        )
        if project_recoveries:
            observe["projectRecoveries"] = project_recoveries


def plan_with_overflow_retry(request_plan, observe, native_turn, compact_history, publish_context_usage):
    """Retry once against the history and prompt window updated by compaction."""
    retry = None
    while True:
        plan = request_plan(retry)
        rejected = plan.pop("_legacyOverflowRetry", None)
        if not rejected or retry is not None or native_turn.cancelled():
            return plan
        compacted, blocked = compact_history(observe, rejected_input_tokens=rejected[0])
        if native_turn.cancelled():
            return plan
        if compacted and (not compacted.get("applied") or blocked):
            return planner_failures.blocked_compaction_plan(
                compacted, phase=plan["plannerFailure"]["phase"], planner_label=plan.get("plannerLabel", ""),
            )
        if not compacted:
            return plan
        publish_context_usage()
        retry = rejected


def publish_truncation_notices(native_turn, task_loop, finished_native_calls, tool_call_trace, append_timeline_event):
    for issue in native_turn.output_truncation.notices:
        call_id = str(issue.get("id") or "")
        trace = None
        if call_id not in finished_native_calls:
            trace = tool_call_trace(issue["name"], call_id=call_id, ordinal=task_loop.model_turns_used or None)
            trace.update(endedAt=trace["startedAt"], dispatchStarted=False)
        append_timeline_event(
            "tool_result", label=issue["name"], tool=issue["name"], status=issue.get("status", "not_executed"),
            call_trace=trace,
            summary=(
                f"工具：{summarize_text(issue['name'], 80)}；参数：{summarize_text(issue['arguments'], 400)}；"
                f"原因：{summarize_text(issue['reason'], 180)}建议：{summarize_text(issue['suggestion'], 180)}"
            ),
        )
    native_turn.output_truncation.notices.clear()
