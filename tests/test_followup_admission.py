from dashboard_api_models import AgentRuntimeMessageRequest
from fastapi import HTTPException
from tests.app_turn_fixture import bind_app_turns
from backend.transport.http import turns as turn_routes
import asyncio
import threading
from unittest.mock import AsyncMock, Mock
import pytest
from backend.tools.contracts import AgentGatewayError
from backend.host import composition as host
from backend.host.gateway import AgentGateway


@pytest.mark.parametrize("already_replied", [False, True])
def test_queued_native_failure_only_releases_an_unconfirmed_message(tmp_path, monkeypatch, already_replied):
    from tests.test_native_runtime_continuations import _write_gateway
    from tests.test_native_runtime_gateway import call

    def fail(_request):
        raise RuntimeError("provider failed")

    first = [call("inspect", "fixture_read", {})] if already_replied else []
    gateway, model = _write_gateway(tmp_path, [*first, fail, {"role": "assistant", "content": "Accepted"}], [])
    gateway.register_tool("fixture_read", "When to use: read. When NOT to use: write.",
                          "read/debug", lambda _: {"ok": True}, write=False)
    bind_app_turns(monkeypatch, host, gateway)
    monkeypatch.setattr(host.APP_TURNS, "events", Mock(broadcast=AsyncMock()))
    monkeypatch.setattr(host.APP_TURNS, "notify_foreground", None)
    monkeypatch.setattr(host.CROSS_SESSION, "_service", Mock())
    message = "Fit the second outfit"
    queue = gateway.turns.steering
    queued = queue.enqueue_runtime_followup({
        "sessionId": "lane", "runtimeSessionId": "s", "chatId": "chat", "clientTurnId": "input", "message": message,
    })
    request = AgentRuntimeMessageRequest(message=message, session_id="s", chatId="chat", projectRoot=str(tmp_path),
                                        clientTurnId="input", followupQueueId=queued["queueId"], followupLaneId="lane")
    failed = asyncio.run(turn_routes.app_agent_runtime_message(request))
    assert failed["plan"]["nextStep"] == "planner_failed"
    item, = queue.list_runtime_followups(session_id="lane")
    if already_replied:
        assert item["status"] == "acked"
        assert len(model.requests) == 2
    else:
        assert (item["status"], item["message"]) == ("paused", message)
        retried = asyncio.run(turn_routes.app_agent_runtime_message(request))
        assert retried["plan"]["nextStep"] == "done"
        assert queue.list_runtime_followups(session_id="lane")[0]["status"] == "acked"
        assert [sum(m["role"] == "user" and m["content"] == message for m in r["messages"])
                for r in model.requests] == [1, 1]


def test_queued_input_remains_owned_by_the_chat_that_received_it(tmp_path, monkeypatch):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.turns.run_turn = Mock(side_effect=AssertionError("wrong chat was admitted"))
    bind_app_turns(monkeypatch, host, gateway)
    queue = gateway.turns.steering
    queued = queue.enqueue_runtime_followup({
        "sessionId": "lane", "runtimeSessionId": "s", "chatId": "original", "clientTurnId": "input", "message": "task",
    })
    request = AgentRuntimeMessageRequest(message="task", session_id="s", chatId="other", clientTurnId="input",
                                        followupQueueId=queued["queueId"], followupLaneId="lane")
    with pytest.raises(HTTPException) as failure:
        asyncio.run(turn_routes.app_agent_runtime_message(request))
    assert failure.value.detail["code"] == "followup_queue_not_ready"
    assert queue.list_runtime_followups(session_id="lane")[0]["status"] == "pending"


def test_rejected_followup_keeps_input_and_can_be_reclaimed(tmp_path, monkeypatch):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    queued = gateway.turns.steering.enqueue_runtime_followup({"sessionId": "lane", "clientTurnId": "input", "message": "do the requested task"})
    error = AgentGatewayError("admission rejected", status_code=409)
    error.runtime_admitted = False
    gateway.turns.run_turn = Mock(side_effect=error)
    monkeypatch.setattr(host, "AGENT_GATEWAY", gateway)
    bind_app_turns(monkeypatch, host, gateway)
    request = AgentRuntimeMessageRequest(message="do the requested task", session_id="s", clientTurnId="input", followupQueueId=queued["queueId"], followupLaneId="lane")
    with pytest.raises(HTTPException) as failure:
        asyncio.run(turn_routes.app_agent_runtime_message(request))
    item = gateway.turns.steering.list_runtime_followups(session_id="lane")[0]
    assert item["status"] == "paused"
    assert item["message"] == "do the requested task"
    assert failure.value.detail["code"] == "followup_admission_rejected"
    assert failure.value.detail["businessStatus"]["code"] == "followup_admission_rejected"
    assert "hardError" not in failure.value.detail
    assert gateway.turns.steering.claim_runtime_followups(session_id="lane", owner_id="manual-retry", queue_id=queued["queueId"])[0]["clientTurnId"] == "input"


@pytest.mark.parametrize("admitted,recovery_status,expected", [(None, "missing", "claimed"), (False, "missing", "paused"), (True, "missing", "claimed"), (True, "failed", "acked"), (True, "completed", "acked")])
def test_followup_exception_uses_admission_and_exact_terminal_facts(tmp_path, monkeypatch, admitted, recovery_status, expected):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    queued = gateway.turns.steering.enqueue_runtime_followup({"sessionId": "lane", "clientTurnId": "input", "message": "task"})
    error = RuntimeError("provider or response failed")
    error.runtime_admitted = admitted
    gateway.turns.run_turn = Mock(side_effect=error)
    gateway.continuations.get_runtime_session = Mock(return_value={"status": recovery_status})
    monkeypatch.setattr(host, "AGENT_GATEWAY", gateway)
    bind_app_turns(monkeypatch, host, gateway)
    request = AgentRuntimeMessageRequest(message="task", session_id="s", clientTurnId="input", followupQueueId=queued["queueId"], followupLaneId="lane")
    with pytest.raises((RuntimeError, HTTPException)):
        asyncio.run(turn_routes.app_agent_runtime_message(request))
    assert gateway.turns.steering.list_runtime_followups(session_id="lane")[0]["status"] == expected


def test_runtime_message_marks_provider_setup_rejection_as_not_admitted(tmp_path, monkeypatch):
    from contextlib import contextmanager
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    @contextmanager
    def reject(_params):
        raise AgentGatewayError("provider not configured", status_code=409)
        yield
    from types import SimpleNamespace
    from backend.providers.turn_model import PlannerTurnScope
    gateway.turns._runtime_planner = SimpleNamespace(turn_scope=PlannerTurnScope(SimpleNamespace(bind=reject)))
    with pytest.raises(AgentGatewayError) as failure:
        gateway.turns.run_turn({"message": "task", "_runtimeAdmitted": True})
    assert failure.value.runtime_admitted is False


def test_paused_release_retains_claim_on_storage_failure_and_can_cancel(tmp_path, monkeypatch):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    queued = gateway.turns.steering.enqueue_runtime_followup({"sessionId": "lane", "clientTurnId": "input", "message": "task"})
    item = gateway.turns.steering.claim_runtime_followups(session_id="lane", owner_id="owner")[0]
    queue = gateway._runtime_followup_queue
    persist = queue._persist
    monkeypatch.setattr(queue, "_persist", Mock(side_effect=OSError("disk unavailable")))
    with pytest.raises(OSError):
        gateway.turns.steering.release_runtime_followup(queued["queueId"], "lane", item["claimToken"])
    assert queue.list()[0]["status"] == "claimed"
    monkeypatch.setattr(queue, "_persist", persist)
    assert gateway.turns.steering.release_runtime_followup(queued["queueId"], "lane", item["claimToken"])
    assert gateway.turns.steering.cancel_runtime_followup(queued["queueId"], "lane")


def test_successful_runtime_is_consumed_even_if_response_projection_fails(tmp_path, monkeypatch):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    queued = gateway.turns.steering.enqueue_runtime_followup({"sessionId": "lane", "clientTurnId": "input", "message": "task"})
    gateway.turns.run_turn = Mock(return_value={"ok": True})
    monkeypatch.setattr(host, "AGENT_GATEWAY", gateway)
    bind_app_turns(monkeypatch, host, gateway)
    monkeypatch.setattr(host.TURN_COMPLETION, "attach", Mock(side_effect=RuntimeError("response projection failed")))
    request = AgentRuntimeMessageRequest(message="task", session_id="s", clientTurnId="input", followupQueueId=queued["queueId"], followupLaneId="lane")
    with pytest.raises(RuntimeError):
        asyncio.run(turn_routes.app_agent_runtime_message(request))
    assert gateway.turns.steering.list_runtime_followups(session_id="lane")[0]["status"] == "acked"


@pytest.mark.parametrize("answer", [False, True])
def test_queued_user_turn_waits_for_child_delivery_before_native_history_advances(tmp_path, monkeypatch, answer):
    from sub_agent_tasks import SubAgentTaskRegistry
    from sub_agent_roles import SubAgentRole
    from tests.test_native_runtime_gateway import call, finish, setup_gateway

    gateway, model, _ = setup_gateway(tmp_path, [
        call("read-with-child", "vrcforge_delegate_subagent", {"task": "Read the fixture."}),
        finish,
        {"role": "assistant", "content": "Queued input handled after the report."},
    ])
    worker_release = threading.Event()
    dispatching = threading.Event()
    parent_resume = threading.Event()
    child_results = []
    dispatcher = Mock()
    monkeypatch.setattr(host.CROSS_SESSION, "_service", dispatcher)

    def worker(_params, _cancel):
        assert worker_release.wait(5)
        return {"ok": True, "summaryText": "Verified fixture report."}

    def deliver(event):
        dispatching.set()
        assert parent_resume.wait(5)
        child_results.append(gateway.continuations.resume_runtime_task_after_sub_agent(event))

    registry = SubAgentTaskRegistry(
        tmp_path / "tasks", roles=[SubAgentRole("fixture", "Fixture", "Read the fixture.")],
        handlers={"fixture": worker}, task_finished=deliver,
        wait_parent_idle=gateway.continuations.wait_runtime_session_idle,
        parent_delivery_settled=host._parent_delivery_settled,
    )
    gateway.bind_runtime_subagent_control(
        active_parent_task_ids=registry.active_parent_task_ids, cancel_task=registry.cancel_task,
        parent_delivery_pending=registry.parent_delivery_pending,
    )

    def delegate(params):
        if answer:
            gateway.questions.create({
                "sessionId": "parent", "projectRoot": str(tmp_path), "question": "Which outfit?", "blocking": False,
                "_runtimeTaskSeed": {**params["_taskSeed"], "requestedTool": "vrcforge_ask_user"},
            })
        created = registry.create_task(
            role="fixture", task="Read", display_name="Reader", parent_session_id="parent",
            params={"_taskSeed": params["_taskSeed"]},
        )["task"]
        return {"ok": True, "status": "running", "subAgentTaskId": created["id"]}

    gateway.register_tool("vrcforge_delegate_subagent", "When to use: delegate a read. When NOT to use: write.",
                          "plan/preview", delegate, effect="session")
    monkeypatch.setattr(host, "AGENT_GATEWAY", gateway)
    bind_app_turns(monkeypatch, host, gateway)
    monkeypatch.setattr(host, "TELEGRAM_SERVICE", Mock())
    monkeypatch.setattr(host.APP_TURNS, "events", Mock(broadcast=AsyncMock()))
    parent = {"sessionId": "parent", "clientTurnId": "initial", "projectRoot": str(tmp_path)}
    assert gateway.turns.run_turn({**parent, "message": "Read using the specialist."})["plan"]["reason"] == "sub_agent_pending"
    task_id = registry.list_tasks()["tasks"][0]["id"]
    if answer:
        question = gateway.questions.list(session_id="parent")["questions"][0]["questionId"]
        gateway.questions.answer(question, {"sessionId": "parent", "answer": "Original dress"})
    queued = gateway.turns.steering.enqueue_runtime_followup({"sessionId": "lane", "clientTurnId": "queued", "message": "Next input"})
    request = AgentRuntimeMessageRequest(
        message="Next input", session_id="parent", clientTurnId="queued", project_root=str(tmp_path),
        followupQueueId=queued["queueId"], followupLaneId="lane",
    )

    def assert_deferred():
        with pytest.raises(HTTPException) as failure:
            asyncio.run(turn_routes.app_agent_runtime_message(request))
        assert failure.value.status_code == 409
        assert failure.value.detail["code"] == "followup_queue_not_ready"
        assert gateway.turns.steering.list_runtime_followups(session_id="lane")[0]["status"] == "pending"
        assert len(model.requests) == 1
        dispatcher.notify_runtime_available.assert_not_called()

    try:
        direct = AgentRuntimeMessageRequest(message="Next input", session_id="parent", clientTurnId="queued")
        with pytest.raises(HTTPException) as direct_failure:
            asyncio.run(turn_routes.app_agent_runtime_message(direct))
        assert direct_failure.value.status_code == 409
        assert direct_failure.value.detail["businessStatus"]["code"] == "sub_agent_parent_delivery_pending"
        assert_deferred()
        worker_release.set()
        assert dispatching.wait(5)
        assert_deferred()
    finally:
        worker_release.set()
        parent_resume.set()
        registry._threads[task_id].join(5)
    assert len(child_results) == 1 and child_results[0]["plan"]["nextStep"] == "done"
    assert registry.get_task(task_id)["task"]["parentContinuationStatus"] == "delivered"
    dispatcher.notify_runtime_available.assert_called_once()
    sent = asyncio.run(turn_routes.app_agent_runtime_message(request))
    assert sent["plan"]["reply"] == "Queued input handled after the report."
    assert gateway.turns.steering.list_runtime_followups(session_id="lane")[0]["status"] == "acked"
    assert len(model.requests) == 3
    if answer:
        assert gateway.questions.get_public(question)["runtimeContinuationStatus"] == "delivered"
        messages = model.requests[-2]["messages"]
        assert sum(item.get("role") == "user" and item.get("content") == "Original dress" for item in messages) == 1

def test_foreground_dispatch_keeps_queued_agent_relay_attributed(tmp_path, monkeypatch):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    turn_id = "agent-forward-source-tool"
    relay = "[VRCForge agent relay]\n\nPlease review the glossary."
    queued = gateway.turns.steering.enqueue_runtime_followup({
        "sessionId": "chat-b", "runtimeSessionId": "session-b",
        "clientTurnId": turn_id, "message": relay,
    })
    run = Mock(return_value={"ok": True, "sessionId": "session-b", "clientTurnId": turn_id})
    monkeypatch.setattr(gateway.turns, "run_turn", run)
    monkeypatch.setattr(host, "AGENT_GATEWAY", gateway)
    bind_app_turns(monkeypatch, host, gateway)
    monkeypatch.setattr(host, "RUNTIME_QUEUE_PORT", gateway.turns.steering)
    monkeypatch.setattr(host, "TELEGRAM_SERVICE", Mock())
    monkeypatch.setattr(host.APP_TURNS, "events", Mock(broadcast=AsyncMock()))
    request = AgentRuntimeMessageRequest(
        message=relay, session_id="session-b", chatId="chat-b",
        clientTurnId=turn_id, followupQueueId=queued["queueId"], followupLaneId="chat-b",
    )
    assert asyncio.run(turn_routes.app_agent_runtime_message(request))["ok"]
    runtime_params = run.call_args.args[0]
    assert runtime_params["message"] == relay
    assert "_humanUserMessageSource" not in runtime_params
