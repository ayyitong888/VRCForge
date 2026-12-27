from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect

from backend.notifications.events import build_event_message
from backend.transport.auth import extract_websocket_auth_token


class DashboardEventBus:
    def __init__(self, write_warning: Callable[[str, dict[str, Any]], None]) -> None:
        self._clients: set[WebSocket] = set()
        self._desktop: WebSocket | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self.write_warning = write_warning
        self._sending = asyncio.Lock()
        self._turn_seq = 0

    def event_loop(self) -> asyncio.AbstractEventLoop | None:
        return self._loop

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    async def connect(self, websocket: WebSocket, *, desktop: bool = False) -> None:
        await websocket.accept()
        self._clients.add(websocket)
        if desktop:
            self._desktop = websocket

    async def disconnect(self, websocket: WebSocket) -> None:
        self._clients.discard(websocket)
        if self._desktop is websocket:
            self._desktop = None

    async def _send(self, websocket: WebSocket, message: dict[str, Any], warning: str) -> bool:
        try:
            await asyncio.wait_for(websocket.send_json(message), timeout=2.0)
            return True
        except (asyncio.TimeoutError, WebSocketDisconnect, RuntimeError):
            await self.disconnect(websocket)
        except Exception as exc:  # Transport failures go only to the diagnostic log.
            await self.disconnect(websocket)
            self.write_warning(warning, {"error": str(exc)})
        return False

    async def send_to_client(self, websocket: WebSocket, event_type: str, payload: Any) -> bool:
        return await self._send(websocket, build_event_message(event_type, payload), "Dropped stale websocket client.")

    def send_to_desktop_from_sync(self, event_type: str, payload: Any) -> bool:
        socket, loop = self._desktop, self._loop
        if socket is None or loop is None or not loop.is_running():
            return False
        try:
            loop.call_soon_threadsafe(lambda: loop.create_task(self.send_to_client(socket, event_type, payload)))
        except RuntimeError:  # The desktop closed while its worker was finishing.
            return False
        return True

    async def broadcast(self, event_type: str, payload: Any) -> None:
        # Both producers enter the same loop queue before contending for the fair lock.
        await asyncio.wrap_future(self._enqueue(asyncio.get_running_loop(), event_type, payload))

    def _enqueue(self, loop, event_type, payload):
        send = self._broadcast(event_type, payload)
        try:
            return asyncio.run_coroutine_threadsafe(send, loop)
        except RuntimeError:
            send.close()
            raise

    async def _broadcast(self, event_type: str, payload: Any) -> None:
        async with self._sending:
            if not self._clients:
                return
            if event_type == "agentRuntimeDelta":
                self._turn_seq += 1
                payload = {**payload, "turnSeq": self._turn_seq}
            message = build_event_message(event_type, payload)
            for websocket in list(self._clients):
                await self._send(websocket, message, "Dropped stale websocket client during broadcast.")

    def broadcast_from_sync(self, event_type: str, payload: Any) -> None:
        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                self._enqueue(loop, event_type, payload)
            except RuntimeError:  # Loop closed during shutdown.
                return


def attach_ws(
    app: FastAPI,
    bus: DashboardEventBus,
    *,
    validate_request: Callable[..., None],
    desktop_bridge: Callable[[WebSocket], bool] | None = None,
    startup_error: Callable[[], Awaitable[dict[str, Any] | None]],
    hello_snapshot: Callable[[], dict[str, Any]],
) -> None:
    @app.websocket("/ws")
    async def dashboard_socket(websocket: WebSocket) -> None:
        client_host = websocket.client.host if websocket.client else ""
        origin = websocket.headers.get("origin", "").strip()
        supplied = extract_websocket_auth_token(websocket.headers)
        try:
            validate_request(client_host=client_host, origin=origin, supplied_token=supplied)
        except HTTPException as exc:
            await websocket.close(code=1008, reason=str(exc.detail))
            return

        error = await startup_error()
        if error is not None:
            await websocket.close(code=1011, reason=error["message"])
            return
        desktop = origin == "tauri://localhost" and desktop_bridge is not None and desktop_bridge(websocket)
        await bus.connect(websocket, desktop=desktop)
        try:
            payload = {} if origin == "tauri://localhost" else await asyncio.to_thread(hello_snapshot)
            if await bus.send_to_client(websocket, "hello", payload):
                while True:
                    await websocket.receive_text()
        except (WebSocketDisconnect, RuntimeError):
            pass
        except Exception as exc:
            bus.write_warning("WebSocket client closed unexpectedly.", {"error": str(exc)})
        finally:
            await bus.disconnect(websocket)
