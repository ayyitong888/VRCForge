"""Compact an active native session or a standalone desktop transcript."""
from __future__ import annotations

from backend.providers.gateway import gateway_args

from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, replace
import hashlib
import math
from typing import Any, Callable, Mapping

from agent_question_service import AgentQuestionServiceError
from backend.agent.planner import RuntimePlannerService
from backend.application.turns import TurnRequestError
from backend.compaction import handoff as compaction_handoff
from backend.context.budget import RUNTIME_CONTEXT_COMPACTION_TRIGGER_RATIO
from backend.providers.configuration_service import ProviderConfigurationBusyError
from backend.tools.contracts import AgentGatewayError
from context_compaction import (
    ContextCompactionInputError,
    compact_context,
    estimate_compaction_prompt_tokens,
)
from dashboard_api_models import AgentCompactRequest
from runtime_error_schema import runtime_error, runtime_error_from_exception
import vrchat_blendshape_agent as model_sdk
from vrchat_blendshape_agent import provider_requires_api_key


@dataclass
class ManualCompaction:
    planner: RuntimePlannerService
    turn: Any
    history_binding: Callable
    sessions: Any
    progress: Any
    goal: Any
    questions: Any
    settings: Callable

    def compact(self, request: AgentCompactRequest) -> dict[str, Any]:
        from compact_provider_usage import (
            aggregate_compact_provider_usage,
            record_compact_provider_receipt,
        )

        provider_receipts: list[Mapping[str, Any]] = []
        bind_turn = self.planner.turn_scope.bind({
            "provider": request.provider, "model": request.model, "_requestedContextLimit": request.real_context_limit,
        }) if request.provider or request.model or request.session_id else nullcontext()
        try:
            with ExitStack() as stack:
                try:
                    route = stack.enter_context(bind_turn)
                except ProviderConfigurationBusyError:
                    raise
                except (RuntimeError, ValueError) as exc:
                    raise TurnRequestError(400, runtime_error("agent_runtime_request_failed",
                        message="The requested provider and model could not be selected for compaction.")) from exc
                if route is not None and request.session_id:
                    planner = self.planner
                    result = planner.native_compaction.compact_session(
                        request.session_id, request.project_root, trigger=request.trigger, phase=request.phase,
                        binding=self.history_binding(request.session_id, request.project_root),
                        state=self.sessions, progress=self.progress, projection=planner.projection,
                        global_instructions=planner._global_instructions,
                        record_provider_usage=lambda usage: record_compact_provider_receipt(provider_receipts, usage),
                    )
                    if result is not None:
                        result["providerUsage"] = aggregate_compact_provider_usage(
                            provider_receipts, provider=route.provider, model=route.model,
                        )
                        return result
                if request.require_native:
                    raise AgentGatewayError("Select the provider and model that own this approval before compacting.", status_code=409)
                history, archive_indices, prior_handoff = compaction_handoff.runtime_handoff_source(request.history)
                if not history:
                    return {"ok": False, "status": "no_content", "summary": ""}
                settings = self.settings()
                if route is not None:
                    config = self.turn.current_config()
                    settings = replace(settings, llm_provider=config.provider, llm_model=config.model,
                                       llm_api_key=config.api_key, llm_base_url=config.base_url,
                                       llm_api_type=config.api_type, gemini_thinking_level=config.thinking_level,
                                       **gateway_args(config))
                summarizer: Callable[[str], Any] | None = None
                if not provider_requires_api_key(settings.llm_provider) or str(settings.llm_api_key or "").strip() or (
                    settings.llm_provider == "custom" and settings.gateway.mode == "none"
                ):
                    summary_settings = replace(settings, request_purpose="summary")

                    def summarize(prompt: str) -> model_sdk.LlmPlanResponse:
                        try:
                            response = model_sdk.request_llm_plan_with_metadata(summary_settings, prompt)
                        except Exception as exc:  # Provider errors are handled by the shared compactor.
                            record_compact_provider_receipt(provider_receipts, getattr(exc, "provider_usage", None), "provider_error")
                            raise
                        record_compact_provider_receipt(provider_receipts, getattr(response, "usage", None))
                        return response
                    summarizer = summarize
                todo_items = self.progress.list(
                    project_root=request.project_root, session_id=request.session_id,
                )["items"] if request.session_id else []
                from agent_native_handoff_blocks import project_legacy_handoff_blocks
                from agent_runtime_session_state import model_handoff_payload

                task_history = []
                for row in request.history:
                    if "references" not in row:
                        task_history.append(row)
                        continue
                    row = {key: value for key, value in row.items() if key != "references"}
                    message_id = str(row.get("messageId") or "")
                    if row.get("role") == "user" and message_id.startswith("question-answer:"):
                        question_id = message_id.removeprefix("question-answer:")
                        try:
                            question = self.questions.get_scoped(
                                question_id, session_id=request.session_id, project_root=request.project_root,
                            )
                        except AgentQuestionServiceError:
                            question = {}
                        if isinstance(question.get("question"), str):
                            row["references"] = [{"id": question_id, "text": question["question"]}]
                    task_history.append(row)
                task_inputs = project_legacy_handoff_blocks(
                    task_history, is_handoff=lambda row: model_handoff_payload(row) is not None,
                    character_budget=request.real_context_limit or 64_000, measure=estimate_compaction_prompt_tokens,
                )["taskInputs"]
                result = compact_context(
                    history, summarizer=summarizer, source_digest=request.source_digest,
                    trigger=request.trigger, phase=request.phase, language=request.language,
                    provider=settings.llm_provider, model=settings.llm_model,
                    real_context_limit=request.real_context_limit, handoff=True, has_todo=bool(todo_items), todo_items=todo_items,
                    prior_handoff=prior_handoff, recovery_history=request.history if prior_handoff is not None else None,
                    handoff_archive_indices=archive_indices if prior_handoff is not None else None,
                    task_inputs=task_inputs,
                    outstanding_operations=(),
                    goal_bindings=self.goal.handoff_goal_bindings(request.session_id or "", request.project_root or ""),
                    goal_acceptances=self.goal.handoff_acceptances(request.session_id or "", request.project_root or ""),
                )
                fit_limits = []
                if request.target_tokens is not None:
                    fit_limits.append(max(0, request.target_tokens))
                if request.real_context_limit is not None and request.real_context_limit > 0:
                    trigger_tokens = math.ceil(request.real_context_limit * RUNTIME_CONTEXT_COMPACTION_TRIGGER_RATIO)
                    fit_limits.append(trigger_tokens - 1)
                    result["triggerTokens"] = trigger_tokens
                if result.get("ok") and fit_limits:
                    from agent_handoff_folding import fold_completed_subtrees
                    from agent_handoff_graph import parse_handoff_graph, serialize_handoff_graph

                    fit_limit = min(fit_limits)
                    full_summary = result["summary"]
                    summary = full_summary
                    estimated = estimate_compaction_prompt_tokens(summary)
                    if estimated > fit_limit and (graph := parse_handoff_graph(summary)) is not None:
                        # Standalone compaction returns a recovery payload, not a
                        # session archive. Preserve the task root and point to the
                        # full graph the caller can actually recover.
                        recovery_id = "handoff:" + result["recovery"]["summaryDigest"]
                        folded = serialize_handoff_graph(fold_completed_subtrees(graph, recovery_message_id=recovery_id))
                        if (cost := estimate_compaction_prompt_tokens(folded)) < estimated:
                            summary, estimated = folded, cost
                    if summary != full_summary:
                        result["summary"] = summary
                        result["summaryDigest"] = hashlib.sha256(summary.encode("utf-8")).hexdigest()
                        result["completeness"]["inlineSummaryComplete"] = False
                    if estimated > fit_limit:
                        result["fallbackReason"] = "still_over_threshold"
            result["providerUsage"] = aggregate_compact_provider_usage(
                provider_receipts, provider=settings.llm_provider, model=settings.llm_model
            )
            return result
        except ContextCompactionInputError as exc:
            raise TurnRequestError(400, runtime_error_from_exception("agent_runtime_request_failed", exc, message=str(exc))) from exc
        except AgentGatewayError as exc:
            raise TurnRequestError(exc.status_code, runtime_error_from_exception("agent_runtime_request_failed", exc, message=str(exc))) from exc
        except ProviderConfigurationBusyError as exc:
            raise TurnRequestError(409, runtime_error_from_exception("agent_runtime_request_failed", exc, message=str(exc))) from exc
