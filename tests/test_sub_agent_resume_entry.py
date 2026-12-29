from __future__ import annotations

import json
import inspect

import pytest
import time
from contextlib import nullcontext

from backend.host import composition as server
from background_goal_runtime import RuntimeLaneBudget
from fastapi.testclient import TestClient
from backend.agent.contracts import PlannerModelResult, PlannerTurnMetadata
from sub_agent_collaboration_service import (
    SubAgentCollaborationPorts,
    SubAgentCollaborationService,
    SubAgentExecutionPorts,
)
from sub_agent_delegate import build_sub_agent_role_handlers, build_sub_agent_roles
from tests.test_native_runtime_gateway import call, setup_gateway


class RoutedTurn:
    def bind(self, request):
        provider = str(request.get("provider") or "fixture-provider")
        model = str(request.get("model") or "fixture-model")
        return nullcontext(PlannerTurnMetadata(
            native_binding=f"{provider}:{model}", provider=provider, model=model,
        ))


def _build_service(gateway, artifact_dir, task_finished):
    roles = build_sub_agent_roles()
    return SubAgentCollaborationService(SubAgentCollaborationPorts(
        artifact_dir=artifact_dir,
        gateway=SubAgentExecutionPorts(
            execute=gateway.runtime_skills.execute,
            run_sub_agent_llm=gateway.continuations.run_sub_agent_llm,
        ),
        lane_budget=RuntimeLaneBudget(),
        build_roles=lambda: roles,
        build_handlers=lambda ports: build_sub_agent_role_handlers(ports, roles),
        task_finished=task_finished,
    ))


def _wait_completed(service, task_id, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task = service.get_task(task_id)["task"]
        if task["status"] in {"completed", "failed", "cancelled", "interrupted"}:
            return task
        time.sleep(0.01)
    raise AssertionError(f"sub-agent task {task_id} did not complete")


def test_dashboard_composition_binds_both_child_execution_capabilities():
    handler = server.SUB_AGENT_COLLABORATION._registry.handlers["llm_readonly"]
    execution_ports = inspect.getclosurevars(handler).nonlocals["gateway"]

    # Read the actual composition root's bound handler closure. Rebuilding a
    # correct fixture service below must not mask a missing production port.
    assert callable(execution_ports.execute)
    assert callable(execution_ports.run_sub_agent_llm)
    assert execution_ports.execute.__self__ is server.AGENT_GATEWAY.runtime_skills
    assert execution_ports.run_sub_agent_llm.__self__ is server.AGENT_GATEWAY.continuations


def test_dashboard_resume_post_keeps_production_child_runtime_and_drops_old_seed(tmp_path, monkeypatch):
    gateway, _model, _invoked = setup_gateway(tmp_path, [
        {"role": "assistant", "content": "Initial child report."},
        {"role": "assistant", "content": "Resumed child report."},
    ])
    gateway.turns.runtime_planner.turn_scope.binding = RoutedTurn()
    events = []
    service = _build_service(gateway, tmp_path / "sub-agents", events.append)
    monkeypatch.setattr(server.subagent_routes, "queries", service)
    try:
        source = service.create_task(
            role="llm_readonly", task="Original child task", display_name="Manuka",
            parent_session_id="parent-session",
            params={
                "model": "fixture-child-model",
                "provider": "fixture-provider",
                "_taskSeed": {"sessionId": "parent-session", "clientTurnId": "old-parent-turn",
                              "_backgroundRead": True, "keepAlive": True},
            },
        )["task"]
        source_task = _wait_completed(service, source["id"])
        assert source_task["status"] == "completed"
        assert source_task["canResume"] is True
        assert service.read_background_task(
            source["id"], session_id="parent-session", project_path="",
        )["status"] == "completed"
        assert events == []

        with TestClient(server.app) as client:
            response = client.post(
                f"/api/app/sub-agents/{source['id']}/resume",
                json={"task": "Continue from the saved child findings."},
            )
            assert response.status_code == 200, response.text
            resumed = response.json()["task"]
            resumed_task = _wait_completed(service, resumed["id"])

        assert resumed_task["status"] == "completed"
        assert resumed_task["resumeOf"] == source["id"]
        assert resumed_task["childSessionId"] == source_task["childSessionId"]
        assert "_taskSeed" not in service._registry._tasks[resumed["id"]].params
        deadline = time.monotonic() + 2
        while len(events) < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(events) == 0, "HTTP resume must not replay the previous parent continuation seed"
        assert service.read_background_task(
            resumed["id"], session_id="parent-session", project_path="",
        )["status"] == "completed"
    finally:
        service.shutdown(timeout_seconds=5)


class NativeResumeToolModel:
    def __init__(self, source_task_id):
        self.source_task_id = source_task_id
        self.resume_tool_called = False
        self.requests = []

    @staticmethod
    def _messages(request):
        return request["messages"] if isinstance(request, dict) else request.messages

    def plan(self, _prompt):
        raise AssertionError("native fixture should not use the legacy JSON planner")

    def plan_native(self, request):
        self.requests.append(request)
        messages = self._messages(request)
        wire = json.dumps(messages, ensure_ascii=False)
        if "PARENT_RESUME_TOOL_SENTINEL" not in wire:
            assert "CHILD_RESUME_TASK_SENTINEL" in wire
            receipt = {"role": "assistant", "content": "Resumed child report from saved history."}
        elif not self.resume_tool_called:
            self.resume_tool_called = True
            receipt = call("native-resume-call", "vrcforge_resume_subagent", {
                "taskId": self.source_task_id, "thinkingLevel": "low",
                "task": "CHILD_RESUME_TASK_SENTINEL continue the same child.",
            })
        elif "Resumed child report from saved history." in wire:
            receipt = {"role": "assistant", "content": "Parent received the resumed child report."}
        else:
            launch = next(m for m in messages if m.get("tool_call_id") == "native-resume-call")
            observation = json.loads(launch["content"])["observations"][0]["observation"]
            evidence, _ = json.JSONDecoder().raw_decode(observation.split("structuredEvidence=", 1)[1])
            receipt = call("read-resumed", "vrcforge_read_subagent", {
                "taskId": evidence["data"]["taskId"], "waitSeconds": 4,
            })
        return PlannerModelResult(
            "", assistant_message=receipt,
            finish_reason="tool_calls" if receipt.get("tool_calls") else "stop",
        )


@pytest.mark.parametrize("plan_mode", [False, True])
def test_native_resume_uses_explicit_task_without_advertising_prior_inquiries(tmp_path, monkeypatch, plan_mode):
    gateway, _initial_model, _invoked = setup_gateway(tmp_path, [
        {"role": "assistant", "content": "Initial child report."},
    ])
    gateway.turns.runtime_planner.turn_scope.binding = RoutedTurn()
    events = []
    service = _build_service(gateway, tmp_path / "sub-agents", events.append)
    source = service.create_task(
        role="llm_readonly", task="Original child task", display_name="Manuka",
        parent_session_id="parent-session",
        project_path=str(tmp_path),
        params={"model": "fixture-child-model", "provider": "fixture-provider",
                "_taskSeed": {"_backgroundRead": True, "keepAlive": True, "sessionId": "parent-session"}},
    )["task"]
    source_task = _wait_completed(service, source["id"])
    assert source_task["status"] == "completed"
    foreign_project_resume = service.resume_task(
        source["id"], task="Continue in a separate fixture project.",
        task_seed={"sessionId": "parent-session", "projectRoot": str(tmp_path / "other-project")},
    )
    assert foreign_project_resume["ok"] is False
    assert "different parent project" in foreign_project_resume["error"]

    gateway.bind_runtime_subagent_control(
        active_parent_task_ids=service.active_parent_task_ids, cancel_task=service.cancel_task,
        read_background_task=service.read_background_task,
    )
    model = NativeResumeToolModel(source["id"])
    gateway.turns.runtime_planner._model = model
    gateway.register_tool(
        "vrcforge_resume_subagent",
        "When to use: resume an idle child with a new task. When NOT to use: retry a new child.",
        "plan/preview",
        server.SUB_AGENT_ACTIONS.resume,
        effect="session",
    )
    gateway.register_tool("vrcforge_read_subagent", "Read the resumed task.", "read/debug",
                          server.SUB_AGENT_ACTIONS.read, write=False)
    old_gateway = server.AGENT_GATEWAY
    monkeypatch.setattr(server, "AGENT_GATEWAY", gateway)
    monkeypatch.setattr(server.SUB_AGENT_ACTIONS, "tasks", service)
    monkeypatch.setattr(server.SUB_AGENT_ACTIONS, "scope", gateway.turns.scope)
    try:
        parent_result = gateway.turns.run_turn({
            "message": "PARENT_RESUME_TOOL_SENTINEL resume the child with its new question.",
            "sessionId": "parent-session",
            "clientTurnId": "parent-resume-turn",
            "projectRoot": str(tmp_path),
            "model": "fixture-parent-model",
            "maxAgenticTurns": 4,
            "planMode": plan_mode,
        })
        assert parent_result["ok"] is True
        first_request = json.dumps(model._messages(model.requests[0]))
        assert "resumableSubagents" not in first_request
        assert source["id"] not in first_request and "Original child task" not in first_request
        deadline = time.monotonic() + 6
        resumed_task = None
        while time.monotonic() < deadline:
            tasks = service.list_tasks(include_events=True)["tasks"]
            resumed_task = next((item for item in tasks if item.get("resumeOf") == source["id"]), None)
            if resumed_task and resumed_task["status"] in {"completed", "failed", "cancelled"}:
                break
            time.sleep(0.02)
        assert resumed_task is not None, "native resume tool did not create a resumed task"
        assert resumed_task["status"] == "completed", resumed_task
        assert resumed_task["childSessionId"] == source_task["childSessionId"]
        assert resumed_task["thinkingLevel"] == "low"
        assert not events
        assert parent_result["sessionId"] == "parent-session"
        assert parent_result["planMode"] is plan_mode
        assert parent_result["plan"]["nextStep"] == "done"
        assert parent_result["plan"]["reply"] == "Parent received the resumed child report."
        launch, finding = parent_result["plan"]["task"]["actions"]
        assert launch["completionReadActionId"] == finding["actionId"]
        assert finding["childReceipt"] == {"taskId": resumed_task["id"], "status": "completed"}
        assert resumed_task["parentClientTurnId"] == "parent-resume-turn"
        report = service.read_background_task(resumed_task["id"], session_id="parent-session", project_path=str(tmp_path))
        assert report["status"] == "completed" and "Resumed child report" in report["summary"]
    finally:
        service.shutdown(timeout_seconds=6)
        server.AGENT_GATEWAY = old_gateway
