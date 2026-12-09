"""Coordinate summary requests and conditional commits under the existing turn owner."""
from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from typing import Any, Callable, Mapping

from backend.common.values import ensure_dict
from backend.compaction import legacy, native
from backend.compaction.summary import RuntimePlannerCompactor
from backend.context import instructions as context_instructions
from backend.context import native as native_context
from backend.tools import contracts as tool_contracts
from agent_runtime_session_state import model_handoff_payload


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
        try:
            result = dict(compactor.compact(history, metadata))
        except Exception as exc:
            proposal.throw(exc)
        else:
            replacement = proposal.send(result)
            try:
                native_turn.replace_compacted_history(
                    replacement.snapshot, replacement.summary, recovery=replacement.recovery,
                    current_context=replacement.current_context, handoff_blocks=replacement.handoff_blocks,
                    compaction_pressure_limit=replacement.pressure_limit,
                )
                if result.get("memoryCandidates") and callable(admit := getattr(compactor, "admit_project_memory", None)):
                    admit(replacement.project_root, result)
            except Exception as exc:
                proposal.throw(exc)
            else:
                next(proposal)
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
        todo = progress.list(limit=None, session_id=session_id,
                                        project_root=project_root, exact_scope=True)["items"]
        observe = {"activeTodo": todo, "compactionEpoch": snapshot.get("compactionEpoch", 0),
                   "internalToolSelections": state.internal_tool_selections(session_id)}
        turn = NativeRuntimeTurn(
            state, projection.observe_result, session_id, snapshot["turnId"], binding, "", [], None, None, None,
            project_context_active=bool(project_root), compaction_only=True,
        )
        request, tools = native_context.build_native_plan_request(projection,
            snapshot["messages"], observe=observe, exposure_layer="planning",
            project_context_active=bool(project_root), project_path=project_root,
            internal_tool_blocks=state.internal_tool_blocks(session_id),
            global_instructions=context_instructions.read_global_instructions(global_instructions),
            project_instructions=load_project_instructions(project_root).content,
        )
        replacement, _ = self.compact(
            request, turn, force=trigger == "manual", preserve_pending=trigger == "manual", has_todo=bool(todo),
            phase=phase, provider_receipt=record_provider_usage, expected_snapshot=snapshot,
            selected_tools=tools,
            resume_read_projection=partial(
                project_native_resume_reads,
                read_catalog=partial(projection.catalog.read, "planning", project_context_active=bool(project_root)),
                selected=tools,
            ),
        )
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
