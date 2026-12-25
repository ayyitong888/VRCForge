from backend.sessions import project_index as chat_project_index
from backend.sessions import transcripts

from copy import deepcopy
import json

import pytest

from session_store_integrity import is_valid_chat_record


def lifecycle_chat():
    # Same public event mapping used by App.reconcileSubAgentHandoffs.
    return {"id": "parent-chat", "items": [
        {"id": f"subagent-event-task-{revision}", "type": "timeline_event",
         "createdAt": "2026-09-17T00:27:39.907643+00:00",
         "event": {"id": f"subagent-event-task-{revision}", "sequence": revision,
                   "timestamp": "2026-09-17T00:27:39.907643+00:00", "kind": "subagent",
                   "payload": {"label": "Reader", "summary": summary, "status": status,
                               "tool": "explorer", "subagentStatus": status}}}
        for revision, status, summary in (
            (1, "created", "Read supplied source"), (2, "started", ""),
            (3, "completed", "Read completed"))
    ]}


def test_lifecycle_events_survive_actual_chat_storage_write_and_read(tmp_path, monkeypatch):
    import dashboard_server as server
    from dashboard_api_models import ChatTranscriptsRequest

    monkeypatch.setattr(chat_project_index, "chat_transcripts_path", lambda: tmp_path / "chats.json")
    monkeypatch.setattr(chat_project_index, "chat_project_index_path", lambda: tmp_path / "projects.json")
    chat = lifecycle_chat()
    chat["items"][1]["event"]["payload"]["dispatchBatchId"] = "ab" * 12
    assert is_valid_chat_record(chat)
    result, _, _ = transcripts.write_chat_transcripts_storage(ChatTranscriptsRequest(chats=[chat]))
    assert result["ok"] is True
    saved = json.loads((tmp_path / "chats.json").read_text(encoding="utf-8"))["chats"]
    assert saved == [{**chat, "compactionRecoveryRefs": []}]
    assert all(is_valid_chat_record(row) for row in saved)


def test_question_answer_item_survives_actual_chat_storage_write(tmp_path, monkeypatch):
    import dashboard_server as server
    from dashboard_api_models import ChatTranscriptsRequest

    monkeypatch.setattr(chat_project_index, "chat_transcripts_path", lambda: tmp_path / "chats.json")
    monkeypatch.setattr(chat_project_index, "chat_project_index_path", lambda: tmp_path / "projects.json")
    chat = {
        "id": "question-answer-chat",
        "items": [{
            "id": "question-answer-q1",
            "type": "question_answer",
            "questionId": "q1",
            "header": "Choose a color",
            "question": "Which color should be used?",
            "text": "blue",
            "revision": 1,
            "updatedAt": "2026-10-23T00:00:00Z",
            "askedAt": "2026-10-22T23:59:00Z",
            "originClientTurnId": "question-issuing-client",
            "originTurnId": "question-issuing-run",
            "displayMetadata": {"source": "question-card", "revision": 1},
            "attachments": [{
                "id": "answer-attachment",
                "name": "Selected text",
                "size": 4,
                "type": "text/plain",
                "text": "blue",
                "originalText": "blue",
                "payloadKind": "text",
            }],
        }],
    }
    assert is_valid_chat_record(chat)
    result, _, _ = transcripts.write_chat_transcripts_storage(ChatTranscriptsRequest(chats=[chat]))
    assert result["ok"] is True
    saved = json.loads((tmp_path / "chats.json").read_text(encoding="utf-8"))["chats"]
    assert saved == [{**chat, "compactionRecoveryRefs": []}]


def test_generated_title_and_generic_runtime_failure_reply_survive_chat_storage(tmp_path, monkeypatch):
    import dashboard_server as server
    from dashboard_api_models import ChatTranscriptsRequest

    monkeypatch.setattr(chat_project_index, "chat_transcripts_path", lambda: tmp_path / "chats.json")
    monkeypatch.setattr(chat_project_index, "chat_project_index_path", lambda: tmp_path / "projects.json")
    generic_failure = {
        "ok": False,
        "status": "failed",
        "error": {"type": "checkpoint", "code": "fixture_blocked", "summary": "Preparation failed."},
    }
    chat = {
        "id": "generated-title-chat",
        "sessionId": "session-1",
        "title": "Generated title",
        "titleSource": "auto",
        "items": [
            {"id": "user-1", "type": "user", "text": "Please make the change."},
            {
                "id": "turn-1",
                "type": "agent",
                "response": {
                    "ok": True,
                    "sessionId": "session-1",
                    "turnId": "turn-1",
                    "plan": {"summary": "The operation failed safely.", "planner": "runtime", "shellNeeded": False},
                    "shell": {
                        "ok": False,
                        "status": "failed",
                        "error": "Preparation failed.",
                        "result": generic_failure,
                    },
                    "skill": {"ok": True, "status": "executed", "tool": "fixture_read", "write": False},
                    "result": generic_failure,
                },
            },
        ],
    }

    saved, _, _ = transcripts.write_chat_transcripts_storage(ChatTranscriptsRequest(chats=[chat]))

    assert saved["ok"] is True
    stored = json.loads((tmp_path / "chats.json").read_text(encoding="utf-8"))["chats"]
    assert stored == [{**chat, "compactionRecoveryRefs": []}]


def test_explicit_test_chat_marker_survives_project_scoped_storage_and_snapshot(tmp_path, monkeypatch):
    import dashboard_server as server
    from chat_snapshot_transport import snapshot_page
    from dashboard_api_models import ChatTranscriptsRequest

    project = tmp_path / "AvatarProject"
    project.mkdir()
    monkeypatch.setattr(chat_project_index, "chat_transcripts_path", lambda: tmp_path / "chats.json")
    monkeypatch.setattr(chat_project_index, "chat_project_index_path", lambda: tmp_path / "projects.json")
    monkeypatch.setattr(chat_project_index, "project_chat_transcripts_path", lambda _path: project / ".vrcforge" / "chat-transcripts.json")
    chat = {
        "id": "acceptance-chat",
        "title": "Natural wardrobe request",
        "isTestChat": True,
        "projectPath": str(project),
        "items": [{"id": "user-1", "type": "user", "text": "Please help me organize this avatar wardrobe."}],
    }
    assert is_valid_chat_record(chat)
    result, _, _ = transcripts.write_chat_transcripts_storage(ChatTranscriptsRequest(chats=[chat]))
    assert result["ok"] is True
    saved = json.loads((project / ".vrcforge" / "chat-transcripts.json").read_text(encoding="utf-8"))["chats"]
    assert saved == [{**chat, "compactionRecoveryRefs": []}]

    page = snapshot_page({"chats": saved})
    projected = json.loads(page["text"])
    assert projected["chats"][0]["isTestChat"] is True
    assert projected["chats"][0]["projectPath"] == str(project)


def test_test_chat_marker_requires_a_boolean():
    chat = {"id": "chat", "isTestChat": "true", "items": []}
    assert not is_valid_chat_record(chat)


@pytest.mark.parametrize("field,value", [
    ("id", ""), ("id", 3), ("sequence", -1), ("sequence", True),
    ("sequence", 1.5), ("timestamp", None), ("timestamp", ""),
    ("kind", "unrecognized"), ("payload", []),
    ("payload", {"summary": {"nested": "raw"}}),
    ("payload", {"summary": "x" * 1001}),
    ("payload", {"subagentStatus": "unknown"}),
    ("payload", {"arguments": {"raw": "hidden"}}),
    ("payload", {"reasoning": "private"}),
])
def test_malformed_lifecycle_event_is_rejected(field, value):
    chat = deepcopy(lifecycle_chat())
    chat["items"][0]["event"][field] = value
    assert not is_valid_chat_record(chat)


def test_lifecycle_event_requires_complete_public_envelope():
    for field in ("id", "sequence", "timestamp", "kind", "payload"):
        chat = lifecycle_chat()
        del chat["items"][0]["event"][field]
        assert not is_valid_chat_record(chat), field


def test_rejected_approval_terminal_response_is_persistable(tmp_path, monkeypatch):
    import dashboard_server as server
    from dashboard_api_models import ChatTranscriptsRequest

    monkeypatch.setattr(chat_project_index, "chat_transcripts_path", lambda: tmp_path / "chats.json")
    monkeypatch.setattr(chat_project_index, "chat_project_index_path", lambda: tmp_path / "projects.json")
    chat = {
        "id": "approval-rejected-chat",
        "sessionId": "session-approval-rejected",
        "items": [{
            "id": "turn-approval-rejected",
            "type": "agent",
            "response": {
                "ok": True,
                "continuationSource": "approval_finished",
                "resumedApprovalId": "approval-1",
                "plan": {
                    "summary": "The requested project change was rejected by the user.",
                    "planner": "runtime",
                    "reply": "The requested project change was rejected by the user.",
                    "nextStep": "needs_user_action",
                },
            },
        }],
    }
    assert is_valid_chat_record(chat)
    result, _, _ = transcripts.write_chat_transcripts_storage(ChatTranscriptsRequest(chats=[chat]))
    assert result["ok"] is True
