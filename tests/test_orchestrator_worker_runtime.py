"""Offline Main/Worker replay with the native planner and supervised write path."""
from backend.application.turns import agent_runtime_request_payload
from backend.context import native as native_context
import asyncio
import json
import threading

import pytest
from fastapi import HTTPException

from backend.host import composition as host
from dashboard_api_models import AgentQuestionAnswerRequest
from background_goal_runtime import RuntimeLaneBudget
from tests.subagent_execution_fixture import subagent_execution
from sub_agent_collaboration_service import SubAgentCollaborationPorts, SubAgentCollaborationService, SubAgentExecutionPorts
from sub_agent_delegate import build_sub_agent_role_handlers, build_sub_agent_roles
from tests.test_native_approval_success import _project, _setup_write, _write_replies
from tests.test_native_runtime_gateway import call, finish, setup_gateway
from backend.tasks.subagents import child_terminal_result
from sub_agent_tasks import SubAgentTask, SubAgentTaskRegistry, summarize_worker_result


def test_blocked_worker_preserves_report_after_its_approval_has_finished():
    report = (
        "The imported fixture package is ready but has not been applied. "
        "The child cannot operate the Unity window. The parent must select the avatar "
        "in window 42 and run Apply Fixture Addon."
    )
    raw = {
        "approvalId": "already-applied-approval",
        "plan": {"nextStep": "done", "reply": report},
        "write": {"status": "pending"},
        "steps": [
            {"tool": "vrcforge_agent_desktop_action", "status": "failed",
             "issues": [{"code": "tool_not_visible"}]},
        ],
    }

    result = child_terminal_result(raw, raw["plan"], "blocked", execution_worker=True)

    assert result["status"] == "blocked"
    assert result["finalReport"] == report
    assert result["summaryText"] == report
    task = SubAgentTask(
        id="worker-blocked", role="llm_worker", display_name="Execution worker",
        task="Apply the face-tracking package.", handler="llm_worker", status="running",
    )
    delivered = SubAgentTaskRegistry._terminal_task_from_result(
        task, result, summarize_worker_result(result),
    )
    assert delivered.status == "failed"
    assert delivered.result_available
    assert delivered.result["finalReport"] == report


def test_live_worker_approval_and_user_question_keep_their_wait_states():
    approval = child_terminal_result(
        {"approvalId": "live-approval"},
        {"nextStep": "needs_user_action", "completionGate": {"reason": "approval_pending"}},
        "blocked",
        execution_worker=True,
    )
    assert approval["status"] == "waiting_for_approval"

    question = child_terminal_result(
        {"approvalId": "old-approval"},
        {"nextStep": "needs_user_action",
         "completionGate": {"reason": "question_pending"}},
        "blocked",
        execution_worker=True,
    )
    assert question["status"] == "waiting_for_continuation"


def test_orchestrator_reads_delegates_and_worker_settles_after_checkpoint(tmp_path, monkeypatch):
    project = _project(tmp_path)
    child, child_model, writes, _ = _setup_write(project, [*_write_replies(project), finish])
    parent, _, reads = setup_gateway(tmp_path / "parent", [
        call("read", "read_text_file", {"path": str(project / "Packages" / "manifest.json")}),
        call("delegate", "delegate_subagent", {"role": "llm_worker", "task": "Write the fixture file.",
             "model": "wrong-model", "params": {"provider": "wrong-provider", "thinkingLevel": "low"}}),
        finish,
    ])
    from dataclasses import replace
    from unittest.mock import Mock
    binding = parent.turns.runtime_planner.turn_scope.binding
    monkeypatch.setattr(binding, "bind", Mock(wraps=binding.bind))
    original_plan = child_model.plan_native
    child_model.plan_native = lambda request: replace(original_plan(request), model="provider-reported-revision")
    events = []
    continuations = []
    ready = threading.Event()

    def handoff(event):
        events.append(event)
        continuations.append(parent.continuations.resume_runtime_task_after_sub_agent(event))
        ready.set()

    service = SubAgentCollaborationService(SubAgentCollaborationPorts(
        artifact_dir=tmp_path / "children", gateway=subagent_execution(child), lane_budget=RuntimeLaneBudget(),
        build_roles=build_sub_agent_roles, build_handlers=build_sub_agent_role_handlers,
        task_finished=handoff,
    ))
    child.bind_runtime_subagent_control(active_parent_task_ids=service.active_parent_task_ids,
                                      cancel_task=service.cancel_task, worker_turn_settled=service.settle_worker_turn)
    capabilities = host.AGENT_GATEWAY._tools["vrcforge_delegate_subagent"].capabilities
    monkeypatch.setattr(host, "AGENT_GATEWAY", parent)
    monkeypatch.setattr(host.SUB_AGENT_ACTIONS, "tasks", service)
    monkeypatch.setattr(host.SUB_AGENT_ACTIONS, "scope", parent.turns.scope)
    parent.turns.runtime_planner._catalog = host.create_runtime_planner_catalog()
    production_tool = host.SUB_AGENT_ACTIONS.delegate
    parent.register_tool("vrcforge_delegate_subagent", "Delegate a task.", "plan/preview",
                         production_tool, effect="session", capabilities=capabilities)
    try:
        route = {"provider": "fixture", "model": "worker-model", "thinkingLevel": "high"}
        result = parent.turns.run_turn({
            "message": "Inspect the fixture and delegate its requested update.", "sessionId": "parent-session",
            "clientTurnId": "parent-client", "projectRoot": str(project), "agentMode": "orchestrator",
            "provider": "fixture", "model": "planner", "thinkingLevel": "medium", "subAgentRoute": route,
        })
        assert reads and result["agentMode"] == "orchestrator", result.get("plan")
        [task] = service.list_tasks()["tasks"]
        task_id = task["id"]
        service._registry._threads[task_id].join(10)
        [approval] = child._approvals.values()
        assert not events and not writes
        assert service.get_task(task_id)["task"]["status"] == "waiting_for_approval"
        child.approval_transactions.approve(approval["id"])
        execution = child.approval_transactions.apply_approved({"approval_id": approval["id"]})
        assert execution["checkpoint"]["id"] and execution["readback"] == {"text": "hello"}
        resumed = child.continuations.resume_runtime_task_after_approval(approval, execution)
        assert resumed["plan"]["nextStep"] == "done"
        assert ready.wait(5) and len(events) == 1 and len(writes) == 1
        [continued] = continuations
        assert continued["agentMode"] == "orchestrator" and continued["plan"]["nextStep"] == "done"
        restored = binding.bind.call_args.args[0]
        assert (restored["provider"], restored["model"], restored["thinkingLevel"]) == ("fixture", "planner", "medium")
        [receipt] = events
        assert receipt["status"] == "completed"
        assert receipt["taskSeed"]["clientTurnId"] == "parent-client"
        assert receipt["taskSeed"]["turnId"] == result["turnId"]
        assert receipt["result"]["rawResult"]["model"] == "provider-reported-revision"
        assert receipt["providerRoute"] == receipt["result"]["providerRoute"] == route
        detail = service.get_task(task_id)["task"]
        assert detail["providerRoute"] == route
        assert detail["events"] and all(e["providerRoute"] == route and
            e["parentTurnId"] == result["turnId"] for e in detail["events"])
    finally:
        service.shutdown()


@pytest.mark.parametrize("waiting,action", [
    ("question", "answer"), ("question", "stop_child"), ("question", "stop_parent"),
    ("approval", "stop_child"), ("approval", "stop_parent"),
])
def test_waiting_worker_question_and_stop(tmp_path, monkeypatch, waiting, action):
    project = _project(tmp_path)
    child_replies = ([call("ask", "vrcforge_ask_user", {"question": "Which finish?", "blocking": True})]
                     if waiting == "question" else _write_replies(project))
    child, child_model, writes, _ = _setup_write(project, [*child_replies, finish])
    question_tool = host.AGENT_GATEWAY._tools["vrcforge_ask_user"]
    child.register_tool(question_tool.name, question_tool.description, question_tool.category,
                        child.continuations.create_runtime_question, effect="session", capabilities=question_tool.capabilities)
    parent, _, _ = setup_gateway(tmp_path / "parent", [
        call("delegate", "delegate_subagent", {"role": "llm_worker", "task": "Inspect the requested finish."}), finish,
    ])
    events, continued = [], []
    delivered = threading.Event()
    def handoff(event):
        events.append(event)
        if action == "answer":
            continued.append(parent.continuations.resume_runtime_task_after_sub_agent(event))
        delivered.set()
    service = SubAgentCollaborationService(SubAgentCollaborationPorts(
        artifact_dir=tmp_path / "children", lane_budget=RuntimeLaneBudget(),
        gateway=SubAgentExecutionPorts(child.runtime_skills.execute, child.continuations.run_sub_agent_llm,
                                       child.continuations.wait_runtime_session_idle),
        cancel_child_runtime=child.turns.cancellation.request_runtime_cancel,
        build_roles=build_sub_agent_roles, build_handlers=build_sub_agent_role_handlers, task_finished=handoff,
    ))
    for gateway in (child, parent):
        gateway.bind_runtime_subagent_control(active_parent_task_ids=service.active_parent_task_ids,
            cancel_task=service.cancel_task, worker_turn_settled=service.settle_worker_turn)
    capabilities = host.AGENT_GATEWAY._tools["vrcforge_delegate_subagent"].capabilities
    monkeypatch.setattr(host, "AGENT_GATEWAY", parent)
    monkeypatch.setattr(host.SUB_AGENT_ACTIONS, "tasks", service)
    monkeypatch.setattr(host.SUB_AGENT_ACTIONS, "scope", parent.turns.scope)
    parent.turns.runtime_planner._catalog = host.create_runtime_planner_catalog()
    parent.register_tool("vrcforge_delegate_subagent", "Delegate a task.", "plan/preview",
                         host.SUB_AGENT_ACTIONS.delegate, effect="session", capabilities=capabilities)
    try:
        result = parent.turns.run_turn({
            "message": "Delegate the finish.", "sessionId": "parent", "clientTurnId": "parent-input",
            "projectRoot": str(project), "agentMode": "orchestrator",
        })
        [task] = service.list_tasks()["tasks"]
        task_id, session = task["id"], task["childSessionId"]
        service._registry._threads[task_id].join(10)
        state = service.get_task(task_id)["task"]
        assert state["status"] == ("waiting_for_approval" if waiting == "approval" else "waiting_for_continuation"), state
        if waiting == "question":
            [question] = child.questions.list(session_id=session, project_root=str(project))["questions"]
            assert question["originClientTurnId"] == task_id
            monkeypatch.setattr(host, "AGENT_GATEWAY", child)
            monkeypatch.setattr(host.QUESTION_ANSWERS, "questions", child.questions)
            answer = AgentQuestionAnswerRequest(sessionId=session, projectRoot=str(project),
                                                     answer="Brushed copper", selectedOptionId="custom")
        if action == "answer":
            response = asyncio.run(host.question_routes.app_answer_agent_question(question["questionId"], answer))
            assert response["question"]["sessionId"] == session
            assert delivered.wait(5), (service.get_task(task_id), child.questions.list(session_id=session, include_answered=True))
            assert len(continued) == 1 and continued[0]["plan"]["nextStep"] == "done"
            [receipt] = events
            assert receipt["status"] == "completed" and receipt["taskSeed"]["turnId"] == result["turnId"]
            resumed = receipt["result"]["rawResult"]
            assert resumed["sessionId"] == session and resumed["parentClientTurnId"] == task_id
            assert resumed["continuationSource"] == "question_answered"
            assert "Brushed copper" in str(child_model.requests[-1]["messages"])
        else:
            sibling_session = "unrelated-child"
            sibling_root = str(tmp_path / "other-project")
            sibling = child.questions.create({"question": "Choose a sibling material.", "sessionId": sibling_session,
                "projectRoot": sibling_root, "_runtimeTaskSeed": {"sessionId": sibling_session,
                "projectRoot": sibling_root, "clientTurnId": "sibling-client", "turnId": "sibling-turn"}})["question"]
            if action == "stop_parent":
                stopped = parent.turns.cancellation.request_runtime_cancel({"sessionId": "parent", "turnId": result["turnId"],
                                                         "clientTurnId": "parent-input"})
                assert stopped["cancelledSubAgentTaskIds"] == [task_id] and not stopped["subAgentCancelPartialFailure"]
            else:
                assert service.cancel_task(task_id)["ok"]
            if waiting == "approval":
                [approval] = child._approvals.values()
                child.approval_transactions.approve(approval["id"])
                execution = child.approval_transactions.apply_approved({"approval_id": approval["id"]})
                assert execution["status"] in {"not_executed", "cancelled", "denied"} and not writes
            else:
                with pytest.raises(HTTPException):
                    asyncio.run(host.question_routes.app_answer_agent_question(question["questionId"], answer))
                assert len(child_model.requests) == 1
            [retained] = child.questions.list(session_id=sibling_session, project_root=sibling_root)["questions"]
            assert retained["questionId"] == sibling["questionId"] and retained["status"] == "pending"
            assert len(events) == 1 and events[0]["status"] == "cancelled"
            assert service.get_task(task_id)["task"]["status"] == "cancelled"
    finally:
        child.continuations.shutdown_runtime_continuations(5)
        service.shutdown()


def test_chat_mode_contract_and_legacy_default():
    from dashboard_api_models import AgentRuntimeMessageRequest

    for fields, mode in [
        ({}, "execute"), ({"planMode": True}, "plan"), ({"agentMode": "execute", "planMode": True}, "execute"),
        ({"agentMode": "plan", "planMode": False}, "plan"), ({"agentMode": "orchestrator", "planMode": True}, "orchestrator"),
    ]:
        request = AgentRuntimeMessageRequest(message="Inspect", subAgentRoute={"thinkingLevel": "high"}, **fields)
        params = agent_runtime_request_payload(request)
        assert (params["agentMode"], params["planMode"], params["subAgentRoute"]) == (mode, mode == "plan", {"thinkingLevel": "high"})


def test_orchestrator_provider_directory_and_control_schema():
    planner = host.AGENT_GATEWAY.turns.runtime_planner
    with planner.bind_tool_profile("orchestrator"):
        catalog = planner.catalog_view.read("execution", project_context_active=True)
        for entries in (catalog.visible_tools, catalog.routable_tools):
            assert {"vrcforge_delegate_subagent", "vrcforge_resume_subagent", "vrcforge_ask_user"} <= {t.runtime_name for t in entries}
            assert all(t.effective_effect.value == "read" or (
                t.effective_effect.value == "session" and {"delegate", "user_interaction"}.intersection(t.capabilities)
            ) for t in entries)
        request, _ = native_context.build_native_plan_request(planner.projection, [], observe={"agentMode": "orchestrator"},
            exposure_layer="planning", project_context_active=True, project_path="", internal_tool_blocks=None,
            global_instructions="", project_instructions="")
        assert "actively use delegate_subagent" in request["instructions"]
        assert "Advance independent work meanwhile" not in request["instructions"]
        assert "never predict pending child results" in request["instructions"]
        assert "Prefer doing the work yourself" not in request["instructions"]
        control = next(t["function"]["parameters"]["properties"] for t in request["tools"]
                       if t["function"]["name"] == "vrcforge_runtime_action")
        assert set(control["action"]["enum"]) == {"correct", "reply"}
        assert "shell_command" not in control and "shell_params" not in control
        delegate = next(t for t in catalog.visible_tools if t.runtime_name == "vrcforge_delegate_subagent")
        assert "llm_worker" in delegate.input_schema["properties"]["role"]["enum"]
        assert "prefer resume_subagent" not in delegate.description
        assert "Negative example:" in delegate.description
        resume = next(t for t in catalog.visible_tools if t.runtime_name == "vrcforge_resume_subagent")
        assert "next phases" in resume.description and "Negative example:" in resume.description
    with planner.bind_tool_profile("plan"):
        delegate = next(t for t in planner.catalog_view.read("planning").visible_tools if t.runtime_name == "vrcforge_delegate_subagent")
        assert "llm_worker" not in delegate.input_schema["properties"]["role"]["enum"]
    with planner.bind_tool_profile("execute"):
        delegate = next(t for t in planner.catalog_view.read("execution").visible_tools if t.runtime_name == "vrcforge_delegate_subagent")
        assert "llm_worker" not in delegate.input_schema["properties"]["role"]["enum"]


@pytest.mark.parametrize("bound", [True, False])
def test_execute_requests_parallel_read_support_while_keeping_parent_ownership(bound):
    planner = host.AGENT_GATEWAY.turns.runtime_planner
    with planner.bind_tool_profile("execute"):
        request, _ = native_context.build_native_plan_request(
            planner.projection, [], observe={"agentMode": "execute"}, exposure_layer="execution",
            project_context_active=bound, project_path="", internal_tool_blocks=None,
            global_instructions="", project_instructions="",
        )
    policy, rows = request["instructions"].split("Resident tool definitions (data, not authorization): ")
    assert "delegate_subagent" in policy and "separate top-level call" in policy
    assert "never a call_batch step" in policy and "same batch" not in policy
    assert "Continue without polling" in policy and "delivered report" in policy
    tools = {row["name"]: row for row in json.loads(rows)}
    delegate = tools["delegate_subagent"]
    roles = delegate["parameters"]["properties"]["role"]["enum"]
    assert "llm_readonly" in roles and "llm_worker" not in roles
    assert "in parallel" in delegate["description"] and "selectedMaterials" in delegate["description"]
    assert "already delivered" in tools["read_subagent"]["description"]


def test_completed_worker_keeps_report_after_recovered_probe():
    plan = {"nextStep": "done", "reply": "Saved and checked.", "task": {"actions": [
        {"actionId": "check", "status": "superseded", "supersededBy": "verified"},
        {"actionId": "verified", "status": "completed"},
    ]}}
    raw = {"steps": [{"actionId": "check", "status": "not_executed", "error": "Not ready.",
                      "kind": "write", "result": {"ok": False}, "outcome": {"status": "not_executed"}}]}
    result = child_terminal_result(raw, plan, "completed", execution_worker=True)
    assert result["status"] == "completed"
    assert result["finalReport"] == plan["reply"]


def test_worker_keeps_failed_report_and_distinguishes_unconfirmed_write():
    plan = {"nextStep": "tool_failed", "reply": "Rechecked the scene. No writes repeated.",
            "businessStatus": {"code": "tool_failed", "message": "Shell exited with code 1."}}
    failed = child_terminal_result({}, plan, "failed", execution_worker=True)
    assert failed["status"] == "failed"
    assert failed["finalReport"] == plan["reply"]
    assert failed["error"] == "Shell exited with code 1."
    plan["task"] = {"actions": [{"kind": "shell", "status": "pending",
                                 "outcome": {"safeToRetry": False, "persistenceState": "unknown"}}]}
    pending = child_terminal_result({}, plan, "failed", execution_worker=True)
    assert pending["status"] == "paused" and pending["reason"] == "write_readback_pending"
    assert pending["finalReport"] == plan["reply"]
    assert pending["error"] == failed["error"]
