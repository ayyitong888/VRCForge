"""Turn history shared by chat storage, session recovery and model requests."""
from __future__ import annotations

import json
from typing import Any

from agent_runtime_input import canonical_history_role
from agent_user_path_context import human_indices, human_user_projection
from backend.common.values import ensure_dict
from context_compaction import handoff_text_payload


def _cited_events(runs, session_id, project_root, action_ids, fields):
    if not session_id or not action_ids:
        return []

    project = runs._normalized_project_path(project_root) if project_root else ""

    def same_scope(event):
        root = event.get("projectRoot")
        return (isinstance(root, str) and any(event.get(key) for key in fields)
                and (runs._normalized_project_path(root) if root else "") == project)

    return runs.read_events(session_id=session_id, limit=0, predicate=same_scope,
                            contains=tuple(json.dumps(key, ensure_ascii=False) for key in action_ids))


def cited_actions(runs, session_id, project_root, action_ids):
    """Resolve only named receipts. Never import another turn's objectives or pending work."""
    found = {}
    for event in _cited_events(runs, session_id, project_root, action_ids, ("chatTurnFields",)):
        fields = ensure_dict(event["chatTurnFields"])
        task = ensure_dict(ensure_dict(fields.get("plan")).get("task") or fields.get("task"))
        for row in task.get("actions") or ():
            if isinstance(row, dict) and row.get("actionId") in action_ids:
                found[row["actionId"]] = row
    return found


def cited_observations(runs, sessions, session_id, project_root, action_ids, approval_session):
    """Join host execution facts to their own live or persisted step, never to a later task snapshot."""
    if session_id != (sessions.stream_context().get("sessionId") or approval_session):
        return {}
    events = _cited_events(runs, session_id, project_root, action_ids, ("chatToolStep", "steps"))
    steps, links = {}, {}
    for event in events:
        turn = (event.get("clientTurnId"), event.get("turnId"))
        if event.get("event") == "runtime_turn_completed":
            steps[turn] = event.get("steps") or []
        timeline = ensure_dict(event.get("timelineEvent"))
        facts = ensure_dict(timeline.get("payload"))
        if timeline.get("kind") == "tool_result" and facts.get("actionId") in action_ids:
            links[facts["actionId"]] = (turn, ensure_dict(event.get("chatToolStep")).get("index"), facts,
                                        event.get("createdAt"))
    found = {}
    for key, (turn, index, facts, timestamp) in links.items():
        if (facts.get("effect") != "read" or facts.get("status") not in {"ok", "done"}
                or type(index) is not int or index < 0):
            continue
        if turn in steps:
            step = steps[turn][index] if index < len(steps[turn]) else None
        else:
            step = sessions.live_tool_step(session_id, *turn, index)
        if step and step.get("actionId") == key and step.get("tool") == facts.get("tool"):
            found[key] = (facts.get("startedAt") or facts.get("endedAt") or timestamp, step.get("result"))
    return found


def cancelled(record: dict[str, Any] | None) -> bool:
    if not record:
        return False
    return (record.get("status") == "cancelled" or ensure_dict(record.get("plan")).get("nextStep") == "cancelled"
            or (record.get("status") == "interrupted" and record.get("dispatchStopped") is True))


def without_dialogue(events):
    return [event for event in events if event.get("kind") not in {"assistant", "reasoning"}]


def unbound_live_receipt(event_id, inputs, timeline):
    """An in-flight request owns its input. A settled batch owns only timeline events."""
    if event_id and event_id in inputs:
        return {"liveStep": {"arguments": inputs[event_id], "status": "started"}}
    if event_id and any(event.get("id") == event_id and event.get("kind") == "tool_result"
                        and ensure_dict(event.get("payload")).get("tool") == "call_batch" for event in timeline):
        return {"timeline": timeline}
    raise LookupError("Runtime tool invocation was not found.")


def clean_chat(chat: dict[str, Any], stopped: dict[str, str]) -> dict[str, Any]:
    """Remove dialogue by owner identity, never by message content or position."""
    items = chat["items"]
    session = chat.get("sessionId")
    for row in items:
        if not isinstance(row, dict):
            return chat
        reply = ensure_dict(row.get("response"))
        if (not row.get("forkInherited") and cancelled(reply) and reply.get("clientTurnId")
                and (not reply.get("sessionId") or not session or reply["sessionId"] == session)):
            stopped[reply["clientTurnId"]] = reply.get("turnId") or reply.get("turn_id") or ""

    def keep(row):
        kind = row.get("type")
        if kind == "streaming":
            return False
        if kind not in ("user", "agent") or row.get("forkInherited"):
            return True
        if kind == "user" and row.get("queueStatus") == "cancelled":
            return False
        owner = row if kind == "user" else ensure_dict(row.get("response"))
        if owner.get("sessionId") and session and owner["sessionId"] != session:
            return True
        if cancelled(owner):
            return False
        key = owner.get("clientTurnId")
        turn = owner.get("turnId") or owner.get("turn_id")
        return key not in stopped or bool(turn and stopped[key] and stopped[key] != turn)

    kept = [row for row in items if keep(row)]
    if len(kept) == len(items):
        return chat
    result = {**chat, "items": kept}
    if chat.get("compactionRecoveryRefs") or chat.get("attachmentPayloads"):
        dropped = {row.get("id") for row in items}.difference(row.get("id") for row in kept)
    if chat.get("compactionRecoveryRefs"):
        result["compactionRecoveryRefs"] = [ref for ref in chat["compactionRecoveryRefs"] if ref.get("itemId") not in dropped]
    if chat.get("attachmentPayloads"):
        removed = {ref["payloadHash"] for row in items if row.get("id") in dropped
                   for ref in row.get("attachments", []) if "payloadHash" in ref}
        removed.difference_update(ref.get("payloadHash") for row in kept for ref in row.get("attachments", []))
        result["attachmentPayloads"] = {key: value for key, value in chat["attachmentPayloads"].items() if key not in removed}
    if not kept and chat.get("titleSource") == "auto":
        result["title"] = ""
    return result


def _context_payload(row, prefix):
    text = row.get("content")
    if not (row.get("runtimeObservation") and isinstance(text, str) and text.startswith(prefix)):
        return {}
    try:
        return ensure_dict(json.loads(text[len(prefix):]))
    except ValueError:
        return {}


def _without_feedback(row, removed, prefix):
    """A compaction can move the active request's feedback into the frozen prefix."""
    payload = _context_payload(row, prefix)
    investigation = ensure_dict(payload.get("investigationContext"))
    feedback = ensure_dict(investigation.get("latestFeedback"))
    source = feedback.get("clientTurnId") or feedback.get("inputId")
    exchange = ensure_dict(payload.get("recentUserExchange"))
    attempt = ensure_dict(payload.get("historicalReplyAttempt"))
    # Current checks are regenerated by their owner on the next request.
    if (source not in removed and exchange.get("messageId") not in removed
            and attempt.get("messageId") not in removed and "currentTaskChecks" not in payload):
        return row
    payload.pop("currentTaskChecks", None)
    if attempt.get("messageId") in removed:
        payload.pop("historicalReplyAttempt")
    if source in removed:
        investigation.pop("latestFeedback")
    if exchange.get("messageId") in removed:
        payload.pop("recentUserExchange")
    return {**row, "content": prefix + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))}


def closed_native_turn(snapshot: dict[str, Any], context_prefix: str) -> dict[str, Any]:
    """Drop the stopped request and replies. Keep matched tool receipts as facts."""
    start = snapshot["activeTurnStart"]
    tail = snapshot["messages"][start:]
    messages = snapshot["messages"][:start]
    discarded = {row["messageId"] for row in tail if row.get("messageId")}
    if discarded and snapshot.get("compactionEpoch"):
        messages = [_without_feedback(row, discarded, context_prefix) for row in messages]
        # A narrative handoff may keep the preceding reply only in the exchange.
        # A later steer's preceding reply still belongs to the stopped turn.
        first_id = tail[0].get("messageId")
        if first_id and not snapshot.get("handoffPriorReply"):
            for row in reversed(tail):
                exchange = ensure_dict(_context_payload(row, context_prefix).get("recentUserExchange"))
                reply = exchange.get("assistant")
                if exchange.get("messageId") == first_id and isinstance(reply, str) and reply.strip():
                    messages.append({"role": "assistant", "content": reply})
                    break
    results = {row["tool_call_id"]: row for row in tail if row["role"] == "tool"}
    prior_reply_index = None
    for index, row in enumerate(tail, start):
        if row["role"] != "assistant":
            payload = _context_payload(row, context_prefix)
            attempt = ensure_dict(payload.get("historicalReplyAttempt"))
            retained = {k: payload[k] for k in ("historicalRemovedChecks",) if payload.get(k)}
            if attempt and attempt.get("messageId") not in discarded:
                retained["historicalReplyAttempt"] = attempt
            if retained:
                messages.append({**row, "content": context_prefix + json.dumps(retained, ensure_ascii=False)})
            continue
        if snapshot.get("handoffPriorReply") and index == snapshot.get("handoffLastReplyIndex"):
            prior_reply_index = len(messages)
            messages.append(row)
            continue
        if snapshot.get("compactionEpoch") and handoff_text_payload(row.get("content") or ""):
            messages.append(row)
            if discarded:
                # Factual receipts and the withdrawn plan can share a narrative paragraph.
                messages.append({"role": "system", "runtimeObservation": True,
                                 "content": context_prefix + json.dumps({"handoffScope":
                                     "An input in this handoff was withdrawn. Preserve recorded effects. "
                                     "Use surviving user messages for requests, never the withdrawn plan."})})
            continue
        calls = []
        for call in row.get("tool_calls", []):
            if call["function"]["name"] == "vrcforge_runtime_action":
                try:
                    if ensure_dict(json.loads(call["function"]["arguments"])).get("action") == "reply":
                        continue
                except ValueError:
                    pass
            result = results.get(call["id"])
            if result is None:
                continue
            try:
                receipt = json.loads(result["content"])
            except ValueError:
                receipt = None
            if ensure_dict(receipt).get("status") in ("cancelled", "not_executed"):
                call = {**call, "function": {**call["function"], "arguments": "{}"}}
            calls.append(call)
        if calls:
            messages.append({"role": "assistant", "content": None, "tool_calls": calls})
            messages.extend(results[call["id"]] for call in calls)

    closed = {**snapshot, "messages": messages, "turnClosed": True, "activeTurnStart": len(messages),
              "humanUserMessageIndices": [i for i in human_indices(snapshot) if i < start]}
    for field in ("inputMeasurement", "activeDispatchCallId", "activeParallelReadIds"):
        closed.pop(field, None)
    closed.pop("handoffPriorReply", None)
    if prior_reply_index is not None:
        closed["handoffLastReplyIndex"] = prior_reply_index
    elif closed.get("handoffLastReplyIndex", -1) >= start:
        discarded.add(closed.pop("handoffLastReplyId"))
        closed.pop("handoffLastReplyIndex")
    archive = snapshot.get("handoffArchive", {})
    discarded.update(attachment["messageId"] for key in tuple(discarded)
                     for attachment in archive.get(key, {}).get("attachments", []) if attachment.get("messageId"))
    for field in ("handoffArchive", "handoffMessageSources"):
        if field in closed:
            closed[field] = {key: row for key, row in closed[field].items() if key not in discarded}
    return closed


def remap_steer_attachments(before, after, attachments, retained_indices):
    """Keep each attachment with its retained human input after history compaction."""
    retained = set(retained_indices) if retained_indices is not None else None
    sources = (
        index for index in human_indices(before)
        if (index in retained if retained is not None else human_user_projection(before["messages"][index]) is not None)
    )
    return {target: attachments[source]
            for source, target in zip(sources, after["humanUserMessageIndices"]) if source in attachments}


def replace_native_input(snapshot, client_turn_id, context_prefix):
    """Edit the last human exchange, keeping the tool pairs that changed the project."""
    if not client_turn_id:
        return snapshot
    human = human_indices(snapshot)
    positions = [i for i in human if snapshot["messages"][i].get("messageId") == client_turn_id]
    if not positions:
        # Stop may already have detached this input. Never guess another owner.
        return snapshot
    if len(positions) != 1 or positions[0] != max(human):
        raise ValueError("The edited input is no longer the latest user message in this session.")
    return closed_native_turn({**snapshot, "activeTurnStart": positions[0]}, context_prefix)


class SessionTurnHistory:
    """Use the session owner's lock and history store to close just one invocation."""

    __slots__ = ()

    def discard_native_assistant_tail(self, session_id: str, *, binding: str) -> bool:
        """Discard the held no-tool assistant receipt at the end of the current turn."""
        with self._session_lock(session_id):
            snapshot = self._native_conversations.get(session_id)
            if not snapshot or snapshot["binding"] != binding:
                return False
            messages = snapshot["messages"]
            if not messages or messages[-1]["role"] != "assistant" or messages[-1].get("tool_calls"):
                return False
            candidate = {**snapshot, "messages": messages[:-1]}
            candidate.pop("inputMeasurement", None)
            self._save_native(session_id, candidate)
            return True

    def stage_native_steers(self, session_id: str) -> None:
        """Keep the last settled history on disk while the next request is unconfirmed."""
        with self._session_lock(session_id):
            if session_id not in self._native_steer_base:
                session = self._sessions.get(session_id, {})
                selections = {key: session[key] for key in ("internalToolBlocks", "internalToolSelections") if key in session}
                self._native_steer_base[session_id] = self._native_conversations[session_id], selections, None

    def settle_native_steers(self, session_id: str, *, confirmed: bool) -> None:
        """Commit exactly the sampled batch, or release it back to its durable owner."""
        with self._session_lock(session_id):
            staged = self._native_steer_base.pop(session_id, None)
            if staged is None:
                return
            if confirmed:
                self._save_native(session_id, self._native_conversations[session_id])
                return
            self._native_conversations[session_id], selections, projection = staged
            if projection is not None:
                media = self._native_media[session_id]
                media.rows, media.seen, media.delivered_sheets = projection
            session = self._sessions.get(session_id, {})
            session.pop("internalToolBlocks", None)
            session.pop("internalToolSelections", None)
            session.update(selections)

    def append_turn(self, session_id: str, *, now: str, updated_at: str, turn: dict[str, Any]) -> None:
        with self._session_lock(session_id):
            session = self._sessions.setdefault(
                session_id,
                {
                    "id": session_id,
                    "createdAt": now,
                    "updatedAt": now,
                    "turns": [],
                },
            )
            session["updatedAt"] = updated_at
            if cancelled(turn):
                self.discard_cancelled_turn(session_id, turn["id"])
            else:
                current = self._native_conversations.get(session_id)
                if not (current and current.get("turnClosed") and current["turnId"] == turn.get("id")):
                    session["turns"].append(turn)

    def restore_session(self, session_id: str, history: list[dict[str, Any]], now: str) -> int:
        """Restore a missing in-memory session from the client transcript once."""

        if not session_id:
            return 0
        with self._session_lock(session_id):
            self._load_native(session_id)
            session = self._sessions.get(session_id)
            if session and session.get("turns"):
                return 0
            turns: list[dict[str, Any]] = []
            for index, entry in enumerate(history):
                text = str(entry.get("text") or entry.get("message") or "")
                if not text.strip():
                    continue
                role = canonical_history_role(entry) or "runtime"
                turns.append(
                    {
                        "id": f"restored_{index:04d}",
                        "createdAt": str(entry.get("createdAt") or now),
                        "restored": True,
                        "role": role,
                        "message": text,
                    }
                )
            if not turns:
                return 0
            self._sessions[session_id] = {
                **(session or {}),
                "id": session_id,
                "createdAt": now,
                "updatedAt": now,
                "restoredFromTranscript": True,
                "turns": turns,
            }
            return len(turns)


def todo_knowledge_source(sources, live_ids, todo, delivered):
    for key in sources.keys() - live_ids:
        del sources[key]
    if not todo:
        return {}
    key = todo["progressId"]
    # Explicitly removing then re-creating an ID gives it a new journal birth
    # time. An in-flight delivery for the retired work keeps its original key.
    created = todo.get("createdAt", "")
    if delivered:
        source = {k: delivered[k] for k in ("name", "file", "version", "target", "sources") if k in delivered}
        if "start" in delivered:
            source["offset"] = delivered["start"]
        sources.setdefault(key, {})[created] = source
        return source
    source = sources.get(key, {}).get(created, {})
    if key in sources:
        sources[key] = {created: source} if source else {}
    return dict(source)
