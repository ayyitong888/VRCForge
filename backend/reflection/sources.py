"""Dialogue evidence and its context-row dependencies for Memory Review."""
from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from chat_display_projection import merged_events, run_owner


def _chat_item_time(value: Any) -> float | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() if isinstance(value, str) else None
    except (ValueError, OSError, OverflowError):
        return None


def chat_item_id(row: Mapping[str, Any], key: str, alias: str = "") -> str:
    value = row.get(key) or row.get(alias)
    return value if isinstance(value, str) else ""


def _project_chat_reply(item: Mapping[str, Any]) -> tuple[Mapping[str, Any], Mapping[str, Any], str] | None:
    if item.get("type") != "agent" or item.get("status") in {"running", "streaming", "pending"}:
        return None
    response = item.get("response")
    response = response if isinstance(response, Mapping) else {}
    plan = response.get("plan")
    plan = plan if isinstance(plan, Mapping) else {}
    text = str(item.get("text") or plan.get("reply") or plan.get("summary") or "").strip()
    return (response, plan, text) if text or plan else None


def _memory_timeline(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [
        event for event in value
        if isinstance(event, dict) and isinstance((payload := event.get("payload")), dict)
        and (event.get("id") is None or isinstance(event["id"], str))
        and (payload.get("messageId") is None or isinstance(payload["messageId"], str))
    ]


def project_chat_entries(raw_items: Iterable[Any], chat_session: str) -> list[dict[str, Any]]:
    items = [item for item in raw_items if isinstance(item, Mapping)]
    replies = {index: reply for index, item in enumerate(items) if (reply := _project_chat_reply(item))}
    claims: dict[str, int | None] = {}
    for index, (response, _, _) in replies.items():
        session = run_owner(response).get("sessionId")
        if session and chat_session and session != chat_session and not items[index].get("forkInherited"):
            continue
        consumed = response.get("consumedSteerInputIds")
        if isinstance(consumed, list):
            for cid in {cid for cid in consumed if isinstance(cid, str) and cid}:
                claims[cid] = None if cid in claims else index
    accepted: dict[str, tuple[int, float, int] | None] = {}
    for index, item in enumerate(items):
        cid = chat_item_id(item, "clientTurnId")
        owner = claims.get(cid)
        sent_at = _chat_item_time(item.get("createdAt"))
        if (owner is None or sent_at is None or item.get("type") != "user"
                or item.get("composerQueued") is True or item.get("queueStatus")
                or not str(item.get("text") or "").strip()
                or bool(items[owner].get("forkInherited")) != bool(item.get("forkInherited"))):
            continue
        accepted[cid] = None if cid in accepted else (owner, sent_at, index)
    steering: dict[int, list[tuple[float, int]]] = {}
    attached: set[int] = set()
    for receipt in accepted.values():
        if receipt is not None:
            owner, sent_at, index = receipt
            steering.setdefault(owner, []).append((sent_at, index))
            attached.add(index)

    entries: list[dict[str, Any]] = []
    user_rows: dict[str, int] = {}
    run_rows: dict[tuple[str, str, str], tuple[tuple[int, ...], int]] = {}
    answer_rows: dict[tuple[str, str, str], int] = {}
    current_user: int | None = None
    current_user_client = ""
    current_input: int | None = None
    projected_input: int | None = None

    def append(row: dict[str, Any], context: tuple[int, ...] | None = None) -> int:
        if context is not None:
            row["contextRows"] = list(context)
        entries.append(row)
        return len(entries)

    def append_user(item: Mapping[str, Any], context: tuple[int, ...] | None = None) -> int:
        relay = item.get("forwardedByAgent") is True or isinstance(item.get("forwardedFrom"), Mapping)
        entry = {"role": "agent_relay" if relay else "user", "text": str(item["text"])}
        if relay and isinstance(item.get("forwardedFrom"), Mapping):
            entry["forwardedFrom"] = dict(item["forwardedFrom"])
        return append(entry, context)

    def run_rows_for(session: str, turn: str, client: str) -> tuple[tuple[int, ...], int | None]:
        if turn:
            return run_rows.get((session, "turn", turn), ((), None))
        return run_rows.get((session, "client", client), ((), None))

    def answer_for(session: str, turn: str, client: str) -> int | None:
        return answer_rows.get((session, "turn", turn)) if turn else answer_rows.get((session, "client", client))

    for index, item in enumerate(items):
        if index in attached:
            continue
        role = item.get("type")
        if role == "user" and str(item.get("text") or "").strip():
            current_user = current_input = projected_input = append_user(item)
            current_user_client = chat_item_id(item, "clientTurnId")
            if current_user_client:
                user_rows[current_user_client] = current_user
        elif role == "question_answer" and str(item.get("text") or "").strip():
            origin = chat_item_id(item, "originTurnId")
            origin_client = chat_item_id(item, "originClientTurnId")
            context, asking_reply = run_rows_for(chat_session, origin, origin_client)
            if not context and origin_client in user_rows:
                context = (user_rows[origin_client],)
            question = str(item.get("question") or "")
            if not question and asking_reply is not None:
                context += (asking_reply,)
            current_input = projected_input = append({"role": "user_answer", "question": question,
                                                      "text": str(item["text"])}, context if origin or origin_client else None)
            if origin or origin_client:
                answer_rows[chat_session, "turn" if origin else "client", origin or origin_client] = current_input
        elif index in replies:
            response, plan, text = replies[index]
            owner = run_owner(response)
            session = owner.get("sessionId") or chat_session
            client = owner.get("clientTurnId", "")
            turn = owner.get("turnId", "")
            parent = chat_item_id(response, "parentTurnId")
            parent_client = chat_item_id(response, "parentClientTurnId")
            if parent or parent_client:
                context, _ = run_rows_for(session, parent, parent_client)
                if not context and parent_client in user_rows:
                    context = (user_rows[parent_client],)
                answer = answer_for(session, parent, parent_client)
                if answer:
                    context = (answer,)
            elif client in user_rows:
                answer = answer_for(session, turn, client)
                context = (answer,) if answer else (user_rows[client],)
            elif client and current_user_client:
                # A response with its own identity must not inherit a different identifiable request.
                context = ()
            else:
                context = (current_input,) if current_input is not None else ()

            pending = sorted(steering.get(index, ()), reverse=True)
            task_context = context

            def append_steering(through: float) -> None:
                nonlocal context, projected_input
                while pending and pending[-1][0] <= through:
                    _, steer_index = pending.pop()
                    projected_input = append_user(items[steer_index], task_context)
                    context += (projected_input,)

            def append_run(row: dict[str, Any]) -> None:
                default = (projected_input,) if projected_input is not None else ()
                append(row, None if context == default else context)

            entry = {"role": "assistant", "text": text,
                     "status": str(plan.get("nextStep") or item.get("status") or "completed")}
            outcomes = []
            steps = response.get("steps")
            for step in steps if isinstance(steps, list) else ():
                if not isinstance(step, Mapping) or not isinstance(step.get("outcome"), Mapping):
                    continue
                outcome = step["outcome"]
                verification = outcome.get("verification")
                outcomes.append({"tool": str(step.get("tool") or ""),
                    "status": str(outcome.get("status") or step.get("status") or ""),
                    "summary": str(outcome.get("summary") or ""),
                    "verification": str(verification.get("state") or "") if isinstance(verification, Mapping) else ""})
            if outcomes:
                entry["observedResults"] = outcomes
            # Durable history can keep the timeline on either the item or its response.
            for event in merged_events(_memory_timeline(response.get("timeline")), _memory_timeline(item.get("timeline"))):
                payload = event["payload"]
                if (event.get("sessionId") and session and event["sessionId"] != session
                        or event.get("turnId") and turn and event["turnId"] != turn
                        or event.get("clientTurnId") and client and event["clientTurnId"] != client):
                    continue
                timestamp = _chat_item_time(event.get("timestamp"))
                if timestamp is not None:
                    append_steering(timestamp)
                if event.get("kind") == "tool_result":
                    append_run({"role": "tool", "tool": str(payload.get("tool") or ""),
                                "status": str(payload.get("status") or ""), "text": str(payload.get("summary") or "")})
                elif event.get("kind") == "assistant" and payload.get("phase") == "commentary":
                    append_run({"role": "assistant_progress", "text": str(payload.get("summary") or "")})
            append_steering(float("inf"))
            append_run(entry)
            if turn:
                run_rows[session, "turn", turn] = (context, len(entries))
            if client:
                run_rows[session, "client", client] = (context, len(entries))
    return entries


def select_project_chat_evidence(rows: list[Any], limit: int) -> str:
    """Select whole feedback/context groups without changing source identity."""
    ranked = {"user": 0, "user_answer": 0, "assistant": 1, "assistant_progress": 2}
    entries: dict[int, str] = {}
    priorities: dict[int, int] = {}
    required_context: dict[int, tuple[int, ...]] = {}
    last_task: int | None = None
    last_input: int | None = None
    last_reply: int | None = None
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            continue
        role = row.get("role")
        context = row.get("contextRows")
        if isinstance(context, list):
            dependencies = tuple(i for i in context if type(i) is int and i in entries)
            if len(dependencies) != len(context):
                continue
        else:
            dependencies = ()
        if role == "user_answer":
            if context is None:
                adjacent = (last_task, None if row.get("question") else last_reply)
                dependencies = tuple(i for i in adjacent if i is not None)
            last_input = index
        elif role in {"user", "agent_relay"}:
            if context is None:
                last_task, last_reply = index, None
            last_input = index
        else:
            if context is None and last_input is not None:
                dependencies = (last_input,)
            # An assistant report or tool result must travel with the request
            # it answers. A typed but unresolved owner is never guessed.
            if not dependencies:
                continue
            if role == "assistant":
                last_reply = index
        projected = {key: value for key, value in row.items() if key != "contextRows"}
        if dependencies or isinstance(context, list):
            projected["contextRows"] = dependencies
        entries[index] = json.dumps({**projected, "sourceRow": index}, ensure_ascii=False, separators=(",", ":"))
        priorities[index] = ranked.get(str(role), 3)
        required_context[index] = dependencies

    selected: set[int] = set()
    # Evidence is itself a JSON string inside the provider request. Count
    # escaped row lengths and intervening commas as they appear on the wire.
    row_cost = {i: len(json.dumps(text, ensure_ascii=False)) - 1 for i, text in entries.items()}
    remaining = limit - 3  # Two outer quotes, two brackets, first row has no comma.
    for index in sorted(entries, key=lambda i: (priorities[i], -i)):
        additional: set[int] = set()
        needed = [index]
        cost = 0
        while needed and cost <= remaining:
            current = needed.pop()
            if current in selected or current in additional:
                continue
            additional.add(current)
            cost += row_cost[current]
            needed.extend(required_context.get(current, ()))
        if cost <= remaining:
            selected.update(additional)
            remaining -= cost
    return "[" + ",".join(entries[i] for i in sorted(selected)) + "]"
