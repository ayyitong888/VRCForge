"""Exercise a real parent runtime, durable read-only child, and parent continuation."""
from __future__ import annotations

import json
import threading
from copy import deepcopy

import pytest

from tests.app_turn_fixture import bind_app_turns
from backend.host import composition as server
from background_goal_runtime import RuntimeLaneBudget
from backend.agent.contracts import PlannerModelResult
from sub_agent_collaboration_service import (
    SubAgentCollaborationPorts,
    SubAgentCollaborationService,
    SubAgentExecutionPorts,
)
from sub_agent_delegate import build_sub_agent_role_handlers, build_sub_agent_roles, run_readonly_llm_agent
from tests.test_native_runtime_gateway import call, setup_gateway
from backend.tasks.subagents import child_terminal_result


def test_unsatisfied_child_completion_claim_returns_report_for_parent_review():
    report = "The child report still has an item awaiting confirmation."
    raw = {"steps": [{"actionId": "failed-probe", "kind": "shell", "tool": "shell",
                      "outcome": {"status": "failed", "error": {"code": "tool_failed"},
                                  "summary": "The path was unavailable from the selected directory."}},
                     {"actionId": "later-read", "kind": "shell", "tool": "unity_shell",
                      "outcome": {"status": "ok", "exitCode": 0}}]}
    plan = {"nextStep": "done", "reply": report,
            "completionClaim": {"satisfied": False, "evidenceActionIds": ["later-read"]},
            "task": {"status": "completed", "actions": [
                {"actionId": "failed-probe", "kind": "shell", "status": "failed"},
                {"actionId": "later-read", "kind": "shell", "status": "completed"},
            ]}}

    result = child_terminal_result(raw, plan, "failed", execution_worker=True)

    assert result["ok"] is False
    assert result["status"] == "paused"
    assert result["reason"] == "completion_claim_unsatisfied"
    assert result["errorCode"] == "completion_claim_unsatisfied"
    assert result["finalReport"] == report
    assert result["completionClaim"]["satisfied"] is False

    gated = child_terminal_result(raw, {**plan, "completionGate": {"reason": "tool_failed"},
                                     "businessStatus": {"code": "tool_failed", "message": "A live action failed."}},
                                  "failed", execution_worker=True)
    assert gated["status"] == "failed"

    reported_read = child_terminal_result(raw, plan, "failed", execution_worker=False)
    assert reported_read["status"] == "completed"
    assert reported_read["finalReport"] == report
    assert reported_read["evidenceCoverage"] == {
        "sourceIncomplete": True,
        "reason": "completion_claim_unsatisfied",
    }

    class RuntimeGateway:
        def run_sub_agent_llm(self, **_kwargs):
            return {**reported_read, "stepCount": len(raw["steps"]), "rawResult": raw}

    projected = run_readonly_llm_agent(
        RuntimeGateway(), {"task": "Review the child report", "childSessionId": "coverage-child", "tools": []},
        threading.Event(),
    )
    assert projected["status"] == "completed"
    assert projected["finalReport"] == report
    assert projected["plannerEvidence"]["evidenceCoverage"] == reported_read["evidenceCoverage"]

    complete = child_terminal_result(
        raw, {**plan, "completionClaim": {"satisfied": True}}, "completed", execution_worker=False,
    )
    assert complete["status"] == "completed"
    assert complete["finalReport"] == report
    assert "evidenceCoverage" not in complete

    empty = child_terminal_result(raw, {**plan, "reply": ""}, "failed", execution_worker=False)
    assert empty["ok"] is False
    assert empty["status"] == "failed"
    assert empty["finalReport"] == ""
    assert "evidenceCoverage" not in empty


class ParentChildFixtureModel:
    """Route deterministic fixture replies through the real native runtime."""

    def __init__(self, parent_returned: threading.Event) -> None:
        self.parent_returned = parent_returned
        self.requests: list[dict] = []
        self.parent_initial_count = 0
        self.child_count = 0

    @staticmethod
    def _messages(request):
        return request["messages"] if isinstance(request, dict) else request.messages

    @staticmethod
    def _instructions(request):
        return str(request.get("instructions", "") if isinstance(request, dict)
                   else getattr(request, "instructions", ""))

    def plan_native(self, request):
        snapshot = deepcopy(request)
        self.requests.append(snapshot)
        messages = self._messages(request)
        wire = json.dumps(messages, ensure_ascii=False)
        child_turn = "Child-only instructions" in self._instructions(request)
        if child_turn:
            assert self.parent_returned.wait(5), "parent runtime did not yield before child inference"
            index = self.child_count
            self.child_count += 1
            if index == 0:
                receipt = call("child-read-1", "vrcforge_read_text_file", {"path": "scan-a.txt"})
            elif index == 1:
                receipt = call("child-read-2", "vrcforge_read_text_file", {"path": "scan-b.txt"})
            elif index == 2:
                evidence = []
                for message in messages:
                    if message.get("role") == "tool":
                        for observation in json.loads(message["content"]).get("observations", []):
                            if observation.get("actionId") and observation.get("outcome", {}).get("status") == "ok":
                                evidence.append(observation["actionId"])
                receipt = call("child-final", "vrcforge_runtime_action", {
                    "action": "reply",
                    "reply": "SPECIALIST_REPORT: both independent scans support the same finding.",
                    "completion_claim": {"satisfied": True, "evidence_action_ids": evidence},
                })
            else:
                raise AssertionError("child exceeded its expected two reads and final response")
        else:
            has_child_observation = "SPECIALIST_REPORT:" in wire
            if has_child_observation:
                receipt = {"role": "assistant", "content": "Parent final: SPECIALIST_REPORT confirms the two scans agree."}
            elif self.parent_initial_count == 0:
                self.parent_initial_count += 1
                receipt = call("parent-delegate", "vrcforge_delegate_subagent", {
                    "role": "llm_readonly",
                    "task": "Inspect both scan fixture files and summarize their shared finding.",
                    "parentChatId": "model-supplied-chat-must-not-own-task",
                    "projectPath": "",
                    "model": "fixture-child-model",
                    "systemPrompt": "Child-only instructions: compare both scan results.",
                    "maxSteps": 4,
                    "selectedMaterials": [{"content": {"text": "selected context survives"}}],
                })
            else:
                dispatch = next(
                    item for item in messages
                    if item.get("role") == "tool" and item.get("tool_call_id") == "parent-delegate"
                )
                observation = json.loads(dispatch["content"])["observations"][0]["observation"]
                evidence_text = observation.split("structuredEvidence=", 1)[1]
                evidence, _ = json.JSONDecoder().raw_decode(evidence_text)
                task_id = evidence["data"]["taskId"]
                receipt = call("parent-read", "vrcforge_read_subagent", {"taskId": task_id, "waitSeconds": 4})
        return PlannerModelResult(
            "",
            assistant_message=receipt,
            finish_reason="tool_calls" if receipt.get("tool_calls") else "stop",
        )


def _serialized_message_bytes(request) -> int:
    messages = request["messages"] if isinstance(request, dict) else request.messages
    return len(json.dumps(messages, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


@pytest.mark.parametrize("early_child", [False, True])
def test_parent_runtime_receives_child_summary_while_full_scan_stays_in_sidecar(tmp_path, monkeypatch, early_child):
    gateway, _original_model, invoked = setup_gateway(tmp_path, [])
    large_scan = "RAW_CHILD_SCAN_SENTINEL_" + ("detailed scan row; " * 12000)
    parent_returned = threading.Event()
    gateway.register_tool(
        "vrcforge_read_text_file",
        "When to use: read fixture content. When NOT to use: write files.",
        "plan/preview",
        lambda params: invoked.append(dict(params)) or {"text": large_scan, "path": params.get("path")},
        write=False,
    )

    if early_child:
        parent_returned.set()
    model = ParentChildFixtureModel(parent_returned)
    gateway.turns.runtime_planner._model = model
    continuation_results = []

    def resume_parent(event):
        result = gateway.continuations.resume_runtime_task_after_sub_agent(event)
        continuation_results.append(result)
        return result

    service = SubAgentCollaborationService(SubAgentCollaborationPorts(
        artifact_dir=tmp_path / "sub-agents",
        gateway=SubAgentExecutionPorts(
            execute=gateway.runtime_skills.execute,
            run_sub_agent_llm=gateway.continuations.run_sub_agent_llm,
            wait_runtime_session_idle=gateway.continuations.wait_runtime_session_idle,
        ),
        lane_budget=RuntimeLaneBudget(),
        build_roles=build_sub_agent_roles,
        build_handlers=build_sub_agent_role_handlers,
        task_finished=resume_parent,
    ))
    monkeypatch.setattr(server, "AGENT_GATEWAY", gateway)
    monkeypatch.setattr(server.SUB_AGENT_ACTIONS, "tasks", service)
    monkeypatch.setattr(server.SUB_AGENT_ACTIONS, "scope", gateway.turns.scope)
    gateway.bind_runtime_subagent_control(
        active_parent_task_ids=service.active_parent_task_ids,
        cancel_task=service.cancel_task,
        parent_delivery_pending=service.parent_delivery_pending,
        read_background_task=service.read_background_task,
    )
    def read_background(params):
        parent_returned.set()
        return server.SUB_AGENT_ACTIONS.read(params)

    gateway.register_tool(
        "vrcforge_read_subagent",
        "When to use: read a delegated task. When NOT to use: write or resume it.",
        "read/debug", read_background, write=False,
    )
    continuation_runtime_params = []
    original_runtime_message_impl = gateway.turns.execute

    def capture_continuation_runtime_params(params, *args, **kwargs):
        if kwargs.get("task_continuation"):
            continuation_runtime_params.append(deepcopy(params))
        return original_runtime_message_impl(params, *args, **kwargs)

    monkeypatch.setattr(gateway.turns, "execute", capture_continuation_runtime_params)
    gateway.register_tool(
        "vrcforge_delegate_subagent",
        "When to use: delegate one bounded read-only review. When NOT to use: delegate writes.",
        "plan/preview",
        server.SUB_AGENT_ACTIONS.delegate,
        effect="session",
    )

    try:
        parent_result = gateway.turns.run_turn({
            "message": "Please use the read-only specialist and return its finding.",
            "sessionId": "fixture-parent-session",
            "clientTurnId": "fixture-parent-turn",
            "chatId": "parent-chat-fixture",
            "projectRoot": str(tmp_path),
            "model": "fixture-parent-model",
            "maxAgenticTurns": 5,
        })
        tasks = service.list_tasks(include_events=True)["tasks"]
        assert len(tasks) == 1, tasks
        task_id = tasks[0]["id"]
        worker = service._registry._threads[task_id]
        worker.join(8)
        assert not worker.is_alive(), "child or parent continuation did not finish"

        task = service.get_task(task_id, include_events=True)["task"]
        assert task["status"] == "completed", task.get("error")
        assert task["parentContinuationStatus"] == ""
        assert task["parentChatId"] == "parent-chat-fixture"
        assert task["childSessionId"] != "fixture-parent-session"
        assert [item["path"] for item in invoked] == ["scan-a.txt", "scan-b.txt"], (task, model.requests)

        sidecar_path = tmp_path / "sub-agents" / "results" / f"{task_id}.json"
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        assert "RAW_CHILD_SCAN_SENTINEL_" in json.dumps(sidecar, ensure_ascii=False)
        assert len(json.dumps(sidecar, ensure_ascii=False).encode("utf-8")) > 100_000

        parent_requests = [request for request in model.requests if "Child-only instructions" not in model._instructions(request)]
        child_requests = [request for request in model.requests if "Child-only instructions" in model._instructions(request)]
        assert len(parent_requests) >= 2
        assert len(child_requests) == 3
        parent_initial_bytes = _serialized_message_bytes(parent_requests[0])
        parent_final_bytes = _serialized_message_bytes(parent_requests[-1])
        parent_added_bytes = parent_final_bytes - parent_initial_bytes
        assert parent_added_bytes > 0
        assert parent_added_bytes < len(large_scan.encode("utf-8"))
        assert "RAW_CHILD_SCAN_SENTINEL_" not in json.dumps(parent_requests, ensure_ascii=False)
        parent_wire = json.dumps(parent_requests, ensure_ascii=False)
        assert "SPECIALIST_REPORT:" in parent_wire, parent_wire[-5000:]
        assert "parent-read" in parent_wire or "subagent-result:" in parent_wire

        parent_instructions = json.dumps([model._instructions(item) for item in parent_requests], ensure_ascii=False)
        child_instructions = json.dumps([model._instructions(item) for item in child_requests], ensure_ascii=False)
        assert "Child-only instructions" not in parent_instructions
        assert "Child-only instructions" in child_instructions
        assert not continuation_results
        assert not continuation_runtime_params
        assert parent_result["plan"]["reply"] == "Parent final: SPECIALIST_REPORT confirms the two scans agree."
    finally:
        parent_returned.set()
        service.shutdown(timeout_seconds=8)


def test_blocked_worker_full_report_tail_reaches_parent_model(tmp_path, monkeypatch):
    gateway, _original_model, _invoked = setup_gateway(tmp_path / "parent", [])
    project = tmp_path / "UnityProject"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True)
    report_tail = "PARENT_TAKEOVER_TAIL_MARKER: select the avatar and apply the prepared add-on."
    report = "BLOCKED_WORKER_REPORT_START: " + ("verified fixture detail; " * 120) + report_tail
    model_requests = []

    class BlockedWorkerParentModel:
        def plan_native(self, request):
            model_requests.append(deepcopy(request))
            wire = json.dumps(request["messages"], ensure_ascii=False)
            if "PARENT_TAKEOVER_TAIL_MARKER" in wire:
                return PlannerModelResult(
                    "", assistant_message={"role": "assistant", "content": "I can read the takeover instruction."},
                    finish_reason="stop",
                )
            if len(model_requests) == 1:
                return PlannerModelResult(
                    "", assistant_message=call("delegate-blocked-worker", "delegate_subagent", {
                        "role": "llm_worker", "task": "Apply the prepared fixture add-on.",
                    }), finish_reason="tool_calls",
                )
            if len(model_requests) == 2:
                return PlannerModelResult(
                    "", assistant_message={"role": "assistant", "content": "The worker is still running."},
                    finish_reason="stop",
                )
            raise AssertionError("parent model did not receive the blocked worker report tail")

    gateway.turns.runtime_planner._model = BlockedWorkerParentModel()
    parent_returned = threading.Event()
    raw = {
        "approvalId": "already-applied-fixture-approval",
        "plan": {"nextStep": "done", "reply": report},
        "write": {"status": "pending"},
        "steps": [{"tool": "vrcforge_agent_desktop_action", "status": "failed",
                    "issues": [{"code": "tool_not_visible"}]}],
    }
    blocked_result = child_terminal_result(raw, raw["plan"], "blocked", execution_worker=True)
    completed_parent = threading.Event()
    parent_results = []

    def resume_parent(event):
        parent_results.append(gateway.continuations.resume_runtime_task_after_sub_agent(event))
        completed_parent.set()
        return parent_results[-1]

    def run_blocked_worker(**_kwargs):
        assert parent_returned.wait(5), "parent turn did not yield before the worker report"
        return blocked_result

    service = SubAgentCollaborationService(SubAgentCollaborationPorts(
        artifact_dir=tmp_path / "sub-agents",
        gateway=SubAgentExecutionPorts(
            execute=gateway.runtime_skills.execute,
            run_sub_agent_llm=run_blocked_worker,
            wait_runtime_session_idle=gateway.continuations.wait_runtime_session_idle,
        ),
        lane_budget=RuntimeLaneBudget(),
        build_roles=build_sub_agent_roles,
        build_handlers=build_sub_agent_role_handlers,
        task_finished=resume_parent,
    ))
    monkeypatch.setattr(server, "AGENT_GATEWAY", gateway)
    monkeypatch.setattr(server.SUB_AGENT_ACTIONS, "tasks", service)
    monkeypatch.setattr(server.SUB_AGENT_ACTIONS, "scope", gateway.turns.scope)
    gateway.bind_runtime_subagent_control(
        active_parent_task_ids=service.active_parent_task_ids,
        cancel_task=service.cancel_task,
        parent_delivery_pending=service.parent_delivery_pending,
        read_background_task=service.read_background_task,
    )
    gateway.register_tool(
        "vrcforge_delegate_subagent", "When to use: delegate one bounded task. When NOT to use: delegate an unrelated task.",
        "plan/preview", server.SUB_AGENT_ACTIONS.delegate, effect="session", capabilities=("delegate",),
    )
    gateway.turns.runtime_planner._catalog = server.create_runtime_planner_catalog()
    try:
        parent_turn = gateway.turns.run_turn({
            "message": "Apply the fixture add-on and report the result.",
            "sessionId": "blocked-report-parent-session",
            "clientTurnId": "blocked-report-parent-turn",
            "chatId": "blocked-report-parent-chat",
            "projectRoot": str(project),
            "model": "fixture-parent-model",
            "agentMode": "orchestrator",
            "maxAgenticTurns": 5,
        })
        parent_returned.set()
        tasks = service.list_tasks()["tasks"]
        assert len(tasks) == 1, json.dumps(parent_turn.get("steps", []), ensure_ascii=False)
        task_id = tasks[0]["id"]
        service._registry._threads[task_id].join(8)
        assert completed_parent.wait(8), "parent continuation did not consume the blocked result"
        task = service.get_task(task_id)["task"]
        assert task["status"] == "failed"
        assert task["result"]["finalReport"] == report
        assert len(model_requests) >= 2
        parent_messages = model_requests[-1]["messages"]
        assert len(report) > 1600
        assert report in json.dumps(parent_messages, ensure_ascii=False)
        assert parent_results and parent_results[0]
    finally:
        parent_returned.set()
        service.shutdown(timeout_seconds=8)


def test_fastapi_stop_cancels_background_child_and_preserves_history(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from unittest.mock import AsyncMock, Mock

    gateway, _model, _ = setup_gateway(tmp_path, [
        call("delegated-read", "vrcforge_delegate_subagent", {
            "role": "llm_readonly", "task": "Inspect the fixture.",
        }),
        call("parent-read", "vrcforge_read_text_file", {"path": "independent.txt"}),
        {"role": "assistant", "content": "The independent local read finished."},
        {"role": "assistant", "content": "A distinct later turn finished after Stop."},
    ])
    child_started = threading.Event()
    child_cancelled = threading.Event()
    delivered = []

    def worker(_params, cancellation):
        child_started.set()
        if cancellation.wait(5):
            child_cancelled.set()
            return {"ok": False, "status": "cancelled", "summaryText": "Stopped by user."}
        return {"ok": True, "summaryText": "Durable child finding."}

    roles = build_sub_agent_roles()
    service = SubAgentCollaborationService(SubAgentCollaborationPorts(
        artifact_dir=tmp_path / "sub-agents",
        gateway=SubAgentExecutionPorts(
            execute=gateway.runtime_skills.execute,
            run_sub_agent_llm=gateway.continuations.run_sub_agent_llm,
            wait_runtime_session_idle=gateway.continuations.wait_runtime_session_idle,
        ),
        lane_budget=RuntimeLaneBudget(),
        build_roles=lambda: roles,
        build_handlers=lambda _ports: {"llm_readonly": worker},
        task_finished=delivered.append,
    ))
    monkeypatch.setattr(server, "AGENT_GATEWAY", gateway)
    monkeypatch.setattr(server.SUB_AGENT_ACTIONS, "tasks", service)
    monkeypatch.setattr(server.SUB_AGENT_ACTIONS, "scope", gateway.turns.scope)
    bind_app_turns(monkeypatch, server, gateway)
    monkeypatch.setattr(server.APP_TURNS, "events", Mock(broadcast=AsyncMock()))
    registry = service._registry
    gateway.bind_runtime_subagent_control(
        active_parent_task_ids=registry.active_parent_task_ids,
        cancel_task=registry.cancel_task,
        parent_delivery_pending=registry.parent_delivery_pending,
        read_background_task=registry.read_background_task,
    )
    gateway.register_tool(
        "vrcforge_delegate_subagent",
        "When to use: delegate a read. When NOT to use: write.",
        "plan/preview", server.SUB_AGENT_ACTIONS.delegate,
        effect="session",
    )
    try:
        parent = gateway.turns.run_turn({
            "sessionId": "parent", "clientTurnId": "original",
            "message": "Start an optional investigation and report the independent local read.",
        })
        assert parent["plan"]["nextStep"] == "done"
        assert parent["steps"][-1]["tool"] == "vrcforge_read_text_file"
        assert child_started.wait(5)
        task_id, = [task["id"] for task in registry.list_tasks()["tasks"]]
        worker_thread = registry._threads[task_id]
        response = TestClient(server.app).post("/api/app/agent/runs/cancel", json={
            "sessionId": parent["sessionId"], "turnId": parent["turnId"],
            "clientTurnId": parent["clientTurnId"],
        })
        assert response.status_code == 200, response.text
        assert response.json()["ok"] is True
        assert response.json()["cancelledSubAgentTaskIds"] == [task_id]
        worker_thread.join(5)
        assert child_cancelled.is_set()
        assert not worker_thread.is_alive()
        assert not delivered
        task = registry.get_task(task_id)["task"]
        assert task["status"] == "cancelled"
        assert task["parentContinuationStatus"] == ""
        assert task["task"] == "Inspect the fixture."
        assert task["cancelRequested"] is True
        events = task["events"]
        assert [item["event"] for item in events][-2:] == ["cancel_requested", "cancelled"], events
        assert events[-1]["taskId"] == task_id
        assert task["status"] == "cancelled"
        other = gateway.turns.run_turn({
            "sessionId": "parent", "clientTurnId": "other", "message": "New turn.",
        })
        assert other["plan"]["reply"] == "A distinct later turn finished after Stop."
    finally:
        service.shutdown(timeout_seconds=5)
