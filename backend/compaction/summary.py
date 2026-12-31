from __future__ import annotations
import time
from typing import Any, Callable, Mapping
from context_compaction import compact_context, estimate_compaction_prompt_tokens
from vrchat_blendshape_agent import provider_requires_api_key
from backend.providers.errors import RuntimePlannerProviderTimeoutError


class RuntimePlannerCompactor:
    _TOTAL_TIMEOUT_SECONDS = 300.0

    def __init__(self):
        self._input_estimates: dict[tuple[str, str, str, str], tuple[int, int]] = {}

    def deadline(self):
        return time.monotonic() + self._TOTAL_TIMEOUT_SECONDS

    def compact(
        self,
        history: tuple[Mapping[str, object], ...],
        metadata: Mapping[str, object], *, config, model, deadline, capture_project_memory,
        project_root, pending_writes, recovery_warning, live_handles, goal_bindings, goal_acceptances,
    ) -> Mapping[str, object]:
        estimate_key = (config.provider, config.model, config.base_url, config.api_type or "")
        previous = self._input_estimates.get(estimate_key)
        ratio = max(1.0, previous[1] / previous[0]) if previous else 1.0
        record_usage = metadata.get("_recordUsage")
        deadline_exceeded = False
        def record(prompt: str, usage: Mapping[str, Any]) -> None:
            actual = usage.get("inputTokens")
            if usage.get("exact") is True and isinstance(actual, int) and actual > 0:
                self._input_estimates[estimate_key] = (estimate_compaction_prompt_tokens(prompt), actual)
            if callable(record_usage):
                record_usage(prompt, dict(usage))
        summarizer: Callable[[str], Any] | None = None
        if not provider_requires_api_key(config.provider) or str(config.api_key or "").strip() or (
            config.provider == "custom" and config.gateway.mode == "none"
        ):
            def summarize(prompt: str):
                nonlocal deadline_exceeded
                try:
                    return model.plan(prompt, _purpose="summary", _deadline=deadline,
                                      _usage_callback=lambda usage: record(prompt, usage))
                except RuntimePlannerProviderTimeoutError as exc:
                    if exc.phase != "compaction":
                        raise
                    deadline_exceeded = True
                    # Non-transient wording prevents the shared data layer from
                    # retrying an already exhausted whole-compaction deadline.
                    raise RuntimeError("compaction deadline exceeded") from exc
            summarizer = summarize
        native_narrative = metadata.get("_nativeNarrative") is True
        result = compact_context(
            [dict(entry) for entry in history],
            summarizer=summarizer,
            trigger=str(metadata.get("trigger") or "auto"),
            phase=str(metadata.get("phase") or "mid_turn"),
            language=str(metadata.get("language") or ""),
            provider=config.provider,
            model=config.model,
            target_tokens=metadata.get("targetTokens"),
            real_context_limit=metadata.get("realContextLimit"),
            input_mode=str(metadata.get("inputMode") or "complete"),
            input_estimate_ratio=ratio,
            handoff=metadata.get("handoff") is True,
            prior_handoff=metadata.get("_priorHandoff"),
            native_narrative=native_narrative,
            capture_project_memory=capture_project_memory,
            prior_narrative=str(metadata.get("_priorNarrative") or ""),
            project_root=project_root,
            handoff_session_id=str((metadata.get("_handoffOwnerScope") or {}).get("sessionId") or ""),
            pending_write_sources=pending_writes,
            handoff_warning=recovery_warning,
            has_todo=metadata.get("hasTodo") is True,
            recovery_history=metadata.get("_recoveryHistory"),
            handoff_archive_indices=metadata.get("_handoffArchiveIndices"),
            retained_evidence=metadata.get("_retainedEvidence") or (),
            retained_tail_messages=metadata.get("_handoffTailMessages") or (),
            prior_guidance=metadata.get("_priorGuidance") or (),
            task_inputs=metadata.get("_handoffTaskInputs") or (),
            todo_items=metadata.get("_handoffTodo"),
            turn_state=metadata.get("_handoffTurnState"),
            outstanding_operations=metadata.get("_outstandingOperations"),
            live_call_ids=live_handles,
            goal_bindings=goal_bindings,
            goal_acceptances=goal_acceptances,
        )
        if deadline_exceeded and not (native_narrative and result.get("ok")
                                      and result["completeness"]["summarizerInputComplete"]):
            result["fallbackReason"] = "compaction_deadline"
        return result
