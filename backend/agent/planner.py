from __future__ import annotations

from backend.agent.todo_gate_hooks import todo_gate_observe

import json
import os
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from functools import partial
from typing import TYPE_CHECKING, Callable, Mapping

from agent_output_truncation import OUTPUT_LIMIT_EXHAUSTED
from agent_tool_result_reader import TOOL_NAME as RESULT_READER_TOOL
from backend.agent import failures as planner_failures
from backend.agent.retry import ProviderRetries
from backend.agent import contracts as turn_contracts
from backend.agent import responses as planner_responses
from backend.common import values
from backend.diagnostics.dispatch_timing import mark
from backend.common.values import ensure_dict
from backend.compaction import budget as compaction_budget
from backend.agent import compaction as turn_compaction
from backend.compaction import native as native_compaction
from backend.context import assembly as context_assembly
from backend.context import attachments as context_attachments
from backend.context import budget as context_budget
from backend.context import instructions as context_instructions
from backend.context import observations
from backend.context import native as native_context
from backend.context import prompt as legacy_prompt
from backend.context import selection as tool_selection
from backend.context.tool_images import guard_tool_request
from backend.providers.request_context import DispatchAttempts
from backend.providers.turn_model import PlannerTurnPort, PlannerTurnScope
from backend.skills.scope import ACTIVATION_SCHEMA
from backend.tools import contracts as tool_contracts
from backend.tools import schemas as planner_schemas
from backend.tools import scoped_catalog
from backend.tools.contracts import EXPOSURE_LAYER_EXECUTION, EXPOSURE_LAYER_PLANNING
from provider_runtime_adapters import shell_poll_arguments
from responses_native_protocol import public_assistant_messages
from runtime_error_schema import runtime_failure_channel

if TYPE_CHECKING:
    from agent_runtime_native_turn import NativeRuntimeTurn

from internal_tool_blocks import canonical_tool_tree
from native_request_composition import attach_native_request_composition, copy_native_request
from project_instruction_context import load_project_instructions


class _RequestRouteChanged(Exception):
    """The prepared request must be measured and encoded for a new route."""


class _RequestInputOverflow(Exception):
    """Retry the same native planning step with a smaller request."""

    def __init__(self, error: Exception, input_tokens: int, retries: int, phase: str):
        self.error = error
        self.input_tokens = input_tokens
        self.retries = retries
        self.phase = phase


class RuntimePlannerService:
    def __init__(self, *, catalog: tool_contracts.PlannerCatalogPort, catalog_scope: scoped_catalog.CatalogScope | None = None, desktop: turn_contracts.DesktopPlanningObservationPort, model: turn_contracts.PlannerModelPort | None = None, compactor: turn_contracts.RuntimeHistoryCompactionPort | None = None, turn: PlannerTurnPort | None = None, global_instructions: Callable[[], str] | None = None,
                 skill_mains: Callable | None = None,
                 tool_image_reader: Callable[[Mapping[str, object], str], Mapping[str, object]] | None = None) -> None:
        self._catalog = catalog
        self._desktop = desktop
        self._model = model
        self._compactor = compactor
        self._skill_mains = skill_mains
        self.turn_scope = PlannerTurnScope(turn)
        self._global_instructions = global_instructions
        self._tool_image_reader = tool_image_reader
        # This is a soft planning budget in input tokens, independent of model capacity.
        self._work_budget_tokens = context_budget.usage_int(os.getenv("VRCFORGE_RUNTIME_WORK_BUDGET_TOKENS")) or context_budget.DEFAULT_RUNTIME_WORK_BUDGET_TOKENS
        self._role_instructions = ContextVar("runtime_role_instructions", default="")
        self.catalog_scope = catalog_scope or scoped_catalog.CatalogScope()
        self.tool_profile_scope = self.catalog_scope.profile
        self._read_catalogs = ContextVar("runtime_read_group_catalogs", default=None)

    def begin_catalog_dispatch(self, layer: str, project_context_active: bool, *, queued: bool) -> None:
        self._read_catalogs.set(scoped_catalog.DispatchCatalogs(layer, project_context_active, queued))

    @property
    def catalog_view(self) -> scoped_catalog.ScopedCatalog:
        return self.catalog_scope.view(self._catalog, snapshots=self._read_catalogs.get())

    @property
    def projection(self) -> context_assembly.ContextInputs:
        return context_assembly.ContextInputs(self.catalog_view, self._desktop, self._role_instructions.get())

    @contextmanager
    def bind_tool_profile(self, profile: str):
        """Scope catalogue and control projections to this turn, including nested tool discovery."""
        token = self.tool_profile_scope.set(profile)
        group_token = self._read_catalogs.set(None)
        try:
            yield profile
        finally:
            self._read_catalogs.reset(group_token)
            self.tool_profile_scope.reset(token)

    @property
    def tool_profile(self) -> str:
        return self.tool_profile_scope.get()

    @contextmanager
    def bind_role_instructions(self, instructions: str, *, allowed_tools=None):
        token = self._role_instructions.set(str(instructions or ""))
        tools = None if allowed_tools is None else frozenset(allowed_tools)
        if tools:
            # A tool receipt can span pages. The reader checks ownership of
            # each reference and cannot start another scan or open a file.
            tools = tools | {RESULT_READER_TOOL}
        tools_token = self.catalog_scope.allowed.set(tools)
        try:
            yield
        finally:
            self._role_instructions.reset(token)
            self.catalog_scope.allowed.reset(tools_token)

    @property
    def work_context_budget(self) -> int:
        return self._work_budget_tokens


    @property
    def native_compaction(self) -> turn_compaction.NativeCompaction:
        return turn_compaction.NativeCompaction(self.turn_scope.metadata, self.work_context_budget, self._skill_mains, self._compactor)

    @property
    def legacy_compaction(self) -> turn_compaction.LegacyCompaction:
        return turn_compaction.LegacyCompaction(
            self.turn_scope.refresh_request(), self.turn_scope.binding is not None, self.turn_scope.last_usage_route,
            self.work_context_budget, self.projection, self._global_instructions, self._compactor,
        )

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
        ) -> dict[str, object]:
            loop_state = loop_state or []
            if params.get("planMode") is True:
                observe = {**observe, "planMode": True}
            if isinstance(params.get("_internalToolSelections"), Mapping):
                observe = {**observe, "internalToolSelections": deepcopy(params["_internalToolSelections"])}
            planner_label = str(params.get("_plannerAttemptLabel") or "").strip()
            if self._model is None:
                return planner_failures.planner_failure_plan(
                    cause_code="provider_not_configured",
                    phase="initial",
                    planner_label=planner_label,
                )
            instruction_snapshot = load_project_instructions(
                params.get("projectRoot") or params.get("projectPath")
            )
            retry_attempts = legacy_overflow_retry[1] if legacy_overflow_retry else 0
            retries = ProviderRetries(retry_attempts, provider_retry_callback, provider_retry_wait)
            input_overflow = None
            while True:
                try:
                    llm_plan = self._llm_plan_agent_turn(
                        message,
                        observe,
                        history or [],
                        loop_state,
                        context_usage=context_usage,
                        reasoning_trace=reasoning_trace,
                        prompt_loop_state=prompt_loop_state,
                        propagate_provider_errors=bool(params.get("_backgroundGoalRun")),
                        exposure_layer=exposure_layer,
                        planner_label=planner_label,
                        project_context_active=params.get("_projectContextActive") is not False,
                        project_path=params.get("projectPath") or params.get("projectRoot"),
                        internal_tool_blocks=params.get("_internalToolBlocks"),
                        global_instructions=context_instructions.read_global_instructions(self._global_instructions),
                        project_instructions=instruction_snapshot.content,
                        native_turn=native_turn,
                        on_model_reply=on_model_reply,
                        sent_knowledge=sent_knowledge,
                        on_context_usage_changed=on_context_usage_changed,
                        on_context_compaction=on_context_compaction,
                        retries=retries,
                        input_overflow=input_overflow,
                        legacy_rejected_tokens=legacy_overflow_retry[0] if legacy_overflow_retry else None,
                    )
                    break
                except _RequestRouteChanged:
                    continue
                except _RequestInputOverflow as rejected:
                    input_overflow = rejected
                    retries.attempts = rejected.retries
            if llm_plan is not None:
                return llm_plan
            return planner_failures.planner_failure_plan(
                cause_code="planner_invalid_response",
                phase="initial",
                planner_label=planner_label,
            )

    def validate_tool_arguments(
            self,
            tool_name: str,
            arguments: object,
            *,
            exposure_layer: str,
        ) -> dict[str, object]:
            catalog = self.catalog_view.read(exposure_layer, tools_only=True)
            requested_name = str(tool_name or "").strip()
            tool = next(
                (
                    item
                    for item in (*catalog.visible_tools, *catalog.routable_tools)
                    if item.name == requested_name or item.runtime_name == requested_name
                ),
                None,
            )
            if tool is None:
                return {"ok": True, "code": "", "summary": "", "issues": []}
            return planner_schemas.validate_planner_tool_arguments(tool.input_schema, arguments, tool_name=tool.runtime_name)


    def _llm_plan_agent_turn(
            self,
            message: str,
            observe: dict[str, object],
            history: list[dict[str, object]],
            loop_state: list[dict[str, object]] | None = None,
            context_usage: dict[str, object] | None = None,
            reasoning_trace: dict[str, object] | None = None,
            prompt_loop_state: list[dict[str, object]] | None = None,
            propagate_provider_errors: bool = False,
            exposure_layer: str = EXPOSURE_LAYER_PLANNING,
            planner_label: str = "",
            project_context_active: bool = True,
            project_path: object = None,
            internal_tool_blocks: object = None,
            global_instructions: str = "",
            project_instructions: str = "",
            native_turn: NativeRuntimeTurn | None = None,
            on_model_reply: Callable[[], bool] | None = None,
            sent_knowledge: dict | None = None,
            on_context_usage_changed: Callable[[], None] | None = None,
            on_context_compaction: Callable[[str], None] | None = None,
            retries: ProviderRetries | None = None,
            input_overflow: _RequestInputOverflow | None = None,
            legacy_rejected_tokens: int | None = None,
        ) -> dict[str, object] | None:
            control_actions = tool_selection.control_actions(self.tool_profile, observe)
            model_port = self._model
            if model_port is None:
                return None
            # Bootstrap observations may populate loop_state before the first
            # provider request. Only a previously completed provider request
            # proves that this is a post-tool continuation.
            phase = (
                "post_tool"
                if int((context_usage or {}).get("requestCount") or 0) > 0
                else "initial"
            )
            format_correction: dict[str, object] = {}
            retries = retries or ProviderRetries(0, None, None)
            actual_model = ""
            native_call_ids: list[str] = []
            legacy_overflow_retry: tuple[int, int] | None = None

            def record_request_usage(measured: Mapping[str, object] | None) -> None:
                if context_usage is not None:
                    context_budget.record_context_usage(
                        context_usage, prompt, history, dict(measured) if measured is not None else None,
                        estimated_prompt_tokens=native_guard["requestTokens"] if native else None,
                    )
                    if on_context_usage_changed is not None:
                        on_context_usage_changed()

            try:
                native = native_turn is not None
                mark("plan.setup")
                metadata = self.turn_scope.refresh_request()
                mark("plan.metadata")
                planner_label = metadata.planner_label or planner_label
                queued_names = native_turn.queued_tool_names if native and native_turn.has_queued_calls else None
                queued_receipt = native_turn.next_receipt() if queued_names is not None else None
                if queued_receipt is not None and native_turn.read_catalogs is not None:
                    self._read_catalogs.set(native_turn.read_catalogs)
                if queued_receipt is None and context_usage is not None:
                    compaction_budget.update_context_usage_scope(self.turn_scope.last_usage_route, self.work_context_budget, context_usage, metadata, metadata.verified_context_limit)
                persist_scan_policy = getattr(native_turn, "persist_scan_result_policy", None) if native else None
                if queued_receipt is None and callable(persist_scan_policy):
                    persist_scan_policy()
                native_history_messages, active_turn_start = (
                    native_turn.request_history() if native and queued_receipt is None else ([], 0)
                )
                mark("plan.queue" if queued_receipt is not None else "plan.history")
                tool_block_ids = ["core", *(row["id"] for row in canonical_tool_tree()["roots"])]
                binding_tool_definition = tool_selection.binding_tool_definition(project_context_active) if queued_receipt is None else None
                if native and queued_receipt is None:
                    if metadata.provider_route and native_turn.provider_route != metadata.provider_route:
                        native_turn.provider_turn_state.clear()
                        if native_turn.provider_route:
                            native_turn.output_truncation.max_output_tokens = None
                        native_turn.provider_route = metadata.provider_route
                    tool_block_ids = native_turn.freeze_tool_block_ids(tool_block_ids)
                    if project_context_active:
                        binding_tool_definition = native_turn.freeze_binding_tool_definition(binding_tool_definition)

                def project_request(selections=None, messages=native_history_messages):
                    context = todo_gate_observe(observe, native_turn)
                    if native_turn and (excluded := native_turn.unloaded_blocks()):
                        context = {**context, "unloadedToolBlocks": excluded}
                    blocks = internal_tool_blocks
                    if selections is not None:
                        # Summary I/O ends the previous dispatch catalog's lifetime.
                        self.begin_catalog_dispatch(exposure_layer, project_context_active, queued=False)
                        context = {**context, "internalToolSelections": selections}
                        if blocks is not None or selections or observe.get("internalToolSelections"):
                            blocks = {"core", *selections}
                    projected, tools = native_context.build_native_plan_request(
                        self.projection, messages, observe=context, exposure_layer=exposure_layer,
                        project_context_active=project_context_active, project_path=project_path, internal_tool_blocks=blocks,
                        global_instructions=global_instructions, project_instructions=project_instructions,
                        current_message=message, current_message_index=active_turn_start, tool_block_ids=tool_block_ids,
                        binding_tool_definition=binding_tool_definition, dispatch_only=queued_receipt is not None,
                        queued_names=queued_names, directory_cache=native_turn.directory_cache,
                    )
                    if queued_receipt is None and native_turn.output_truncation.max_output_tokens is not None:
                        projected["_maxOutputTokens"] = native_turn.output_truncation.max_output_tokens
                    return projected, tools

                native_request, native_tools = project_request() if native else ({}, [])
                mark("plan.catalog")
                if native and queued_receipt is None and ensure_dict(observe.get("turn")).get("directImageInput") is True:
                    image_bound = any(
                        isinstance(item.get("content"), list)
                        and any(isinstance(part, Mapping) and part.get("type") == "image_url"
                                for part in item["content"])
                        for item in native_request.get("messages", [])
                        if isinstance(item, Mapping)
                    )
                    if not image_bound:
                        return planner_failures.planner_failure_plan(
                            cause_code="provider_image_not_bound", phase=phase,
                            planner_label=planner_label,
                        )
                if native and queued_receipt is None:
                    # Images belong to the current provider request, but they
                    # are transport data rather than persisted conversation
                    # text. Keep the append-only native history comparison
                    # text-only so a multimodal request cannot rewrite the
                    # stored user message.
                    state_index = native_context._latest_native_state_index(native_request["messages"], start=len(native_history_messages))
                    if state_index > len(native_history_messages):
                        persisted_messages = deepcopy(native_request["messages"][:state_index])
                        # Restore only the current-user image projection before
                        # comparing against append-only history. Other existing
                        # multimodal history must remain byte-for-byte intact.
                        for index, original in enumerate(native_history_messages):
                            if index < len(persisted_messages):
                                persisted_messages[index] = deepcopy(original)
                        native_turn.persist_request_context(persisted_messages)
                    native_request = native_compaction.native_recovery_request(native_request, native_turn)
                    native_request = context_attachments._bind_steer_attachments(native_request, native_turn.steer_attachments)
                    mark("plan.recovery")
                    from native_tool_images import ToolMediaBatch
                    media = ToolMediaBatch(native_turn.tool_media, loop_state or [], self._tool_image_reader,
                                           project_path, active_turn_start)
                    native_request = media.bind(native_request, active_turn_start)
                    original_projection = native_request
                    mark("plan.images")
                    project_resume_reads = partial(
                        native_context.project_native_resume_reads,
                        read_catalog=lambda: self.catalog_view.read(exposure_layer, project_context_active=project_context_active),
                        selected=native_tools,
                        task_context={key: observe[key] for key in ("pendingQuestions", "outstandingGoalChecks") if observe.get(key)},
                    )

                    native_request, native_guard = self.native_compaction.compact(
                        native_request, native_turn, context_usage=context_usage, has_todo=bool(values.ensure_list(observe.get("activeTodo"))),
                        resume_read_projection=project_resume_reads, selected_tools=native_tools, reproject=project_request,
                        related_context=observe.get("relatedContext"),
                        rejected_input_tokens=input_overflow.input_tokens if input_overflow else None,
                        on_context_compaction=on_context_compaction,
                    )
                    mark("plan.guardAndCompaction")
                    if native_request is not original_projection:
                        _, active_turn_start = native_turn.request_history()
                        native_request = context_attachments._bind_native_image_blocks(
                            native_request, observe, message, message_index=active_turn_start,
                        )
                        native_request = context_attachments._bind_steer_attachments(native_request, native_turn.steer_attachments)
                        native_request = media.bind(native_request, active_turn_start)
                    state_index = native_context._latest_native_state_index(native_request["messages"])
                    state_message = native_request["messages"][state_index]
                    following_observations = native_request["messages"][state_index + 1:]
                    provider_messages, shortened = context_budget.project_native_history(
                        self.turn_scope.metadata, self.work_context_budget, native_request["messages"],
                        session_id=native_turn.session_id, handoff_snapshot=native_turn.snapshot(),
                        resume_read_projection=project_resume_reads, following_observations=following_observations,
                        related_context=observe.get("relatedContext"), todo_items=observe.get("activeTodo"))
                    native_request = copy_native_request(native_request, {"messages": provider_messages})
                    mark("plan.projection")
                    native_guard = guard_tool_request(self.turn_scope.metadata, self.work_context_budget,
                        native_request, context_usage=context_usage, messages_projected=True, shortened_tool_results=shortened,
                        retained_media=len(native_turn.tool_media.rows),
                        prior_measurement=getattr(native_turn, "input_measurement", None),
                        session_id=native_turn.session_id,
                    )
                    mark("plan.guard")
                    # Refresh only the private diagnostic provenance after
                    # recovery/compaction/image projection.  The provider sees
                    # instructions/messages/tools only; the sidecar is removed
                    # from measurement serialization and never persisted.
                    origin = context_attachments._refresh_native_provenance(native_request)
                    native_request = attach_native_request_composition(
                        native_request,
                        origin=origin,
                    )
                    native_request._provider_turn_state = getattr(native_turn, "provider_turn_state", None)
                    mark("plan.composition")
                    if native_guard is not None and context_usage is not None:
                        context_usage["nativeContextGuard"] = native_guard
                        if on_context_usage_changed is not None:
                            on_context_usage_changed()
                    last_compaction = native_turn.compaction or {}
                    if last_compaction.get("failureClass") == "selection_changed":
                        return planner_failures.blocked_compaction_plan(last_compaction, phase=phase, planner_label=planner_label)
                    if input_overflow and not native_turn.cancelled() and (
                        not last_compaction.get("applied") or
                        native_guard["requestTokens"] + native_guard["visualBlockTokens"] >= input_overflow.input_tokens
                    ):
                        if not last_compaction.get("applied") and last_compaction:
                            return planner_failures.blocked_compaction_plan(last_compaction, phase=input_overflow.phase, planner_label=planner_label)
                        return planner_failures.planner_failure_plan(
                            cause_code="context_window_exceeded", phase=input_overflow.phase, planner_label=planner_label,
                            provider_error=input_overflow.error, retry_attempts=retries.attempts,
                        )
                    pause_for_pressure = bool(last_compaction.get("pressure")
                        and input_overflow is None
                        and metadata.verified_context_limit is not None
                        and last_compaction.get("contextLimit") == metadata.verified_context_limit
                        and not native_turn.allow_pressure_send)
                    if (native_turn.cancelled() or pause_for_pressure or native_guard is not None and native_guard.get("blocked")
                            or last_compaction.get("applied") and last_compaction.get("blocked")
                            and last_compaction.get("contextLimit") == metadata.verified_context_limit):
                        cancelled = native_turn.cancelled()
                        if not cancelled and self.turn_scope.refresh_request() != metadata:
                            raise _RequestRouteChanged()
                        if pause_for_pressure and not cancelled and not (native_guard or {}).get("blocked") and not last_compaction.get("blocked"):
                            return compaction_budget.context_pressure_pause_plan()
                        return planner_failures.blocked_compaction_plan(last_compaction or native_guard, phase=phase,
                                                            planner_label=planner_label, cancelled=cancelled)
                    # Record the exact post-recovery state transition before
                    # dispatch. Unchanged snapshots already belong to the prefix.
                    native_turn.persist_runtime_state(state_message)
                    if following_observations:
                        native_turn.persist_following_context(following_observations)
                    media.remember(native_request)
                    mark("plan.persist")
                if not native and ensure_dict(observe.get("turn")).get("directImageInput") is True:
                    return planner_failures.planner_failure_plan(
                        cause_code="provider_image_transport_unsupported",
                        phase=phase,
                        planner_label=planner_label,
                    )
                # Count the complete request, including schemas and history. Never log it.
                legacy_projection = {}
                runtime_aliases = {}
                prompt = "" if queued_receipt is not None else json.dumps(
                    context_budget.native_request_projection(native_request),
                    ensure_ascii=False, separators=(",", ":"),
                ) if native else legacy_prompt.build_llm_plan_prompt(self.projection,
                    message, history, (prompt_loop_state if not native and prompt_loop_state is not None else loop_state or []),
                    observe=observe, exposure_layer=exposure_layer,
                    project_context_active=project_context_active, project_path=project_path,
                    internal_tool_blocks=internal_tool_blocks, global_instructions=global_instructions,
                    project_instructions=project_instructions,
                    knowledge_projection=legacy_projection if sent_knowledge is not None else None,
                    runtime_aliases=runtime_aliases,
                )
                if legacy_rejected_tokens is not None and context_budget.estimate_runtime_context_tokens(prompt) >= legacy_rejected_tokens:
                    return planner_failures.planner_failure_plan(
                        cause_code="context_window_exceeded", phase=phase, planner_label=planner_label,
                        retry_attempts=retries.attempts,
                    )
                for format_attempt in range(1 if native else 2):
                    mark("plan.serialize")
                    rejected_native_batch = False
                    attempts = DispatchAttempts()
                    try:
                        while True:
                            if queued_receipt is None:
                                selected = self.turn_scope.refresh_request()
                                if native and selected != metadata:
                                    raise _RequestRouteChanged()
                                metadata = selected
                                if not native and context_usage is not None:
                                    compaction_budget.update_context_usage_scope(self.turn_scope.last_usage_route, self.work_context_budget, context_usage, metadata, metadata.verified_context_limit)
                                    if on_context_usage_changed is not None:
                                        on_context_usage_changed()
                            try:
                                mark("plan.route")
                                with attempts.bind():
                                    raw_response = (
                                        turn_contracts.PlannerModelResult("", assistant_message=queued_receipt, finish_reason="tool_calls")
                                        if queued_receipt is not None else
                                        model_port.plan_native(native_request) if native else model_port.plan(prompt)
                                    )
                                mark("plan.queue" if queued_receipt is not None else "plan.provider")
                                if queued_receipt is None and self._read_catalogs.get() is not None:
                                    # Authority may have changed during provider I/O.
                                    self.begin_catalog_dispatch(exposure_layer, project_context_active, queued=False)
                                break
                            except Exception as provider_exc:
                                mark("plan.queue" if queued_receipt is not None else "plan.provider")
                                reason = retries.retry_reason(
                                    provider_exc, queued=queued_receipt is not None,
                                    cancelled=native_turn.cancelled if native_turn is not None else None,
                                )
                                if not reason:
                                    raise
                                measured = getattr(provider_exc, "provider_usage", None)
                                if isinstance(measured, Mapping):
                                    record_request_usage(measured)
                                retries.backoff(provider_exc, reason)
                    except _RequestRouteChanged:
                        raise
                    except Exception as exc:
                        from provider_runtime_adapters import (
                            ProviderNativeToolRejection,
                        )

                        if native and queued_receipt is None and isinstance(exc, ProviderNativeToolRejection):
                            rejected_native_batch = True
                            raw_response = turn_contracts.PlannerModelResult(
                                "", usage=getattr(exc, "provider_usage", {}),
                                assistant_message=exc.rejected_native_receipt, finish_reason="tool_calls",
                            )
                        # Parsing can fail after the provider reports usage.
                        # Count this receipt once; missing usage stays unknown.
                        elif queued_receipt is None and context_usage is not None:
                            measured = getattr(exc, "provider_usage", None)
                            record_request_usage(measured if isinstance(measured, Mapping) else None)
                        if not rejected_native_batch:
                            if (queued_receipt is None and retries.attempts < 5
                                    and getattr(exc, "stream_started", None) is not True
                                    and not planner_failures.provider_no_more_retry(exc)
                                    and planner_failures.provider_input_overflow(exc)):
                                if native and input_overflow is None and not native_turn.cancelled():
                                    raise _RequestInputOverflow(
                                        exc, native_guard["requestTokens"] + native_guard["visualBlockTokens"],
                                        retries.attempts + 1, phase,
                                    ) from exc
                                if not native and legacy_rejected_tokens is None:
                                    legacy_overflow_retry = (context_budget.estimate_runtime_context_tokens(prompt), retries.attempts + 1)
                            raise
                    may_request_correction = True
                    if queued_receipt is None and on_model_reply is not None:
                        if sent_knowledge is not None:
                            sent_knowledge.clear()
                            if observe.get("relatedContext"):
                                sent_knowledge.update({"visible": context_instructions._visible_knowledge(native_request["messages"])}
                                                      if native else legacy_projection)
                        may_request_correction = on_model_reply()
                    provider_reasoning = dict(raw_response.reasoning)
                    if reasoning_trace is not None:
                        reasoning_trace.clear()
                        reasoning_trace.update(provider_reasoning)
                    planner_label = raw_response.planner_label.strip() or str(planner_label or "").strip()
                    actual_model = str(raw_response.model or "").strip() or actual_model
                    response_text, provider_usage = planner_responses.normalize_llm_plan_result(raw_response)
                    if queued_receipt is None:
                        record_request_usage(provider_usage)
                        if native and native_guard is not None and provider_usage.get("exact") is True:
                            observed_input = context_budget.usage_int(provider_usage.get("inputTokens"))
                            if observed_input is not None:
                                metadata = self.turn_scope.metadata
                                native_guard.update({
                                    "observedInputTokens": observed_input,
                                    "observedProvider": metadata.provider,
                                    "observedModel": metadata.model,
                                    "providerRoute": metadata.provider_route,
                                })
                    parse_diagnostics: dict[str, object] = {}
                    if native:
                        receipt = deepcopy(dict(raw_response.assistant_message))
                        if queued_receipt is None:
                            native_turn.response_guard = native_guard
                        if queued_receipt is None and metadata.provider_route:
                            receipt["providerRoute"] = metadata.provider_route
                        truncated = raw_response.finish_reason == "length"
                        if (raw_response.finish_reason == "pause_turn" and receipt.get("pause_turn") is True
                                and receipt.get("role") == "assistant" and receipt.get("anthropic_content") and not receipt.get("tool_calls")):
                            native_turn.admit(receipt)
                            return {"planner": "llm", "model": actual_model, "reply": "", "summary": "",
                                    "_outputContinuation": True, "continueLoop": True, "nextStep": "continue"}
                        if raw_response.finish_reason not in {"stop", "tool_calls", "length"} or receipt.get("role") != "assistant":
                            raise ValueError("Invalid native assistant response finish state.")
                        if truncated and queued_receipt is None:
                            continuation = native_turn.output_truncation.accept(
                                receipt, {**dict(raw_response.truncation), "toolNames": [tool.name for tool in native_tools]}, native_turn,
                            )
                            if continuation == OUTPUT_LIMIT_EXHAUSTED:
                                final = next((message for message in reversed(public_assistant_messages(receipt))
                                              if message.get("phase") != "commentary"), None)
                                return {
                                    "planner": "llm", "model": actual_model, "reply": "", "summary": "",
                                    "continueLoop": False, "nextStep": "output_length_limit", "reason": "output_length_limit",
                                    "outputTruncation": {"reason": OUTPUT_LIMIT_EXHAUSTED,
                                                         "extensions": native_turn.output_truncation.continuations},
                                    **({"publicMessages": [final]} if final else {}),
                                }
                            if continuation != "tools":
                                return {
                                     "planner": "llm", "model": actual_model, "reply": "",
                                     "summary": "Output length continuation" if continuation == "continue" else "",
                                    "_outputContinuation": continuation == "continue", "continueLoop": continuation == "continue",
                                    "nextStep": "continue" if continuation == "continue" else "output_length_limit",
                                     **({
                                         "reason": "output_length_limit",
                                         **runtime_failure_channel("output_length_limit", message=continuation),
                                     } if continuation != "continue" else {}),
                                }
                        calls, native_call_ids = planner_responses.native_tool_calls(receipt)
                        mark("plan.response")
                        if queued_receipt is None:
                            empty_continuation_final = (
                                raw_response.finish_reason == "stop" and not calls
                                and not receipt.get("content") and bool(native_turn.output_truncation.parts)
                            )
                            if not truncated and not empty_continuation_final:
                                native_turn.admit(receipt, tool_names=[tool.name for tool in native_tools])
                            # Each proposal reuses the queue's accepted-response
                            # scope. A bad call is settled independently.
                            if calls:
                                if len(calls) > 1:
                                    native_turn.prepare_admitted_batch(native_tools)
                                receipt = native_turn.next_receipt()
                                if native_turn.has_queued_calls and native_turn.read_catalogs is not None:
                                    self._read_catalogs.set(native_turn.read_catalogs)
                                native_call_ids = [receipt["tool_calls"][0]["id"]]
                        mark("plan.admit")
                        activate_skill_call = any(
                            tool_selection.native_call_name(ensure_dict(ensure_dict(call).get("function"))) == "activate_skill"
                            for call in values.ensure_list(receipt.get("tool_calls")))
                        current_catalog = self.catalog_view.read(
                            exposure_layer, project_context_active=project_context_active, tools_only=not activate_skill_call)
                        if calls and queued_receipt is None:
                            native_tools = tool_selection.current_authority(native_tools, current_catalog, native_turn.unloaded_blocks())
                        # Each new dispatch checks current authority. Settling already-started
                        # reads never expands the receipt's original advertised scope.
                        native_tools = [tool for tool in native_tools
                                        if tool.name in (native_turn.admitted_tool_names or set())]
                        if native_turn.has_queued_calls:
                            native_turn.classify_queued_calls(native_tools)
                        if calls and (skill_policy := observe.get("skillPolicy")):
                            current_catalog = tool_selection.ToolRecoveryScope(current_catalog, skill_policy)
                        payload, rejection = planner_responses.native_action_payload(
                            receipt, native_tools, catalog=current_catalog, turn=native_turn, project_root=project_path,
                        )
                        mark("plan.decodeAction")
                        if (not rejection and native_call_ids and native_turn.receipt_has_multiple_calls
                                and payload.get("action") in {"reply", "enter_execution"}):
                            rejection = {"kind": "control", "tool": "vrcforge_runtime_action", "arguments": payload,
                                         "summary": "Submit final reply or enter_execution in its own response.",
                                         "issues": [{"path": "action", "code": "native_control_requires_own_response"}]}
                        if not rejection and context_instructions._read_only_runtime_constraint(observe) and payload.get("action") in {"shell", "enter_execution"}:
                            rejection = {"kind": "control", "tool": "vrcforge_runtime_action", "arguments": payload,
                                         "summary": context_instructions._read_only_runtime_constraint(observe),
                                         "issues": [{"path": "action", "code": "plan_mode_read_only"}]}
                        if not rejection and exposure_layer != EXPOSURE_LAYER_PLANNING and payload.get("action") == "enter_execution":
                            rejection = {"kind": "control", "tool": "vrcforge_runtime_action", "arguments": payload,
                                         "summary": "Execution is already active. Choose a currently available action.",
                                         "issues": [{"path": "action", "code": "already_in_execution"}]}
                        if rejection:
                            return planner_failures.planner_argument_error_plan(
                                base={"planner": "llm", "nativeCallIds": native_call_ids,
                                      **({"publicMessages": public_assistant_messages(receipt)} if public_assistant_messages(receipt) else {}),
                                      "skillNeeded": False, "writeNeeded": False, "shellNeeded": False},
                                action_kind=rejection["kind"], tool_name=rejection["tool"],
                                arguments=rejection.get("arguments"), validation=rejection, phase=phase,
                            )
                        response_text = json.dumps(payload, ensure_ascii=False)
                    else:
                        payload = planner_responses.parse_llm_plan_response(response_text, diagnostics=parse_diagnostics)
                        native_function = parse_diagnostics.get("nativeFunction")
                        if isinstance(payload, dict) and isinstance(payload.get("action"), str):
                            payload["action"] = payload["action"].strip().lower()
                        if isinstance(payload, dict) and (native_function is not None or payload.get("action") in ("call_tool", "write", "skill")):
                            _, selected_tools = native_context.build_native_plan_request(self.projection,
                                [], observe={**observe, "legacyDispatch": True}, exposure_layer=exposure_layer,
                                project_context_active=project_context_active, project_path=project_path,
                                internal_tool_blocks=internal_tool_blocks, global_instructions="",
                                project_instructions="", dispatch_only=True,
                            )
                            if native_function is None and payload.get("action") != "call_tool":
                                payload, rejection = tool_selection.legacy_operation(payload, selected_tools,
                                    self.catalog_view.read(exposure_layer, project_context_active=project_context_active, tools_only=True),
                                    runtime_aliases=runtime_aliases, skill_policy=observe.get("skillPolicy"))
                            else:
                                arguments = payload["skill_params"] if native_function else {
                                    key: value for key, value in payload.items() if key != "action"
                                }
                                payload, rejection = tool_selection.model_tool_payload(
                                    native_function or "call_tool", arguments, selected_tools,
                                )
                            if rejection:
                                return planner_failures.planner_argument_error_plan(
                                    base={"planner": "llm", "skillNeeded": False, "writeNeeded": False, "shellNeeded": False},
                                    action_kind=rejection["kind"], tool_name=rejection["tool"],
                                    arguments=rejection.get("arguments"), validation=rejection, phase=phase,
                                )
                    action_value = payload.get("action") if isinstance(payload, dict) else None
                    has_valid_action = isinstance(action_value, str) and bool(action_value.strip())
                    has_legacy_tool_hint = isinstance(payload, dict) and any(
                        isinstance(payload.get(key), str) and payload.get(key).strip()
                        for key in ("skill_tool", "skillTool", "write_tool", "writeTool")
                    )
                    if format_correction:
                        format_correction["parseRecovered"] = has_valid_action
                    format_error = parse_diagnostics.get("jsonError") or (
                        {"reason": "empty_response"} if not response_text.strip() else None
                    )
                    if format_error is None and isinstance(payload, dict):
                        if not has_valid_action and not has_legacy_tool_hint:
                            format_error = {"reason": "missing_planner_action"}
                    if format_attempt or not format_error or not may_request_correction:
                        break
                    # One formatting correction in this planning step, before
                    # dispatch. Keep the same observations, tools and authority;
                    # return only bounded parser diagnostics, never raw output.
                    format_correction = {
                        "attemptCount": 1, "parseRecovered": False,
                        "initialError": format_error,
                    }
                    if format_error.get("reason") == "missing_planner_action":
                        correction_instruction = (
                            "Your preceding response did not contain a valid planner envelope. "
                            "Return one outer planner JSON object with an explicit action field. "
                        )
                    else:
                        correction_instruction = (
                            "Your preceding response could not be parsed as JSON. "
                            "Return one valid outer planner JSON object with escaped string characters. "
                        )
                    prompt += (
                        "\n\n" + correction_instruction
                        + "Use the same task, observations, tool catalog and permissions above. "
                        "No tool was dispatched from that invalid response. Parser error: "
                        + json.dumps(format_error, ensure_ascii=False)
                    )
            except (_RequestRouteChanged, _RequestInputOverflow):
                raise
            except Exception as exc:  # noqa: BLE001 - interactive failures become a bounded typed result.
                if propagate_provider_errors:
                    raise
                failure = planner_failures.planner_failure_plan(
                    cause_code=planner_failures.planner_failure_code(exc),
                    phase=phase,
                    planner_label=str(planner_label or "").strip(),
                    transport_phase=planner_failures.planner_transport_phase(exc),
                    provider_error=exc,
                    format_correction=format_correction,
                    retry_attempts=retries.attempts,
                    retry_decision=retries.decision,
                )
                if legacy_overflow_retry is not None:
                    failure["_legacyOverflowRetry"] = legacy_overflow_retry
                return failure
            if not isinstance(payload, dict):
                return planner_failures.planner_failure_plan(
                    cause_code="planner_invalid_response",
                    phase=phase,
                    planner_label=planner_label,
                    invalid_response_preview=response_text,
                    invalid_response_stage="json_object_parse",
                    format_correction=format_correction,
                )

            action = str(payload.get("action") or "").strip().lower()
            summary_value = payload.get("summary")
            summary = str(summary_value or "").strip()
            reply_value = payload.get("reply")
            reply = reply_value if isinstance(reply_value, str) and reply_value.strip() else ""
            public_messages = public_assistant_messages(receipt) if native else []
            skill_tool = str(payload.get("skill_tool") or payload.get("skillTool") or "").strip()
            skill_params, valid_skill_params = observations.model_object_field(payload, "skill_params", "skillParams")
            write_tool = str(payload.get("write_tool") or payload.get("writeTool") or "").strip()
            write_params, valid_write_params = observations.model_object_field(payload, "write_params", "writeParams")
            shell_command = str(payload.get("shell_command") or payload.get("shellCommand") or "").strip()
            shell_params, valid_shell_params = observations.model_object_field(
                payload,
                "shell_params",
                "shellParams",
            )
            if not all((valid_skill_params, valid_write_params, valid_shell_params)):
                return planner_failures.planner_failure_plan(
                    cause_code="planner_invalid_response",
                    phase=phase,
                    planner_label=planner_label,
                    invalid_response_preview=response_text,
                    invalid_response_stage="parameter_object_validation",
                    format_correction=format_correction,
                    model_reply=reply,
                    public_messages=public_messages,
                )
            correction_for_action_id = str(
                payload.get("correction_for_action_id")
                or payload.get("correctionForActionId")
                or ""
            ).strip()
            completion_claim = ensure_dict(
                payload.get("completion_claim") or payload.get("completionClaim")
            )
            checkpoint_choice = planner_responses.checkpoint_selection(payload)

            base = {
                **({"nativeCallIds": native_call_ids} if native_call_ids else {}),
                **({"progressDelta": payload["progressDelta"]} if action in ("skill", "write") and payload.get("progressDelta") else {}),
                **({"publicMessages": public_messages} if public_messages else {}),
                **({"_modelReply": reply} if reply else {}),
                **({"formatCorrection": dict(format_correction)} if format_correction else {}),
                "planner": "llm",
                "plannerLabel": planner_label,
                **({"model": actual_model} if actual_model else {}),
                "reply": reply,
                "userConstraintsApplied": bool(observe.get("userConstraints", {}).get("enabled")),
                "shellNeeded": False,
                "shellCommand": "",
                "shellParams": {},
                "skillNeeded": False,
                "skillTool": "",
                "skillDisplayTool": "",
                "skillCategory": "",
                "skillParams": {},
                "skillReason": "",
                "writeNeeded": False,
                "writeTool": "",
                "writeDisplayTool": "",
                "writeParams": {},
                "toolCapabilities": [],
                "correctionForActionId": correction_for_action_id,
                # 工具型动作执行后，把结果回灌给 LLM 再决定下一步（真正的多步循环）。
                "continueLoop": False,
                "expectedResult": "",
                "completionClaim": {},
            }

            if action == "enter_execution" and action in control_actions and exposure_layer == EXPOSURE_LAYER_PLANNING:
                return {
                    **base,
                    "summary": summary or "Enter execution mode for the explicit project-change request.",
                    "enterExecution": True,
                    "continueLoop": True,
                    "expectedResult": "Write tools will become visible without executing a tool.",
                    "nextStep": "enter_execution",
                }
            if action == "skill" or (action == "write" and exposure_layer == EXPOSURE_LAYER_EXECUTION):
                catalog = self.catalog_view.read(
                    exposure_layer,
                    project_context_active=project_context_active, tools_only=True,
                )
            if action == "skill":
                visible_tool = tool_contracts.resolve_catalog_tool(catalog.visible_tools, skill_tool)
                routable_tool = tool_contracts.resolve_catalog_tool(catalog.routable_tools, skill_tool)
                selected_tool = visible_tool or routable_tool
                selected_runtime_tool = (
                    selected_tool.runtime_name if selected_tool is not None else skill_tool
                )
                if selected_tool is not None and selected_tool.write:
                    return {
                        **planner_failures.planner_argument_error_plan(
                            base=base,
                            action_kind="skill",
                            tool_name=skill_tool,
                            arguments=skill_params,
                            validation={
                                "ok": False,
                                "summary": (
                                    "The selected tool is a supervised write. Use the write action "
                                    "contract instead of calling it as a read skill."
                                ),
                                "issues": [
                                    {
                                        "path": "action",
                                        "code": "wrong_action_kind",
                                        "expected": "write",
                                    }
                                ],
                            },
                            phase=phase,
                        ),
                        "enterExecution": exposure_layer == EXPOSURE_LAYER_PLANNING,
                    }
                known_tool = bool(skill_tool) and visible_tool is not None and not visible_tool.write
                selected_skill = None
                if visible_tool is None and skill_tool and exposure_layer == EXPOSURE_LAYER_EXECUTION and project_context_active:
                    skills = self.catalog_view.read(exposure_layer, project_context_active=True).skills
                    selected_skill = next((skill for skill in skills
                                           if skill.enabled and skill.available and not skill.disable_model_invocation
                                           and observations.normalize_skill_id(skill.name) == observations.normalize_skill_id(skill_tool)), None)
                    known_tool = selected_skill is not None
                    if known_tool and selected_skill.instruction_only:
                        known_tool = not context_instructions._read_only_runtime_constraint(observe)
                if known_tool:
                    if visible_tool is not None or (selected_skill is not None and selected_skill.instruction_only and not native):
                        argument_validation = planner_schemas.validate_planner_tool_arguments(
                            visible_tool.input_schema if visible_tool is not None else ACTIVATION_SCHEMA,
                            skill_params,
                            tool_name=selected_runtime_tool,
                        )
                        if argument_validation.get("ok") is not True:
                            return planner_failures.planner_argument_error_plan(
                                base=base,
                                action_kind="skill",
                                tool_name=skill_tool,
                                arguments=skill_params,
                                validation=argument_validation,
                                phase=phase,
                            )
                    if selected_runtime_tool == "vrcforge_vision_audit_multi":
                        active_capture_receipt = observations.managed_multi_capture_receipt(
                            loop_state or []
                        )
                        supplied_capture_receipt = str(
                            skill_params.get("captureReceipt") or ""
                        ).strip()
                        if not active_capture_receipt:
                            if observations.managed_multi_visual_audit_consumed_without_retry(
                                loop_state or []
                            ):
                                message = (
                                    "The visual audit failed and its capture receipt can no longer be reused. "
                                    "Inspect the retained review images if available. "
                                    "A new audit requires a fresh managed capture."
                                )
                                return {
                                    **base,
                                    "summary": "The visual audit failed without a reusable image capability.",
                                    **runtime_failure_channel("visual_audit_image_discarded", message=message),
                                    "continueLoop": False,
                                    "nextStep": "needs_user_action",
                                    "completionGate": {
                                        "status": "needs_user_action",
                                        "reason": "visual_audit_image_discarded",
                                    },
                                }
                            return planner_failures.planner_argument_error_plan(
                                base=base,
                                action_kind="skill",
                                tool_name=skill_tool,
                                arguments=skill_params,
                                validation={
                                    "ok": False,
                                    "summary": (
                                        "No current Runtime-owned managed capture receipt is available."
                                    ),
                                    "issues": [
                                        {
                                            "path": "captureReceipt",
                                            "code": "runtime_capability_unavailable",
                                            "expected": "successful managed capture result",
                                        }
                                    ],
                                },
                                phase=phase,
                            )
                        if supplied_capture_receipt != active_capture_receipt:
                            return planner_failures.planner_argument_error_plan(
                                base=base,
                                action_kind="skill",
                                tool_name=skill_tool,
                                arguments=skill_params,
                                validation={
                                    "ok": False,
                                    "summary": (
                                        "The capture receipt is stale or already consumed. Use only "
                                        "the current Runtime-owned retry capability."
                                    ),
                                    "issues": [
                                        {
                                            "path": "captureReceipt",
                                            "code": "stale_runtime_capability",
                                            "expected": "current runtime-owned capture receipt",
                                        }
                                    ],
                                },
                                phase=phase,
                            )
                    return {
                        **base,
                        "summary": summary or f"调用 {skill_tool} 处理该请求。",
                        "skillNeeded": True,
                        "skillTool": (
                            selected_tool.runtime_name
                            if selected_tool is not None
                            else skill_tool
                        ),
                        "skillDisplayTool": skill_tool,
                        "toolCapabilities": (
                            list(selected_tool.capabilities)
                            if selected_tool is not None
                            else []
                        ),
                        "skillCategory": (
                            visible_tool.category
                            if visible_tool is not None
                            else selected_skill.category if selected_skill is not None else ""
                        ),
                        "skillParams": skill_params,
                        "skillReason": "llm planner",
                        "continueLoop": True,
                        "expectedResult": "Skill output will be returned inline.",
                        "nextStep": "call_skill",
                    }
            elif action == "write" and exposure_layer == EXPOSURE_LAYER_EXECUTION:
                known_write_tool = tool_contracts.resolve_catalog_tool(catalog.visible_tools, write_tool)
                if known_write_tool is not None and known_write_tool.write:
                    batch = native_turn.batch if native_turn else None
                    argument_validation = (batch.validate_group(known_write_tool, write_params) if batch and batch.group
                                           else planner_schemas.validate_planner_tool_arguments(
                                               known_write_tool.input_schema, write_params))
                    if argument_validation.get("ok") is not True:
                        return planner_failures.planner_argument_error_plan(
                            base=base,
                            action_kind="write",
                            tool_name=write_tool,
                            arguments=write_params,
                            validation=argument_validation,
                            phase=phase,
                        )
                    if known_write_tool.runtime_name == "vrcforge_execute_shell":
                        command = str(write_params.get("command") or "").strip()
                        shell_options = {
                            str(key): value
                            for key, value in write_params.items()
                            if str(key) != "command"
                        }
                        return {
                            **base,
                            "summary": summary or "Prepared Shell execution for the requested scope.",
                            "shellNeeded": True,
                            "shellCommand": command,
                            "shellParams": shell_options,
                            **({"checkpointChoice": checkpoint_choice} if checkpoint_choice else {}),
                            "writeDisplayTool": write_tool,
                            "toolCapabilities": list(known_write_tool.capabilities),
                            "continueLoop": True,
                            "expectedResult": "Shell output will be returned inline.",
                            "nextStep": "classify_shell",
                        }
                    return {
                        **base,
                        "summary": summary or f"Prepared supervised execution for {write_tool}.",
                        "writeNeeded": True,
                        "writeTool": known_write_tool.runtime_name,
                        "writeDisplayTool": write_tool,
                        "toolCapabilities": list(known_write_tool.capabilities),
                        "writeParams": write_params,
                        **({"checkpointChoice": checkpoint_choice} if checkpoint_choice else {}),
                        "continueLoop": True,
                        "expectedResult": "The supervised write result will be returned inline.",
                        "nextStep": "request_write",
                    }
            elif action == "shell" and action in control_actions and not shell_command and (poll_args := shell_poll_arguments(shell_params)):
                catalog = self.catalog_view.read(exposure_layer, project_context_active=project_context_active)
                _, visible_tools = tool_selection.select_plan_tools(
                    catalog, internal_tool_blocks, observe, project_context_active=project_context_active,
                    preloaded=self.catalog_scope.allowed.get() is not None,
                )
                return planner_failures.planner_argument_error_plan(
                    base=base, action_kind="control", tool_name="shell", arguments=shell_params,
                    validation=tool_selection.shell_poll_correction(
                        poll_args, visible_tools, catalog.visible_tools, native=False, skill_policy=observe.get("skillPolicy")),
                    phase=phase,
                )
            elif action == "shell" and action in control_actions and shell_command:
                return {
                    **base,
                    "summary": summary or "Prepared a shell step for the requested task.",
                    "shellNeeded": True,
                    "shellCommand": shell_command,
                    "shellParams": shell_params,
                    **({"checkpointChoice": checkpoint_choice} if checkpoint_choice else {}),
                    "continueLoop": True,
                    "expectedResult": "Shell output will be returned inline.",
                    "nextStep": "classify_shell",
                }
            elif action == "reply":
                public_final = next((item["text"] for item in reversed(public_messages)
                                     if item.get("phase") != "commentary"), "")
                reply_text = reply or public_final or (
                    summary_value if not native and summary and isinstance(summary_value, str) else ""
                )
                if reply_text or (native and native_turn.output_truncation.parts and not receipt.get("tool_calls")):
                    memory_usage = []
                    if payload.get("memory_ids"):
                        visible_steps = (loop_state or []) if native or prompt_loop_state is None else prompt_loop_state
                        available_memory = context_instructions._available_memory_items(observe)
                        for step in visible_steps:
                            available_memory.extend(context_instructions._listed_memory_items(step))
                        memory_usage = context_instructions._cited_memory_items(payload["memory_ids"], available_memory)
                    return {
                        **base,
                        "summary": reply_text,
                        "reply": reply_text,
                        **({"_modelReply": reply_text} if reply_text else {}),
                        **({"checkpointChoice": checkpoint_choice} if checkpoint_choice else {}),
                        "expectedResult": "Conversational reply.",
                        "completionClaim": completion_claim,
                        **({"memoryUsage": memory_usage} if memory_usage else {}),
                        "nextStep": "done",
                    }
                return {
                    **base,
                    **planner_failures.planner_failure_plan(
                        cause_code="native_final_answer_missing", phase=phase,
                        planner_label=planner_label, public_messages=public_messages,
                    ),
                }
            requested_tool_hint = skill_tool or write_tool or action
            if requested_tool_hint:
                correction_catalog = self.catalog_view.read(
                    exposure_layer,
                    project_context_active=project_context_active,
                )
                normalized_hint = observations.normalize_skill_id(requested_tool_hint)
                suffix_matches = [
                    tool
                    for tool in correction_catalog.visible_tools
                    if observations.normalize_skill_id(tool.name).endswith(normalized_hint)
                ]
                if len(suffix_matches) == 1:
                    corrected_tool = suffix_matches[0]
                    corrected_action = "write" if corrected_tool.write else "skill"
                    corrected_params = write_params if corrected_tool.write else skill_params
                    issues: list[dict[str, str]] = [
                        {
                            "path": "action",
                            "code": "enum",
                            "expected": corrected_action,
                        }
                    ]
                    if requested_tool_hint != corrected_tool.name:
                        issues.append(
                            {
                                "path": f"{corrected_action}_tool",
                                "code": "exact_tool_name",
                                "expected": corrected_tool.name,
                            }
                        )
                    argument_validation = planner_schemas.validate_planner_tool_arguments(
                        corrected_tool.input_schema,
                        corrected_params,
                    )
                    issues.extend(
                        issue
                        for issue in values.ensure_list(argument_validation.get("issues"))
                        if isinstance(issue, dict)
                    )
                    return planner_failures.planner_argument_error_plan(
                        base=base,
                        action_kind=corrected_action,
                        tool_name=corrected_tool.name,
                        arguments=payload,
                        validation={
                            "ok": False,
                            "summary": (
                                "The planner used a tool name as the action. Correct the envelope to "
                                f"action={corrected_action}, use the exact tool name "
                                f"{corrected_tool.name}, and satisfy its registered argument schema."
                            ),
                            "issues": issues,
                        },
                        phase=phase,
                    )
            return planner_failures.planner_failure_plan(
                cause_code="planner_invalid_response",
                phase=phase,
                planner_label=planner_label,
                invalid_response_preview=response_text,
                invalid_response_stage="action_validation",
                format_correction=format_correction,
                model_reply=reply,
                public_messages=public_messages,
            )
