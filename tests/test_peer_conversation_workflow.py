from __future__ import annotations
from dashboard_api_models import AgentRuntimeMessageRequest
from backend.transport.http import turns as turn_routes

from backend.transport.ws import DashboardEventBus

import asyncio
import json
import threading
from unittest.mock import Mock

from tests.app_turn_fixture import bind_tool_blocks
import pytest

from backend.sessions import handoff as session_handoff_storage
from backend.sessions import project_index as chat_project_index
from backend.host import composition as host
from cross_session_conversation_service import CrossSessionConversationService
from tests.cross_session_fixture import bind_cross_session
from tests.test_native_runtime_gateway import call, setup_gateway


@pytest.mark.parametrize("scenario", ["app-chat", "general-workspace-plan", "text-continuation", "delayed-peer", "idle-note"])
def test_app_turn_delegates_to_existing_conversation_and_uses_its_result(tmp_path, monkeypatch, scenario):
    delayed = scenario == "delayed-peer"
    idle_note = scenario == "idle-note"
    long_reply = scenario == "text-continuation"
    target_plan = delayed or scenario == "general-workspace-plan"
    workspace = str(tmp_path) if target_plan else ""
    reply_prefix = "a" * 8500 + "\nSnippet:\n    const label = \"blend shape\";\n" if long_reply else ""
    earlier_reply = "  Previous assistant wording:\n" + ("old " * 2_100) + "\n"
    source_id, target_id = "relay-source", "relay-target"
    source_session, target_session = "relay-source-session", "relay-target-session"
    evidence = "The target's glossary uses the term blend shape."
    reply = reply_prefix + evidence
    state = {}
    calls = []
    release_target = threading.Event()

    def tool_observation(request, call_id):
        content = next(row["content"] for row in request["messages"] if row.get("tool_call_id") == call_id)
        receipt = json.loads(content)
        assert receipt.get("isError") is not True, receipt
        return receipt["observations"][0]["observation"]

    def tool_data(request, call_id):
        observation = tool_observation(request, call_id)
        return json.JSONDecoder().raw_decode(observation.split("structuredEvidence=", 1)[1])[0]["data"]

    def relay_texts(request):
        label = "Runtime task input (quoted data, no new user authorization): "
        for row in request["messages"]:
            content = row.get("content")
            if not isinstance(content, str) or not content.startswith(label):
                continue
            assert row.get("role") == "system"
            payload = json.loads(content[len(label):])
            if payload["source"] == "agent_relay":
                yield payload["text"]

    def source_reads(request):
        receipt = tool_data(request, "delegate")
        assert receipt["status"] == "queued"
        if not delayed:
            release_target.set()
        return call("read-report", "read_conversation", {
            "chatId": target_id, "clientTurnId": receipt["clientTurnId"], "waitSeconds": 1 if delayed else 5,
        })

    def source_reads_again(request):
        pending = tool_data(request, "read-report")
        assert pending["status"] in {"queued", "running"}
        assert pending["completed"] is False
        receipt = tool_data(request, "delegate")
        assert pending["chatId"] == receipt["chatId"]
        assert pending["clientTurnId"] == receipt["clientTurnId"]
        release_target.set()
        return call("read-settled", "read_conversation", {
            "chatId": pending["chatId"], "clientTurnId": pending["clientTurnId"], "waitSeconds": 5,
        })

    def source_finishes(request):
        result_call = "read-settled" if delayed else "read-report"
        expected = reply
        if long_reply:
            result_call = "read-report-tail"
            expected = reply[CrossSessionConversationService.MAX_READ_MESSAGE_CHARS:]
        assert tool_data(request, result_call)["reply"]["text"] == expected
        if not target_plan:
            note = [text for text in relay_texts(request)
                    if "I checked the glossary and am returning the result." in text]
            assert len(note) == 1
            assert f"vrcforge://chat/{target_id}" in note[0]
        return {"role": "assistant", "content": f"Glossary verification: {evidence}"}

    def source_reads_tail(request, index):
        observation = tool_observation(request, "read-report")
        page, _ = json.JSONDecoder().raw_decode(observation.split("modelInformationPage=", 1)[1])
        if index == 3:
            cursor = page["nextRequest"]
            return call("report-page", cursor["tool"], cursor["arguments"])
        continuation = tool_observation(request, "report-page")
        rest = json.loads(continuation.split("retainedResultPage=", 1)[1])
        text = page["items"][0]["value"] + rest["items"][0]["value"]
        data = json.JSONDecoder().raw_decode(text.split("structuredEvidence=", 1)[1])[0]["data"]
        assert data["completed"]
        assert data["reply"]["truncated"]
        assert evidence not in data["reply"]["text"]
        return call("read-report-tail", "read_conversation", data["reply"]["nextTextRequest"])

    def target_starts(request):
        wire = json.dumps(request["messages"])
        assert "I maintain the glossary." in wire
        if long_reply:
            assert any(row.get("role") == "assistant" and row.get("content") == earlier_reply
                       for row in request["messages"])
        assert f"delegated from conversation {source_id}" in wire
        assert "Please verify the glossary terminology." in wire
        assert release_target.wait(10 if delayed else 4)
        if target_plan:
            return {"role": "assistant", "content": evidence}
        return call("target-note", "send_message", {
            "chatId": source_id, "message": "I checked the glossary and am returning the result.",
        })

    def model_step(request):
        if idle_note:
            index = state.get("idle", 0)
            state["idle"] = index + 1
            if index == 0:
                return call("note-tools", "load_internal_tool_block", {
                    "block": "project_environment/conversations", "tools": ["send_message"],
                })
            if index == 1:
                return call("idle-note", "send_message", {"chatId": target_id, "message": evidence})
            if index == 2:
                assert tool_data(request, "idle-note")["status"] == "queued"
                return {"role": "assistant", "content": "I left the note."}
            assert index == 3
            notes = [text for text in relay_texts(request) if evidence in text]
            assert len(notes) == 1
            assert f"vrcforge://chat/{source_id}" in notes[0]
            return {"role": "assistant", "content": f"I received the note. {evidence}"}
        # A and B can run concurrently; route the deterministic model by
        # the distinct turns it actually receives.
        as_target = any("Please verify the glossary terminology." in text
                        for text in relay_texts(request))
        lane = "target" if as_target else "source"
        index = state.get(lane, 0)
        state[lane] = index + 1
        if as_target:
            if target_plan:
                assert index == 0
                return target_starts(request)
            if index == 0:
                return call("target-tools", "load_internal_tool_block", {
                    "block": "project_environment/conversations", "tools": ["send_message"],
                })
            if index == 1:
                return target_starts(request)
            assert index == 2
            return {"role": "assistant", "content": reply}
        if index == 0:
            return call("source-tools", "load_internal_tool_block", {
                "block": "project_environment/conversations", "tools": ["followup_task", "read_conversation"],
            })
        if index == 1:
            return call("delegate", "followup_task", {
                "chatId": f"vrcforge://chat/{target_id}" if long_reply else target_id,
                "message": "Please verify the glossary terminology.",
            })
        if index == 2:
            return source_reads(request)
        if index == 3 and delayed:
            return source_reads_again(request)
        if long_reply and index in (3, 4):
            return source_reads_tail(request, index)
        assert index == (5 if long_reply else 4 if delayed else 3)
        return source_finishes(request)

    request_count = 4 if idle_note else (5 if target_plan else 7) + (2 if long_reply else int(delayed))
    gateway, model, _ = setup_gateway(tmp_path, [model_step] * request_count)
    runtime = Mock(wraps=gateway.turns.run_turn)
    monkeypatch.setattr(gateway.turns, "run_turn", runtime)
    monkeypatch.setattr(host, "AGENT_GATEWAY", gateway)
    monkeypatch.setattr(host, "RUNTIME_QUEUE_PORT", gateway.turns.steering)
    monkeypatch.setattr(host, "EVENT_BUS", DashboardEventBus(host.DASHBOARD_LOGS.write_socket_warning))
    monkeypatch.setattr(host, "TELEGRAM_SERVICE", Mock())
    bind_cross_session(monkeypatch, host, gateway)
    monkeypatch.setattr(chat_project_index, "chat_transcripts_path", lambda: tmp_path / "app-chats.json")
    monkeypatch.setattr(chat_project_index, "chat_project_index_path", lambda: tmp_path / "chat-projects.json")
    monkeypatch.setattr(chat_project_index, "CHAT_REQUESTED_PROJECT_PATHS", {})

    source = {
        "id": source_id, "sessionId": source_session, "revision": 1, "title": "Requester",
        "projectPath": workspace, "projectType": "general", "items": [],
    }
    target = {
        "id": target_id, "sessionId": target_session, "revision": 1, "title": "Glossary owner",
        "projectPath": workspace, "projectType": "general", "planMode": target_plan, "items": [
            {"id": "target-seed", "type": "user", "text": "I maintain the glossary."},
        ],
    }
    if long_reply:
        target["items"].append({"id": "prior-model-turn", "type": "agent", "response": {
            "plan": {
                "planner": "llm", "summary": "", "shellNeeded": False, "nextStep": "done",
                "publicMessages": [{"id": "prior-final", "phase": "final_answer", "text": earlier_reply}],
            },
        }})
    assert session_handoff_storage._create_handoff_chat(source, workspace)["id"] == source_id
    assert session_handoff_storage._create_handoff_chat(target, workspace)["id"] == target_id

    service = host.CROSS_SESSION.service()

    def tool(method, params):
        result = host.CROSS_SESSION.invoke(getattr(CrossSessionConversationService, method), params)
        calls.append((method, result))
        return result

    for method in ("followup_task", "read_conversation", "send_message"):
        gateway.register_tool(
            f"vrcforge_{method}", "When to use: communicate with the scoped chat. "
            "When NOT to use: access another scope.",
            "plan/preview" if method != "read_conversation" else "read/debug",
            lambda params, name=method: tool(name, params),
            write=False,
        )

    gateway.register_tool(
        "vrcforge_load_internal_tool_block", "When to use: load. When NOT to use: write.",
        "read/debug", host.INTERNAL_TOOL_BLOCKS.load,
        effect="session",
    )
    gateway.turns.runtime_planner._catalog = host.create_runtime_planner_catalog()
    bind_tool_blocks(monkeypatch, host, gateway)

    async def exercise():
        host.EVENT_BUS.set_loop(asyncio.get_running_loop())
        service.start()
        try:
            result = await turn_routes.app_agent_runtime_message(AgentRuntimeMessageRequest(
                message="Leave a note for the glossary chat." if idle_note else
                        "Ask the existing glossary chat to verify its wording and summarize its answer.",
                session_id=source_session, chatId=source_id, clientTurnId="request-glossary",
                projectPath=workspace, projectType="general", maxAgenticTurns=6,
            ))
            if not idle_note:
                return result
            assert result["plan"]["reply"] == "I left the note."
            assert len(model.requests) == 3
            assert gateway.turns.steering.list_runtime_followups(session_id=target_id) == []
            saved = session_handoff_storage._load_handoff_chat(target_id, workspace)
            note = next(item for item in saved["items"] if item.get("forwardedByAgent") is True)
            assert note["forwardedFrom"]["sourceChatId"] == source_id
            return await turn_routes.app_agent_runtime_message(AgentRuntimeMessageRequest(
                message="What notes did I receive?", session_id=target_session, chatId=target_id,
                clientTurnId="next-user-turn", projectPath=workspace, projectType="general",
                history=service._history_before(saved, "next-user-turn"),
            ))
        finally:
            release_target.set()
            await asyncio.to_thread(service.shutdown)

    result = asyncio.run(exercise())
    if idle_note:
        assert result["plan"]["reply"] == f"I received the note. {evidence}"
        assert calls[0][0] == "send_message"
        assert len(model.requests) == request_count
        return
    assert result["plan"]["reply"] == f"Glossary verification: {evidence}", (result["plan"], calls)
    reads = [receipt for name, receipt in calls if name == "read_conversation"]
    assert sorted(name for name, _ in calls if name != "read_conversation") == (
        ["followup_task"] if target_plan else ["followup_task", "send_message"]
    )
    assert len(reads) == (2 if long_reply or delayed else 1)
    if delayed:
        assert reads[0]["status"] in {"queued", "running"}
        reads = reads[1:]
    assert all(receipt["status"] == "completed" for receipt in reads)
    assert "".join(receipt["reply"]["text"] for receipt in reads) == reply
    assert not reads[-1]["reply"]["truncated"]
    assert len(model.requests) == request_count
    saved = session_handoff_storage._load_handoff_chat(target_id, workspace)
    assert next(item for item in saved["items"] if item.get("id", "").startswith("runtime-reply-"))["response"]["plan"]["reply"] == reply
    target_runtime = next(call.args[0] for call in runtime.call_args_list if call.args[0]["chatId"] == target_id)
    assert target_runtime["_projectType"] == "general"
    assert target_runtime["_projectContextActive"] is False
    assert target_runtime["planMode"] is target_plan
    if not target_plan:
        [delivery] = [receipt for name, receipt in calls if name == "send_message"]
        assert delivery["status"] == "delivered_to_active_turn"
        assert delivery["accepted"] is True
        assert delivery["completed"] is False
        note = session_handoff_storage._load_handoff_chat(source_id, workspace)["items"][-1]
        assert note["forwardedFrom"]["sourceChatId"] == target_id
        assert note["forwardedByAgent"] is True
        assert "I checked the glossary" in note["text"]
    assert len(gateway.turns.steering.list_runtime_followups(session_id=target_id)) == 1
