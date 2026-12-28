"""Publish each persisted timeline event and track its timing within the current turn."""
from __future__ import annotations

import re
import sys
from urllib.parse import urlsplit
from credential_redaction import redact_persistence_text
import time
from typing import Any
from backend.agent import observe as runtime_observation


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
