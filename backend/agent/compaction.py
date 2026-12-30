"""Coordinate summary requests and conditional commits under the existing turn owner."""
from __future__ import annotations

import time
from dataclasses import dataclass, replace
from functools import partial
from typing import Any, Callable, Mapping

from backend.common.values import ensure_dict
from backend.compaction import budget, handoff, legacy, native
from backend.compaction.summary import RuntimePlannerCompactor
from backend.context import instructions as context_instructions
from backend.context import native as native_context
from backend.sessions.history_format import NativeSelectionChanged
from backend.tools import contracts as tool_contracts
from backend.unity.job_status import write_job_status
from agent_runtime_session_state import model_handoff_payload
from agent_tool_result_contract import (
    job_poll_state, job_receipt, job_status_for_handoff, pending_execution_receipt,
)


def retain_handoff_job_receipt(step, observation, arguments, session_id, find_writer, resolve_poll):
    """Keep a status receipt on the internal observation that will be compacted."""
    if not session_id:
        return
    tool, payload = step["tool"], step["result"]
    writer = find_writer(tool) if step["kind"] == "write" else None
    if writer:
        route = write_job_status(writer,
            pending_execution_receipt(payload), arguments.get("projectPath") or arguments.get("project_path"), session_id,
        )
        if not route:
            return
        status = route["status"]
    else:
        route = {"tool": tool, "arguments": {
            "projectPath": arguments.get("projectPath") or arguments.get("project_path"),
            "jobId": arguments.get("jobId", arguments.get("job_id")),
            **({"buildTool": arguments["buildTool"]} if arguments.get("buildTool") else {}),
        }}
        job_id = route["arguments"]["jobId"]
        if not job_id or job_poll_state(payload, job_id) != "terminal":
            return
        status = job_status_for_handoff(job_receipt(payload).get("status"))
        if not status:
            return
    if not (resolved := resolve_poll(route)) or resolved[2]:
        return
    observation["jobStatusReceipt"] = {"sessionId": session_id, **route, "status": status}


class TurnCompactor:
    def __init__(self, turn, prepare_model, *, goal, memory_access, checkpoint_recovery,
                 approval_transactions, runtime_runs):
        self._goal = goal
        self._memory_access = memory_access
        self._checkpoint_recovery = checkpoint_recovery
        self._approval_transactions = approval_transactions
        self._runtime_runs = runtime_runs
        self._turn = turn
        self._prepare_model = prepare_model
        self.summary = RuntimePlannerCompactor()

    def admit_project_memory(self, project_root: str, result: Mapping[str, Any]) -> None:
        self._memory_access.admit_verified_project_memory(
            project_root, result.get("memoryCandidates", ()), result.get("_memoryEvidence", ()),
        )

    def compact(self, history, metadata):
        config = self._turn.current_config()
        deadline = self.summary.deadline()
        goal_scope = ensure_dict(metadata.get("_handoffOwnerScope"))
        session_id = str(goal_scope.get("sessionId") or "")
        project_root = str(goal_scope.get("projectRoot") or "")
        native_narrative = metadata.get("_nativeNarrative") is True
        recovery_warning = ""

        def mark_recovery_read_problem() -> None:
            nonlocal recovery_warning
            recovery_warning = "恢复日志读取异常，待确认写入记录可能不完整。"

        def read_exact_runtime_receipts(owner_session: str, owner_project: str):
            # The ledger applies both filters before projecting events.  Keep
            # this read scoped to the handoff owner; it is never a recovery
            # replay or a project-wide asset scan.
            return self._runtime_runs.list_runs(
                limit=100, session_id=owner_session, project_root=owner_project,
            ).get("runs", ())

        live_handles = set(metadata.get("_liveCallIds") or ())
        pending_writes = (self._checkpoint_recovery.pending_handoff_writes(
            session_id, project_root, on_read_problem=mark_recovery_read_problem,
            receipt_reader=read_exact_runtime_receipts, live_handles=live_handles) if native_narrative else ())
        if native_narrative and session_id:
            live_handles.update(row["id"] for row in self._approval_transactions.list_approvals(
                include_expired=False, project_root=project_root, global_only=not project_root)
                if row.get("status") in {"pending", "approved", "applying", "queued"}
                and ensure_dict(row.get("taskContext")).get("sessionId") == session_id)
        return self.summary.compact(
            history, metadata, config=config, model=self._prepare_model(), deadline=deadline,
            capture_project_memory=bool(session_id and project_root and metadata.get("_projectMemoryAllowed")
                                        and self._memory_access.preferences()["crossSessionEnabled"]),
            project_root=project_root if native_narrative and session_id else "",
            pending_writes=pending_writes, recovery_warning=recovery_warning,
            live_handles=live_handles if "_liveCallIds" in metadata else None,
            goal_bindings=self._goal.handoff_goal_bindings(session_id, project_root),
            goal_acceptances=self._goal.handoff_acceptances(session_id, project_root),
        )


def _complete(proposal, compactor, native_turn=None):
    """Run the requested summary, then commit a fitted native replacement if supplied."""
    try:
        history, metadata = next(proposal)
        deadline = time.monotonic() + RuntimePlannerCompactor._TOTAL_TIMEOUT_SECONDS
        try:
            result = dict(compactor.compact(history, metadata))
        except Exception as exc:
            proposal.throw(exc)
        else:
            fit = proposal.send(result)
            try:
                while True:
                    replacement = fit()
                    try:
                        native_turn.replace_compacted_history(
                            replacement.snapshot, replacement.summary, recovery=replacement.recovery,
                            current_context=replacement.current_context, handoff_blocks=replacement.handoff_blocks,
                            compaction_pressure_limit=replacement.pressure_limit,
                            expected_selections=replacement.expected_selections,
                            retained_selections=replacement.retained_selections,
                        )
                        break
                    except NativeSelectionChanged:
                        # Refit locally against the latest scope within the same compaction budget.
                        if not replacement.refreshable or native_turn.cancelled() or time.monotonic() >= deadline:
                            raise
                if result.get("memoryCandidates") and callable(admit := getattr(compactor, "admit_project_memory", None)):
                    admit(replacement.project_root, result)
            except Exception as exc:
                proposal.throw(exc)
            else:
                proposal.send(replacement)
    except StopIteration as done:
        return done.value
    finally:
        proposal.close()


@dataclass(frozen=True)
class NativeCompaction(native.NativeBudget):
    compactor: Any

    def compact(self, request, native_turn, **options):
        proposal = self.propose(request, native_turn, available=self.compactor is not None, **options)
        return _complete(proposal, self.compactor, native_turn)

    def compact_session(
        self, session_id: str, project_root: str, *, binding: str, state, progress, projection,
        global_instructions, trigger: str, phase: str,
        record_provider_usage: Callable[[Mapping[str, Any]], None],
    ) -> dict[str, Any] | None:
        from agent_runtime_native_turn import NativeRuntimeTurn
        from project_instruction_context import load_project_instructions
        from backend.context.native import project_native_resume_reads

        snapshot = state.native_conversation(session_id, binding=binding) if binding and session_id else None
        if snapshot is None:
            return None
        if state.session_busy(session_id):
            raise tool_contracts.AgentGatewayError("Wait for the active model or tool to finish before compacting this session.", status_code=409)
        observe = {**progress.model_context(session_id, project_root), "compactionEpoch": snapshot.get("compactionEpoch", 0),
                   "internalToolSelections": state.internal_tool_selections(session_id)}
        turn = NativeRuntimeTurn(
            state, projection.observe_result, session_id, snapshot["turnId"], binding, "", [], None, None, None,
            project_context_active=bool(project_root), compaction_only=True,
        )
        # Manual and pre-turn projections must not reuse dispatch snapshots across summary I/O.
        projection = replace(projection, catalog=replace(projection.catalog, snapshots=None))
        global_text = context_instructions.read_global_instructions(global_instructions)
        project_text = load_project_instructions(project_root).content

        def project_request(selections):
            return native_context.build_native_plan_request(
                projection, snapshot["messages"], observe={**observe, "internalToolSelections": selections, "unloadedToolBlocks": turn.unloaded_blocks()},
                exposure_layer="planning", project_context_active=bool(project_root), project_path=project_root,
                internal_tool_blocks={"core", *selections}, global_instructions=global_text,
                project_instructions=project_text,
            )

        request, tools = project_request(observe["internalToolSelections"])
        replacement, _ = self.compact(
            request, turn, force=trigger == "manual", preserve_pending=trigger == "manual", has_todo=bool(observe["activeTodo"]),
            phase=phase, provider_receipt=record_provider_usage, expected_snapshot=snapshot,
            selected_tools=tools, reproject=project_request,
            resume_read_projection=partial(
                project_native_resume_reads,
                read_catalog=partial(projection.catalog.read, "planning", project_context_active=bool(project_root)),
                selected=tools,
            ),
        )
        if turn.compaction is None and trigger == "auto":
            return {"ok": True, "status": "below_threshold", "summary": ""}
        audit = dict(turn.compaction or {})
        if audit.get("applied") is not True:
            return {"ok": False, "summary": "", **audit,
                    **({"status": "no_content"} if audit.get("failureClass") == "no_compactable_history" else {})}
        summary = next(row["content"] for row in replacement["messages"] if model_handoff_payload(row) is not None)
        return {"ok": True, "nativeApplied": True, **audit, "summary": summary}


@dataclass(frozen=True)
class LegacyCompaction(legacy.LegacyBudget):
    compactor: Any

    def compact(self, **options):
        return _complete(self.propose(available=self.compactor is not None, **options), self.compactor)


@dataclass(kw_only=True)
class TurnWindow:
    """One turn's model window. Executed steps stay in the unabridged journal."""
    history: list[dict[str, Any]]
    loop_state: list[dict[str, Any]]
    context_usage: dict[str, Any]
    timeline: list[dict[str, Any]]
    message: str
    params: dict[str, Any]
    observe: dict[str, Any]
    native_binding: Any
    result: dict[str, Any] | None = None
    attempted: bool = False
    compacted_steps: int = 0
    usage_checkpoint: dict[str, Any] | None = None

    def adopt_handoff(self, planner, exposure_layer, manual_pressure_send):
        if self.native_binding or not any(model_handoff_payload(row) is not None for row in self.history):
            return None
        self.history, adoption, blocked = planner.legacy_compaction.compact(
            message=self.message, params=self.params, observe=self.observe, history=self.history, loop_state=[],
            context_usage=self.context_usage, runtime_exposure_layer=exposure_layer, adopt_handoff=True,
        )
        if adoption and adoption.get("pressure"):
            self.attempted = True
            self.result = adoption
            if not blocked and not manual_pressure_send:
                return budget.context_pressure_pause_plan()
        if blocked:
            self.result = adoption
            return {
                "businessStatus": {
                    "code": "context_compaction_required",
                    "message": "VRCForge kept the handoff and paused before sending it. A model with a larger "
                               "verified context window can continue from it.",
                },
                "planner": "runtime",
                "shellNeeded": False,
                "nextStep": "context_compaction_required",
            }
        return None

    def compact(self, planner, compaction_observe, *, exposure_layer, rejected_input_tokens,
                turn_recovery, native_turn, on_context_compaction):
        usage_before_compaction = dict(self.context_usage)
        self.history, compacted, blocked = planner.legacy_compaction.compact(
            message=self.message, params=self.params,
            observe={**compaction_observe, "_handoffLastPublicReply": next(
                (text for event in reversed(self.timeline) if event.get("kind") == "assistant"
                 and isinstance(text := ensure_dict(event.get("payload")).get("summary"), str)), None,
            )},
            history=self.history, loop_state=self.loop_state[self.compacted_steps:], context_usage=self.context_usage,
            attempt_compaction=not self.attempted or rejected_input_tokens is not None,
            runtime_exposure_layer=exposure_layer, rejected_input_tokens=rejected_input_tokens,
            on_context_compaction=on_context_compaction,
        )
        if compacted is not None:
            self.attempted = (
                not compacted.get("applied") or compacted.get("afterTokens", 0) >= compacted["triggerTokens"]
            )
            if compacted.get("applied"):
                self.compacted_steps += int(compacted.get("compactedLoopStepCount") or 0)
                if compacted.get("recovery"):
                    recovery = [turn_recovery.retain_compaction_recovery_catalog(native_turn.recovery_index())]
                    self.observe["compactionRecoveryInformation"] = recovery
                    compaction_observe["compactionRecoveryInformation"] = recovery
                if self.usage_checkpoint is None:
                    self.usage_checkpoint = usage_before_compaction
                self.result = compacted
            elif self.result is None or not self.result.get("applied"):
                self.result = compacted
            elif blocked:
                self.result = {**self.result, "blocked": True}
        return compacted, blocked

    def discard_for_cancel(self) -> None:
        if self.native_binding:
            # Native compaction has already committed.
            return
        if self.usage_checkpoint is not None:
            # Cancellation restores the prompt window, never already billed
            # compaction requests (including attempts with unknown usage).
            for key in ("lastInputTokens", "lastOutputTokens", "lastTotalTokens",
                        "peakInputTokens", "peakTotalTokens", "lastPromptCharacterCount",
                        "lastPromptEstimatedTokens", "lastUsageExact", "preCompactionPeakInputTokens",
                        "compactionCount", "windowId"):
                if key in self.usage_checkpoint:
                    self.context_usage[key] = self.usage_checkpoint[key]
                else:
                    self.context_usage.pop(key, None)
        if self.result is not None:
            self.result = handoff.runtime_compaction_cancelled_view(self.result)
