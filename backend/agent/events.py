"""Runtime phase events and accepted public model messages."""
from __future__ import annotations

from typing import Any, Mapping

from chat_display_projection import display_events, run_owner


def cancel_requested_event(
    session_id: str, turn_id: str, client_turn_id: str, reason: str, *, write_admitted: bool | None = None, sessions=None,
) -> dict[str, Any]:
    event = {
        "event": "runtime_turn_cancel_requested", "status": "cancel_requested",
        "sessionId": session_id, "turnId": turn_id, "clientTurnId": client_turn_id,
        "reason": reason, "cancellationReason": reason,
    }
    if write_admitted is not None:
        event.update(dispatchStopped=True, unityWriteMayHaveExecuted=write_admitted)
    if sessions and write_admitted:
        owner = sessions.turn_signals(session_id=session_id, turn_id=turn_id,
                                      client_turn_id=client_turn_id).observed_write_owner
        if owner:
            event.update(writeTurnId=owner[0], writeClientTurnId=owner[1])
    return event


def publish_timeline(publisher, payload: dict[str, Any]) -> None:
    event = payload.get("timelineEvent")
    if event and (owner := run_owner(payload)):
        projected = display_events([event], [], owner)
        payload = {**payload, "timelineEvent": projected[0]}
    if isinstance(event, Mapping) and event.get("kind") == "context_compaction":
        publisher.delta(payload)
    else:
        publisher.publish(payload)


def emit_runtime_status(
    sessions, publish, phase: str,
    *,
    session_id: str,
    turn_id: str,
    client_turn_id: str,
    provider_retry: dict[str, Any] | None = None,
    context_usage: dict[str, Any] | None = None,
    started_at: str = "",
    running_tool: str = "",
) -> None:
    allowed_phases = {
        "preparing",
        "waiting_for_model",
        "running_tool",
        "waiting_for_approval",
        "verifying",
    }
    if not client_turn_id or (phase not in allowed_phases and context_usage is None):
        return
    if sessions.cancel_requested(
        session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
    ):
        return
    # These are the same identifiers used by the ledger and provider stream.
    payload = {
        **sessions.stream_context(),
        "sessionId": session_id,
        "turnId": turn_id,
        "clientTurnId": client_turn_id,
    }
    if phase in allowed_phases:
        payload["phase"] = phase
    if running_tool:
        payload["runningTool"] = running_tool
    if context_usage is not None:
        payload["contextUsage"] = context_usage
    if started_at:
        payload["startedAt"] = started_at
    if isinstance(provider_retry, dict):
        if index := sessions.capture_provider_scope().current_index():
            payload["providerRequestIndex"] = index
        payload["providerRetry"] = {
            key: provider_retry[key]
            for key in ("attempt", "max", "reason", "statusCode", "terminal")
            if key in provider_retry
        }
    try:
        publish(payload)
    except Exception:
        # A presentation-only event must never fail or delay the Runtime.
        return


def remember_model_messages(model_messages, plan, *, turn_id, iteration, from_planner=False, include_finals=True):
    messages = list(plan.get("publicMessages") or [])
    if from_planner:
        reply = plan.get("_modelReply")
        if reply is None and plan.get("planner") == "llm" and not plan.get("plannerFailed"):
            reply = plan.get("reply")
        if isinstance(reply, str) and reply.strip() and not any(item["text"] == reply for item in messages):
            has_action = any(plan.get(key) for key in ("shellNeeded", "writeNeeded", "skillNeeded"))
            messages.append({
                "id": f"{turn_id}:model:{iteration}", "text": reply,
                "phase": "commentary" if has_action else "final_answer",
            })
    for item in messages:
        if not isinstance(item, Mapping) or not item.get("id"):
            continue
        if not include_finals and item.get("phase") == "final_answer":
            continue
        model_messages[item["id"]] = item


def unpublished_model_events(messages, published_model_ids, *, final_status):
    for item in messages:
        if item["id"] in published_model_ids:
            continue
        phase = item.get("phase") or ""
        yield dict(
            kind="assistant", label="Assistant", summary=item["text"],
            status="progress" if phase == "commentary" else final_status,
            phase=phase, message_id=item["id"], author_role="model",
        )
        published_model_ids.add(item["id"])

class QuestionUpdates:
    def __init__(self, read_public, notify):
        self.read_public = read_public
        self.notify = notify

    def publish(self, question_id: str) -> None:
        """Broadcast one redacted question state transition without holding gateway locks."""
        try:
            question = self.read_public(question_id)
            if question is not None:
                self.notify(question)
        except Exception:  # noqa: BLE001 - durable question storage already committed.
            pass
