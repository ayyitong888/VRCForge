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
        self._loop: asyncio.AbstractEventLoop | None = None
        self.write_warning = write_warning

    def event_loop(self) -> asyncio.AbstractEventLoop | None:
        return self._loop

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    async def connect(self, websocket: WebSocket) -> None:
        await websocket.accept()
        self._clients.add(websocket)

    async def disconnect(self, websocket: WebSocket) -> None:
        self._clients.discard(websocket)

    async def _send(self, websocket: WebSocket, message: dict[str, Any], warning: str) -> bool:
        try:
            await asyncio.wait_for(websocket.send_json(message), timeout=2.0)
            return True
        except (asyncio.TimeoutError, WebSocketDisconnect, RuntimeError):
            self._clients.discard(websocket)
        except Exception as exc:  # Transport failures go only to the diagnostic log.
            self._clients.discard(websocket)
            self.write_warning(warning, {"error": str(exc)})
        return False

    async def send_to_client(self, websocket: WebSocket, event_type: str, payload: Any) -> bool:
        return await self._send(websocket, build_event_message(event_type, payload), "Dropped stale websocket client.")

    async def broadcast(self, event_type: str, payload: Any) -> None:
        if not self._clients:
            return
        message = build_event_message(event_type, payload)
        for websocket in list(self._clients):
            await self._send(websocket, message, "Dropped stale websocket client during broadcast.")

    def broadcast_from_sync(self, event_type: str, payload: Any) -> None:
        if self._loop is not None and not self._loop.is_closed():
            asyncio.run_coroutine_threadsafe(self.broadcast(event_type, payload), self._loop)


def attach_ws(
    app: FastAPI,
    bus: DashboardEventBus,
    *,
    validate_request: Callable[..., None],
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
        await bus.connect(websocket)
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
