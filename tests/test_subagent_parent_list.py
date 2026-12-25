from threading import Event

from fastapi.testclient import TestClient

from sub_agent_roles import SubAgentRole
from backend.transport.http import subagents as subagent_routes
from backend.host import composition as server
from sub_agent_collaboration_service import SubAgentCollaborationService
from sub_agent_tasks import SubAgentTaskRegistry


def test_parent_scope_filters_before_paging_and_keeps_global_list(tmp_path, monkeypatch):
    release = Event()
    started = Event()

    def run(task, _):
        if task["task"] == "Long-running A":
            started.set()
            assert release.wait(15)
        return {"ok": True, "summaryText": task["task"]}

    registry = SubAgentTaskRegistry(
        artifact_dir=tmp_path, roles=[SubAgentRole(id="fixture", title="Fixture", description="Test worker")],
        handlers={"fixture": run},
    )
    monkeypatch.setattr(server, "SUB_AGENT_COLLABORATION", SubAgentCollaborationService.from_registry_for_testing(registry))
    monkeypatch.setattr(subagent_routes, "queries", server.SUB_AGENT_COLLABORATION)
    client = TestClient(server.app)

    def post(chat, message):
        response = client.post("/api/app/sub-agents", json={
            "role": "fixture", "task": message, "parentChatId": chat,
        })
        assert response.status_code == 200, response.text
        return response.json()["task"]["id"]

    try:
        running = post("chat-A", "Long-running A")
        assert started.wait(5)
        pending = post("chat-A", "Pending review A")
        registry._threads[pending].join(5)
        for index in range(50):
            newer = post("chat-B", f"Completed B {index}")
            registry._threads[newer].join(5)
            assert not registry._threads[newer].is_alive()

        global_tasks = client.get("/api/app/sub-agents").json()["tasks"]
        assert len(global_tasks) == 50
        assert {task["parentChatId"] for task in global_tasks} == {"chat-B"}
        assert client.get(f"/api/app/sub-agents/{running}").json()["task"]["status"] == "running"
        for limit in (50, 1):
            scoped = client.get("/api/app/sub-agents", params={"parentChatId": "chat-A", "limit": limit}).json()
            assert {task["id"]: task["status"] for task in scoped["tasks"]} == {
                running: "running", pending: "completed",
            }
    finally:
        release.set()
        registry.shutdown()


def test_parent_model_comes_from_the_delegating_turn(tmp_path):
    registry = SubAgentTaskRegistry(
        artifact_dir=tmp_path,
        roles=[SubAgentRole(id="fixture", title="Fixture", description="File check")],
        handlers={"fixture": lambda task, _: {"ok": True, "summaryText": task["task"]}},
    )
    seed = {
        "sessionId": "parent-session",
        "parentChatId": "parent-chat",
        "turnId": "parent-turn",
        "clientTurnId": "parent-client-turn",
        "model": "delegating-model",
    }
    try:
        matched = registry.create_task(
            role="fixture", display_name="Fixture", task="Check file names", parent_chat_id="parent-chat",
            parent_session_id="parent-session", params={"_taskSeed": seed, "model": "role-override"},
        )
        mismatched = registry.create_task(
            role="fixture", display_name="Fixture", task="Check file names", parent_chat_id="different-chat",
            parent_session_id="parent-session", params={"_taskSeed": seed},
        )
        assert registry.get_task(matched["task"]["id"])["task"]["parentModel"] == "delegating-model"
        assert "parentModel" not in registry.get_task(mismatched["task"]["id"])["task"]
        public = registry.list_tasks(parent_chat_id="parent-chat")["tasks"][0]
        assert public["parentModel"] == "delegating-model"
        assert public["model"] == "role-override"
    finally:
        registry.shutdown()


def test_nested_grandchild_tasks_resolve_root_parent_chat_and_summary_uses_final_report(tmp_path):
    from backend.tasks.subagents import child_terminal_result
    from sub_agent_tasks import summarize_worker_result

    # 1. Completed worker result must carry summaryText / summarize_worker_result must fall back to finalReport.
    terminal = child_terminal_result(
        {"steps": []},
        {"nextStep": "done", "reply": "All 4 outfits fitted and verified in Gesture Manager."},
        "completed",
        execution_worker=True,
    )
    assert terminal["ok"] is True
    assert terminal["summaryText"] == "All 4 outfits fitted and verified in Gesture Manager."
    assert summarize_worker_result({"ok": True, "status": "completed", "finalReport": "Detailed worker report."}) == "Detailed worker report."

    # 2. Legacy grandchildren with empty parentChatId resolve to their root chat via parentSessionId.
    registry = SubAgentTaskRegistry(
        artifact_dir=tmp_path,
        roles=[SubAgentRole(id="fixture", title="Fixture", description="Worker")],
        handlers={"fixture": lambda task, _: {"ok": True, "finalReport": f"Report: {task['task']}"}},
    )
    try:
        worker = registry.create_task(
            role="fixture", display_name="Worker", task="Outer task",
            parent_chat_id="root-chat", parent_session_id="root-session",
            project_path=str(tmp_path), params={},
        )["task"]
        registry._threads[worker["id"]].join(5)
        with registry._lock:
            registry._tasks[worker["id"]].child_session_id = "worker-session"

        grandchild = registry.create_task(
            role="fixture", display_name="Reader", task="Nested read",
            parent_chat_id="", parent_session_id="worker-session",
            project_path=str(tmp_path), params={},
        )["task"]
        registry._threads[grandchild["id"]].join(5)
        with registry._lock:
            registry._tasks[grandchild["id"]].child_session_id = "grandchild-session"

        listed = registry.list_tasks(parent_chat_id="root-chat")["tasks"]
        by_id = {row["id"]: row for row in listed}
        assert worker["id"] in by_id
        assert grandchild["id"] in by_id, "legacy grandchild with empty parentChatId must appear under root chat"
        assert by_id[grandchild["id"]]["parentChatId"] == "root-chat"
        assert by_id[grandchild["id"]]["summary"] == "Report: Nested read"

        detail = registry.get_task(grandchild["id"])["task"]
        assert detail["parentChatId"] == "root-chat"

        sessions = registry.child_turn_sessions("root-chat", "root-session", str(tmp_path))
        assert sessions[worker["id"]] == "worker-session"
        assert sessions[grandchild["id"]] == "grandchild-session"
    finally:
        registry.shutdown()
