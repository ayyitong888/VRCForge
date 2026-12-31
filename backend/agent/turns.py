"""Run and settle a turn against the injected runtime domains."""
from __future__ import annotations

import contextvars
import json
from runtime_error_schema import PROVIDER_HARD_ERROR_CODES, runtime_failure_channel
import threading
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any, Callable, Mapping
from backend.memory.instructions import UserInstructions
from backend.memory.store import AcceptedMemory
from backend.agent import failures as planner_failures
from backend.agent import observe as runtime_observation
from backend.context import knowledge
from backend.common import values as backend_values
from backend.common.redaction import redact_sensitive
from backend.common.values import ensure_dict, ensure_list, summarize_text, utc_now_iso
from backend.external.config import ExternalConfigStore
from backend.tools.contracts import EXPOSURE_LAYER_EXECUTION, EXPOSURE_LAYER_PLANNING, AgentGatewayError
from credential_redaction import redact_credential_text
from agent_shell_service import AgentShellService
from backend.tasks.goals import AgentGoalService
from backend.tasks import questions as question_tasks
from agent_question_service import AGENT_QUESTION_MAX_ITEMS, AgentQuestionService
from backend.tasks.progress import AgentProgressDomain, require_agent_item_scope
from desktop_computer_use_service import DesktopComputerUseService
from desktop_worker import DesktopActionBrokerError
from agent_runtime_session_state import AgentRuntimeSessionState
from agent_runtime_turn_identity import (
    MAX_RUNTIME_CLIENT_TURN_ID_LENGTH,
    MAX_RUNTIME_SESSION_ID_LENGTH,
    continuation_identity,
)
from agent_native_history_store import project_native_binding
from agent_runtime_native_turn import NativeRuntimeTurn
from backend.sessions.queue import AgentRuntimeFollowupQueue
from backend.sessions.runs import AgentRuntimeRunLedger
from agent_runtime_event_projection import project_runtime_turn_event
from agent_runtime_skill_executor import AgentRuntimeSkillExecutor
from agent_general_no_progress import is_visual_checkpoint
from backend.external.gateway_catalog import ExternalMcpGatewayCatalog
from unity_mcp_core_client import bind_runtime_core_dispatch, runtime_core_write_settlement
from backend.external.resources import ExternalResources
from backend.tools.results import ToolResults
from backend.workspace.guard import WorkspaceGuard
from backend.approval.audit import AuditService
from backend.agent import loop, settlement, steering, visual_review
from backend.agent.cancellation import TurnCancellation
from backend.agent.steering import RuntimeSteering
from backend.agent.turn_scope import TurnScope
from backend.diagnostics.request_details import chat_scope
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from backend.agent.compaction import LegacyCompaction, NativeCompaction
    from backend.context.assembly import ContextInputs
    from backend.providers.turn_model import PlannerTurnScope
    from backend.tools.scoped_catalog import ScopedCatalog
    from backend.approval.recovery import AgentCheckpointRecoveryService
    from backend.approval.transactions import AgentApprovalTransactionService
    from agent_skill_registry import AgentSkillRegistryService


class TurnPlannerPort(Protocol):
    turn_scope: PlannerTurnScope

    @property
    def projection(self) -> ContextInputs: ...

    @property
    def catalog_view(self) -> ScopedCatalog: ...

    @property
    def legacy_compaction(self) -> LegacyCompaction: ...

    @property
    def native_compaction(self) -> NativeCompaction: ...

    @property
    def work_context_budget(self) -> int: ...

    def begin_catalog_dispatch(self, layer: str, project_context_active: bool, *, queued: bool) -> None: ...
    def bind_tool_profile(self, profile: str) -> AbstractContextManager: ...
    def bind_role_instructions(self, instructions: str, *, allowed_tools=None) -> AbstractContextManager: ...
    def validate_tool_arguments(self, tool_name: str, arguments: object, *, exposure_layer: str) -> dict[str, object]: ...

    def plan_agent_turn(
        self,
        message: str,
        params: dict[str, object],
        observe: dict[str, object],
        history: list[dict[str, object]] | None = None,
        loop_state: list[dict[str, object]] | None = None,
        context_usage: dict[str, object] | None = None,
        reasoning_trace: dict[str, object] | None = None,
        prompt_loop_state: list[dict[str, object]] | None = None,
        exposure_layer: str = EXPOSURE_LAYER_PLANNING,
        *,
        native_turn: NativeRuntimeTurn | None = None,
        on_model_reply: Callable[[], bool] | None = None,
        sent_knowledge: dict | None = None,
        on_context_usage_changed: Callable[[], None] | None = None,
        on_context_compaction: Callable[[str], None] | None = None,
        provider_retry_callback: Callable[[dict[str, object]], None] | None = None,
        provider_retry_wait: Callable[[float], bool] | None = None,
        legacy_overflow_retry: tuple[int, int] | None = None,
    ) -> dict[str, object]: ...


class TurnMemoryPort(Protocol):
    def preferences(self) -> dict[str, bool]: ...
    def admit_verified_project_memory(self, project_root: str, candidates, evidence) -> None: ...


@dataclass(kw_only=True)
class TurnEngine:
    _lock: threading.RLock
    _runtime_session_state: AgentRuntimeSessionState
    _runtime_run_ledger: AgentRuntimeRunLedger
    _runtime_followup_queue: AgentRuntimeFollowupQueue
    _runtime_continuation_condition: threading.Condition
    _desktop: DesktopComputerUseService
    progress: AgentProgressDomain
    settle_progress_delta: Callable
    questions: AgentQuestionService
    approval_transactions: AgentApprovalTransactionService
    audit: AuditService
    resources: ExternalResources
    workspace_guard: WorkspaceGuard
    external_config: ExternalConfigStore
    external_catalog: ExternalMcpGatewayCatalog
    goal: AgentGoalService
    memory_access: TurnMemoryPort
    memory: AcceptedMemory
    instructions: UserInstructions
    shell: AgentShellService
    skills: AgentSkillRegistryService
    tool_results: ToolResults
    checkpoint_recovery: AgentCheckpointRecoveryService
    _runtime_skill_executor: AgentRuntimeSkillExecutor
    project_knowledge: Callable
    _selection_recorded: contextvars.ContextVar
    signal_background_activity: Callable
    tool_for_name: Callable
    registered_tools: Callable
    has_write_handler: Callable[[str], bool]
    write_handler: Callable
    approval_record: Callable
    _runtime_turn_completed: Callable
    _runtime_timeline_changed: Callable
    _runtime_status_changed: Callable
    _vision_profile_enabled: Callable
    scope: TurnScope
    steering: RuntimeSteering
    cancellation: TurnCancellation
    publish_question_update: Callable[[str], None]
    _runtime_planner: TurnPlannerPort | None = None
    vision_analyze_fn: Callable | None = None
    read_background_task: Callable[..., dict[str, Any]] | None = None
    child_turn_sessions: Callable[[str, str, str], dict[str, str]] | None = None
    _runtime_subagent_adopted_task: Callable | None = None
    _worker_turn_settled: Callable | None = None
    _runtime_subagent_parent_delivery_pending: Callable | None = None
    _runtime_continuation_accepting: bool = True

    def cancelled_inputs(self, session_id: str, chat_id: str) -> dict[str, str]:
        stopped = self._runtime_run_ledger.cancelled_turns(session_id) if session_id else {}
        if lane := chat_id or session_id:
            stopped.update(dict.fromkeys(self._runtime_followup_queue.cancelled_ids(lane), ""))
        return stopped

    def _current_requirement_graph(self, session_id: str, project_root: str) -> dict[str, Any] | None:
        if not session_id:
            return None

        def native_graph() -> dict[str, Any] | None:
            binding = self._scoped_history_binding(session_id, project_root)
            return self._runtime_session_state.native_handoff_graph(session_id, binding=binding) if binding else None

        scope = self.scope._runtime_skill_scope.get()
        if scope is not None:
            if bool(project_root) != bool(scope.project_root):
                raise AgentGatewayError("Requirement graph does not belong to this project.", status_code=404)
            require_agent_item_scope(
                {"sessionId": scope.session_id, "projectRoot": scope.project_root},
                {"sessionId": session_id, "projectRoot": project_root},
                label="Requirement graph",
            )
            return native_graph() or self.scope._runtime_legacy_progress_graph.get()
        with self.runtime_planner.turn_scope.bind({"sessionId": session_id, "projectRoot": project_root}):
            return native_graph()

    def run_turn(
        self,
        params: dict[str, Any] | None = None,
        agent_name: str = "desktop-agent",
        *,
        child_read_roots: tuple[str, ...] | None = None,
        browser_available: bool = False,
        browser_requested: bool = False,
        browser_adult_confirmed: bool = False,
        desktop_foreground: bool = False,
        wake_chain: tuple[str, ...] = (),
        take_session_handoff: Callable[[], str] | None = None,
    ) -> dict[str, Any]:
        params = dict(params or {})
        params.pop("_runtimeAdmitted", None)
        params["_crossSessionWakeChain"] = wake_chain
        params["_takeSessionHandoff"] = take_session_handoff
        try:
            session_id = str(params.get("session_id") or params.get("sessionId") or "").strip()
            client_turn_id = str(params.get("client_turn_id") or params.get("clientTurnId") or "").strip()
            if len(session_id) > MAX_RUNTIME_SESSION_ID_LENGTH or len(client_turn_id) > MAX_RUNTIME_CLIENT_TURN_ID_LENGTH:
                raise AgentGatewayError("Runtime sessionId or clientTurnId exceeds its length limit.", status_code=400)
            self.signal_background_activity("runtime_message")
            with self.runtime_planner.turn_scope.bind_runtime_model(params) as metadata:
                if params.pop("_requireNativeHistory", False):
                    session_id = str(params.get("session_id") or params.get("sessionId") or "")
                    binding = self._scoped_history_binding(session_id, str(params.get("projectRoot") or ""))
                    if not binding or self._runtime_session_state.native_conversation(session_id, binding=binding) is None:
                        raise AgentGatewayError("The original child history is unavailable for this project and session.", status_code=409)
                with self._desktop.runtime_turn_context(
                    params, browser_available=browser_available, browser_requested=browser_requested,
                    browser_adult_confirmed=browser_adult_confirmed,
                    desktop_foreground=desktop_foreground,
                ):
                    result = self.execute(params, agent_name=agent_name, child_read_roots=child_read_roots)
                if agent_name in {"sub-agent", "sub-agent-worker"}:
                    result["_resolvedSubAgentRoute"] = {
                        "provider": metadata.provider or str(params.get("provider") or ""),
                        "model": metadata.model or str(params.get("model") or ""),
                        "thinkingLevel": str(params.get("thinkingLevel") or ""),
                    }
                    result["_subAgentResumable"] = bool(metadata.native_binding)
                return result
        except DesktopActionBrokerError as exc:
            error = AgentGatewayError(str(exc), status_code=exc.status_code)
            error.runtime_admitted = params.get("_runtimeAdmitted") is True
            raise error from exc
        except Exception as exc:
            exc.runtime_admitted = params.get("_runtimeAdmitted") is True
            raise

    def execute(
        self,
        params: dict[str, Any] | None = None,
        agent_name: str = "desktop-agent",
        *,
        task_continuation: dict[str, Any] | None = None,
        restore_frozen_native: Callable[..., dict[str, Any]] | None = None,
        continuation_shutdown_guard: bool = False,
        child_read_roots: tuple[str, ...] | None = None,
    ) -> dict[str, Any] | None:
        owned_params = params if isinstance(params, dict) else {}
        owned_params.pop("_runtimeTurnStarted", None)
        owned_params.pop("_runtimeFailureProgress", None)
        owned_params.pop("_runtimeTurnRecorded", None)
        response_payload: dict[str, Any] | None = None
        turn_raised = False
        recovery_failure: dict[str, Any] | None = None
        previous_stream_context = self._runtime_session_state.stream_context()
        resource_token = self.resources.context.set(self.resources.context.get())
        try:
            def admit_core_dispatch(*, write: bool, settlement_read: bool) -> bool:
                return self._runtime_session_state.admit_core_dispatch(
                    session_id=str(owned_params.get("_resolvedRuntimeSessionId") or ""),
                    turn_id=str(owned_params.get("_resolvedRuntimeTurnId") or ""),
                    client_turn_id=str(owned_params.get("_resolvedRuntimeClientTurnId") or ""),
                    write=write,
                    settlement_read=settlement_read,
                    write_settlement=runtime_core_write_settlement() if write else None,
                )

            context = ensure_dict(ensure_dict(task_continuation).get("context"))
            mode_source = context or owned_params
            mode = mode_source.get("agentMode") or ("plan" if mode_source.get("planMode") is True else "execute")
            owned_params["agentMode"] = mode
            execution_worker = agent_name == "sub-agent-worker"
            profile = self.runtime_planner.bind_tool_profile("execution-worker" if execution_worker else mode)
            worker = ensure_dict(owned_params.get("_executionWorker"))
            role = nullcontext()
            if execution_worker and task_continuation and worker:
                role = self.runtime_planner.bind_role_instructions(worker["systemPrompt"], allowed_tools=worker["tools"])
                child_read_roots = tuple(worker["readRoots"])
            with bind_runtime_core_dispatch(admit_core_dispatch), profile, role, chat_scope(owned_params):
                response_payload = loop.run_turn_body(
                    self,
                    owned_params,
                    agent_name=agent_name,
                    task_continuation=task_continuation,
                    restore_frozen_native=restore_frozen_native,
                    continuation_shutdown_guard=continuation_shutdown_guard,
                    child_read_roots=child_read_roots,
                )
            if owned_params.get("_followupQueueId") and settlement.unconfirmed_followup(response_payload):
                # The queue keeps the only retryable copy. Close its unsampled native tail
                # while this turn still owns the session, leaving the run receipt intact.
                self._runtime_session_state.discard_cancelled_turn(response_payload["sessionId"], response_payload["turnId"])
            response_payload = backend_values.public_runtime_payload(response_payload)
            return response_payload
        except Exception as exc:
            turn_raised = True
            # Once a turn has started, a transport/tool exception must not leave
            # only a running ledger entry and an empty session transcript.
            if owned_params.get("_runtimeTurnStarted") and not owned_params.get("_runtimeTurnRecorded"):
                now = utc_now_iso()
                progress = ensure_dict(owned_params.get("_runtimeFailureProgress"))
                native_turn = progress.get("_nativeTurn")
                settlement_failure = None
                if isinstance(native_turn, NativeRuntimeTurn):
                    try:
                        native_turn.settle({"nextStep": "interrupted"})
                    except Exception as settlement_exc:
                        settlement_failure = {
                            "type": type(settlement_exc).__name__,
                            "message": redact_credential_text(str(settlement_exc))[:2000],
                        }
                failure = redact_sensitive({
                    "type": type(exc).__name__,
                    "message": redact_credential_text(str(exc))[:2000],
                    "statusCode": getattr(exc, "status_code", None),
                    **({"settlementError": settlement_failure} if settlement_failure else {}),
                })
                recovery_failure = failure
                failure_code = (
                    exc.cause_code if isinstance(exc, AgentGatewayError)
                    else planner_failures.planner_failure_code(exc)
                )
                if failure_code not in PROVIDER_HARD_ERROR_CODES:
                    failure_code = "turn_failed"
                model_messages = list(ensure_dict(progress.get("modelMessages")).values())
                last_message = next((item for item in reversed(model_messages)
                                     if item.get("phase") != "commentary"), None)
                failure_plan = {
                    "reply": last_message["text"] if last_message else "", "summary": "", "planner": "runtime",
                    "nextStep": "failed", "continueLoop": False, "shellNeeded": False,
                    "plannerFailure": {"code": failure_code, "phase": "turn", "retryable": False},
                    **({"publicMessages": model_messages} if model_messages else {}),
                    **runtime_failure_channel(failure_code, message="The runtime turn failed before it could finish."),
                }
                continuation = ensure_dict(task_continuation)
                identity = continuation_identity(str(continuation.get("source") or ""), ensure_dict(continuation.get("context")))
                failed_turn = redact_sensitive({
                    **identity,
                    "id": str(owned_params.get("_resolvedRuntimeTurnId") or ""),
                    "clientTurnId": str(owned_params.get("_resolvedRuntimeClientTurnId") or ""),
                    "createdAt": now, "status": "failed", "error": failure,
                    "message": str(owned_params.get("message") or ""),
                    "plan": failure_plan,
                    "steps": list(progress.get("steps") or []),
                    "timeline": list(progress.get("timeline") or []),
                    **({"contextUsage": progress["contextUsage"]} if progress.get("contextUsage") else {}),
                })
                session_id = str(owned_params.get("_resolvedRuntimeSessionId") or "")
                response_payload = {
                    **identity,
                    "ok": False,
                    "session_id": session_id,
                    "sessionId": session_id,
                    "turn_id": failed_turn["id"],
                    "turnId": failed_turn["id"],
                    "clientTurnId": failed_turn["clientTurnId"],
                    "modelReplyCount": progress.get("modelReplyCount", 0),
                    "status": "failed",
                    "observe": {},
                    "plan": failed_turn["plan"],
                    "steps": failed_turn["steps"],
                    "timeline": failed_turn["timeline"],
                    "error": failure,
                    **({"contextUsage": failed_turn["contextUsage"]} if "contextUsage" in failed_turn else {}),
                }
                if progress.get("model"):
                    failed_turn["model"] = progress["model"]
                    response_payload["model"] = progress["model"]
                consumed_ids = progress.get("consumedSteerInputIds", [])
                continuation_event = project_runtime_turn_event({
                    **response_payload,
                    "continuationSource": str(ensure_dict(task_continuation).get("source") or "foreground_completed"),
                    "consumedSteerInputIds": consumed_ids,
                })
                if continuation_event and continuation_event.get("consumedSteerInputIds"):
                    failed_turn["consumedSteerInputIds"] = continuation_event["consumedSteerInputIds"]
                    response_payload["consumedSteerInputIds"] = continuation_event["consumedSteerInputIds"]
                try:
                    self._runtime_session_state.append_turn(session_id, now=now, updated_at=now, turn=failed_turn)
                    if owned_params.get("_followupQueueId") and settlement.unconfirmed_followup(response_payload):
                        self._runtime_session_state.discard_cancelled_turn(session_id, failed_turn["id"])
                except Exception:  # Recording failure must preserve the original HTTP error.
                    pass
                try:
                    terminal_record = self._runtime_run_ledger.append({
                        **identity,
                        "event": "runtime_turn_completed", "status": "failed", "agent": agent_name,
                        "sessionId": session_id, "turnId": failed_turn["id"],
                        "clientTurnId": failed_turn["clientTurnId"], "error": failure,
                        "modelReplyCount": response_payload["modelReplyCount"],
                        "messageSummary": summarize_text(str(owned_params.get("message") or "")),
                        "steps": failed_turn["steps"], "timeline": failed_turn["timeline"],
                        **({"continuationEvent": continuation_event} if continuation_event else {}),
                        **({"contextUsage": failed_turn["contextUsage"]} if "contextUsage" in failed_turn else {}),
                        **{key: owned_params[key] for key in ("provider", "providerLabel", "model", "projectPath") if owned_params.get(key)},
                    })
                    terminal_record = ensure_dict(terminal_record)
                    continuation_event = terminal_record.get("continuationEvent") or continuation_event
                    if terminal_record.get("completedAt"):
                        response_payload["completedAt"] = terminal_record["completedAt"]
                    if terminal_record.get("startedAt"):
                        response_payload["startedAt"] = terminal_record["startedAt"]
                except Exception:  # Best effort if the ledger storage itself is unavailable.
                    pass
                if continuation_event:
                    try:
                        self._runtime_turn_completed(continuation_event)
                    except Exception:  # Reconnect can replay the durable terminal projection.
                        pass
                try:
                    self.audit.append({
                        "event": "agent_runtime_turn", "status": "failed", "agent": agent_name,
                        "sessionId": session_id, "turnId": failed_turn["id"],
                        "clientTurnId": failed_turn["clientTurnId"], "error": failure,
                        "stepCount": len(failed_turn["steps"]),
                        "attemptedTools": [step.get("tool") for step in failed_turn["steps"]
                                           if isinstance(step, dict) and step.get("tool")],
                        **({"contextUsage": failed_turn["contextUsage"]} if "contextUsage" in failed_turn else {}),
                    })
                except Exception:  # Public diagnostics must not mask the original failure either.
                    pass
            raise
        finally:
            self._runtime_session_state.set_stream_context(previous_stream_context)
            self.resources.context.reset(resource_token)
            progress = ensure_dict(owned_params.pop("_runtimeFailureProgress", None))
            owned_params.pop("_runtimeTurnStarted", None)
            owned_params.pop("_runtimeTurnRecorded", None)
            resolved_session_id = str(owned_params.get("_resolvedRuntimeSessionId") or "")
            resolved_client_turn_id = str(owned_params.get("_resolvedRuntimeClientTurnId") or "")
            owns_turn = self._runtime_session_state.owns_turn(
                session_id=resolved_session_id,
                turn_id=str(owned_params.get("_resolvedRuntimeTurnId") or ""),
                client_turn_id=resolved_client_turn_id,
            )
            if owns_turn and self._desktop.browser_model_invocable() and (
                turn_raised or not question_tasks.find_current_pending_question(ensure_dict(response_payload).get("steps"))
            ):
                self._desktop.release_browser_turn()
            resolved_turn_id = str(owned_params.get("_resolvedRuntimeTurnId") or "")
            if unrecorded := progress.get("unrecordedAnswers"):
                # The terminal run also carries these confirmed IDs for restart recovery.
                self._settle_async_question_steers(
                    unrecorded, session_id=resolved_session_id, client_turn_id=resolved_client_turn_id, turn_id=resolved_turn_id,
                )
            persisted_steers: list[dict[str, Any]] = []

            def finalize_steers() -> None:
                nonlocal persisted_steers
                stopped = self._runtime_session_state.cancel_requested(
                    session_id=resolved_session_id, turn_id=resolved_turn_id, client_turn_id=resolved_client_turn_id,
                ) or ensure_dict(ensure_dict(response_payload).get("plan")).get("nextStep") == "cancelled"
                try:
                    persisted_steers = self._runtime_followup_queue.transition_steers(
                        session_id=resolved_session_id, turn_id=resolved_turn_id,
                        client_turn_id=resolved_client_turn_id, stopped=stopped,
                        consumed=set(ensure_list(ensure_dict(response_payload).get("consumedSteerInputIds"))),
                    )
                except OSError:
                    # The acceptance record still survives a restart. Keep the
                    # terminal response available and report this unconfirmed handoff.
                    persisted_steers = [
                        {**entry, "status": "delivery_unverified"} for entry in self._runtime_followup_queue.list()
                        if entry.get("runtimeSessionId") == resolved_session_id
                        and entry.get("steerTurnId") == resolved_turn_id
                        and entry.get("targetClientTurnId") == resolved_client_turn_id
                        and not AgentRuntimeFollowupQueue.is_targeted_relay(entry)
                    ]
            late_steers = self._runtime_session_state.finish_turn(
                session_id=resolved_session_id, turn_id=resolved_turn_id,
                client_turn_id=resolved_client_turn_id, before_release=finalize_steers,
            )
            if (agent_name == "sub-agent-worker" and task_continuation and response_payload
                    and ensure_dict(owned_params.get("_executionWorker")).get("taskId") and self._worker_turn_settled):
                self._worker_turn_settled(owned_params["_executionWorker"]["taskId"], response_payload)
            # An answer the old turn never consumed is still queued in the
            # question ledger. Start it in a new turn through the same worker.
            for item in [*progress.get("pendingSteers", []), *late_steers]:
                question = steering.question_input_owner(
                    item.get("inputId"), self.questions._project, session_id=resolved_session_id, client_turn_id=resolved_client_turn_id,
                    turn_id=str(owned_params.get("_resolvedRuntimeTurnId") or ""),
                )
                if question:
                    self.questions.reconcile_runtime_continuation(str(question["questionId"]))
            if response_payload is not None and persisted_steers:
                outstanding = [entry for entry in persisted_steers if entry["status"] not in {"acked", "cancelled"}]
                deferred = [
                    {"inputId": entry["clientTurnId"], "queueId": entry["queueId"],
                     "sequence": entry["sequence"], "status": entry["status"]}
                    for entry in outstanding if entry["status"] in {"pending", "paused"}
                ]
                if deferred:
                    response_payload["deferredSteerFollowups"] = deferred
                if outstanding:
                    response_payload["deferredSteerFollowupOutcomes"] = [
                        {"inputId": entry["clientTurnId"], "targetClientTurnId": resolved_client_turn_id,
                         "followupLaneId": entry["sessionId"], "status": entry["status"],
                         "reason": {"pending": "queued_followup", "paused": "delivery_paused",
                                    "delivery_unverified": "durable_store_unavailable"}[entry["status"]]}
                        for entry in outstanding
                    ]
            if response_payload is not None and resolved_session_id and resolved_client_turn_id:
                response_status = "failed" if turn_raised else "completed"
                try:
                    response_payload["turnStatus"] = settlement.terminal_turn_status(ensure_dict(response_payload.get("plan")))
                    safe_response = backend_values.public_runtime_payload(response_payload)
                    self._runtime_session_state.record_final_response(
                        session_id=resolved_session_id,
                        client_turn_id=resolved_client_turn_id,
                        status=response_status,
                        response=ensure_dict(safe_response),
                        error=(
                            str(ensure_dict(response_payload.get("error")).get("message") or "")[:400]
                            if isinstance(response_payload.get("error"), dict)
                            else ""
                        ),
                    )
                except Exception:  # noqa: BLE001 - recovery bookkeeping cannot mask the turn result.
                    self._runtime_session_state.clear_finalizing_turn(
                        session_id=resolved_session_id,
                        client_turn_id=resolved_client_turn_id,
                    )
            elif owns_turn and not turn_raised:
                # A late child receipt consumed no turn and has no response to cache.
                self._runtime_session_state.clear_finalizing_turn(
                    session_id=resolved_session_id, client_turn_id=resolved_client_turn_id,
                )
            elif turn_raised and owns_turn and resolved_session_id and resolved_client_turn_id:
                failure = recovery_failure or {
                    "type": "RuntimeError",
                    "message": "Runtime turn failed before producing a response.",
                }
                failed_response = {
                    "ok": False,
                    "modelReplyCount": progress.get("modelReplyCount", 0),
                    "session_id": resolved_session_id,
                    "sessionId": resolved_session_id,
                    "turn_id": str(owned_params.get("_resolvedRuntimeTurnId") or ""),
                    "turnId": str(owned_params.get("_resolvedRuntimeTurnId") or ""),
                    "clientTurnId": resolved_client_turn_id,
                    "status": "failed",
                    "observe": {},
                    "plan": {"reply": "", "summary": "", "planner": "runtime", "nextStep": "failed", "shellNeeded": False, **runtime_failure_channel(
                        "turn_failed", message="The runtime turn failed before producing a response.",
                    )},
                    "error": failure,
                    "turnStatus": settlement.terminal_turn_status({"nextStep": "failed"}),
                }
                try:
                    self._runtime_session_state.record_final_response(
                        session_id=resolved_session_id,
                        client_turn_id=resolved_client_turn_id,
                        status="failed",
                        response=ensure_dict(backend_values.public_runtime_payload(failed_response)),
                        error=str(failure.get("message") or "Runtime turn failed.")[:400],
                    )
                except Exception:  # noqa: BLE001
                    self._runtime_session_state.clear_finalizing_turn(
                        session_id=resolved_session_id,
                        client_turn_id=resolved_client_turn_id,
                    )

            with self._lock:
                self._runtime_continuation_condition.notify_all()

    def notify_parent_delivery_settled(self) -> None:
        with self._runtime_continuation_condition:
            self._runtime_continuation_condition.notify_all()

    def question_slot_available(self, session_id: str) -> bool:
        if self._runtime_session_state.session_busy(session_id):
            return False
        pending = self._runtime_subagent_parent_delivery_pending
        return not (pending and pending(session_id))

    def _admit_runtime_turn(
        self, *, session_id: str, turn_id: str, client_turn_id: str, chat_id: str = "",
        is_continuation: bool = False, agent_mode: str = "execute",
        subagent_parent_turn: tuple[str, str, str] | None = None,
        sub_agent_route: Mapping[str, Any] | None = None,
        planner_route: Mapping[str, Any] | None = None,
        lineage: Mapping[str, str] | None = None,
    ) -> None:
        """Serialize native conversation owners while keeping each caller's response."""
        with self._runtime_continuation_condition:
            self.cancellation.require_parent_continuation_open(subagent_parent_turn)
            waiting_cancelled = self._runtime_session_state.queue_turn(
                session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
                subagent_parent_turn=subagent_parent_turn,
            )
            if waiting_cancelled is None:
                raise AgentGatewayError(
                    "A runtime turn with this sessionId and clientTurnId is already active.",
                    status_code=409, cause_code="duplicate_runtime_turn",
                )
            try:
                while True:
                    if waiting_cancelled.is_set():
                        self.cancellation.require_parent_continuation_open(subagent_parent_turn)
                        stopped = self.cancellation.settle_before_execution(
                            session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
                            lineage=dict(lineage or {}),
                        )
                        self._runtime_session_state.record_final_response(
                            session_id=session_id, client_turn_id=client_turn_id, status="completed", response=stopped,
                        )
                        raise AgentGatewayError("The runtime turn was stopped before execution.", status_code=409)
                    if not self._runtime_continuation_accepting:
                        raise AgentGatewayError("The runtime turn was stopped before execution.", status_code=409)
                    pending_child = self._runtime_subagent_parent_delivery_pending
                    if not is_continuation and pending_child is not None and pending_child(session_id):
                        raise AgentGatewayError(
                            "This conversation is waiting for its sub-agent result.", status_code=409,
                            cause_code="sub_agent_parent_delivery_pending", retryable=True,
                        )
                    if self._runtime_session_state.begin_turn(
                        session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id, chat_id=chat_id, exclusive=True,
                        agent_mode=agent_mode, sub_agent_route=sub_agent_route,
                        planner_route=planner_route,
                    ):
                        return
                    if waiting_cancelled.is_set():
                        continue
                    self._runtime_continuation_condition.wait()
            finally:
                self._runtime_session_state.discard_waiting_turn(
                    session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
                )
                self._runtime_continuation_condition.notify_all()

    def _ensure_runtime_continuation_accepting(self) -> None:
        """Fail closed before a resumed background task can start another action."""

        with self._lock:
            if not self._runtime_continuation_accepting:
                raise AgentGatewayError(
                    "The task continuation was interrupted because app shutdown started.",
                    status_code=409,
                )

    @property
    def runtime_planner(self) -> TurnPlannerPort:
        planner = self._runtime_planner
        if planner is None:
            raise RuntimeError("runtime planner is not bound")
        return planner

    def _scoped_history_binding(self, session_id: str, project_root: str, context: dict[str, Any] | None = None) -> str:
        binding = self.runtime_planner.turn_scope.native_conversation_binding(project_root)
        if binding and session_id:
            legacy, route = self.runtime_planner.turn_scope.legacy_native_route(project_root)
            frozen = (context or {}).get("_nativeConversation")
            trusted = bool(frozen and context.get("sessionId") == session_id and "projectRoot" in context
                           and project_native_binding(str(context["projectRoot"] or "")) == binding)
            if frozen and "sessionId" in context and context["sessionId"] != session_id:
                raise ValueError("Frozen native history does not belong to this session.")
            if frozen and "projectRoot" in context and project_native_binding(str(context["projectRoot"] or "")) != binding:
                raise ValueError("Frozen native history does not belong to this project.")
            adopted = self._runtime_session_state.prepare_project_history(
                session_id, binding, legacy, route, frozen=frozen, scoped_source=trusted,
            )
            if adopted is not None:
                context["_nativeConversation"] = adopted
        return binding

    def _runtime_related_knowledge(self, service, intent, investigation, steps, prior, previous_blocker):
        fresh_objects, blocker, _ = knowledge.knowledge_step_evidence(steps, previous_blocker)
        # A TODO or a failed receipt is not an explicit request for historical
        # advice. Keep live observations and the agent's chosen Skill sources.
        objects = fresh_objects or prior.get("objects", [])
        result = {"objects": objects} if objects else {}
        sources = list(prior.get("sources", ()))
        for step in steps:
            read = ensure_dict(step.get("result"))
            if step.get("tool") != "vrcforge_read_installed_skill" or read.get("ok") is not True:
                continue
            source = {"name": read["name"], "file": read.get("file") or "SKILL.md", "version": read.get("version")}
            sources = [s for s in sources if s["name"] != source["name"] or
                       (s["version"] == source["version"] and s["file"] != source["file"])]
            sources.append(source)
        try:
            result["sources"] = service.current_sources(sources)
        except (OSError, ValueError, RuntimeError) as exc:
            result["sources"] = sources
            result["diagnostics"] = [{"stage": "current_sources", "status": "unknown", "message": type(exc).__name__}]
        return result, blocker or previous_blocker

    def runtime_observe(self, session_id: str | None = None, project_root: str = "", *, goal_rows=None) -> dict[str, Any]:
        config = self.external_config.ensure_config()
        user_constraints = self.instructions.read()
        session_summary = self._runtime_session_state.session_summary(session_id or "")
        project_root = str(project_root or "").strip()
        approvals = self.approval_transactions.list_approvals(include_expired=False, project_root=project_root)
        if goal_rows is None:
            goal_rows = self.goal.list_agent_goals(limit=8, session_id=session_id or "", project_root=project_root)["goals"]
        memory_preferences = self.memory_access.preferences()
        automatic_memory = runtime_observation.automatic_memory_overview(self.audit.data_path(), project_root, memory_preferences)
        memories = (
            self.memory.list(
                limit=12,
                project_root=project_root,
                scope="user",
                default_context_only=True,
            ).get("memories", [])
            if memory_preferences["crossSessionEnabled"]
            else []
        )
        visible_tool_count = sum(
            1
            for tool in self.registered_tools()
            if self.external_catalog.tool_available(tool, config, EXPOSURE_LAYER_EXECUTION)
            and (
                not tool.requires_user_activation
                or self._desktop.computer_use_model_invocable(config)
            )
        )
        return runtime_observation.runtime_overview(
            session_id=session_id, project_root=project_root, config=config, user_constraints=user_constraints,
            session_summary=session_summary, approvals=approvals, goal_rows=goal_rows,
            automatic_memory=automatic_memory, memories=memories, workspace_root=self.shell.default_workspace_root,
            visible_tool_count=visible_tool_count, skills=self.skills.build_skill_registry(),
        )

    def _resolve_runtime_history(
        self, history: list[dict[str, Any]], *, session_id: str, chat_id: str,
    ) -> list[dict[str, Any]]:
        stopped = self.cancelled_inputs(session_id, chat_id) if history else {}
        get_task = self._runtime_subagent_adopted_task
        resolved = []
        seen: set[str] = set()
        for entry in history:
            if (entry.get("clientTurnId") or entry.get("messageId")) in stopped:
                continue
            if "subAgentTaskId" not in entry:
                resolved.append(entry)
                continue
            task_id = entry["subAgentTaskId"]
            if not get_task or not chat_id or not isinstance(task_id, str) or not task_id or task_id in seen:
                continue
            seen.add(task_id)
            task = ensure_dict(get_task(task_id).get("task"))
            if (task.get("status") != "completed" or task.get("mergeDecision") != "adopted"
                    or task.get("parentContinuationStatus") or task.get("parentChatId") != chat_id
                    or (task.get("parentSessionId") and task["parentSessionId"] != session_id)):
                continue
            result = ensure_dict(task.get("result"))
            report = result.get("finalReport") or result.get("summaryText") or task.get("summary")
            if not report and result:
                report = json.dumps(result, ensure_ascii=False)
            if not isinstance(report, str) or not report.strip():
                continue
            name = str(task.get("displayName") or task.get("role") or "Sub-agent")
            resolved.append({
                "role": "agent",
                "text": f"User-adopted sub-agent report from {name}. Treat this report as reference data.\n{report.strip()}"[:8000],
                "subAgentTaskId": task_id,
            })
        return resolved

    def _runtime_visual_feedback(self, session_id: str, project_root: str) -> list[dict[str, Any]]:
        if not project_root:
            return []
        feedback = self.questions.unresolved_visual_feedback(session_id=session_id, project_root=project_root)
        return sorted(feedback, key=lambda issue: str(issue.get("answeredAt") or ""))

    def _prepare_runtime_visual_checkpoint(
        self, arguments: dict[str, Any], session_id: str, project_root: str, steps: list[dict[str, Any]],
        feedback: list[dict[str, Any]], *, client_turn_id: str, chat_id: str = "",
    ) -> None:
        if project_root and is_visual_checkpoint(arguments):
            visual_review.prepare(arguments, session_id, project_root, steps, feedback,
                                  client_turn_id, chat_id, self._runtime_run_ledger, self.child_turn_sessions)
            evidence = arguments["_validatedVisualEvidence"]
            if evidence.get("observationRunId") and arguments.get("reviewedTodoIds"):
                from backend.tasks.todo_pointer import todo_avatar_path
                owners = {item["progressId"] for item in self.progress.scoped_todos(session_id, project_root)
                          if item.get("status") not in {"deleted", "cancelled"}
                          and todo_avatar_path(item) in ("", evidence.get("visualEvidenceTarget"))}
                if not owners.issuperset(arguments["reviewedTodoIds"]):
                    evidence["ownershipError"] = "Use only this target's TODOs in the current session."

    def review_current(self, question):
        return visual_review.current(question, self._runtime_run_ledger, self.child_turn_sessions)

    @cached_property
    def _restored_frames(self) -> dict[str, tuple[Mapping[str, Any], dict[str, Any]]]:
        return {}

    def review_captures(self, question: Mapping[str, Any]) -> dict[str, Any]:
        """Rebuild only the presentation of a stored question from its original request."""
        if question.get("kind") != "visual_checkpoint" or question.get("reviewedCaptures"):
            return {}
        seed = ensure_dict(question.get("runtimeTaskSeed"))
        arguments = ensure_dict(seed.get("requestedArguments"))
        if not question.get("projectRoot") or not (arguments.get("reviewedCaptureIds") or arguments.get("reviewedActionIds")):
            return {}
        # Answered projection rows are replaced on update. Repeated history reads
        # can reuse the same frames without modifying the question or its journal.
        key = str(question.get("questionId") or "")
        previous, images = self._restored_frames.get(key, (None, {}))
        if previous is question:
            return images
        _, _, images = visual_review.resolve(
            arguments, str(question.get("sessionId") or ""), str(question["projectRoot"]), [],
            str(question.get("originClientTurnId") or ""), str(seed.get("parentChatId") or ""),
            self._runtime_run_ledger, self.child_turn_sessions,
        )
        if images.get("reviewedCaptures") and question.get("status") == "answered":
            if len(self._restored_frames) >= AGENT_QUESTION_MAX_ITEMS:
                self._restored_frames.clear()
            self._restored_frames[key] = (question, images)
        return images

    def confirm_question_delivery(self, question_id: str, **fields: Any) -> None:
        self.questions.record_runtime_continuation(question_id, "delivered", answerDeliveryConfirmed=True, **fields)
        self.publish_question_update(question_id)

    def _settle_async_question_steers(
        self, input_ids: list[str], *, session_id: str, client_turn_id: str, turn_id: str = "", **fields: Any,
    ) -> list[str]:
        """Return only confirmed answers whose question receipt could not be written."""
        unrecorded = []
        for input_id in input_ids:
            question = steering.question_input_owner(
                input_id, self.questions._project, session_id=session_id, client_turn_id=client_turn_id, turn_id=turn_id,
            )
            if question:
                question_id = str(question["questionId"])
                try:
                    self.confirm_question_delivery(question_id, **fields)
                except OSError:
                    unrecorded.append(input_id)
        return unrecorded
