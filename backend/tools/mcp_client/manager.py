"""Desktop-owned MCP clients. All connection state changes run on the app loop."""
from __future__ import annotations

import asyncio
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from backend.common.atomic_io import atomic_write_json
from backend.tools.mcp_client import config, transport


@dataclass
class Connection:
    status: str = "connecting"
    error: str = ""
    client: Any = None
    tools: dict[str, dict] = field(default_factory=dict)
    task: asyncio.Task | None = None
    calls: set[asyncio.Task] = field(default_factory=set)


def _failure(exc: Exception) -> str:
    # Transport exceptions may contain request headers, URLs, or process output.
    while isinstance(exc, ExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    if isinstance(exc, FileNotFoundError):
        return "The MCP server command was not found."
    if isinstance(exc, TimeoutError):
        return "The MCP server timed out."
    response = getattr(exc, "response", None)
    if code := getattr(response, "status_code", None):
        return f"The MCP endpoint returned HTTP {code}."
    return f"MCP connection failed ({type(exc).__name__})."


class McpClients:
    def __init__(self, path: Path, write_guard=nullcontext):
        self._path = path
        self._write_guard = write_guard
        self._servers: dict[str, dict] = {}
        self._connections: dict[str, Connection] = {}
        self._load_error = ""
        self._loop: asyncio.AbstractEventLoop | None = None
        self._changes = asyncio.Lock()

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        try:
            self._servers = config.read_servers(self._path)
        except (OSError, ValueError, RecursionError):
            self._load_error = "Could not read mcp-client.json. Correct the file and restart the app."
            return
        self._load_error = ""
        for name, entry in self._servers.items():
            if entry["enabled"]:
                self._start(name, entry)

    def _start(self, name: str, entry: dict) -> None:
        connection = self._connections[name] = Connection()
        connection.task = asyncio.create_task(self._serve(connection, entry))

    async def _serve(self, connection: Connection, entry: dict) -> None:
        try:
            async with asyncio.timeout(30) as setup:
                # The SDK's async context must enter and exit in this same task.
                async with transport.connect(entry) as client:
                    tools = await client.list_tools()
                    connection.tools = {tool["name"]: tool for tool in tools}
                    if len(connection.tools) != len(tools):
                        raise ValueError("Duplicate tool name.")
                    setup.reschedule(None)
                    connection.client = client
                    connection.status = "connected"
                    await asyncio.Event().wait()
        except Exception as exc:
            connection.error = _failure(exc)
        finally:
            connection.client = None
            connection.tools = {}
            connection.status = "error"

    async def _stop(self, name: str) -> None:
        connection = self._connections.pop(name, None)
        if connection is None:
            return
        calls = tuple(connection.calls)
        for call in calls:
            call.cancel()
        if calls:
            await asyncio.gather(*calls, return_exceptions=True)
        connection.task.cancel()
        await asyncio.gather(connection.task, return_exceptions=True)

    async def close(self) -> None:
        async with self._changes:
            self._loop = None
            await asyncio.gather(*(self._stop(name) for name in tuple(self._connections)))

    def status(self) -> dict:
        if self._load_error:
            raise ValueError(self._load_error)
        servers = []
        for name, entry in self._servers.items():
            connection = self._connections.get(name)
            row = {key: value for key, value in entry.items() if key not in ("env", "headers")}
            row.update(
                name=name, envKeys=list(entry.get("env", {})), headerKeys=list(entry.get("headers", {})),
                status=connection.status if connection else "disabled",
                tools=[{"name": t["name"], "description": t.get("description") or ""}
                       for t in connection.tools.values()] if connection else [],
            )
            if connection and connection.error:
                row["error"] = connection.error
            servers.append(row)
        return {"ok": True, "servers": servers}

    async def change(self, request: dict) -> dict:
        async with self._changes:
            if self._load_error:
                raise ValueError(self._load_error)
            if self._loop is None:
                raise ValueError("The MCP client is not running.")
            name = request.get("name")
            active = self._connections.get(name) if isinstance(name, str) else None
            updated = config.apply_change(self._servers, request, set(active.tools) if active else set())
            if updated != self._servers:
                with self._write_guard():
                    atomic_write_json(self._path, updated)
            old = self._servers
            self._servers = updated
            if request["action"] != "import":
                entry = updated.get(name)
                if request["action"] == "retry" or _connection_settings(entry) != _connection_settings(old.get(name)):
                    await self._stop(name)
                    if entry and entry["enabled"]:
                        self._start(name, entry)
            return self.status()


def _connection_settings(entry: dict | None) -> dict:
    return {k: v for k, v in (entry or {}).items() if k != "readOnlyTools"}
