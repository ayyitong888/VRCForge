from __future__ import annotations
from dashboard_api_models import AgentRuntimeMessageRequest
from backend.transport.http import turns as turn_routes

from backend.transport.ws import DashboardEventBus

import asyncio
from unittest.mock import Mock

from backend.sessions import handoff as session_handoff_storage
from backend.sessions import project_index as chat_project_index
from backend.host import composition as host
from tests.cross_session_fixture import bind_cross_session
from tests.test_native_runtime_gateway import setup_gateway


def test_expired_relay_lease_recovers_existing_terminal_result_without_dispatch(tmp_path, monkeypatch):
    turn_id = "agent-forward-expired-lease"
    session_id = "session-b"
    lane = "chat-b"
    input_text = "Review the glossary index."
    reply = "The index was reviewed."
    first_gateway, _, _ = setup_gateway(tmp_path, [{"role": "assistant", "content": reply}])
    first_gateway._runtime_followup_queue.LEASE_SECONDS = 0
    queued = first_gateway.turns.steering.enqueue_runtime_followup({
        "sessionId": lane, "runtimeSessionId": session_id, "clientTurnId": turn_id, "message": input_text,
    })
    assert first_gateway.turns.steering.claim_runtime_followups(session_id=lane, owner_id="old-process")
    first = first_gateway.turns.run_turn({"session_id": session_id, "chatId": lane,
                                           "clientTurnId": turn_id, "message": input_text})
    assert first["plan"]["reply"] == reply
    assert first_gateway.turns.steering.list_runtime_followups(session_id=lane)[0]["status"] == "claimed"

    # A restart happens after the runtime commits, before the queue ACK.
    restored, duplicate_model, _ = setup_gateway(tmp_path, [{"role": "assistant", "content": "Duplicate dispatch."}])
    assert restored.continuations.get_runtime_session(session_id, client_turn_id=turn_id)["status"] == "completed"
    monkeypatch.setattr(host, "AGENT_GATEWAY", restored)
    monkeypatch.setattr(host, "RUNTIME_QUEUE_PORT", restored.turns.steering)
    monkeypatch.setattr(host, "TELEGRAM_SERVICE", Mock())
    monkeypatch.setattr(host, "EVENT_BUS", DashboardEventBus(host.DASHBOARD_LOGS.write_socket_warning))
    bind_cross_session(monkeypatch, host, restored)
    request = AgentRuntimeMessageRequest(message=input_text, session_id=session_id, chatId=lane,
                                             clientTurnId=turn_id, followupQueueId=queued["queueId"], followupLaneId=lane)
    recovered = asyncio.run(host.APP_TURNS.execute(request, human_user_message=False))
    assert recovered["plan"]["reply"] == reply
    assert duplicate_model.requests == []
    assert restored.turns.steering.list_runtime_followups(session_id=lane)[0]["status"] == "acked"


def test_restarted_wake_chain_reaches_model_tool_and_human_restarts_it(tmp_path, monkeypatch):
    import json
    from fastapi import HTTPException
    from tests.app_turn_fixture import bind_tool_blocks
    import pytest
    from tests.test_native_runtime_gateway import call

    def bind(gateway):
        monkeypatch.setattr(host, "AGENT_GATEWAY", gateway)
        monkeypatch.setattr(host, "RUNTIME_QUEUE_PORT", gateway.turns.steering)
        bind_cross_session(monkeypatch, host, gateway)

    monkeypatch.setattr(host, "EVENT_BUS", DashboardEventBus(host.DASHBOARD_LOGS.write_socket_warning))
    monkeypatch.setattr(chat_project_index, "chat_transcripts_path", lambda: tmp_path / "app-chats.json")
    monkeypatch.setattr(chat_project_index, "chat_project_index_path", lambda: tmp_path / "chat-projects.json")
    monkeypatch.setattr(chat_project_index, "CHAT_REQUESTED_PROJECT_PATHS", {})

    first, _, _ = setup_gateway(tmp_path, [])
    bind(first)
    for name in ("a", "b"):
        assert session_handoff_storage._create_handoff_chat({
            "id": name, "sessionId": f"session-{name}", "title": name, "revision": 1,
            "projectPath": "", "projectType": "general", "items": [],
        }, "")["id"] == name
    source = {"chatId": "a", "sessionId": "session-a", "clientTurnId": "source-turn", "actionId": "start"}
    original = "  Check the original report verbatim.  "
    started = host.CROSS_SESSION.service().followup_task({
        "_trustedConversationContext": source, "chatId": "b", "message": original,
    })
    queue_id, turn_id = started["queueId"], started["clientTurnId"]
    assert first.turns.steering.list_runtime_followups(session_id="b")[0]["crossSessionWakeChain"] == ["session-a", "session-b"]

    outcomes = []

    def after_claim(request):
        content = next(row["content"] for row in request["messages"]
                       if row["role"] == "system" and row.get("content", "").startswith("Runtime task input"))
        assert json.loads(content.split(": ", 1)[1])["text"].endswith(original)
        assert all("tampered" not in row.get("content", "") for row in request["messages"] if row.get("content"))
        return call("open-conversations", "load_internal_tool_block", {
            "block": "project_environment/conversations", "tools": ["followup_task"],
        })

    return_to_a = lambda request: call("return-to-a", "followup_task", {"chatId": "a", "message": "Check A."})
    reply = {"role": "assistant", "content": "The report is ready."}
    manual_return = call("manual-return-to-a", "followup_task", {"chatId": "a", "message": "Check A."})
    restored, model, _ = setup_gateway(tmp_path, [after_claim, return_to_a, reply, manual_return, reply])
    bind(restored)
    service = host.CROSS_SESSION.service()

    def tool(params):
        outcome = service.followup_task(params)
        outcomes.append(outcome)
        return outcome

    restored.register_tool("vrcforge_followup_task", "When to use: delegate work. When NOT to use: edit.",
                           "plan/preview", tool, effect="session")
    restored.register_tool("vrcforge_load_internal_tool_block", "When to use: load. When NOT to use: write.",
                           "read/debug", host.INTERNAL_TOOL_BLOCKS.load, effect="session")
    restored.turns.runtime_planner._catalog = host.create_runtime_planner_catalog()
    bind_tool_blocks(monkeypatch, host, restored)

    def run_queued(project=None):
        return asyncio.run(turn_routes.app_agent_runtime_message(AgentRuntimeMessageRequest(
            chatId="b", session_id="session-b", clientTurnId=turn_id,
            message="tampered foreground request", followupQueueId=queue_id, followupLaneId="b",
            projectPath=project,
        )))

    with pytest.raises(HTTPException) as refused:
        run_queued(str(tmp_path))
    assert refused.value.status_code == 409 and model.requests == []

    automatic = run_queued()
    assert automatic["plan"]["reply"] == reply["content"]
    assert len(outcomes) == 1 and outcomes[0]["reason"] == "cross_session_wake_cycle"
    assert outcomes[0]["businessStatus"]["code"] == "cross_session_wake_cycle"
    assert "hardError" not in automatic["plan"]
    assert restored.turns.steering.list_runtime_followups(session_id="a") == []
    assert restored.turns.steering.list_runtime_followups(session_id="b")[0]["status"] == "acked"

    manual = asyncio.run(turn_routes.app_agent_runtime_message(AgentRuntimeMessageRequest(
        chatId="b", session_id="session-b", clientTurnId="manual-b", message="Please ask A for a second check.",
    )))
    assert manual["plan"]["reply"] == reply["content"], (manual["plan"], outcomes)
    assert outcomes[1]["status"] == "queued"
    assert restored.turns.steering.list_runtime_followups(session_id="a")[0]["crossSessionWakeChain"] == ["session-b", "session-a"]
