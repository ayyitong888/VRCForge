"""Publish each persisted timeline event and track its timing within the current turn."""
from __future__ import annotations

import re
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlsplit

from credential_redaction import redact_persistence_text
from backend.agent import events as runtime_events, observe as runtime_observation
from backend.common.values import ensure_dict, summarize_text, utc_now_iso
from backend.tasks import goal_recovery


def tool_targets(arguments):
    result = {}
    for key in ("targets", "items", "changes", "operations", "edits", "materials", "paths", "objects", "assetPaths", "materialPaths"):
        values = arguments.get(key)
        if isinstance(values, list) and 0 < len(values) <= 1_000_000:
            result["targetCount"] = len(values)
            break
    for key in ("packageId", "packageName", "packagePath", "materialPath", "assetPath", "objectPath", "scenePath", "rendererPath",
                "path", "avatarPath", "skillName", "skill", "componentType", "name", "block", "url",
                "query", "projectPath", "projectRoot"):
        value = arguments.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        value = value.strip()
        if key == "url" or "://" in value:
            try:
                value = urlsplit(value).hostname or ""
            except ValueError:
                continue
        elif key == "query" and re.search(r"[@=:?&#/\\]|password|token|secret|bearer|api.?key", value, re.I):
            continue
        else:
            value = re.split(r"[?#]", value.replace("\\", "/"))[0].rstrip("/").split("/")[-1]
        if value and not re.search(r"[\r\n@]|^[a-z]:$", value, re.I) and redact_persistence_text(value) == value:
            field = "projectLabel" if key in ("projectPath", "projectRoot") else "targetLabel"
            result.setdefault(field, value[:160])
            if field == "projectLabel":
                break
    return result


def timed_preparation(turn_id, stage, operation, /, *args, **kwargs):
    """Keep a start marker even when preparation never reaches the timeline."""
    def emit(fields):
        # Packaged stderr is captured by DiagnosticTextStream. Keep the
        # stdio protocol clean and never log session contents or exceptions.
        try:
            print(f"INFO: runtime_preparation turn={turn_id} stage={stage} {fields}", file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass

    emit("status=started")
    started = time.perf_counter()
    status = "failed"
    try:
        result = operation(*args, **kwargs)
        status = "completed"
        return result
    finally:
        emit(f"status={status} elapsedMs={(time.perf_counter() - started) * 1000:.3f}")


def timeline_publisher(
    *, visible=False, state, runs, publish, session_id, turn_id, client_turn_id, task_loop, params,
    project_root, identity, timeline, timeline_clock_start, cancellation_reason,
):
    previous_timeline_timing: dict[str, Any] | None = None

    def append_timeline_event(
        kind: str,
        *,
        label: str = "",
        summary: str = "",
        status: str = "",
        tool: str = "",
        phase: str = "",
        subagent_status: str = "",
        action_id: str = "",
        message_id: str = "",
        author_role: str = "",
        capture_result: object = None,
        chat_tool_input: dict[str, Any] | None = None,
        chat_tool_step: dict[str, Any] | None = None,
        timing: dict[str, Any] | None = None,
        call_trace: dict[str, Any] | None = None,
        transient_phase: str = "",
    ) -> None:
        """Persist the visible runtime order without prompts, private provider state, or raw arguments."""
        nonlocal previous_timeline_timing
        terminal = kind == "reasoning" or (kind == "context_compaction" and status in {"completed", "cancelled", "failed"})
        if not terminal and (cancellation_reason() is not None or state.cancel_requested(
            session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
        )):
            return
        sequence = len(timeline)
        event = runtime_observation.timeline_event(
            kind, turn_id=turn_id, sequence=sequence, label=label, summary=summary, status=status,
            tool=tool, phase=phase, subagent_status=subagent_status, action_id=action_id, message_id=message_id,
            author_role=author_role, call_trace=call_trace, capture_result=capture_result,
            pagination=task_loop.pagination_display(action_id) if kind == "tool_result" else None,
        )
        payload = event["payload"]
        if kind == "tool_call":
            transient_phase = "running_tool"
        if kind == "tool_call" and isinstance(chat_tool_input, dict):
            payload.update(tool_targets(chat_tool_input))
        if kind == "tool_result" and chat_tool_step and chat_tool_step.get("callEventId"):
            payload["callEventId"] = chat_tool_step["callEventId"]
        timeline.append(event)
        # The callback is a live projection only. Commit the same bounded
        # visible event first so a tray/process kill cannot lose observed
        # dialogue or tool activity.
        persist_started = time.perf_counter()
        ledger_timing = {
            "clock": "monotonic_turn_ms",
            "eventReadyMs": round((persist_started - timeline_clock_start) * 1000, 3),
            **(timing or {}),
            **({"previousEvent": previous_timeline_timing} if previous_timeline_timing else {}),
        }
        runs.append_timeline_event(
            session_id=session_id,
            turn_id=turn_id,
            client_turn_id=client_turn_id,
            event=event,
            provider=str(params.get("provider") or ""),
            provider_label=str(params.get("providerLabel") or params.get("provider_label") or ""),
            model=str(params.get("model") or ""),
            project_root=project_root,
            timing=ledger_timing,
            chat_tool_input=chat_tool_input, chat_tool_step=chat_tool_step,
        )
        persisted_at = time.perf_counter()
        if terminal or cancellation_reason() is None and not state.cancel_requested(
            session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
        ):
            try:
                publish(
                    {
                        **identity,
                        "sessionId": session_id,
                        "turnId": turn_id,
                        "clientTurnId": client_turn_id,
                        "timelineEvent": event,
                        **({"phase": transient_phase} if transient_phase else {}),
                    }
                )
            except Exception:
                # Presentation must never fail or delay the Runtime.
                pass
        previous_timeline_timing = {
            # Attach completed persistence/publication durations to the next
            # existing event, never add an I/O solely to time this I/O.
            "eventId": event["id"],
            "persistMs": round((persisted_at - persist_started) * 1000, 3),
            "publishMs": round((time.perf_counter() - persisted_at) * 1000, 3),
        }

    from backend.diagnostics.request_details import bind_visible_timeline
    bind_visible_timeline(append_timeline_event if visible else None)
    return append_timeline_event


def start_turn(*, state, runs, notify, identity, session_id, turn_id, client_turn_id,
               agent_name, project_root, params, goal_delivery_id, read_only, attachment_count):
    """Open the runtime ledger before the first visible status."""
    state.set_stream_context(
        {
            **identity,
            "sessionId": session_id,
            "turnId": turn_id,
            "clientTurnId": client_turn_id,
        }
    )
    started = runs.append(
        {
            "event": "runtime_turn_started",
            **identity,
            "status": "running",
            "agent": agent_name,
            "sessionId": session_id,
            "turnId": turn_id,
            "clientTurnId": client_turn_id,
            **goal_recovery.run_identity(params, goal_delivery_id, read_only=read_only),
            "attachmentCount": attachment_count,
            "provider": params.get("provider") or "",
            "providerLabel": params.get("providerLabel") or params.get("provider_label") or "",
            "model": params.get("model") or "",
            "projectRoot": project_root,
            "computerUseVisualTheme": str(params.get("_computerUseVisualTheme") or "light"),
            "computerUseVisualAccent": runs.normalize_visual_accent(
                params.get("_computerUseVisualAccent")
            ),
        }
    )

    params["_runtimeTurnStarted"] = True
    runtime_events.emit_runtime_status(
        state, notify, "preparing",
        session_id=session_id,
        turn_id=turn_id,
        client_turn_id=client_turn_id,
        started_at=str(started.get("startedAt") or ""),
    )
    return started


@dataclass(kw_only=True)
class TurnProgress:
    """Publish status and timeline changes for one admitted turn."""
    state: Any
    notify: Callable
    session_id: str
    turn_id: str
    client_turn_id: str
    timeline: list[dict[str, Any]]
    append_event: Callable
    context_usage: dict[str, Any]
    retry_id: str = ""
    published_model_ids: set[str] = field(default_factory=set)
    last_usage_snapshot: dict[str, Any] = field(default_factory=dict)
    usage_snapshot_sequence: int = 0

    def _status(self, phase, **details):
        runtime_events.emit_runtime_status(
            self.state, self.notify, phase,
            session_id=self.session_id, turn_id=self.turn_id, client_turn_id=self.client_turn_id, **details,
        )

    def running_tool(self, tool):
        self._status("running_tool", running_tool=tool)

    def publish_retry(self, retry):
        self.retry_id = self.retry_id or f"retry-{len(self.timeline)}"
        self._status("waiting_for_model", provider_retry=retry)
        if not retry.get("terminal"):
            self.append_event(
                "phase", phase="provider_retry", action_id=self.retry_id, status="retrying",
                label=str(retry.get("reason") or ""), summary=str(retry["attempt"]),
            )

    def finish_retry(self, native_turn, plan):
        if self.retry_id:
            if not native_turn.cancelled():
                failed = plan.get("plannerFailed") or plan.get("hardError") or plan.get("plannerFailure")
                self.append_event("phase", phase="provider_retry", action_id=self.retry_id,
                                  status="failed" if failed else "recovered")
            self.retry_id = ""

    def publish_model_messages(self, messages, *, final_status="done"):
        for event in runtime_events.unpublished_model_events(messages, self.published_model_ids, final_status=final_status):
            self.append_event(**event)

    def publish_context_usage(self) -> None:
        context_usage = self.context_usage
        snapshot = {key: context_usage[key] for key in (
            "provider", "model", "contextLimit", "workBudgetTokens", "windowId",
            "lastInputTokens", "lastUsageExact", "peakInputTokens", "cumulativeInputTokens", "exact",
            "cacheReadTokens", "cacheUsageComplete", "cacheUsageRequestCount", "requestCount", "cacheStats",
        ) if key in context_usage}
        if snapshot == self.last_usage_snapshot:
            return
        self.last_usage_snapshot = snapshot
        self.usage_snapshot_sequence += 1
        self._status("", context_usage={
            **snapshot, "snapshotSequence": self.usage_snapshot_sequence, "updatedAt": utc_now_iso(),
        })


def record_vision_step(steps, vision_payload):
    """Vision usage belongs to its own step, outside the conversation window."""
    steps.append(
        {
            "index": 0,
            "kind": "vision",
            "tool": "vision_analysis",
            "summary": summarize_text(str(vision_payload.get("text") or vision_payload.get("notice") or ""), 240),
            "status": vision_payload.get("status") or "",
            "provider": vision_payload.get("provider") or "",
            "providerLabel": vision_payload.get("providerLabel") or "",
            "model": vision_payload.get("model") or "",
            "source": vision_payload.get("source") or "",
            "usage": ensure_dict(vision_payload.get("usage")),
            "imageCount": vision_payload.get("imageCount") or 0,
            "errorType": vision_payload.get("errorType") or "",
            "retryable": bool(vision_payload.get("retryable")),
            "retainImages": bool(vision_payload.get("retainImages")),
        }
    )
