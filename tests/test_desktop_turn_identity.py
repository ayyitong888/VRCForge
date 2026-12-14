"""Real CU handlers with isolated files and no connected desktop bridge."""
from backend.context import selection as tool_selection
from backend.context.observations import RuntimePlannerDesktopObservation
from backend.tools import scoped_catalog
from backend.unity import checkpoint_io
import asyncio
from contextlib import nullcontext
import json
import threading
from types import SimpleNamespace

import pytest

from backend.tools.contracts import AgentGatewayError
from backend.host.gateway import AgentGateway
from agent_approval_policy import mandatory_write_confirmation
from desktop_worker import EmbeddedDesktopWorker


def owned_turn(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    scope = {"sessionId": "owned-session", "clientTurnId": "owned-client", "projectRoot": str(tmp_path / "ProjectA")}
    return gateway, scope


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
    from backend.host import composition

    gateway, turn = foreground_unity_turn(tmp_path, monkeypatch)
    monkeypatch.setattr(composition, "AGENT_GATEWAY", gateway)
    composition.register_agent_gateway_tools()
    registry = scoped_catalog.build_runtime_profiled_tool_registry(*gateway.external_catalog.registered_definitions())
    monkeypatch.setattr(composition, "_RUNTIME_PROFILED_TOOL_REGISTRY", registry)
    config = gateway.external_config.ensure_config()
    with gateway.desktop.runtime_turn_context({**turn, "planMode": plan_mode}, desktop_foreground=foreground):
        assert gateway.desktop.computer_use_model_invocable(config) is visible
        layer = "planning" if plan_mode else "execution"
        catalog = composition.create_runtime_planner_catalog().read(layer, project_context_active=True)
        _, default_tools = tool_selection.select_plan_tools(catalog, ["core"], {}, project_context_active=True)
        assert any(tool.name == "agent_desktop_action" for tool in default_tools) is visible
    assert gateway.desktop.computer_use_model_invocable(config) is False


@pytest.mark.parametrize(("app_answer", "plan_mode", "project_type", "desktop_visible"), [
    (True, False, "unity", True),
    (True, True, "unity", False),
    (True, False, "general", True),
    (False, False, "unity", False),
])
def test_question_answer_matches_composer_tool_visibility(
    tmp_path, monkeypatch, app_answer, plan_mode, project_type, desktop_visible,
):
    from backend.host import composition
    from agent_task_loop import TASK_LOOP_SCHEMA
    from dashboard_api_models import AgentQuestionAnswerRequest
    from tests.test_dashboard_server import bind_test_runtime_planner

    gateway, turn = foreground_unity_turn(tmp_path, monkeypatch)
    bind_test_runtime_planner(gateway, lambda _prompt: {"text": "{}"})
    monkeypatch.setattr(composition, "AGENT_GATEWAY", gateway)
    monkeypatch.setattr(composition.QUESTION_ANSWERS, "questions", gateway.questions)
    composition.register_agent_gateway_tools()
    registry = scoped_catalog.build_runtime_profiled_tool_registry(*gateway.external_catalog.registered_definitions())
    monkeypatch.setattr(composition, "_RUNTIME_PROFILED_TOOL_REGISTRY", registry)
    session_id = turn["sessionId"]
    project_root = turn["projectPath"]
    leaf = "project_environment/assets_packages"
    loaded = ["unity_handle_unity_editor_dialog", "unity_inspect_unity_editor_dialogs"]
    gateway.runtime_sessions.load_internal_tool_block_selected(session_id, leaf, loaded)
    ready = threading.Event()
    snapshots = []

    async def discard_broadcast(_name, _payload):
        pass

    monkeypatch.setattr(composition.EVENT_BUS, "broadcast", discard_broadcast)

    def capture(params, **_kwargs):
        active = params["_projectContextActive"]
        layer = "planning" if params["planMode"] else "execution"
        catalog = composition.create_runtime_planner_catalog().read(layer, project_context_active=active)
        selections = gateway.runtime_sessions.internal_tool_selections(session_id)
        _, tools = tool_selection.select_plan_tools(
            catalog, gateway.runtime_sessions.internal_tool_blocks(session_id),
            {"internalToolSelections": selections}, project_context_active=active,
        )
        snapshots.append((catalog.computer_use_model_invocable, {tool.name for tool in tools}, selections))
        ready.set()
        return {"ok": True}

    monkeypatch.setattr(gateway.turns, "execute", capture)
    gateway.turns.run_turn(
        {**turn, "_projectType": project_type, "_projectContextActive": project_type == "unity", "planMode": plan_mode},
        browser_available=app_answer, desktop_foreground=app_answer,
    )
    ready.clear()
    question = gateway.questions.create({
        "question": "继续检查 Unity 吗？",
        "sessionId": session_id,
        "projectRoot": project_root,
        "_runtimeTaskSeed": {
            "schema": TASK_LOOP_SCHEMA, "taskId": "parity-task", "objective": "inspect Unity",
            "sessionId": session_id, "turnId": "original-turn", "clientTurnId": turn["clientTurnId"],
            "projectRoot": project_root, "planMode": plan_mode, "_projectType": project_type,
            "requestedTool": "vrcforge_call_user", "requestedKind": "skill",
        },
        "_runtimeSessionId": session_id,
        "_runtimeClientTurnId": turn["clientTurnId"],
    })["question"]
    answer = {"answer": "你去看看是什么情况", "sessionId": session_id, "projectRoot": project_root}
    try:
        if app_answer:
            result = asyncio.run(composition.question_routes.app_answer_agent_question(
                question["questionId"], AgentQuestionAnswerRequest.model_validate(answer),
            ))
        else:
            result = asyncio.run(composition.TELEGRAM_ACTIONS.answer_question(question["questionId"], answer))
        assert result["runtimeContinuation"]["status"] == "queued"
        assert ready.wait(5)
        assert len(snapshots) == 2
        assert snapshots[0] == snapshots[1]
        visible, names, selections = snapshots[1]
        assert visible is desktop_visible
        assert ("agent_desktop_action" in names) is desktop_visible
        if project_type == "unity":
            assert "unity_inspect_unity_editor_dialogs" in names
        assert selections[leaf] == loaded
    finally:
        assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]


def test_unity_observation_routes_to_bound_editor_and_internal_input_requires_confirmation(tmp_path, monkeypatch):
    gateway, turn = foreground_unity_turn(tmp_path, monkeypatch)
    with gateway.desktop.runtime_turn_context(turn, desktop_foreground=True):
        gateway.desktop.bind_runtime_identity(session_id="owner", turn_id="internal-turn-1", client_turn_id="turn-1")
        observed = gateway.desktop.request_turn_authorized_desktop_action_and_wait({
            "action": "computer_use", "params": {"operation": "list_windows"}, "waitForCompletion": False,
        })
        assert observed["event"]["requiredUnityProcessId"] == 372
        input_action = gateway.desktop.request_turn_authorized_desktop_action_and_wait({
            "params": {"operation": "click", "windowHandle": 101, "screenshotId": "screen-1", "x": 14, "y": 21},
            "waitForCompletion": False,
        })
        assert input_action["event"]["requiredUnityProcessId"] == 372
        assert input_action["status"] == "unavailable"  # No embedded Windows executor in this fixture.
        assert input_action["event"]["controlRisk"] == "interactive"
        for operation in ("list_apps", "launch_app"):
            task_app_action = gateway.desktop.request_turn_authorized_desktop_action_and_wait({
                "action": "computer_use", "params": {"operation": operation}, "waitForCompletion": False,
            })
            assert task_app_action["event"]["unityDesktopWithTaskApps"] is True
        prepared, preview = gateway.desktop.prepare_unity_desktop_input({
            "action": "computer_use", "prompt": "Open the visible preview menu",
            "params": {"operation": "click", "windowHandle": 101, "screenshotId": "screen-1", "x": 14, "y": 21},
            "unityProcessId": 999,
        })
    assert prepared["unityProcessId"] == 372
    assert prepared["turnId"] == "internal-turn-1"
    assert prepared["params"]["screenshotId"] == "screen-1"
    assert preview["summary"] == "Open the visible preview menu"
    assert mandatory_write_confirmation("vrcforge_apply_unity_desktop_input", False, "exact action") == ("exact action", False)
    assert mandatory_write_confirmation("vrcforge_apply_unity_desktop_input", True, "exact action") == ("", False)
    monkeypatch.setattr("desktop_computer_use_service.resolve_unity_project_process_id", lambda root: 373)
    with pytest.raises(AgentGatewayError, match="Editor changed"):
        gateway.desktop.apply_unity_desktop_input(prepared)


def test_approved_internal_unity_input_resumes_the_scoped_desktop_tool_for_readback(tmp_path, monkeypatch):
    gateway, turn = foreground_unity_turn(tmp_path, monkeypatch)
    original_instruction = "Open the Inspector menu and verify it is visible"
    context = {
        "objective": original_instruction, "sessionId": "owner", "clientTurnId": "turn-1",
        "projectRoot": turn["projectPath"], "continueAfterApproval": True,
    }
    monkeypatch.setattr(type(gateway.approval_transactions), "get_trusted_task_context", lambda _self, _id: context)
    monkeypatch.setattr(gateway.turns, "_runtime_planner", SimpleNamespace(
        turn_scope=SimpleNamespace(bind_runtime_model=lambda _params: nullcontext()),
    ))

    def readback(params, **_):
        assert gateway.desktop.computer_use_model_invocable()
        assert gateway.desktop._runtime_computer_use_context.user_instruction == original_instruction
        assert params["projectRoot"] == turn["projectPath"]
        return {"ok": True}

    monkeypatch.setattr(gateway.turns, "execute", readback)
    result = gateway.continuations.resume_runtime_task_after_approval({
        "id": "approval-1", "targetTool": "vrcforge_apply_unity_desktop_input",
        "arguments": {"userInstruction": original_instruction},
    }, {"status": "applied", "taskCompletion": {"status": "completed"}})
    assert result == {"ok": True}
    assert not gateway.desktop.computer_use_model_invocable()


@pytest.mark.parametrize("trusted", [True, False])
def test_desktop_after_an_ordinary_approval_uses_only_the_saved_parent_scope(tmp_path, monkeypatch, trusted):
    gateway, turn = foreground_unity_turn(tmp_path, monkeypatch)
    context = {
        "objective": "Inspect the installed package", "sessionId": "owner", "clientTurnId": "original",
        "projectRoot": turn["projectPath"], "continueAfterApproval": True, "_foregroundProjectType": "unity",
    }
    monkeypatch.setattr(type(gateway.approval_transactions), "get_trusted_task_context",
                        lambda _self, _id: context if trusted else None)
    monkeypatch.setattr(gateway.turns, "_runtime_planner", SimpleNamespace(
        turn_scope=SimpleNamespace(bind_runtime_model=lambda _params: nullcontext()),
    ))

    def resumed(params, **_):
        assert params["projectRoot"] == turn["projectPath"]
        assert gateway.desktop.computer_use_turn_active() is trusted
        assert gateway.desktop.unity_desktop_turn_active() is trusted
        return {"ok": True}

    monkeypatch.setattr(gateway.turns, "execute", resumed)
    result = gateway.continuations.resume_runtime_task_after_approval({
        "id": "approval-1", "targetTool": "vrcforge_install_vpm_package", "taskContext": context,
    }, {"status": "applied", "taskCompletion": {"status": "completed"}})
    assert result == {"ok": True}
    assert not gateway.desktop.computer_use_turn_active()


def test_registered_unity_action_uses_host_foreground_without_desktop_grant(tmp_path, monkeypatch):
    from backend.host import composition

    gateway, turn = foreground_unity_turn(tmp_path, monkeypatch)
    monkeypatch.setattr(composition, "AGENT_GATEWAY", gateway)
    composition.register_agent_gateway_tools()
    config = gateway.external_config.ensure_config()
    config.execution_mode = "roslyn_full_auto"
    gateway.external_config.save_config(config)
    request = {
        "action": "computer_use", "prompt": "Open the Unity Inspector menu",
        "params": {"operation": "click", "windowHandle": 101, "screenshotId": "screen-1", "x": 14, "y": 21},
    }
    with gateway.desktop.runtime_turn_context(turn, desktop_foreground=True):
        gateway.desktop.bind_runtime_identity(session_id="owner", turn_id="internal-turn-1", client_turn_id="turn-1")
        result = gateway._tools["vrcforge_agent_desktop_action"].handler(request)
    assert result["status"] == "unavailable"
    assert result["event"]["requiredUnityProcessId"] == 372
    assert result["event"]["turnId"] == "internal-turn-1"
    assert result["event"]["action"] == "computer_use"
    assert not gateway._approvals


@pytest.mark.parametrize("operation", ["list_windows", "click"])
def test_native_desktop_observation_and_input_complete_under_host_foreground(tmp_path, monkeypatch, operation):
    from backend.host import composition
    from backend.agent.planner import RuntimePlannerService
    from tests.test_native_runtime_gateway import NativeModel, NativeTurn, call, finish

    gateway, turn = foreground_unity_turn(tmp_path, monkeypatch)
    monkeypatch.setattr(composition, "AGENT_GATEWAY", gateway)
    monkeypatch.setattr(checkpoint_io, "prepare_unity_checkpoint_sync", lambda _root: {"ok": True})
    composition.register_agent_gateway_tools()
    registry = scoped_catalog.build_runtime_profiled_tool_registry(*gateway.external_catalog.registered_definitions())
    monkeypatch.setattr(composition, "_RUNTIME_PROFILED_TOOL_REGISTRY", registry)
    params = {"operation": operation}
    if operation == "click":
        params.update(windowHandle=101, screenshotId="screen-1", x=14, y=21)
    arguments = {"action": "computer_use", "params": params, "prompt": "Open the current Unity menu"}
    delivered_inputs = []
    observations = []

    def dispatch_input(request, **scope):
        assert scope["required_unity_process_id"] == 372
        if request["params"]["operation"] == "click":
            assert request["params"].items() >= params.items()
            delivered_inputs.append("click")
            return {"ok": True, "status": "completed", "result": {"operation": "click", "windowHandle": 101,
                    "mutationApplied": True, "readbackVerified": True,
                    "readback": {"inputDelivered": "click", "targetHandle": 101, "targetInForeground": True}}}
        observations.append(request["params"]["operation"])
        if operation == "click":
            assert delivered_inputs == ["click"]
            assert gateway.desktop.computer_use_model_invocable()
        return {"ok": True, "status": "completed", "result": {"operation": "list_windows", "count": 1,
                                                               "windows": [{"windowHandle": 101, "processId": 372}]}}

    def readback_after_input(request):
        receipt, = [json.loads(item["content"]) for item in request["messages"] if item.get("tool_call_id") == "desktop-1"]
        observed, = receipt["observations"]
        assert observed["outcome"]["status"] == "done"
        assert observed["runtimeTool"] == "vrcforge_agent_desktop_action"
        assert delivered_inputs == ["click"]
        return call("desktop-readback", "agent_desktop_action", {
            "action": "computer_use", "params": {"operation": "list_windows"}, "prompt": "Verify the Unity menu",
        })

    replies = [call("desktop-1", "agent_desktop_action", arguments)]
    if operation == "click":
        replies.append(readback_after_input)
    model = NativeModel([*replies, finish])
    gateway.bind_runtime_planner(RuntimePlannerService(
        catalog=composition.create_runtime_planner_catalog(), desktop=RuntimePlannerDesktopObservation(composition.AGENT_GATEWAY.desktop.desktop_action_observation),
        model=model, turn=NativeTurn(),
    ))
    monkeypatch.setattr(gateway.desktop, "request_desktop_action", dispatch_input)
    monkeypatch.setattr(gateway.desktop, "_wait_for_desktop_action_payload", lambda payload, _request: payload)
    message = "Use the current Unity window"
    result = gateway.turns.run_turn({**turn, "message": message, "_humanUserMessageSource": {
        "source": "app_user_message", "sessionId": turn["sessionId"], "clientTurnId": turn["clientTurnId"],
        "projectRoot": turn["projectPath"], "message": message,
    }}, desktop_foreground=True)
    assert result["steps"][0]["kind"] == "skill", result["steps"][0]
    if operation == "list_windows":
        assert result["plan"]["nextStep"] == "done"
        assert result["task"]["status"] == "completed"
    else:
        assert not gateway._approvals
        assert result["plan"]["nextStep"] == "done", result["steps"]
        assert result["task"]["status"] == "completed"
        assert len(model.requests) == 3
        assert delivered_inputs == ["click"]
        assert observations == ["list_windows"]
        assert [item["tool_call_id"] for item in model.requests[-1]["messages"] if item["role"] == "tool"] == [
            "desktop-1", "desktop-readback",
        ]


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
    with gateway.desktop.runtime_turn_context(turn, desktop_foreground=True):
        result = gateway.desktop.request_turn_authorized_desktop_action_and_wait(action)
    # No bridge is registered: verify dispatch metadata without any OS action.
    assert result["status"] == "unavailable"
    for field in ("sessionId", "clientTurnId", "projectRoot"):
        assert result["event"][field] == turn[field]
    assert not gateway.desktop.computer_use_model_invocable()


def test_cu_general_turn_keeps_empty_project_scope(tmp_path):
    gateway, turn = owned_turn(tmp_path)
    scope = {"sessionId": turn["sessionId"], "clientTurnId": "general-turn", "projectRoot": ""}
    with gateway.desktop.runtime_turn_context(scope, desktop_foreground=True):
        result = gateway.desktop.request_turn_authorized_desktop_action_and_wait({
            "action": "computer_use", "params": {"operation": "list_apps"},
            "projectRoot": "", "waitForCompletion": False,
        })
    assert result["event"]["projectRoot"] == ""
    assert result["event"]["sessionId"] == scope["sessionId"]


def test_cu_requires_host_foreground_and_ignores_request_self_authority(tmp_path):
    gateway, turn = owned_turn(tmp_path)
    request = {
        "action": "computer_use", "params": {"operation": "list_apps"},
        "taskApplicationAuthority": True, "unityDesktopWithTaskApps": True,
        "waitForCompletion": False,
    }
    with gateway.desktop.runtime_turn_context(turn):
        with pytest.raises(AgentGatewayError):
            gateway.desktop.request_turn_authorized_desktop_action_and_wait(request)
    assert not gateway.desktop.desktop_action_log_path.exists()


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
