"""Real CU handlers with isolated files and no connected desktop bridge."""
from contextlib import nullcontext
import json

import pytest

from agent_gateway import AgentGateway, AgentGatewayError
from agent_approval_policy import mandatory_write_confirmation
from desktop_worker import EmbeddedDesktopWorker


def owned_turn(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.ensure_config()
    config.enabled = True
    config.developer_options_enabled = True
    config.computer_use_enabled = True
    gateway.save_config(config)
    scope = {"sessionId": "owned-session", "clientTurnId": "owned-client", "projectRoot": str(tmp_path / "ProjectA")}
    grant = gateway.desktop.issue_computer_use_turn_grant(scope)
    return gateway, {**scope, "_computerUseRequested": True, "_computerUseGrantId": grant["grantId"]}


def foreground_unity_turn(tmp_path, monkeypatch):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    project = tmp_path / "ProjectA"
    settings = project / "ProjectSettings"
    settings.mkdir(parents=True)
    (project / "Assets").mkdir()
    (project / "Packages").mkdir()
    (settings / "ProjectVersion.txt").write_text("m_EditorVersion: 2022.3.22f1\n", encoding="utf-8")
    monkeypatch.setattr(EmbeddedDesktopWorker, "available", property(lambda self: True))
    monkeypatch.setattr("desktop_computer_use_service.resolve_unity_project_process_id", lambda root: 372)
    return gateway, {"sessionId": "owner", "clientTurnId": "turn-1", "projectPath": str(project), "_projectType": "unity"}


@pytest.mark.parametrize(("foreground", "plan_mode", "visible"), [(True, False, True), (True, True, False), (False, False, False)])
def test_unity_desktop_visibility_is_host_owned_without_developer_setup(tmp_path, monkeypatch, foreground, plan_mode, visible):
    import dashboard_server
    from runtime_planner_service import RuntimePlannerService

    gateway, turn = foreground_unity_turn(tmp_path, monkeypatch)
    monkeypatch.setattr(dashboard_server, "AGENT_GATEWAY", gateway)
    dashboard_server.register_agent_gateway_tools()
    monkeypatch.setattr(dashboard_server, "_RUNTIME_PROFILED_TOOL_REGISTRY", dashboard_server._build_runtime_profiled_tool_registry())
    config = gateway.ensure_config()
    assert config.developer_options_enabled is False
    assert config.computer_use_enabled is False
    with gateway.desktop.runtime_turn_context({**turn, "planMode": plan_mode}, desktop_foreground=foreground):
        assert gateway.desktop.computer_use_model_invocable(config) is visible
        layer = "planning" if plan_mode else "execution"
        catalog = dashboard_server._RuntimePlannerCatalog().read(layer, project_context_active=True)
        _, default_tools = RuntimePlannerService._select_plan_tools(catalog, ["core"], {}, project_context_active=True)
        assert any(tool.name == "agent_desktop_action" for tool in default_tools) is visible
    assert gateway.desktop.computer_use_model_invocable(config) is False


def test_unity_observation_routes_only_to_bound_editor_and_input_requires_confirmation(tmp_path, monkeypatch):
    gateway, turn = foreground_unity_turn(tmp_path, monkeypatch)
    with gateway.desktop.runtime_turn_context(turn, desktop_foreground=True):
        gateway.desktop.bind_runtime_identity(session_id="owner", turn_id="internal-turn-1", client_turn_id="turn-1")
        observed = gateway.desktop.request_turn_authorized_desktop_action_and_wait({
            "action": "computer_use", "params": {"operation": "list_windows"}, "waitForCompletion": False,
        })
        assert observed["event"]["requiredUnityProcessId"] == 372
        for operation in ("click", "list_apps", "launch_app"):
            with pytest.raises(AgentGatewayError) as denied:
                gateway.desktop.request_turn_authorized_desktop_action_and_wait({
                    "action": "computer_use", "params": {"operation": operation},
                })
            assert denied.value.status_code == 403
        prepared, preview = gateway.desktop.prepare_unity_desktop_input({
            "action": "computer_use", "prompt": "Open the visible preview menu",
            "params": {"operation": "click", "windowHandle": 101, "screenshotId": "screen-1", "x": 14, "y": 21},
            "unityProcessId": 999,
        })
    assert prepared["unityProcessId"] == 372
    assert prepared["turnId"] == "internal-turn-1"
    assert prepared["params"]["screenshotId"] == "screen-1"
    assert preview["summary"] == "Open the visible preview menu"
    assert mandatory_write_confirmation("vrcforge_apply_unity_desktop_input", True, "exact action") == ("exact action", False)
    monkeypatch.setattr("desktop_computer_use_service.resolve_unity_project_process_id", lambda root: 373)
    with pytest.raises(AgentGatewayError, match="Editor changed"):
        gateway.desktop.apply_unity_desktop_input(prepared)


def test_registered_unity_input_requests_manual_approval_in_full_permission(tmp_path, monkeypatch):
    import dashboard_server

    gateway, turn = foreground_unity_turn(tmp_path, monkeypatch)
    monkeypatch.setattr(dashboard_server, "AGENT_GATEWAY", gateway)
    dashboard_server.register_agent_gateway_tools()
    config = gateway.ensure_config()
    config.execution_mode = "roslyn_full_auto"
    gateway.save_config(config)
    request = {
        "action": "computer_use", "prompt": "Open the Unity Inspector menu",
        "params": {"operation": "click", "windowHandle": 101, "screenshotId": "screen-1", "x": 14, "y": 21},
    }
    with gateway.desktop.runtime_turn_context(turn, desktop_foreground=True):
        gateway.desktop.bind_runtime_identity(session_id="owner", turn_id="internal-turn-1", client_turn_id="turn-1")
        result = gateway._tools["vrcforge_agent_desktop_action"].handler(request)
    assert result["approval"]["status"] == "pending"
    assert result["approval"]["targetTool"] == "vrcforge_apply_unity_desktop_input"
    assert result["approval"]["arguments"]["unityProcessId"] == 372
    assert not gateway.desktop.desktop_action_log_path.exists()


@pytest.mark.parametrize("operation", ["list_windows", "click"])
def test_native_desktop_observation_completes_and_input_links_approval(tmp_path, monkeypatch, operation):
    import dashboard_server
    from runtime_planner_service import RuntimePlannerService
    from tests.test_native_runtime_gateway import NativeModel, NativeTurn, call, finish

    gateway, turn = foreground_unity_turn(tmp_path, monkeypatch)
    monkeypatch.setattr(dashboard_server, "AGENT_GATEWAY", gateway)
    monkeypatch.setattr(dashboard_server, "prepare_unity_checkpoint_sync", lambda _root: {"ok": True})
    dashboard_server.register_agent_gateway_tools()
    monkeypatch.setattr(dashboard_server, "_RUNTIME_PROFILED_TOOL_REGISTRY", dashboard_server._build_runtime_profiled_tool_registry())
    params = {"operation": operation}
    if operation == "click":
        params.update(windowHandle=101, screenshotId="screen-1", x=14, y=21)
    arguments = {"action": "computer_use", "params": params, "prompt": "Open the current Unity menu"}
    delivered_inputs = []
    observations = []

    def dispatch_input(request, **scope):
        assert scope["approved_unity_input"] is True
        assert scope["required_unity_process_id"] == 372
        assert request["params"].items() >= params.items()
        delivered_inputs.append(request["params"]["operation"])
        return {"status": "completed", "result": {"operation": "click", "windowHandle": 101}}

    def observe_window(request):
        observations.append(request["params"]["operation"])
        if operation == "click":
            assert delivered_inputs == ["click"]
            assert gateway.desktop.computer_use_model_invocable()
        return {"ok": True, "status": "completed", "result": {"operation": "list_windows", "count": 1,
                                                               "windows": [{"windowHandle": 101, "processId": 372}]}}

    def readback_after_approval(request):
        receipt, = [json.loads(item["content"]) for item in request["messages"] if item.get("tool_call_id") == "desktop-1"]
        if receipt.get("status") != "completed":
            return {"role": "assistant", "content": "Waiting for the Unity approval."}
        return call("desktop-readback", "agent_desktop_action", {
            "action": "computer_use", "params": {"operation": "list_windows"}, "prompt": "Verify the Unity menu",
        })

    replies = [call("desktop-1", "agent_desktop_action", arguments)]
    if operation == "click":
        replies.append(readback_after_approval)
    model = NativeModel([*replies, finish])
    gateway.bind_runtime_planner(RuntimePlannerService(
        catalog=dashboard_server._RuntimePlannerCatalog(), desktop=dashboard_server._RuntimePlannerDesktopObservation(),
        model=model, turn=NativeTurn(),
    ))
    monkeypatch.setattr(gateway.desktop, "request_desktop_action", dispatch_input)
    monkeypatch.setattr(gateway.desktop, "_wait_for_desktop_action_payload", lambda payload, _request: payload)
    monkeypatch.setattr(gateway.desktop, "request_turn_authorized_desktop_action_and_wait", observe_window)
    message = "Use the current Unity window"
    result = gateway.runtime_message({**turn, "message": message, "_humanUserMessageSource": {
        "source": "app_user_message", "sessionId": turn["sessionId"], "clientTurnId": turn["clientTurnId"],
        "projectRoot": turn["projectPath"], "message": message,
    }}, desktop_foreground=True)
    assert result["steps"][0]["kind"] == "skill", result["steps"][0]
    if operation == "list_windows":
        assert result["plan"]["nextStep"] == "done"
        assert result["task"]["status"] == "completed"
    else:
        approval_id = result["approval_id"]
        approval = gateway._approvals[approval_id]
        assert approval["status"] == "pending"
        assert approval["targetTool"] == "vrcforge_apply_unity_desktop_input"
        assert approval["arguments"]["userInstruction"] == message
        assert approval["taskContext"]["tool"] == "vrcforge_agent_desktop_action"
        assert approval["taskContext"]["_nativeConversation"]["messages"][-1]["tool_calls"][0]["id"] == "desktop-1"
        calls_before_approval = len(model.requests)
        assert not delivered_inputs and not observations
        gateway.approval_transactions.approve(approval_id)
        applied = gateway.approval_transactions.apply_approved({"approval_id": approval_id})
        assert applied["status"] == "applied", applied
        resumed = gateway.resume_runtime_task_after_approval(approval, applied)
        assert resumed["plan"]["nextStep"] == "done", resumed["steps"]
        assert calls_before_approval == 1
        assert result["steps"][0]["status"] == "approval_pending"
        assert result["steps"][0]["outcome"]["status"] == "needs_user_action"
        assert gateway.resume_runtime_task_after_approval(approval, applied) is None
        assert len(model.requests) == 3
        assert delivered_inputs == ["click"]
        assert observations == ["list_windows"]
        assert [item["tool_call_id"] for item in model.requests[-1]["messages"] if item["role"] == "tool"] == [
            "desktop-1", "desktop-readback",
        ]


def test_approved_unity_input_resumes_the_scoped_desktop_tool_for_readback(tmp_path, monkeypatch):
    gateway, turn = foreground_unity_turn(tmp_path, monkeypatch)
    original_instruction = "Open the Inspector menu and verify it is visible"
    context = {
        "objective": original_instruction, "sessionId": "owner", "clientTurnId": "turn-1",
        "projectRoot": turn["projectPath"], "continueAfterApproval": True,
    }
    monkeypatch.setattr(type(gateway.approval_transactions), "get_trusted_task_context", lambda _self, _id: context)
    monkeypatch.setattr(gateway, "_bind_runtime_model", lambda _params: nullcontext())

    def readback(params, **_):
        assert gateway.desktop.computer_use_model_invocable()
        assert gateway.desktop._runtime_computer_use_context.user_instruction == original_instruction
        assert params["projectRoot"] == turn["projectPath"]
        return {"ok": True}

    monkeypatch.setattr(gateway, "_runtime_message_impl", readback)
    result = gateway.resume_runtime_task_after_approval({
        "id": "approval-1", "targetTool": "vrcforge_apply_unity_desktop_input",
        "arguments": {"userInstruction": original_instruction},
    }, {"status": "applied", "taskCompletion": {"status": "completed"}})
    assert result == {"ok": True}
    assert not gateway.desktop.computer_use_model_invocable()


@pytest.mark.parametrize("field", ["sessionId", "session_id", "clientTurnId", "client_turn_id", "projectRoot", "project_root", "projectPath"])
def test_cu_action_rejects_explicit_scope_conflict_before_dispatch(tmp_path, field):
    gateway, turn = owned_turn(tmp_path)
    with gateway.desktop.runtime_turn_context(turn):
        with pytest.raises(AgentGatewayError) as blocked:
            gateway.desktop.request_turn_authorized_desktop_action_and_wait({
                "action": "computer_use", "params": {"operation": "list_apps"},
                field: "different-scope", "waitForCompletion": False,
            })
        assert blocked.value.status_code == 403
    assert not gateway.desktop.desktop_action_log_path.exists()


@pytest.mark.parametrize("explicit", [False, True])
def test_cu_action_keeps_owned_scope_and_restores_context(tmp_path, explicit):
    gateway, turn = owned_turn(tmp_path)
    action = {"action": "computer_use", "params": {"operation": "list_apps"}, "waitForCompletion": False}
    if explicit:
        action.update(session_id=turn["sessionId"], client_turn_id=turn["clientTurnId"],
                      projectPath=turn["projectRoot"].replace("\\", "/"))
    with gateway.desktop.runtime_turn_context(turn):
        result = gateway.desktop.request_turn_authorized_desktop_action_and_wait(action)
    # No bridge is registered: verify dispatch metadata without any OS action.
    assert result["status"] == "unavailable"
    for field in ("sessionId", "clientTurnId", "projectRoot"):
        assert result["event"][field] == turn[field]
    assert not gateway.desktop.computer_use_turn_active()


def test_cu_general_turn_keeps_empty_project_scope(tmp_path):
    gateway, turn = owned_turn(tmp_path)
    scope = {"sessionId": turn["sessionId"], "clientTurnId": "general-turn", "projectRoot": ""}
    grant = gateway.desktop.issue_computer_use_turn_grant(scope)
    with gateway.desktop.runtime_turn_context({**scope, "_computerUseRequested": True,
                                              "_computerUseGrantId": grant["grantId"]}):
        result = gateway.desktop.request_turn_authorized_desktop_action_and_wait({
            "action": "computer_use", "params": {"operation": "list_apps"},
            "projectRoot": "", "waitForCompletion": False,
        })
    assert result["event"]["projectRoot"] == ""
    assert result["event"]["sessionId"] == scope["sessionId"]


def test_cu_conflicting_alias_cannot_hide_behind_matching_canonical(tmp_path):
    gateway, turn = owned_turn(tmp_path)
    with gateway.desktop.runtime_turn_context(turn):
        with pytest.raises(AgentGatewayError) as blocked:
            gateway.desktop.request_turn_authorized_desktop_action_and_wait({
                "action": "computer_use", "params": {"operation": "list_apps"},
                "sessionId": turn["sessionId"], "session_id": "other-session",
                "waitForCompletion": False,
            })
        assert blocked.value.status_code == 403
    assert not gateway.desktop.desktop_action_log_path.exists()
