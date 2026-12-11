"""Exercise the registered async routes with slow synchronous service ports."""
import asyncio
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import BackgroundTasks
import pytest

from dashboard_api_models import AgentRuntimeCancelRequest, AgentRuntimeQueueRequest
from backend.host import composition
from backend.host.gateway import AgentGateway


def post_endpoint(path):
    return next(route.endpoint for route in composition.app.routes
                if route.path == path and "POST" in route.methods)


@pytest.mark.parametrize("operation", ["cancel", "steer", "enqueue"])
def test_runtime_mutation_does_not_block_event_loop(operation, monkeypatch):
    def slow_result(*args, **kwargs):
        time.sleep(0.15)
        return {"ok": True, "accepted": True}

    async def exercise():
        ticks = 0

        async def heartbeat():
            nonlocal ticks
            while True:
                ticks += 1
                await asyncio.sleep(0.005)

        queue = SimpleNamespace(submit_runtime_steer=slow_result, enqueue_runtime_followup=slow_result)
        monkeypatch.setattr(composition.APP_TURNS.engine.cancellation, "request_runtime_cancel", slow_result)
        monkeypatch.setattr(composition.APP_TURNS, "runs", SimpleNamespace(list_runs=lambda **kwargs: {}))
        monkeypatch.setattr(composition, "RUNTIME_QUEUE_PORT", queue)
        monkeypatch.setattr(composition.EVENT_BUS, "broadcast", AsyncMock())
        if operation == "cancel":
            route = post_endpoint("/api/app/agent/runs/cancel")
            request = SimpleNamespace(session_id="session", turn_id="turn", client_turn_id="cid", reason="user stop")
        else:
            route = post_endpoint("/api/app/agent/runs/queue")
            request = AgentRuntimeQueueRequest(
                sessionId="session", laneId="session", clientTurnId="cid",
                targetClientTurnId="owner" if operation == "steer" else None,
                message="continue", attachments=[], projectType="general", projectPath="", projectRoot="",
                provider="fixture", providerLabel="fixture", planMode=False, model="fixture",
            )
        task = asyncio.create_task(heartbeat())
        try:
            await asyncio.sleep(0)
            before = ticks
            result = await (route(request, BackgroundTasks()) if operation == "cancel" else route(request))
            assert result["ok"] is True
            assert ticks - before >= 3, f"{operation} blocked the event loop"
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    asyncio.run(exercise())

def test_runtime_cancel_acknowledges_stop_before_owned_work_cleanup(monkeypatch):
    cleaned = []

    def request_stop(params, *, defer_cleanup):
        defer_cleanup(cleaned.append, (params["session_id"], params["turnId"], params["clientTurnId"]))
        return {"ok": True, "status": "cancel_requested", "dispatchStopped": True}

    async def exercise():
        background = BackgroundTasks()
        notifications = []
        monkeypatch.setattr(composition.APP_TURNS.engine.cancellation, "request_runtime_cancel", request_stop)
        monkeypatch.setattr(composition.EVENT_BUS, "broadcast_from_sync", lambda *event: notifications.append(event))
        route = post_endpoint("/api/app/agent/runs/cancel")
        request = SimpleNamespace(session_id="session", turn_id="turn", client_turn_id="cid", reason="user_stop")
        payload = await route(request, background)

        assert payload["dispatchStopped"] is True
        assert notifications == [("agentRuntimeCancel", payload)]
        assert not cleaned
        await background()
        assert cleaned == [("session", "turn", "cid")]

    asyncio.run(exercise())


def test_runtime_stop_fences_dispatch_with_gateway_lock_held(tmp_path, monkeypatch):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    state = gateway.runtime_sessions
    owner = {"session_id": "session-a", "turn_id": "server-a", "client_turn_id": "client"}
    other = {"session_id": "session-b", "turn_id": "server-b", "client_turn_id": "client"}
    assert state.begin_turn(**owner)
    assert state.begin_turn(**other)
    queued = state.queue_turn(session_id="session-a", turn_id="server-queued", client_turn_id="queued")
    assert queued is not None and not queued.is_set()
    assert state.admit_core_dispatch(**owner, write=True, settlement_read=False)
    assert state.submit_steer(session_id="session-a", target_client_turn_id="client", input_id="steer", message="update")["accepted"]
    signals = state.turn_signals(**owner)
    assert signals.steer_pending()
    monkeypatch.setattr(composition.APP_TURNS, "engine", gateway.turns)
    monkeypatch.setattr(composition.EVENT_BUS, "broadcast_from_sync", lambda *_: None)

    locked = threading.Event()
    release = threading.Event()

    def stall_gateway():
        with state.shared_state_lock:
            locked.set()
            release.wait(5)

    blocker = threading.Thread(target=stall_gateway)
    blocker.start()

    async def exercise():
        route = post_endpoint("/api/app/agent/runs/cancel")
        request = AgentRuntimeCancelRequest(sessionId="session-a", clientTurnId="client")
        background = BackgroundTasks()
        try:
            result = await asyncio.wait_for(route(request, background), timeout=1)
            assert result["dispatchStopped"] is True
            assert result["unityWriteMayHaveExecuted"] is True
            assert result["turnId"] == owner["turn_id"]
            assert signals.cancelled() and not signals.steer_pending()
            assert state.consume_cancel_reason(**owner) == "user_stop"
            assert signals.cancelled()
            assert not state.admit_core_dispatch(**owner, write=True, settlement_read=False)
            assert state.admit_core_dispatch(**owner, write=False, settlement_read=True)
            assert state.admit_core_dispatch(**other, write=True, settlement_read=False)
            result = await asyncio.wait_for(route(request, background), timeout=1)
            assert result["dispatchStopped"] is True
            queue_request = AgentRuntimeCancelRequest(sessionId="session-a", clientTurnId="queued")
            result = await asyncio.wait_for(route(queue_request, background), timeout=1)
            assert result["dispatchStopped"] is True and result["turnId"] == "server-queued"
            assert queued.is_set()
            assert not release.is_set()
        finally:
            release.set()
        await background()
        events = gateway.runtime_runs.read_events(limit=0)
        assert sorted(event["turnId"] for event in events if event["event"] == "runtime_turn_cancel_requested") == [
            "server-a", "server-queued",
        ]

    try:
        assert locked.wait(3)
        asyncio.run(exercise())
    finally:
        release.set()
        blocker.join(5)
