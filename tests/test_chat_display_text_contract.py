"""Local authenticated chat history is content, not diagnostic output."""
import json
import os
from pathlib import Path

from chat_snapshot_transport import snapshot_page


def test_local_chat_display_roundtrip_keeps_original_text_in_typed_slots():
    texts = [
        '事件桥通过 WebSocket + Bearer 会话令牌连接。',
        '```json\n{"authorization": "Bearer <session token>"}\n```',
        '用户粘贴的本地原文: api_key=local-synthetic-value; Bearer local-synthetic-token',
    ]
    fixture = os.environ.get('VRCFORGE_CHAT_DISPLAY_REPLAY')
    if fixture:
        texts.extend(row['text'] for row in json.loads(Path(fixture).read_text(encoding='utf-8-sig')))
    for text in texts:
        snapshot = {'chats': [{'title': text, 'items': [
            {'type': 'user', 'text': text},
            {'type': 'agent', 'response': {'plan': {'reply': text, 'publicMessages': [{'text': text}]}}},
        ]}], '_validatedChatTextPaths': ['/private/config/api_key'], 'private': {'config': {'api_key': 'not-a-chat-slot'}}}
        projected = json.loads(snapshot_page(snapshot)['text'])
        assert projected['chats'] == snapshot['chats']
        assert projected['_validatedChatTextPaths'] == [
            '/chats/0/title', '/chats/0/items/0/text',
            '/chats/0/items/1/response/plan/reply',
            '/chats/0/items/1/response/plan/publicMessages/0/text',
        ]


def test_fork_metadata_survives_pages_without_putting_drafts_in_catalog(tmp_path, monkeypatch):
    import chat_snapshot_transport as transport
    from chat_transcript_pages import read_chat_page, sidebar_entry
    from session_store_integrity import is_valid_chat_record

    draft = "  原话 🐈\r\n" + "config api_key=fixture-only " * 400 + "\t"
    branch = {
        "id": "child",
        "sessionId": "child-session",
        "title": "Branch",
        "forkedFromChatId": "task-parent",
        "forkPointMessageId": "user-cut",
        "forkPointSeq": 31,
        "forkInheritedItemCount": 30,
        "forkCheckpointId": "checkpoint-at-fork",
        "forkSourceTitle": "Original authorization discussion",
        "forkDraft": draft,
        "items": [
            {"id": f"user-{index}", "type": "user", "text": "Historical text", "forkInherited": True}
            for index in range(30)
        ],
    }
    index = sidebar_entry(branch)
    for key in ("forkedFromChatId", "forkPointMessageId", "forkPointSeq", "forkInheritedItemCount", "forkCheckpointId"):
        assert index[key] == branch[key]
    assert "forkDraft" not in index
    catalog_paths = transport._validated_chat_text_paths({"entries": [{**index, "forkDraft": "not catalog data"}]})
    assert catalog_paths == [
        "/entries/0/forkedFromChatId", "/entries/0/forkPointMessageId", "/entries/0/forkCheckpointId",
    ]
    assert is_valid_chat_record(branch)
    assert not is_valid_chat_record({**branch, "forkPointSeq": 0})
    assert not is_valid_chat_record({**branch, "forkDraft": ["untyped"]})
    assert not is_valid_chat_record({
        **branch, "items": [{**branch["items"][0], "forkInherited": "true"}],
    })

    page, start = read_chat_page(branch, tmp_path / "branch.json", len(branch["items"]))
    assert start > 0
    assert page["forkInheritedItemCount"] == 30
    assert all(item["forkInherited"] is True for item in page["items"])
    assert page["forkDraft"] == draft

    monkeypatch.setattr(transport, "PAGE_CHARACTERS", 512)
    envelope = transport.snapshot_page({"chats": [page], "private": {"forkDraft": "hidden"}})
    assert envelope["hasMore"]
    pieces = [envelope["text"]]
    while envelope["hasMore"]:
        envelope = transport.snapshot_page(
            {"chats": [page], "private": {"forkDraft": "hidden"}},
            text_offset=envelope["nextOffset"], snapshot_digest=envelope["snapshotDigest"],
        )
        pieces.append(envelope["text"])
    hydrated = json.loads("".join(pieces))
    assert hydrated["chats"] == [page]
    assert "/chats/0/forkDraft" in hydrated["_validatedChatTextPaths"]
    assert "/chats/0/forkSourceTitle" in hydrated["_validatedChatTextPaths"]
    assert "/private/forkDraft" not in hydrated["_validatedChatTextPaths"]


def test_initial_handoff_card_provenance_is_typed_and_separate_from_chat_input():
    from session_store_integrity import is_valid_chat_record

    handoff_card = {
        "id": "handoff-note", "type": "handoff_card", "cardId": "handoff-note",
        "handoffId": "handoff-1", "kind": "handoff", "payloadDigest": "handoff-digest",
        "status": "materialized", "initialHandoff": True, "handoffSource": "agent",
        "summary": {"goal": "Resume the agent's report."},
    }
    branch = {"id": "child", "sessionId": "session", "items": [handoff_card]}
    assert is_valid_chat_record(branch)
    assert is_valid_chat_record({**branch, "items": [{**handoff_card, "handoffSource": "user"}]})
    assert not is_valid_chat_record({**branch, "items": [{**handoff_card, "handoffSource": "tool"}]})
    assert not is_valid_chat_record({**branch, "items": [{**handoff_card, "initialHandoff": "true"}]})


def test_packed_chat_page_counts_only_visible_items_against_page_limit():
    from chat_transcript_pages import PAGE_ITEMS, packed_chat_page

    items = []
    for i in range(15):
        items.append({"id": f"msg-{i}", "type": "user", "text": f"Visible {i}"})
        for j in range(3):
            items.append({
                "id": f"subagent-event-t{i}-{j}",
                "type": "timeline_event",
                "event": {"id": f"subagent-event-t{i}-{j}", "kind": "subagent", "payload": {"status": "completed"}},
            })
    chat = {"id": "c1", "sessionId": "s1", "items": items}
    page, start = packed_chat_page(chat, len(items), projected=True)
    visible = [item for item in page["items"] if item["type"] == "user"]
    assert len(visible) == PAGE_ITEMS
    assert visible[0]["id"] == "msg-3"
    assert visible[-1]["id"] == "msg-14"
    assert start > 0


def test_display_projection_preserves_pre_truncation_timeline_failure_count():
    from backend.sessions.timeline import _desktop_turn
    from chat_display_projection import PREVIEW_EVENTS, display_chat_item, project_response

    events = []
    for index in range(30):
        status = "ok"
        action_id = f"act-{index}"
        payload = {"tool": "unity_inspect", "actionId": action_id, "status": status}
        if index == 1:
            payload["status"] = "failed"
        elif index == 2:
            payload["status"] = "failed"
            payload["actionId"] = "act-recovered"
        elif index == 3:
            payload["status"] = "ok"
            payload["correctionForActionId"] = "act-recovered"
        elif index == 4:
            payload["status"] = "error"
        elif index == 5:
            payload["status"] = "denied"
        elif index == 6:
            payload["status"] = "rollback_failed"
        elif index == 7:
            payload["status"] = "not_executed"
        events.append({
            "id": f"ev-{index}",
            "kind": "tool_result",
            "sequence": index,
            "timestamp": f"2026-12-24T01:00:{index:02d}Z",
            "payload": payload,
        })
    response = {
        "sessionId": "s1",
        "turnId": "t1",
        "clientTurnId": "c1",
        "plan": {"reply": "Done."},
        "timeline": events,
    }
    chat = {
        "id": "chat-1",
        "projectPath": "E:/fixture",
        "items": [{"id": "item-1", "type": "agent", "response": response}],
    }
    displayed = display_chat_item(chat["items"][0], chat)
    assert displayed["response"]["timelineTruncated"] is True
    assert len(displayed["timeline"]) == PREVIEW_EVENTS
    assert displayed["response"]["timelineFailureCount"] == 5
    # Re-projecting keeps the authoritative count intact.
    assert project_response(displayed["response"])["timelineFailureCount"] == 5
    # Live/run desktop turn projection also records pre-truncation failure count.
    desktop = _desktop_turn(response)
    assert desktop["timelineTruncated"] is True
    assert desktop["timelineFailureCount"] == 5
