from dashboard_api_models import AgentRuntimeMessageRequest
from backend.transport.http import turns as turn_routes
from backend.transport.ws import DashboardEventBus

import asyncio
import json
from copy import deepcopy
from unittest.mock import Mock

from tests.app_turn_fixture import bind_tool_blocks
import pytest
from fastapi.testclient import TestClient

from backend.workspace import projects as workspace_projects
from backend.sessions import handoff as handoff_storage, project_index, transcripts
from backend.host import composition as host
from tests.cross_session_fixture import bind_cross_session
from tests.test_native_runtime_gateway import call, setup_gateway


LEGACY_ASSISTANT_TEXT = "  I collected two examples.\n    Original indentation stays.\n"


@pytest.fixture
def app_workflow(tmp_path, monkeypatch):
    def setup(replies, *, project_type="general"):
        gateway, model, invoked = setup_gateway(tmp_path, replies)
        monkeypatch.setattr(host.APP_AUTH, "session_token", "conversation-workflow-fixture")
        for key, value in {
            "AGENT_GATEWAY": gateway,
            "RUNTIME_QUEUE_PORT": gateway.turns.steering,
            "EVENT_BUS": DashboardEventBus(host.DASHBOARD_LOGS.write_socket_warning),
            "TELEGRAM_SERVICE": Mock(),
        }.items():
            monkeypatch.setattr(host, key, value)
        bind_cross_session(monkeypatch, host, gateway)
        monkeypatch.setattr(project_index, "state_root", lambda: tmp_path)
        monkeypatch.setattr(project_index, "CHAT_REQUESTED_PROJECT_PATHS", {})
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        draft = " \tCan we compare these?\n    Keep the exact indentation.\n  "
        parent = handoff_storage._create_handoff_chat({
            "id": "parent-chat", "title": "Parent title", "sessionId": "parent-runtime", "revision": 1,
            "projectPath": str(workspace), "projectType": project_type, "items": [
                {"id": "first-input", "type": "user", "text": "Collect two examples."},
                {"id": "first-answer", "type": "agent", "response": {
                    "plan": {"planner": "llm", "summary": "", "shellNeeded": False},
                    "timeline": [{
                        "id": "legacy-final", "sequence": 0, "timestamp": "2026-01-01T00:00:00Z", "kind": "assistant",
                        "payload": {"authorRole": "model", "status": "done", "summary": LEGACY_ASSISTANT_TEXT},
                    }, {
                        "id": "legacy-status", "sequence": 1, "timestamp": "2026-01-01T00:00:01Z", "kind": "assistant",
                        "payload": {"authorRole": "runtime", "status": "done", "summary": "Unrelated runtime status."},
                    }],
                }},
                {"id": "next-input", "type": "user", "text": draft},
                {"id": "next-answer", "type": "agent", "response": {"plan": {
                    "planner": "llm", "summary": "", "shellNeeded": False,
                    "publicMessages": [{"id": "latest-public", "phase": "final_answer", "text": "Here is the comparison."}],
                }}},
            ],
        }, str(workspace))
        client = TestClient(host.app, client=("127.0.0.1", 50000), headers={
            "Authorization": "Bearer conversation-workflow-fixture", "Origin": "http://tauri.localhost",
        })
        return gateway, model, invoked, parent, draft, client

    return setup


def test_one_step_app_handoff_consumes_only_separate_runtime_context(app_workflow, monkeypatch, tmp_path):
    handoff = "Compare the selected examples without repeating the search."
    human = "Continue with the first comparison."

    def reply(request):
        user_texts = [row["content"] for row in request["messages"] if row["role"] == "user"]
        assert user_texts == [human]
        assert all(handoff not in str(text) for text in user_texts)
        system_rows = [str(row["content"]) for row in request["messages"] if row["role"] == "system"]
        assert any("sessionHandoff" in row and handoff in row and "parent-chat" in row for row in system_rows)
        return {"role": "assistant", "content": "The comparison is ready."}

    _, model, invoked, parent, _, client = app_workflow([reply])
    destination = tmp_path / "other-project"
    destination.mkdir()
    monkeypatch.setattr(workspace_projects, "load_project_prefs", lambda _path: {
        "customProjects": [{"path": str(destination), "projectType": "general"}],
    })
    response = client.post("/api/app/session-handoff/send", json={
        "sourceChatId": parent["id"], "projectPath": str(destination),
        "title": "Follow-up", "payload": {"summary": handoff},
    })
    assert response.status_code == 200, response.text
    created = response.json()
    assert created["chatLink"] == f"vrcforge://chat/{created['chatId']}"
    target = transcripts.read_single_chat(created["chatId"], str(destination), before=None, full=True)["chats"][0]
    assert target["projectPath"] == str(destination)
    card, = target["items"]
    assert card["type"] == "handoff_card" and card["initialHandoff"] is True
    assert card["handoffSource"] == "user" and card["summary"]["summary"] == handoff
    assert model.requests == [] and invoked == []

    result = asyncio.run(turn_routes.app_agent_runtime_message(AgentRuntimeMessageRequest(
        message=human, session_id=created["sessionId"], chatId=created["chatId"], clientTurnId="first-human",
        projectPath=str(destination), projectType="general",
    )))
    assert result["plan"]["reply"] == "The comparison is ready."
    assert len(model.requests) == 1
    binding = {"session_id": created["sessionId"], "project_root": str(destination)}
    assert handoff_storage._consume_handoff_context(created["chatId"], "first-human", **binding)["payload"]["summary"] == handoff
    assert handoff_storage._consume_handoff_context(created["chatId"], "second-human", **binding) is None
    assert handoff_storage._load_handoff_chat(parent["id"], parent["projectPath"]) == parent


def test_takeover_carries_exact_unchecked_todos_from_the_linked_source(app_workflow):
    from backend.tasks.progress import ProgressEvidence

    title = "Verify the default outfit and Play Mode results"
    summary = "Default: keep the current outfit.\nPlay Mode: verify the same parameter bindings."

    def reply(request):
        context = "\n".join(str(row["content"]) for row in request["messages"] if row["role"] == "system")
        assert "sessionHandoff" in context and "unfinishedTodo" in context and title in context
        assert "checked-task" not in context and "unrelated-task" not in context
        return {"role": "assistant", "content": "I received the unfinished checks."}

    gateway, _, _, parent, _, client = app_workflow([reply])
    config = gateway.external_config.ensure_config()
    config.execution_mode = "roslyn_full_auto"
    gateway.external_config.save_config(config)
    project = parent["projectPath"]
    scope = {"sessionId": parent["sessionId"], "projectRoot": project}
    gateway.progress.replace({**scope, "items": [
        {"id": "open-task", "title": title, "summary": summary, "status": "in_progress"},
        {"id": "blocked-task", "title": "Inspect the clip", "status": "blocked"},
        {"id": "checked-task", "title": "Set up the fixture", "status": "completed"},
    ]}, ProgressEvidence())
    gateway.progress.replace({**scope, "sessionId": "unrelated-session", "items": [
        {"id": "unrelated-task", "title": "Different chat's task"},
    ]}, ProgressEvidence())
    before = gateway.progress.list(limit=None, session_id=parent["sessionId"], project_root=project, exact_scope=True)
    expected = [{key: item[key] for key in ("progressId", "title", "summary", "status", "order")}
                for item in before["items"] if item["status"] != "completed"]
    linked = host.CROSS_SESSION.service().read_conversation({
        "chatId": f"vrcforge://chat/{parent['id']}", "mode": "overview",
        "_trustedConversationContext": {"chatId": "new-chat", "sessionId": "new-session", "clientTurnId": "new-turn",
                                        "actionId": "read-link", "projectRoot": project},
    })
    assert linked["unfinishedTodo"] == expected
    assert gateway.progress.list(session_id="new-session", project_root=project, exact_scope=True)["items"] == []

    response = client.post("/api/app/session-handoff/send", json={
        "sourceChatId": parent["id"], "projectPath": project,
        "title": "Take over", "payload": {"summary": "Continue the unverified work."},
    })
    assert response.status_code == 200, response.text
    created = response.json()
    target = handoff_storage._load_handoff_chat(created["chatId"], project)
    assert target["items"][0]["summary"]["unfinishedTodo"] == expected
    assert gateway.progress_writes.unfinished_handoff(created["sessionId"], project) == []
    result = asyncio.run(turn_routes.app_agent_runtime_message(AgentRuntimeMessageRequest(
        message="Continue the unchecked tasks.", session_id=created["sessionId"], chatId=created["chatId"],
        clientTurnId="takeover", projectPath=project, projectType="general",
    )))
    assert result["plan"]["reply"] == "I received the unfinished checks."
    assert gateway.progress_writes.unfinished_handoff(created["sessionId"], project) == expected
    seeded = gateway.progress.list(limit=None, session_id=created["sessionId"], project_root=project, exact_scope=True)
    gateway.progress_writes.seed_handoff(created["sessionId"], project, expected)
    assert gateway.progress.list(limit=None, session_id=created["sessionId"], project_root=project, exact_scope=True) == seeded
    destination = {"sessionId": created["sessionId"], "projectRoot": project}
    gateway.progress.update("open-task", {**destination, "status": "completed"}, ProgressEvidence())
    gateway.progress_writes.seed_handoff(created["sessionId"], project, expected)
    assert gateway.progress.find("open-task", destination)["status"] == "completed"
    gateway.progress.replace({**destination, "items": []}, ProgressEvidence())
    gateway.progress_writes.seed_handoff(created["sessionId"], project, expected)
    assert gateway.progress_writes.unfinished_handoff(created["sessionId"], project) == []
    assert gateway.progress.list(limit=None, session_id=parent["sessionId"], project_root=project, exact_scope=True) == before


def test_app_forks_latest_and_both_message_roles_with_cold_lineage(app_workflow, monkeypatch):
    gateway, model, invoked, parent, draft, client = app_workflow([], project_type="unity")
    checkpoints = Mock(return_value={"checkpoints": [{"id": "saved-checkpoint"}]})
    monkeypatch.setattr(type(gateway.checkpoint_recovery), "list_checkpoints", checkpoints)
    project = parent["projectPath"]
    parent_before = deepcopy(handoff_storage._load_handoff_chat(parent["id"], project))
    ids = set()
    sessions = set()
    for anchor, expected_point, expected_items, expected_draft in (
        (None, "next-answer", ["first-input", "first-answer", "next-input", "next-answer"], None),
        ("next-input", "next-input", ["first-input", "first-answer"], draft),
        ("first-answer", "first-answer", ["first-input", "first-answer"], None),
    ):
        spec = {"sourceChatId": parent["id"]}
        if anchor:
            spec["messageId"] = anchor
        response = client.post("/api/app/session-handoff/fork", json=spec)
        assert response.status_code == 200, response.text
        receipt = response.json()
        assert receipt["chatLink"] == f"vrcforge://chat/{receipt['chatId']}"
        assert "forkDraft" not in receipt
        child = transcripts.read_single_chat(receipt["chatId"], project, before=None, full=True)["chats"][0]
        ids.add(child["id"])
        sessions.add(child["sessionId"])
        assert child["forkedFromChatId"] == parent["id"] and child["forkSourceTitle"] == parent["title"]
        assert child["forkPointMessageId"] == expected_point
        assert child["forkPointSeq"] == [item["id"] for item in parent["items"]].index(expected_point) + 1
        assert child["forkCheckpointId"] == "saved-checkpoint"
        assert child["forkInheritedItemCount"] == len(expected_items)
        assert all(item["forkInherited"] for item in child["items"])
        assert [item["id"] for item in child["items"]] == expected_items
        inherited = next(item for item in child["items"] if item["id"] == "first-answer")
        messages = inherited["response"]["plan"]["publicMessages"]
        assert [(row["phase"], row["text"]) for row in messages] == [("final_answer", LEGACY_ASSISTANT_TEXT)]
        assert child.get("forkDraft") == expected_draft and "parentSessionId" not in child
    assert len(ids | {parent["id"]}) == len(sessions | {parent["sessionId"]}) == 4
    assert handoff_storage._load_handoff_chat(parent["id"], project) == parent_before
    assert model.requests == [] and invoked == []
    assert checkpoints.call_count == 3


def test_model_tools_create_handoff_and_fork_without_starting_child(app_workflow, monkeypatch):
    receipts = {}
    handoff = "Continue the glossary comparison."
    delegated_task = "Check the glossary output."
    relay_reply = "I checked the glossary output."

    def capture(request):
        assert not any(row.get("content") == handoff for row in request["messages"] if row["role"] == "user")
        return {"role": "assistant", "content": "Both chats are ready."}

    def delegated_turn(request):
        assert not any(row["role"] == "user" for row in request["messages"])
        system_rows = [str(row["content"]) for row in request["messages"] if row["role"] == "system"]
        assert any("sessionHandoff" in row and handoff in row and "parent-chat" in row for row in system_rows)
        assert any(delegated_task in row and "agent_relay" in row for row in system_rows)
        return call("open-followup", "load_internal_tool_block", {
            "block": "project_environment/conversations", "tools": ["followup_task"],
        })

    gateway, model, invoked, parent, _, _ = app_workflow([
        call("load", "load_internal_tool_block", {
            "block": "project_environment/conversations", "tools": ["create_conversation", "fork_conversation"],
        }),
        call("new", "create_conversation", {"title": "New scope", "handoff": {"summary": handoff}}),
        call("fork", "fork_conversation", {"messageId": "first-answer"}),
        capture,
        delegated_turn,
        call("try-waking-parent", "followup_task", {"chatId": "parent-chat", "message": "Wake the requester."}),
        {"role": "assistant", "content": relay_reply},
    ])

    invoke = host.CROSS_SESSION.invoke

    def capture_tool(method, params):
        result = invoke(method, params)
        receipts[method.__name__] = result
        return result

    host.register_agent_gateway_tools()
    monkeypatch.setattr(host.CROSS_SESSION, "invoke", capture_tool)
    gateway.turns.runtime_planner._catalog = host.create_runtime_planner_catalog()
    bind_tool_blocks(monkeypatch, host, gateway)
    response = asyncio.run(turn_routes.app_agent_runtime_message(AgentRuntimeMessageRequest(
        message="Prepare a follow-up chat and keep a branch.", session_id=parent["sessionId"], chatId=parent["id"],
        clientTurnId="source-tools-turn", projectPath=parent["projectPath"], projectType="general", maxAgenticTurns=6,
    )))
    assert response["plan"]["reply"] == "Both chats are ready."
    assert len(model.requests) == 4 and not invoked
    new, branch = (receipts[name] for name in ("create_conversation", "fork_conversation"))
    for result in (new, branch):
        assert result["chatLink"] == f"vrcforge://chat/{result['chatId']}"
        assert result["sessionId"] != parent["sessionId"]
    assert not gateway.turns.steering.list_runtime_followups(session_id=new["chatId"])
    child = handoff_storage._load_handoff_chat(new["chatId"], parent["projectPath"])
    assert len(child["items"]) == 1 and child["items"][0]["handoffSource"] == "agent"
    assert child["items"][0]["summary"]["summary"] == handoff
    fork = handoff_storage._load_handoff_chat(branch["chatId"], parent["projectPath"])
    assert fork["forkedFromChatId"] == parent["id"] and fork["forkPointMessageId"] == "first-answer"

    service = host.CROSS_SESSION.service()
    context = {"_trustedConversationContext": {
        "chatId": parent["id"], "sessionId": parent["sessionId"], "clientTurnId": "source-tools-turn",
        "actionId": "explicit-delegation", "projectRoot": parent["projectPath"], "projectType": "general",
    }}

    async def run_delegation():
        host.EVENT_BUS.set_loop(asyncio.get_running_loop())
        service.start()
        try:
            queued = await asyncio.to_thread(service.followup_task, {
                **context, "chatId": new["chatId"], "message": delegated_task,
            })
            assert queued["status"] == "queued"
            return await asyncio.to_thread(service.read_conversation, {
                **context, "chatId": new["chatId"], "clientTurnId": queued["clientTurnId"], "waitSeconds": 5,
            })
        finally:
            await asyncio.to_thread(service.shutdown)

    delegated = asyncio.run(run_delegation())
    assert delegated["reply"]["text"] == relay_reply
    assert len(model.requests) == 7
    cycle = receipts["followup_task"]
    assert cycle["status"] == "blocked" and cycle["businessStatus"]["code"] == "cross_session_wake_cycle"
    assert "hardError" not in cycle
