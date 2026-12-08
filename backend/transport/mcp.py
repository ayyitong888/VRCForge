"""ASGI mount for the authenticated external Agent MCP transport."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from fastapi.responses import JSONResponse


class AgentMcpMount:
    def __init__(self) -> None:
        self.app = None

    def publish(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if self.app is None:
            response = JSONResponse({"ok": False, "error": "Agent MCP app is not ready."}, status_code=503)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _notify_mcp_pending_approval(_approval: dict[str, Any], *, broadcast_approvals: Callable) -> None:
    """Schedule the narrow external-MCP pending-approval UI refresh."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    loop.create_task(broadcast_approvals())


def _notify_mcp_connection_changed(*, broadcast: Callable, connection_component: Callable) -> None:
    """Push only the external connection component after session lifecycle changes."""
    loop = asyncio.get_running_loop()
    loop.create_task(broadcast("agentConnection", {"component": connection_component()}))


async def initialize_agent_mcp_mount(*, create_app: Callable, publish_app: Callable, emit_log: Callable) -> None:
    try:
        publish_app(create_app())
        emit_log("info", "agent", "Agent MCP app initialized.", {"mcpPath": "/mcp"})
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - external MCP must not block the desktop agent.
        publish_app(None)
        emit_log("warn", "agent", "Agent MCP app failed to initialize; desktop normal-agent mode remains available.", {"error": str(exc)})
    finally:
        publish_app(None)
