from tests.app_turn_fixture import bind_app_turns
from backend.transport.http import turns as turn_routes
import asyncio
import json
import threading

import pytest

from agent_task_loop import AgentTaskLoop, approval_task_context
from dashboard_api_models import AgentRuntimeMessageRequest, AgentRuntimeQueueRequest
from backend.application.turns import agent_runtime_request_payload
from tests.test_native_permission_modes import MODES, _set_mode, _write_gateway_for_mode
from tests.test_native_runtime_gateway import call, run, setup_gateway, finish


@pytest.fixture
def queue_routes():
    from dashboard_server import app

    return {method: route.endpoint for route in app.routes
            if route.path == "/api/app/agent/runs/queue" for method in route.methods}


def runtime_state(request):
    prefix = "Current runtime state (data): "
    return next(json.loads(item["content"][len(prefix):]) for item in reversed(request["messages"])
                if item.get("role") == "system" and item["content"].startswith(prefix))


def test_plan_request_defaults_to_execution_and_accepts_explicit_plan():
    assert AgentRuntimeMessageRequest(message="hi").plan_mode is False
    assert AgentRuntimeMessageRequest(message="hi", planMode=True).plan_mode is True
    assert agent_runtime_request_payload(AgentRuntimeMessageRequest(message="hi", planMode=True))["planMode"] is True


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("action", ["enter_execution", "shell"])
def test_explicit_plan_hides_writes_and_model_cannot_enter_execution(tmp_path, mode, action):
    gateway, model, invoked = _write_gateway_for_mode(tmp_path, [
        call("phase", "vrcforge_runtime_action", {
            "action": action, "shell_command": "Set-Content bypass.txt bad",
        }),
        {"role": "assistant", "content": "Here is the plan."},
    ])
    _set_mode(gateway, mode)
    result = run(gateway, tmp_path, planMode=True)
    assert result["exposureLayer"] == "planning"
    assert not invoked
    assert not (tmp_path / "bypass.txt").exists()
    assert len(model.requests) == 2
    assert any("plan_mode_read_only" in message.get("content", "")
               for message in model.requests[1]["messages"] if message["role"] == "tool")
    for request in model.requests:
        assert request["tools"] == model.requests[0]["tools"]
        tools = {item["function"]["name"]: item["function"] for item in request["tools"]}
        assert "fixture_write" not in tools
        assert "fixture_write" not in runtime_state(request)["availableToolNames"]
        assert runtime_state(request)["allowedRuntimeActions"] == ["reply", "correct"]
        assert runtime_state(request)["planMode"] is True


def test_plan_lock_survives_continuation_context():
    loop = AgentTaskLoop.from_approval_context(
        {"objective": "plan", "planMode": True, "exposureLayer": "planning"},
        {"status": "completed"},
    )
    assert loop.plan_mode is True
    seed = loop.approval_seed(requested_tool="vrcforge_ask_user", requested_kind="skill")
    context = approval_task_context(seed, tool="vrcforge_ask_user", arguments={})
    assert context["planMode"] is True


@pytest.mark.parametrize("proposal", [
    {"enterExecution": True},
    {"writeNeeded": True, "writeTool": "fixture_write", "writeParams": {}},
    {"skillNeeded": True, "skillTool": "fixture_write", "skillParams": {}},
    {"shellNeeded": True, "shellCommand": "Set-Content bypass.txt bad"},
    {"skillNeeded": True, "skillTool": "vrcforge_followup_task", "skillParams": {}},
    {"skillNeeded": True, "skillTool": "user.package", "skillParams": {}},
])
def test_gateway_plan_guard_blocks_proposals_even_if_planner_ignores_mode(tmp_path, proposal):
    gateway, model, invoked = _write_gateway_for_mode(tmp_path, [])
    _set_mode(gateway, "roslyn_full_auto")
    gateway.turns.runtime_planner.plan_agent_turn = lambda *args, **kwargs: proposal
    result = run(gateway, tmp_path, planMode=True)
    assert result["plan"]["nextStep"] == "plan_mode_blocked"
    assert result["exposureLayer"] == "planning"
    assert not invoked
    assert not (tmp_path / "bypass.txt").exists()


def test_plan_allows_read_tools(tmp_path):
    gateway, model, invoked = setup_gateway(tmp_path, [
        call("read", "vrcforge_read_text_file", {"path": "fixture.txt"}), finish,
    ])
    result = run(gateway, tmp_path, planMode=True)
    assert invoked
    assert result["exposureLayer"] == "planning"


def test_plan_can_finish_after_rejected_control_correction(tmp_path):
    gateway, model, invoked = setup_gateway(tmp_path, [
        call("read", "vrcforge_read_text_file", {"path": "fixture.txt"}),
        call("invalid-correction", "vrcforge_runtime_action", {"action": "correct"}),
        finish,
    ])
    result = run(gateway, tmp_path, planMode=True)
    assert len(invoked) == 1
    assert result["plan"]["nextStep"] == "done"
    assert result["exposureLayer"] == "planning"


def test_plan_question_continuation_keeps_readonly_mode(tmp_path):
    from tests.test_native_permission_modes import _question_gateway

    gateway, model = _question_gateway(tmp_path, [
        call("question", "vrcforge_ask_user", {"question": "Which option?"}),
        {"role": "assistant", "content": "Here is the revised plan."},
    ])
    completed, done = [], threading.Event()
    gateway.turns._runtime_turn_completed = lambda payload: (completed.append(payload), done.set())
    first = run(gateway, tmp_path, planMode=True)
    assert first["plan"]["nextStep"] == "needs_user_action"
    question = gateway.questions.list(session_id="native-session", project_root=str(tmp_path))["questions"][0]
    gateway.questions.answer(question["questionId"], {"sessionId": "native-session", "projectRoot": str(tmp_path), "answer": "first"})
    assert done.wait(5)
    assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]
    assert completed[0]["planMode"] is True
    assert completed[0]["exposureLayer"] == "planning"


def test_plan_queue_envelope_survives_reload(tmp_path):
    gateway, _, _ = setup_gateway(tmp_path, [])
    gateway.turns.steering.enqueue_runtime_followup({"sessionId": "queue", "clientTurnId": "queued-plan", "message": "Plan", "planMode": True})
    reloaded, _, _ = setup_gateway(tmp_path, [])
    assert reloaded.turns.steering.claim_runtime_followups(session_id="queue", owner_id="test", limit=1)[0]["planMode"] is True


@pytest.mark.parametrize("route", [{"provider": "custom", "model": "worker", "thinkingLevel": "high"}, None])
@pytest.mark.parametrize("mode", ["execute", "orchestrator"])
def test_queue_admission_reload_and_dispatch_retain_child_route(tmp_path, monkeypatch, route, queue_routes, mode):
    from unittest.mock import Mock
    from backend.host import composition as host

    gateway, _, _ = setup_gateway(tmp_path, [])
    monkeypatch.setattr(host, "AGENT_GATEWAY", gateway)
    bind_app_turns(monkeypatch, host, gateway)
    monkeypatch.setattr(host.RUNTIME_QUEUE_PORT, "_callbacks", gateway.turns.steering)
    result = asyncio.run(queue_routes["POST"](AgentRuntimeQueueRequest(
        sessionId="session", laneId="chat", targetClientTurnId="finished", clientTurnId="next",
        message="Continue", agentMode=mode, subAgentRoute=route, provider="custom", model="planner", thinkingLevel="low",
    )))
    restarted, _, _ = setup_gateway(tmp_path, [])
    monkeypatch.setattr(host, "AGENT_GATEWAY", restarted)
    bind_app_turns(monkeypatch, host, restarted)
    monkeypatch.setattr(host.RUNTIME_QUEUE_PORT, "_callbacks", restarted.turns.steering)
    [entry] = queue_routes["GET"](sessionId="chat")["items"]
    assert (entry.get("agentMode"), entry.get("subAgentRoute")) == (mode, route)
    restarted.turns.run_turn = Mock(return_value={"ok": True, "sessionId": "session", "plan": {"nextStep": "done"}})
    asyncio.run(turn_routes.app_agent_runtime_message(AgentRuntimeMessageRequest(
        session_id="session", clientTurnId="next", message="Continue", followupLaneId="chat",
        followupQueueId=result["queueId"], agentMode="execute", subAgentRoute={"model": "changed"},
    )))
    dispatched = restarted.turns.run_turn.call_args.args[0]
    assert (dispatched["agentMode"], dispatched.get("subAgentRoute"), dispatched["planMode"]) == (mode, route, False)
    if mode == "orchestrator":
        assert (dispatched["provider"], dispatched["model"], dispatched["thinkingLevel"]) == ("custom", "planner", "low")
    else:
        assert dispatched["model"] is None and "thinkingLevel" not in dispatched


@pytest.mark.parametrize("mode", ["execute", "orchestrator"])
def test_queue_steers_only_matching_active_child_route(tmp_path, monkeypatch, queue_routes, mode):
    from backend.host import composition as host

    entered, release = threading.Event(), threading.Event()
    def provider(_request):
        entered.set()
        release.wait(10)
        return {"role": "assistant", "content": "Done"}

    gateway, _, _ = setup_gateway(tmp_path, [provider])
    monkeypatch.setattr(host, "AGENT_GATEWAY", gateway)
    bind_app_turns(monkeypatch, host, gateway)
    monkeypatch.setattr(host.RUNTIME_QUEUE_PORT, "_callbacks", gateway.turns.steering)
    with_route = {"provider": "custom", "model": "worker", "thinkingLevel": "high"}
    worker = threading.Thread(target=run, args=(gateway, tmp_path),
                              kwargs={"agentMode": mode, "subAgentRoute": with_route, "model": "planner", "thinkingLevel": "high"})
    worker.start()
    try:
        assert entered.wait(5)
        for input_id, route in [("same", with_route), ("changed", {**with_route, "thinkingLevel": "low"}), ("follow-main", None)]:
            receipt = asyncio.run(queue_routes["POST"](AgentRuntimeQueueRequest(
                sessionId="native-session", clientTurnId=input_id, targetClientTurnId="native-turn",
                message="Continue", agentMode=mode, subAgentRoute=route,
            )))
            assert receipt["accepted"]
            assert (receipt.get("mode") == "steer") == (input_id == "same")
        queued = gateway.turns.steering.list_runtime_followups(session_id="native-session")
        assert [item["clientTurnId"] for item in queued] == ["changed", "follow-main"]
        if mode == "orchestrator":
            receipt = asyncio.run(queue_routes["POST"](AgentRuntimeQueueRequest(
                sessionId="native-session", clientTurnId="new-planner", targetClientTurnId="native-turn",
                message="Continue", agentMode=mode, subAgentRoute=with_route, model="other", thinkingLevel="low",
            )))
            assert receipt["accepted"] and receipt["mode"] == "followup"
    finally:
        release.set()
        worker.join(6)


@pytest.mark.parametrize("saved_mode,replay_mode", [(True, None), (True, False), (False, True)])
def test_queued_replay_uses_persisted_plan_mode(tmp_path, monkeypatch, saved_mode, replay_mode):
    from unittest.mock import Mock
    from backend.host import composition as host

    gateway, _, _ = setup_gateway(tmp_path, [])
    queued = gateway.turns.steering.enqueue_runtime_followup({
        "sessionId": "queue", "clientTurnId": "queued-plan", "message": "Inspect", "planMode": saved_mode,
    })
    reloaded, _, _ = setup_gateway(tmp_path, [])
    reloaded.turns.run_turn = Mock(return_value={
        "ok": True, "sessionId": "queue", "plan": {"nextStep": "done"}, "steps": [],
    })
    monkeypatch.setattr(host, "AGENT_GATEWAY", reloaded)
    bind_app_turns(monkeypatch, host, reloaded)
    request = {"session_id": "queue", "clientTurnId": "queued-plan", "message": "Inspect",
               "followupQueueId": queued["queueId"], "followupLaneId": "queue"}
    if replay_mode is not None:
        request["planMode"] = replay_mode
    asyncio.run(turn_routes.app_agent_runtime_message(AgentRuntimeMessageRequest(**request)))
    assert reloaded.turns.run_turn.call_args.args[0]["planMode"] is saved_mode



def test_same_chat_execute_after_explicit_plan_exit_runs_authorized_request(tmp_path):
    gateway, model, invoked = _write_gateway_for_mode(tmp_path, [
        {"role": "assistant", "content": "Here is the requested plan."},
        call("write", "fixture_write", {"projectRoot": str(tmp_path / "UnityProject"), "value": "done"}),
    ])
    _set_mode(gateway, "approval")
    planned = run(gateway, tmp_path, message="How would you do this?", planMode=True)
    assert planned["planMode"] is True
    assert not invoked
    executed = run(
        gateway, tmp_path, message="First research the approach, then make the change.",
        clientTurnId="explicit-plan-exit", planMode=False,
    )
    assert executed["planMode"] is False
    assert "fixture_write" in runtime_state(model.requests[-1])["availableToolNames"]
    assert executed["write"]["status"] == "awaiting_approval"
    assert not invoked


@pytest.mark.parametrize("active_mode", [False, True])
def test_mode_change_while_restored_turn_is_running_queues_its_own_mode(tmp_path, monkeypatch, active_mode, queue_routes):
    from backend.host import composition as host

    entered, release = threading.Event(), threading.Event()
    result = []

    def provider(_request):
        entered.set()
        release.wait(5)
        return {"role": "assistant", "content": "Current turn finished."}

    gateway, _model, _invoked = setup_gateway(tmp_path, [provider])
    monkeypatch.setattr(host, "AGENT_GATEWAY", gateway)
    bind_app_turns(monkeypatch, host, gateway)
    monkeypatch.setattr(host.RUNTIME_QUEUE_PORT, "_callbacks", gateway.turns.steering)
    def run_restored_turn():
        params = {
            "message": "Continue the original instructions.",
            "sessionId": "native-session",
            "clientTurnId": "native-turn",
            "projectRoot": str(tmp_path),
            "planMode": not active_mode,
        }
        context = {
            "objective": params["message"], "sessionId": "native-session", "clientTurnId": "native-turn",
            "projectRoot": str(tmp_path), "planMode": active_mode,
            "exposureLayer": "planning" if active_mode else "execution",
        }
        with gateway.turns.runtime_planner.turn_scope.bind(params):
            result.append(gateway.turns.execute(
                params, task_continuation={"context": context, "completion": {"status": "completed"}},
            ))

    worker = threading.Thread(target=run_restored_turn)
    worker.start()
    try:
        assert entered.wait(5)
        reply = asyncio.run(queue_routes["POST"](AgentRuntimeQueueRequest(
            sessionId="native-session", targetClientTurnId="native-turn", clientTurnId="new-mode",
            message="Work in the mode selected for this message.", planMode=not active_mode,
        )))
        assert reply["queueId"]
        assert reply.get("mode") != "steer"
        queued = gateway.turns.steering.list_runtime_followups(session_id="native-session")
        assert [(entry["clientTurnId"], entry["planMode"]) for entry in queued] == [("new-mode", not active_mode)]
    finally:
        release.set()
        worker.join(6)
    assert result[0]["planMode"] is active_mode
