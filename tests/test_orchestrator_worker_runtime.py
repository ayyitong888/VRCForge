"""Offline Main/Worker replay with the native planner and supervised write path."""
import threading

import dashboard_server as host
from background_goal_runtime import RuntimeLaneBudget
from sub_agent_collaboration_service import SubAgentCollaborationPorts, SubAgentCollaborationService
from sub_agent_delegate import build_sub_agent_role_handlers, build_sub_agent_roles
from tests.test_native_approval_success import _project, _setup_write, _write_replies
from tests.test_native_runtime_gateway import call, finish, setup_gateway


def test_orchestrator_reads_delegates_and_worker_settles_after_checkpoint(tmp_path, monkeypatch):
    project = _project(tmp_path)
    child, child_model, writes, _ = _setup_write(project, [*_write_replies(project), finish])
    parent, _, reads = setup_gateway(tmp_path / "parent", [
        call("read", "read_text_file", {"path": str(project / "Packages" / "manifest.json")}),
        call("delegate", "delegate_subagent", {"role": "llm_worker", "task": "Write the fixture file."}),
        finish,
    ])
    from dataclasses import replace
    original_plan = child_model.plan_native
    child_model.plan_native = lambda request: replace(original_plan(request), model="provider-reported-revision")
    events = []
    continuations = []
    ready = threading.Event()

    def handoff(event):
        events.append(event)
        continuations.append(parent.resume_runtime_task_after_sub_agent(event))
        ready.set()

    service = SubAgentCollaborationService(SubAgentCollaborationPorts(
        artifact_dir=tmp_path / "children", gateway=child, lane_budget=RuntimeLaneBudget(),
        build_roles=build_sub_agent_roles, build_handlers=build_sub_agent_role_handlers,
        task_finished=handoff,
    ))
    child.bind_runtime_subagent_control(active_parent_task_ids=service.active_parent_task_ids,
                                      cancel_task=service.cancel_task, worker_turn_settled=service.settle_worker_turn)
    capabilities = host.AGENT_GATEWAY._tools["vrcforge_delegate_subagent"].capabilities
    monkeypatch.setattr(host, "AGENT_GATEWAY", parent)
    monkeypatch.setattr(host, "SUB_AGENT_COLLABORATION", service)
    parent.runtime_planner._catalog = host._RuntimePlannerCatalog()
    production_tool = host.delegate_sub_agent_runtime
    parent.register_tool("vrcforge_delegate_subagent", "Delegate a task.", "plan/preview",
                         production_tool, effect="session", capabilities=capabilities)
    try:
        route = {"provider": "fixture", "model": "worker-model", "thinkingLevel": "high"}
        result = parent.runtime_message({
            "message": "Inspect the fixture and delegate its requested update.", "sessionId": "parent-session",
            "clientTurnId": "parent-client", "projectRoot": str(project), "agentMode": "orchestrator",
            "subAgentRoute": route,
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
        resumed = child.resume_runtime_task_after_approval(approval, execution)
        assert resumed["plan"]["nextStep"] == "done"
        assert ready.wait(5) and len(events) == 1 and len(writes) == 1
        [continued] = continuations
        assert continued["agentMode"] == "orchestrator" and continued["plan"]["nextStep"] == "done"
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

def test_chat_mode_contract_and_legacy_default():
    from dashboard_api_models import AgentRuntimeMessageRequest

    for fields, mode in [
        ({}, "execute"), ({"planMode": True}, "plan"), ({"agentMode": "execute", "planMode": True}, "execute"),
        ({"agentMode": "plan", "planMode": False}, "plan"), ({"agentMode": "orchestrator", "planMode": True}, "orchestrator"),
    ]:
        request = AgentRuntimeMessageRequest(message="Inspect", subAgentRoute={"thinkingLevel": "high"}, **fields)
        params = host.agent_runtime_request_payload(request)
        assert (params["agentMode"], params["planMode"], params["subAgentRoute"]) == (mode, mode == "plan", {"thinkingLevel": "high"})


def test_orchestrator_provider_directory_and_control_schema():
    planner = host.AGENT_GATEWAY.runtime_planner
    with planner.bind_tool_profile("orchestrator"):
        catalog = planner.scoped_catalog("execution", project_context_active=True)
        for entries in (catalog.visible_tools, catalog.routable_tools):
            assert {"vrcforge_delegate_subagent", "vrcforge_resume_subagent", "vrcforge_ask_user"} <= {t.runtime_name for t in entries}
            assert all(t.effective_effect.value == "read" or (
                t.effective_effect.value == "session" and {"delegate", "user_interaction"}.intersection(t.capabilities)
            ) for t in entries)
        request, _ = planner._build_native_plan_request([], observe={"agentMode": "orchestrator"},
            exposure_layer="planning", project_context_active=True, project_path="", internal_tool_blocks=None,
            global_instructions="", project_instructions="")
        control = next(t["function"]["parameters"]["properties"] for t in request["tools"]
                       if t["function"]["name"] == "vrcforge_runtime_action")
        assert set(control["action"]["enum"]) == {"correct", "reply"}
        assert "shell_command" not in control and "shell_params" not in control
        delegate = next(t for t in catalog.visible_tools if t.runtime_name == "vrcforge_delegate_subagent")
        assert "llm_worker" in delegate.input_schema["properties"]["role"]["enum"]
    with planner.bind_tool_profile("plan"):
        delegate = next(t for t in planner.scoped_catalog("planning").visible_tools if t.runtime_name == "vrcforge_delegate_subagent")
        assert "llm_worker" not in delegate.input_schema["properties"]["role"]["enum"]
