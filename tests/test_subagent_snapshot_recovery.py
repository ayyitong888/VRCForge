from backend.notifications.events import publish_sub_agent_task_status

from threading import Event

from fastapi.testclient import TestClient

from backend.transport.http import subagents as subagent_routes
from backend.host import composition as server
from background_goal_runtime import RuntimeLaneBudget
from sub_agent_collaboration_service import SubAgentCollaborationPorts, SubAgentCollaborationService
from sub_agent_delegate import build_sub_agent_roles


def test_subagent_publishes_durable_running_state_before_work_finishes(tmp_path, monkeypatch):
    release = Event()
    started = Event()

    def run_manual_worker(*_):
        started.set()
        assert release.wait(5)
        return {"ok": True, "summaryText": "completed manual worker"}

    events = []
    monkeypatch.setattr(server.EVENT_BUS, "broadcast_from_sync", lambda event, payload: events.append((event, payload)))
    service = SubAgentCollaborationService(SubAgentCollaborationPorts(
        artifact_dir=tmp_path, gateway=None, lane_budget=RuntimeLaneBudget(),
        build_roles=build_sub_agent_roles, build_handlers=lambda _: {"llm_readonly": run_manual_worker},
        task_finished=server.SUB_AGENT_COMPLETION.task_finished,
        task_status_changed=lambda payload: publish_sub_agent_task_status(server.EVENT_BUS.broadcast_from_sync, payload),
    ))
    monkeypatch.setattr(server, "SUB_AGENT_COLLABORATION", service)
    monkeypatch.setattr(subagent_routes, "queries", server.SUB_AGENT_COLLABORATION)
    client = TestClient(server.app)
    try:
        initial = client.post("/api/app/sub-agents", json={
            "role": "llm_readonly", "task": "Review the note.", "parentChatId": "manual-chat",
        }).json()["task"]
        assert started.wait(5)
        running = client.get(f"/api/app/sub-agents/{initial['id']}").json()["task"]
        assert running["status"] == "running"
        assert [payload["status"] for name, payload in events if name == "subAgentTasks"] == ["queued", "running"]
        assert events[-1][1] == {
            "taskId": running["id"], "parentChatId": "manual-chat",
            "parentSessionId": "", "parentTurnId": "", "parentClientTurnId": "",
            "provider": "", "model": "", "providerRoute": {"provider": "", "model": "", "thinkingLevel": ""},
            "status": "running", "revision": running["revision"],
        }
        release.set()
        service._registry._threads[initial["id"]].join(5)
        task = client.get(f"/api/app/sub-agents/{initial['id']}").json()["task"]
        assert task["status"] == "completed", task
        assert [payload["status"] for name, payload in events if name == "subAgentTasks"] == [
            "queued", "running", "completed",
        ]
    finally:
        release.set()
        service.shutdown()
