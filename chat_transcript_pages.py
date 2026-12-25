"""Sidebar metadata and bounded transcript reads from packed chat records."""

import json
from pathlib import Path
from typing import Any

from chat_transcript_archive import REF_FIELD, decode_chats
from session_store_integrity import is_valid_chat_record


PAGE_ITEMS = 12
PAGE_BYTES = 2 * 1024 * 1024
PROJECTED_ARCHIVED_ITEM_BYTES = 32 * 1024


def sidebar_entry(chat: dict[str, Any]) -> dict[str, Any]:
    project_path = chat.get("projectPath", "")
    project_type = chat.get("projectType")
    if project_type not in ("general", "unity"):
        project_type = "unity" if project_path.strip() else "general"
    return {
        "id": chat["id"],
        "sessionId": chat.get("sessionId", ""),
        "title": chat.get("title", ""),
        "projectPath": project_path,
        "projectType": project_type,
        **{key: chat[key] for key in ("pinned", "archived", "isTestChat") if key in chat},
        **{key: chat[key] for key in ("createdAt", "updatedAt", "lastViewedAt") if isinstance(chat.get(key), str)},
        **{key: chat[key] for key in ("forkedFromChatId", "forkPointMessageId", "forkPointSeq",
                                     "forkInheritedItemCount", "forkCheckpointId") if key in chat},
    }


def navigation_turns(items: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Index human turns without loading archived responses or retaining message bodies."""
    seen = set()
    markers = []
    for item in items:
        if item["type"] not in {"user", "question_answer"}:
            continue
        if item.get("composerQueued") or (item.get("queuedFrom") and item.get("queueStatus") in {
            "queued", "waiting_for_resources", "paused", "cancelled",
        }):
            continue
        text = str(item.get("text") or "").strip()
        turn = (item.get("clientTurnId") if item["type"] == "user" else None) or item["id"]
        if turn in seen or text == "<task-notification-trigger/>":
            continue
        seen.add(turn)
        excerpt = " ".join(text[:97].split())
        markers.append({"id": item["id"], "preview": (excerpt[:95] + "…") if len(text) > 96 else excerpt})
    return markers


def last_actionable_items(chat: dict[str, Any]) -> dict[str, str]:
    result = {}
    for item in reversed(chat["items"]):
        if item["type"] == "user" and item.get("queueStatus") == "cancelled" and (item.get("composerQueued") or item.get("queuedFrom")):
            continue
        if item["type"] == "user" and "editableUser" not in result:
            result["editableUser"] = item["id"]
        if item["type"] in {"user", "agent", "result", "error", "subagent"} and "retry" not in result:
            result["retry"] = item["id"]
        if len(result) == 2:
            break
    return result


def _item_bytes(item: dict[str, Any], *, projected: bool = False) -> int:
    if REF_FIELD in item:
        if projected and item[REF_FIELD].get("itemType") in ("agent", "compact"):
            return PROJECTED_ARCHIVED_ITEM_BYTES
        return item[REF_FIELD]["uncompressedBytes"]
    return len(json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def hydrate_chat(chat: dict[str, Any], path: Path) -> dict[str, Any]:
    [hydrated] = decode_chats([chat], path)
    if not is_valid_chat_record(hydrated):
        raise ValueError("Invalid archived chat")
    return hydrated


def read_chat_page(chat: dict[str, Any], path: Path, end: int) -> tuple[dict[str, Any], int]:
    page, start = packed_chat_page(chat, end)
    return hydrate_chat(page, path), start


def _is_hidden_history_item(item: dict[str, Any]) -> bool:
    item_type = item.get("type")
    if item_type == "subagent":
        return True
    if item_type == "timeline_event":
        event = item.get("event")
        return isinstance(event, dict) and event.get("kind") == "subagent"
    return item_type == "compact" and bool(item.get("timelineEventId"))


def packed_chat_page(
    chat: dict[str, Any], boundary: int, *, forward: bool = False, projected: bool = False,
) -> tuple[dict[str, Any], int]:
    items = chat["items"]
    cursor = boundary
    remaining_bytes = PAGE_BYTES
    tail = []
    visible_count = 0
    max_total_items = PAGE_ITEMS * 8
    step = 1 if forward else -1
    limit = len(items) if forward else 0
    while cursor != limit:
        item = items[cursor if forward else cursor - 1]
        # Keep a durable queue cancellation visible. Local superseded drafts
        # without a queue receipt still do not occupy a history slot.
        if (item["type"] == "user" and item.get("queueStatus") == "cancelled"
                and (item.get("composerQueued") or item.get("queuedFrom"))
                and not (item.get("queueEnvelope") or {}).get("queueId")):
            cursor += step
            continue
        hidden = _is_hidden_history_item(item)
        if len(tail) >= max_total_items or (not hidden and visible_count >= PAGE_ITEMS):
            break
        size = _item_bytes(item, projected=projected)
        # A single large item stays whole; the existing IPC transport pages it.
        if tail and size > remaining_bytes:
            break
        cursor += step
        remaining_bytes -= size
        tail.append(item)
        if not hidden:
            visible_count += 1

    if not forward:
        tail.reverse()
    page = {key: value for key, value in chat.items() if key not in {"items", "attachmentPayloads", "compactedAttachmentRefs", "sessionReadOnly"}}
    page["items"] = tail
    payload_hashes = {
        attachment.get("payloadHash")
        for item in tail if item["type"] == "user"
        for attachment in item.get("attachments", ())
        if attachment.get("payloadHash")
    }
    if payload_hashes:
        page["attachmentPayloads"] = {
            key: value for key, value in chat.get("attachmentPayloads", {}).items()
            if key in payload_hashes
        }
        page["compactedAttachmentRefs"] = [
            reference for reference in chat.get("compactedAttachmentRefs", ())
            if reference.get("payloadHash") in payload_hashes
        ]
    return page, cursor
