"""Recover durable turn and compaction data from stored chat references."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from agent_native_history_store import project_native_binding
from agent_runtime_event_projection import (
    RUNTIME_TURN_EVENT_SCHEMA, is_sub_agent_wait, runtime_user_action_summary,
)
from backend.common.values import ensure_dict
from backend.sessions import project_index
from backend.sessions.turn_history import cancelled, clean_chat
from backend.tools.contracts import AgentGatewayError
from chat_display_projection import display_chat_item, merged_events, restore_display_edit, run_owner
from chat_transcript_archive import REF_FIELD as CHAT_ARCHIVE_REF_FIELD, read_archived_item


@dataclass(frozen=True)
class RuntimeHistoryReads:
    cancelled_inputs: Callable[[str, str], dict[str, str]]
    read_chat_turn: Callable[..., dict[str, Any]]
    read_terminal_continuation: Callable[..., dict[str, Any] | None]
    read_approval_step: Callable[..., dict[str, Any]]
    get_runtime_session: Callable[..., dict[str, Any]]
    native_recovery_index: Callable[..., list[dict[str, Any]]]


_runtime_history: RuntimeHistoryReads | None = None


def bind_runtime_history(reads: RuntimeHistoryReads) -> None:
    global _runtime_history
    _runtime_history = reads


def visible_transcript(chat: dict[str, Any]) -> dict[str, Any]:
    stopped = _runtime_history.cancelled_inputs(chat.get("sessionId") or "", chat.get("id") or "") if _runtime_history else {}
    return clean_chat(chat, stopped)


def _chat_recovery_entries(item: Mapping[str, Any]):
    response = item.get("response")
    context = response.get("contextCompaction") if isinstance(response, Mapping) else None
    for value in (item.get("compactionRecovery"), context.get("recovery") if isinstance(context, Mapping) else None):
        for entry in value if isinstance(value, list) else [value]:
            if (isinstance(entry, dict) and isinstance(entry.get("sourceDigest"), str) and entry["sourceDigest"]
                    and isinstance(entry.get("sourceEntries"), list)
                    and all(isinstance(row, dict) and isinstance(row.get("role"), str)
                            and isinstance(row.get("text"), str) for row in entry["sourceEntries"])):
                yield entry


def _chat_recovery_key(entry: Mapping[str, Any]) -> tuple[str, str, str]:
    return tuple(str(entry.get(field) or "") for field in ("sourceDigest", "summaryDigest", "summarySource"))


def _indexed_recovery_ref(ref: Mapping[str, Any], item: Mapping[str, Any]) -> dict[str, Any]:
    # The archive locator addresses a whole message, which can own several recoveries.
    keys = list(dict.fromkeys(_chat_recovery_key(entry) for entry in _chat_recovery_entries(item)))
    return {**ref, "recoveryKeys": [list(key) for key in keys]} if keys else dict(ref)


def _archive_locator(ref: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in ref.items() if key != "recoveryKeys"}


def _has_compaction_recovery(item: Mapping[str, Any]) -> bool:
    if item.get("compactionRecovery"):
        return True
    response = item.get("response")
    return isinstance(response, Mapping) and bool((response.get("contextCompaction") or {}).get("recovery"))


def _chat_with_recovery_index(packed, hydrated, unavailable, previous):
    """Preserve unreadable items at their original locators when saving this chat in place."""
    previous = previous or {}
    known = {ref["itemId"]: ref for ref in previous.get("compactionRecoveryRefs", [])
             if isinstance(ref, dict) and ref.get("chatId") == packed["id"] and ref.get("itemId")}
    source = {item["id"]: item for item in hydrated["items"]}
    refs, items = [], []
    incomplete = False
    previous_complete = isinstance(previous.get("compactionRecoveryRefs"), list) and not previous.get("compactionRecoveryRefsIncomplete")
    for item in packed["items"]:
        item_id = item["id"]
        original = unavailable.get((packed["id"], item_id))
        if original is not None:
            if item_id in known:
                refs.append(known[item_id])
            incomplete |= not previous_complete
            items.append(original)
        else:
            items.append(item)
            # The decoded page omits cancelled messages, even when an old packed index still names them.
            if CHAT_ARCHIVE_REF_FIELD in item and item_id in source and _has_compaction_recovery(source[item_id]):
                refs.append(_indexed_recovery_ref(item[CHAT_ARCHIVE_REF_FIELD], source[item_id]))
    result = {**packed, "items": items}
    result.pop("compactionRecoveryRefsIncomplete", None)
    if incomplete and not refs:
        result.pop("compactionRecoveryRefs", None)
    else:
        result["compactionRecoveryRefs"] = refs
    if incomplete and refs:
        result["compactionRecoveryRefsIncomplete"] = True
    return result


def _recover_chat_compaction(
    chat_id: str, project_path: str, packed: Mapping[str, Any], store_path: Path, *,
    recovery_refs: list[dict[str, Any]] | None,
    carried: list[dict[str, Any]] | None,
    session_id: str | None,
    native_refs: list[dict[str, str]] | None,
) -> list[dict[str, Any]]:
    indexed = {ref["itemId"]: ref for ref in packed.get("compactionRecoveryRefs", [])
               if isinstance(ref, dict) and ref.get("itemId") and ref.get("chatId") == chat_id}
    recovered = {}
    for entry in carried or []:
        if isinstance(entry, dict) and isinstance(entry.get("sourceEntries"), list) and entry.get("sourceDigest"):
            recovered.setdefault(_chat_recovery_key(entry), entry)
    items = {}
    for item in packed.get("items", []):
        items[item["id"]] = item
        for entry in _chat_recovery_entries(item):
            recovered.setdefault(_chat_recovery_key(entry), entry)
    failed = []
    native_keys = None
    retained_keys = set()
    # A single chat item can be rewritten between a client read and its send.
    # Its immutable archive locator still identifies the exact requested version.
    refs = {(ref["itemId"], str(ref.get("digest") or "")): ref for ref in recovery_refs or []
            if isinstance(ref, dict) and isinstance(ref.get("itemId"), str) and ref.get("chatId") == chat_id}
    refs.update({(item_id, str(ref.get("digest") or "")): ref for item_id, ref in indexed.items()})
    for (item_id, digest), ref in refs.items():
        item = items.get(item_id, {})
        current = indexed.get(item_id, {})
        locator = _archive_locator(ref)
        # A stale client projection describes its own request only. The current
        # owner index remains a separate dependency after a same-item rewrite.
        projection = current if digest == current.get("digest") else ref
        raw_keys = projection.get("recoveryKeys")
        keys = {tuple(key) for key in raw_keys} if isinstance(raw_keys, list) and all(
            isinstance(key, list) and len(key) == 3 and all(isinstance(value, str) for value in key)
            for key in raw_keys) else set()
        needed = keys.difference(recovered, retained_keys)
        if needed and native_refs is not None and session_id and session_id == packed.get("sessionId"):
            if native_keys is None:
                try:
                    native_keys = {_chat_recovery_key(row) for row in _runtime_history.native_recovery_index(
                        session_id, binding=project_native_binding(project_path))}
                except (OSError, ValueError):
                    # The durable transcript remains an independent source.
                    native_keys = set()
            retained_keys.update(needed & native_keys)
        if keys and keys.issubset(recovered.keys() | retained_keys):
            continue
        try:
            body = read_archived_item(locator, store_path)
        except (OSError, ValueError) as exc:
            failed.append((locator, keys, exc))
            alternate = item.get(CHAT_ARCHIVE_REF_FIELD)
            if not keys or not alternate or alternate.get("digest") == digest:
                continue
            try:
                body = read_archived_item(alternate, store_path)
            except (OSError, ValueError):
                continue
        if body.get("type") == "agent" and not visible_transcript({
            "id": chat_id, "sessionId": packed.get("sessionId") or session_id, "items": [body],
        })["items"]:
            continue
        found = False
        for entry in _chat_recovery_entries(body):
            key = _chat_recovery_key(entry)
            if not keys or key in keys:
                recovered.setdefault(key, entry)
                found = True
        if not found or keys.difference(recovered, retained_keys):
            failed.append((locator, keys, ValueError("Referenced recovery is missing from the archived item.")))
    for ref, keys, error in failed:
        if not keys or not keys.issubset(recovered.keys() | retained_keys):
            raise HTTPException(status_code=409, detail={"code": "chat_store_recovery_required",
                                "reason": "chat_archive_unavailable", "chatId": chat_id,
                                "itemId": ref["itemId"], "ref": ref.get("digest")}) from error
    # A following turn can be sent while the prior response waits for its chat
    # ACK. Resolve that exact already-completed ledger record on demand only.
    for ref in recovery_refs or []:
        if not isinstance(ref, dict) or not session_id or ref.get("sessionId") != session_id or not (
            isinstance(ref.get("clientTurnId"), str) and isinstance(ref.get("turnId"), str)
        ):
            continue
        keys = {tuple(key) for key in ref.get("recoveryKeys", []) if isinstance(key, list)
                and len(key) == 3 and all(isinstance(value, str) for value in key)}
        if not (keys - recovered.keys() - retained_keys):
            continue
        try:
            raw = _runtime_history.read_chat_turn(session_id, ref["clientTurnId"], ref["turnId"])
        except LookupError:
            raw = _runtime_history.get_runtime_session(session_id, client_turn_id=ref["clientTurnId"]).get("response") or {}
        if run_owner(raw) == {key: ref[key] for key in ("sessionId", "turnId", "clientTurnId")} and (
            project_index._chat_path_key(str(raw.get("projectRoot") or "")) == project_index._chat_path_key(project_path)
        ):
            for row in _chat_recovery_entries({"response": raw}):
                if (key := _chat_recovery_key(row)) in keys:
                    recovered.setdefault(key, row)
    if native_refs is not None:
        native_refs.extend({"sourceDigest": source, "summaryDigest": summary, "summarySource": origin}
                           for source, summary, origin in sorted(retained_keys.difference(recovered)))
    return list(recovered.values())


def _restore_public_chat_item(item: Mapping[str, Any], session_id: str | None) -> Mapping[str, Any]:
    if item.get("type") != "agent" or item.get("forkInherited"):
        return item
    response = ensure_dict(item.get("response"))
    marked = response.get("displayTurn") is True
    if marked and response.get("schema") != RUNTIME_TURN_EVENT_SCHEMA:
        return item  # The regular HTTP response uses the full tool receipt below.
    # Older desktop continuations had lineage and a clipped timeline but no marker.
    needs_public_receipt = bool(response.get("continuationSource") and (marked or response.get("timelineTruncated")))
    waiting = ensure_dict(response.get("plan")).get("nextStep") in {
        "waiting_for_tool", "pending_approval", "needs_user_action",
    }
    if not (needs_public_receipt or waiting):
        return item
    owner = run_owner(response)
    boundary = None
    if len(owner) == 3 and owner["sessionId"] == session_id:
        try:
            boundary = _runtime_history.read_terminal_continuation(
                session_id=session_id, client_turn_id=owner["clientTurnId"], turn_id=owner["turnId"],
                include_parked=True, chat_boundary=response,
            )
        except AgentGatewayError as exc:
            if needs_public_receipt:
                raise HTTPException(status_code=exc.status_code, detail={"code": "chat_turn_source_unavailable", "itemId": item["id"]}) from exc
    if cancelled(boundary):
        return {"id": item["id"], "type": "agent", "response": boundary}
    if not needs_public_receipt:
        return item
    if boundary is None:
        raise HTTPException(status_code=409, detail={"code": "chat_turn_source_unavailable", "itemId": item["id"]})

    # Keep the original displayed boundary and its metadata. Only restore the
    # public dialogue and timeline omitted from that receipt's desktop preview.
    restored = {key: val for key, val in response.items() if key not in ("timeline", "displayTurn", "timelineSource", "timelineTruncated")}
    if boundary.get("timelineTruncated"):
        restored["timelineTruncated"] = True
    dialogue = {key: boundary["plan"][key] for key in ("publicMessages", "visualReview")
                if boundary["plan"].get(key) is not None}
    if dialogue:
        restored["plan"] = {**ensure_dict(restored.get("plan")), **dialogue}
    captured = boundary.get("timeline") or []
    preview = item.get("timeline") or response.get("timeline") or []
    if is_sub_agent_wait(boundary["plan"]) or runtime_user_action_summary(boundary["plan"]):
        captured_ids = {entry["id"] for entry in captured}
        preview = [entry for entry in preview if ensure_dict(entry).get("id") in captured_ids]
    timeline = merged_events(captured, preview)
    for entry in timeline:
        entry["payload"].pop("detailRef", None)
    return {**item, "response": restored, "timeline": timeline}


def _restore_public_chat_history(chat: dict[str, Any]) -> dict[str, Any]:
    return {**chat, "items": [_restore_public_chat_item(item, chat.get("sessionId")) for item in chat["items"]]}


def _restore_new_display_turns(
    chat: dict[str, Any],
    read_archived_display_item: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    restored = []
    source_cache = {}
    for item in chat["items"]:
        if ensure_dict(item.get("response")).get("displayTurn") is True:
            item = _restore_public_chat_item(item, chat.get("sessionId"))
        source = item.get("displaySource") or (item.get("detailRef") if item.get("type") == "result" else None)
        if isinstance(source, dict) and source.get("chatId") and source.get("itemId"):
            path = source.get("projectPath", "")
            archived = read_archived_display_item(source["chatId"], source["itemId"], path, source_cache=source_cache)
            source_chat = {"id": source["chatId"], "projectPath": path}
            before = display_chat_item(archived, source_chat, context=source.get("context") is True)
            restored.append(restore_display_edit(archived, before, item))
            continue
        if item.get("type") == "result" and (ref := item.get("detailRef")) and ref.get("approvalId") and ref["approvalId"] == item.get("approvalId"):
            try:
                step = _runtime_history.read_approval_step(ref["approvalId"])
            except LookupError as exc:
                raise HTTPException(status_code=409, detail={"code": "chat_tool_source_unavailable", "itemId": item["id"]}) from exc
            restored.append({**{key: val for key, val in item.items() if key != "detailRef"}, "result": step["result"]})
            continue
        response = item.get("response") or {}
        if item.get("type") != "agent" or not response.get("displayTurn"):
            restored.append(item)
            continue
        owner = run_owner(response)
        if len(owner) != 3 or chat.get("sessionId") and chat["sessionId"] != owner["sessionId"]:
            raise HTTPException(status_code=409, detail={"code": "chat_turn_source_changed", "itemId": item["id"]})
        try:
            raw = _runtime_history.read_chat_turn(owner["sessionId"], owner["clientTurnId"], owner["turnId"])
        except LookupError:
            # The failed-turn path can be recovered from the existing in-process
            # receipt when its best-effort terminal ledger append failed.
            raw = _runtime_history.get_runtime_session(owner["sessionId"], client_turn_id=owner["clientTurnId"]).get("response")
            if not isinstance(raw, dict) or run_owner(raw) != owner or raw.get("displayTurn"):
                raise HTTPException(status_code=409, detail={"code": "chat_turn_source_unavailable", "itemId": item["id"]})
        # Some receipts contain only terminal metadata. The displayed plan and
        # identity still belong to the actual response presented to the user.
        raw_timeline = raw.get("timeline", [])
        merged = {**response, **{key: val for key, val in raw.items() if key != "timeline"}}
        if isinstance(response.get("contextCompaction"), dict):
            compact = {**response["contextCompaction"], **(raw.get("contextCompaction") or {})}
            compact.pop("recoveryTurn", None)
            merged["contextCompaction"] = compact
        for key in ("displayTurn", "timelineSource"):
            merged.pop(key, None)
        if raw_timeline and len(raw_timeline) >= len(item.get("timeline") or []):
            merged.pop("timelineTruncated", None)
        timeline = merged_events(raw_timeline, item.get("timeline"))
        for event in timeline:
            event["payload"].pop("detailRef", None)
        result = {**item, "response": merged, "timeline": timeline}
        recovery = (merged.get("contextCompaction") or {}).get("recovery")
        if recovery and not result.get("compactionRecovery"):
            result["compactionRecovery"] = recovery if isinstance(recovery, list) else [recovery]
        restored.append(result)
    return {**chat, "items": restored}


def _restore_cold_recovery_items(chat: Mapping[str, Any], store_path: Path) -> dict[str, Any]:
    """Reattach archived recovery fields to a projected full-save item.

    The client deliberately sends only lightweight refs after a cold load.  A
    same-item rewrite must therefore merge the old recovery back before the
    normal archive encoder hashes the new item, otherwise the blob would be
    silently replaced by a recovery-less copy.
    """
    refs = {
        str(ref.get("itemId")): ref
        for ref in chat.get("compactionRecoveryRefs", [])
        if isinstance(ref, Mapping) and ref.get("chatId") == chat.get("id")
    }
    if not refs or not isinstance(chat.get("items"), list):
        return dict(chat)
    restored: list[Any] = []
    for item in chat["items"]:
        if not isinstance(item, Mapping) or _has_compaction_recovery(item):
            restored.append(item)
            continue
        ref = refs.get(str(item.get("id")))
        if ref is None or item.get("type") not in {"agent", "compact"}:
            restored.append(item)
            continue
        archived = read_archived_item(_archive_locator(ref), store_path)
        merged = dict(item)
        if archived.get("compactionRecovery"):
            merged["compactionRecovery"] = archived["compactionRecovery"]
        old_response = archived.get("response")
        new_response = item.get("response")
        if isinstance(old_response, Mapping) and isinstance(new_response, Mapping):
            old_context = old_response.get("contextCompaction")
            if isinstance(old_context, Mapping) and old_context.get("recovery"):
                context = new_response.get("contextCompaction") or {}
                merged["response"] = {**new_response, "contextCompaction": {
                    **context, "recovery": old_context["recovery"],
                }}
        restored.append(merged)
    return {**dict(chat), "items": restored}
