from __future__ import annotations

import asyncio
from threading import Thread
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.diagnostics.logs import DashboardLogs
from backend.transport.ws import DashboardEventBus, attach_ws


@pytest.mark.parametrize(("token", "code"), [("wrong", 1008), ("fixture", 1011)])
def test_socket_gate_closes_before_accept_or_hello(token, code):
    def validate(*, client_host, origin, supplied_token):
        if supplied_token != "fixture":
            raise HTTPException(status_code=401, detail="unauthorized")

    app = FastAPI()
    bus = DashboardEventBus(Mock())
    startup_error = AsyncMock(return_value={"message": "startup failed"})
    hello_snapshot = Mock()
    attach_ws(app, bus, validate_request=validate, startup_error=startup_error, hello_snapshot=hello_snapshot)

    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as caught:
            with client.websocket_connect("/ws", headers={"Authorization": f"Bearer {token}"}):
                pytest.fail("The socket was accepted")
    assert caught.value.code == code
    assert caught.value.reason == ("unauthorized" if code == 1008 else "startup failed")
    assert startup_error.await_count == int(code == 1011)
    hello_snapshot.assert_not_called()


def test_failed_socket_writes_one_warning_without_broadcasting_a_log():
    manager = Mock()
    publish = Mock()
    publish_async = AsyncMock()
    logs = DashboardLogs(manager, lambda: {"projectPath": "sample"}, publish, publish_async)
    bus = DashboardEventBus(logs.write_socket_warning)
    broken, healthy = AsyncMock(), AsyncMock()
    broken.send_json.side_effect = OSError("unavailable")

    async def scenario():
        await bus.connect(broken)
        await bus.connect(healthy)
        await bus.broadcast("progress", {"count": 1})
        await bus.broadcast("progress", {"count": 2})

    asyncio.run(scenario())
    broken.send_json.assert_awaited_once()
    assert [call.args[0]["payload"]["count"] for call in healthy.send_json.await_args_list] == [1, 2]
    manager.emit.assert_called_once_with(
        "warn", "socket", "Dropped stale websocket client during broadcast.",
        {"error": "unavailable"}, context={"projectPath": "sample"},
    )
    publish.assert_not_called()
    publish_async.assert_not_awaited()


def test_worker_and_async_broadcasts_are_fifo_even_during_slow_send():
    async def scenario():
        bus = DashboardEventBus(Mock())
        bus.set_loop(asyncio.get_running_loop())
        socket = AsyncMock()
        received = []

        async def send(message):
            if message["payload"]["phase"] == "waiting_for_model":
                await asyncio.sleep(0.02)
            received.append(message["payload"])

        socket.send_json.side_effect = send
        await bus.connect(socket)
        # Keep the loop on this tick until the worker has enqueued but cannot yet send.
        part = {"itemId": "r", "regime": "raw", "delta": " "}
        worker = Thread(target=bus.broadcast_from_sync, args=("agentRuntimeDelta", {
            "phase": "waiting_for_model", "reasoningDelta": part,
        }))
        worker.start()
        worker.join(timeout=2)
        assert not worker.is_alive()
        await bus.broadcast("agentRuntimeDelta", {"phase": "running_tool"})
        assert [row["phase"] for row in received] == ["waiting_for_model", "running_tool"]
        assert received[0]["reasoningDelta"] == part
        assert 0 < received[0]["turnSeq"] < received[1]["turnSeq"]

    asyncio.run(scenario())
