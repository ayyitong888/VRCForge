"""Read tool details and timelines from live runs or archived chat records."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from backend.sessions import transcripts
from backend.sessions.display_projection import paired_tool_calls
from backend.sessions.runs import AgentRuntimeRunLedger
from chat_display_projection import (
    EVENT_DETAIL_FIELDS, detail_step, display_events, pick, project_timeline, public_tool_input,
    response_events, run_owner, stored_steps,
)


class ChatTimelineNotFound(LookupError):
    pass


def _batch_events(parent, events, projected):
    """Select the public event pairs for this settlement, without loading child outputs."""
    batch = parent["payload"]
    call_id = batch.get("toolCallId")
    if not call_id or batch.get("dispatchStarted") is not False:
        return []
    ids = set()
    for event in events:
        if event["id"] == parent["id"]:
            break
        child = event.get("payload") or {}
        if (event.get("kind") != "tool_result" or not child.get("callEventId")
                or event.get("turnId") != parent.get("turnId")
                or child.get("modelReplyOrdinal") != batch.get("modelReplyOrdinal")):
            continue
        # CallBatch.child_id appends one read ordinal to an opaque provider ID.
        owner, _, ordinal = str(child.get("toolCallId") or "").rpartition("/read/")
        if owner == call_id and ordinal.isdecimal():
            ids.update((child["callEventId"], event["id"]))
    return [event for event in projected if event.get("id") in ids]


def read_tool_detail(
    request: dict[str, Any],
    *,
    runtime_ledger: Callable[[], AgentRuntimeRunLedger],
    live_tool_step: Callable[[], Callable[..., Any] | None],
) -> dict[str, Any]:
    explicit_event_bindings = False
    if request.get("chatId") and request.get("itemId"):
        item = transcripts._archived_display_item(request["chatId"], request["itemId"], request.get("projectPath", ""))
        if item.get("type") == "result":
            return {"ok": True, "step": {"kind": "shell", "result": item.get("result")}}
        if item["type"] != "agent":
            raise LookupError("The item does not contain a tool.")
        response = item["response"]
        owner = pick(request, "chatId itemId projectPath")
        explicit_event_bindings = response.get("timelineTruncated") is True
        events = response_events(response, item.get("timeline"))
    elif isinstance(request.get("approvalId"), str) and request["approvalId"]:
        return {"ok": True, "step": runtime_ledger().read_approval_step(request["approvalId"])}
    elif all(isinstance(request.get(key), str) and request[key] for key in ("sessionId", "turnId", "clientTurnId")):
        response = runtime_ledger().read_chat_turn(
            request["sessionId"], request["clientTurnId"], request["turnId"], live_event=request.get("eventId", ""), include_recovery=False,
            live_step=live_tool_step(),
        )
        if "liveStep" in response:
            return {"ok": True, "step": response["liveStep"]}
        owner = run_owner(request)
        events = response.get("timeline", [])
    else:
        raise LookupError("Tool invocation identity is missing.")
    index = request.get("stepIndex")
    if not (event_id := request.get("eventId")):
        return {"ok": True, "step": detail_step(response, index)}
    event = next((row for row in events if row.get("id") == event_id), None)
    if event is None:
        raise LookupError("Tool invocation was not found.")
    projected = display_events(events, stored_steps(response), owner,
                               explicit_event_bindings=explicit_event_bindings)
    display = next(row for row in projected if row.get("id") == event_id)
    bound = display["payload"].get("detailRef", {}).get("stepIndex")
    if index is not None and index != bound:
        raise LookupError("Tool step does not match the event.")
    payload = event.get("payload") or {}
    embedded = pick(payload, EVENT_DETAIL_FIELDS)
    if bound is None and not embedded and event.get("kind") == "tool_result" and payload.get("tool") == "call_batch":
        if children := _batch_events(event, events, projected):
            return {"ok": True, "step": {**pick(display["payload"], "actionId tool status summary"), "batchEvents": children}}
    # Some requests end before dispatch. Their public receipt is the only
    # evidence, and must never be promoted to a successful tool result.
    receipt = event.get("kind") == "tool_result" and payload.get("status") in (
        "failed", "not_executed", "denied", "rejected", "error",
    ) and payload.get("summary")
    if bound is None and not embedded and not receipt:
        raise LookupError("Tool invocation was not found.")
    step = detail_step(response, bound) if bound is not None else pick(display["payload"], "actionId tool status summary")
    fields = "arguments params paramsSummary input"
    if not pick(step, fields) and not pick(embedded, fields):
        call = paired_tool_calls(events, explicit_only=explicit_event_bindings).get(event_id, {})
        embedded.update(pick(call.get("payload"), fields))
    for key in pick(embedded, fields):
        embedded[key] = public_tool_input(embedded[key])
    return {"ok": True, "step": {**embedded, **step}}


def read_timeline(
    *,
    runtime_ledger: Callable[[], AgentRuntimeRunLedger],
    session_id: str,
    client_turn_id: str,
    after_sequence: int,
    limit: int,
    chat_id: str,
    item_id: str,
    project_path: str,
    turn_id: str,
) -> dict[str, Any]:
    if chat_id and item_id:
        item = transcripts._archived_display_item(chat_id, item_id, project_path)
        if item["type"] != "agent":
            raise ChatTimelineNotFound("Chat timeline was not found.")
        response = item["response"]
        source = {"chatId": chat_id, "itemId": item_id, "projectPath": project_path}
        events = project_timeline(response, response_events(response, item.get("timeline")), source)
        start = max(0, after_sequence)
        end = min(len(events), start + max(1, min(200, limit)))
        return {"ok": True, "events": events[start:end], "nextSequence": end, "hasMore": end < len(events),
                "run": {**run_owner(response), "status": "completed"}}
    page = runtime_ledger().read_timeline(
        session_id=session_id, client_turn_id=client_turn_id,
        after_sequence=after_sequence, limit=limit, **({"turn_id": turn_id} if turn_id else {}),
    )
    if page.get("run"):
        page["events"] = display_events(page["events"], [], run_owner(page["run"]))
    return page
