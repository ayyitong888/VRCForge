"""Exercise the registered async routes with slow synchronous service ports."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import BackgroundTasks
import pytest

from dashboard_api_models import AgentRuntimeQueueRequest
import dashboard_server


def post_endpoint(path):
    return next(route.endpoint for route in dashboard_server.app.routes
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

        gateway = SimpleNamespace(turns=SimpleNamespace(cancellation=SimpleNamespace(request_runtime_cancel=slow_result)), runtime_runs=SimpleNamespace(list_runs=lambda **kwargs: {}))
        queue = SimpleNamespace(submit_runtime_steer=slow_result, enqueue_runtime_followup=slow_result)
        monkeypatch.setattr(dashboard_server, "AGENT_GATEWAY", gateway)
        monkeypatch.setattr(dashboard_server, "RUNTIME_QUEUE_PORT", queue)
        monkeypatch.setattr(dashboard_server.EVENT_BUS, "broadcast", AsyncMock())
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
        gateway = SimpleNamespace(turns=SimpleNamespace(cancellation=SimpleNamespace(request_runtime_cancel=request_stop)))
        background = BackgroundTasks()
        notifications = []
        monkeypatch.setattr(dashboard_server, "AGENT_GATEWAY", gateway)
        monkeypatch.setattr(dashboard_server.EVENT_BUS, "broadcast_from_sync", lambda *event: notifications.append(event))
        route = post_endpoint("/api/app/agent/runs/cancel")
        request = SimpleNamespace(session_id="session", turn_id="turn", client_turn_id="cid", reason="user_stop")
        payload = await route(request, background)

        assert payload["dispatchStopped"] is True
        assert notifications == [("agentRuntimeCancel", payload)]
        assert not cleaned
        await background()
        assert cleaned == [("session", "turn", "cid")]

    asyncio.run(exercise())
