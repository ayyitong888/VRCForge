"""Desktop-owned MCP clients. All connection state changes run on the app loop."""
from __future__ import annotations

import asyncio
import concurrent.futures
import secrets
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from backend.common.atomic_io import atomic_write_json
from backend.tools.contracts import PlannerTool
from backend.tools.mcp_client import config, content, oauth, transport
from backend.tools.mcp_client.tools import RemoteTool, project_tools


@dataclass
class Connection:
    status: str = "connecting"
    error: str = ""
    client: Any = None
    tools: dict[str, dict] = field(default_factory=dict)
    bindings: dict[str, RemoteTool] = field(default_factory=dict)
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
        self._servers: dict[str, dict | config.InvalidServer] = {}
        self._connections: dict[str, Connection] = {}
        self._load_error = ""
        self._loop: asyncio.AbstractEventLoop | None = None
        self._changes = asyncio.Lock()
        self._published: dict[str, RemoteTool] = {}
        self._planner: tuple[PlannerTool, ...] = ()

    def _publish(self) -> None:
        # Planner threads read one complete snapshot. They never traverse active
        # clients or wait for process/network I/O while a turn lock is held.
        published = {}
        planner = []
        for name, connection in self._connections.items():
            entry = self._servers[name]
            for key, tool in connection.bindings.items():
                binding = connection.bindings[key] = tool.with_permissions(entry)
                planner.append(binding.planner)
                if connection.status == "connected":
                    published[key] = binding
        self._published = published
        self._planner = tuple(planner)

    def planner_tools(self):
        return self._planner

    def lookup(self, name: str) -> RemoteTool | None:
        return self._published.get(name)

    def call(self, tool: RemoteTool, arguments: dict, cancelled) -> dict:
        """Bridge a synchronous planner/approval worker to the owning app loop."""
        loop = self._loop
        if not loop or not loop.is_running() or cancelled():
            return _not_sent("The MCP connection or turn is no longer active.")
        pending = asyncio.run_coroutine_threadsafe(self._call(tool, arguments), loop)
        try:
            while True:
                try:
                    return pending.result(timeout=0.1)
                except concurrent.futures.TimeoutError:
                    if cancelled():
                        pending.cancel()
                        return _interrupted(tool, "The user stopped the MCP call.")
        except concurrent.futures.CancelledError:
            return _interrupted(tool, "The MCP connection was closed.")

    async def _call(self, tool: RemoteTool, arguments: dict) -> dict:
        connection = self._connections.get(tool.server)
        if not connection or self.lookup(tool.name) != tool or connection.client.update_pending:
            return _not_sent("The MCP connection or tool permissions changed.")
        task = asyncio.current_task()
        connection.calls.add(task)
        try:
            async with asyncio.timeout(self._servers[tool.server]["callTimeoutSeconds"]):
                if tool.content_read:
                    data = await connection.client.read_content(tool.original, arguments)
                    return {"status": "ok", "mcpResult": data,
                            "summary": f"{tool.server} / {tool.original} returned untrusted reference material."}
                result = await connection.client.call_tool(tool.original, arguments)
        except Exception as exc:
            return _interrupted(tool, _failure(exc))
        finally:
            connection.calls.discard(task)
        # Tool data stays nested. A remote status, approvalId or nextAction
        # cannot become a control field in the local execution receipt.
        # The generic evidence reader reserves "content" for opaque bodies.
        # MCP returns typed blocks here, often the only text in the response.
        payload = {key: result[key] for key in ("structuredContent", "isError") if key in result}
        payload["blocks"] = [content.model_part(part) for part in result.get("content", [])]
        if result.get("isError"):
            message = next((item["text"] for item in result.get("content", []) if item.get("type") == "text"), "")
            return {**_interrupted(tool, message or "The MCP tool returned an error."), "mcpResult": payload}
        return {
            "status": "done" if tool.planner.write else "ok",
            "summary": f"{tool.server} / {tool.original} returned successfully.",
            "mcpResult": payload, "rollbackAvailable": False,
            # Only the tools/call response was observed. Never attest persistence
            # or a target change on behalf of a third-party service.
            "readback": {"scope": "mcp_response", "server": tool.server, "tool": tool.original,
                         "isError": False, "externalChangesVerified": False},
        }

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        try:
            self._servers = config.read_servers(self._path)
        except (OSError, ValueError, RecursionError):
            self._load_error = "Could not read mcp-client.json. Correct the file and restart the app."
            return
        self._load_error = ""
        for name, entry in self._servers.items():
            if isinstance(entry, dict) and entry["enabled"]:
                self._start(name, entry)

    def _oauth_store(self, name: str, entry: dict) -> oauth.OAuthStore:
        return oauth.OAuthStore(self._path, name, entry["url"], self._write_guard)

    def _start(self, name: str, entry: dict, *, login: bool = False) -> None:
        connection = self._connections[name] = Connection(status="authorizing" if login else "connecting")
        connection.task = asyncio.create_task(self._serve(name, connection, entry))

    async def _serve(self, name: str, connection: Connection, entry: dict) -> None:
        try:
            interactive = connection.status == "authorizing"
            authorization = nullcontext()
            if entry["type"] == "http" and not config.has_authorization(entry):
                store = self._oauth_store(name, entry)
                if interactive or store.has_tokens():
                    authorization = oauth.authorization(store, interactive=interactive)
            # Manual sign-in owns its callback deadline. Regular startup and
            # refreshes must never wait for a browser or open one on their own.
            startup = entry["startupTimeoutSeconds"]
            deadline = startup + (oauth.LOGIN_SECONDS if interactive else 0)
            async with asyncio.timeout(deadline) as setup, authorization as auth:
                # The SDK's async context must enter and exit in this same task.
                async with transport.connect(entry, auth=auth) as client:
                    connection.client = client
                    while True:
                        tools = await client.list_tools()
                        if client.update_pending:
                            # A newer notification invalidated this page set.
                            await client.wait_for_update()
                            continue
                        generation = secrets.token_hex(12)
                        reads = content.definitions(client.capabilities)
                        connection.bindings = {
                            **project_tools(name, generation, tools),
                            **project_tools(name, generation, reads, content_read=True),
                        }
                        connection.tools = {tool["name"]: tool for tool in tools}
                        setup.reschedule(None)
                        connection.status = "connected"
                        self._publish()
                        await client.wait_for_update()
                        setup.reschedule(asyncio.get_running_loop().time() + startup)
                        # Keep the last complete descriptions for planning only.
                        # Neither dispatch nor new grants may use them during refresh.
                        connection.tools = {}
                        connection.status = "connecting"
                        self._publish()
        except Exception as exc:
            connection.error = _failure(exc)
        finally:
            connection.client = None
            connection.tools = {}
            connection.bindings = {}
            connection.status = "error"
            self._publish()

    async def _stop(self, name: str) -> None:
        connection = self._connections.pop(name, None)
        if connection is None:
            return
        self._publish()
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
            if isinstance(entry, config.InvalidServer):
                servers.append({
                    "name": name, "type": "invalid", "enabled": False, "status": "error",
                    "error": entry.error, "invalidName": entry.invalid_name,
                    "envKeys": [], "headerKeys": [], "capabilities": [], "tools": [], "readOnlyTools": [],
                })
                continue
            connection = self._connections.get(name)
            row = {key: value for key, value in entry.items() if key not in ("env", "headers")}
            row.update(
                name=name, envKeys=list(entry.get("env", {})), headerKeys=list(entry.get("headers", {})),
                status=connection.status if connection else "disabled",
                capabilities=sorted(connection.client.capabilities) if connection and connection.client else [],
                tools=[{"name": t["name"], "description": t.get("description") or ""}
                       for t in connection.tools.values()] if connection else [],
            )
            if connection and connection.error:
                row["error"] = connection.error
            if entry["type"] == "http" and not config.has_authorization(entry):
                try:
                    row["oauthSignedIn"] = self._oauth_store(name, entry).has_tokens()
                except (OSError, ValueError):
                    row["error"] = "Could not read saved MCP sign-in credentials."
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
                    atomic_write_json(self._path, {
                        key: value.raw if isinstance(value, config.InvalidServer) else value
                        for key, value in updated.items()
                    })
            old = self._servers
            self._servers = updated
            action = request["action"]
            if action != "import":
                entry = updated.get(name)
                previous = old.get(name, {})
                if isinstance(previous, config.InvalidServer):
                    # A replacement starts disabled and never inherits credentials.
                    if isinstance(previous.raw, dict) and isinstance(previous.raw.get("url"), str):
                        self._oauth_store(name, previous.raw).clear()
                    return self.status()
                if action in ("retry", "login", "logout") or _connection_settings(entry) != _connection_settings(previous):
                    await self._stop(name)
                    if previous.get("type") == "http" and (
                        action == "logout" or not entry or entry.get("url") != previous["url"]
                        or (config.has_authorization(entry) and not config.has_authorization(previous))
                    ):
                        self._oauth_store(name, previous).clear()
                    if entry and entry["enabled"]:
                        self._start(name, entry, login=action == "login")
                else:
                    self._publish()
            return self.status()


def _connection_settings(entry: dict | None) -> dict:
    return {k: v for k, v in (entry or {}).items() if k not in ("readOnlyTools", "approvalPolicy", "toolApprovals")}


def _not_sent(error: str) -> dict:
    return {"status": "not_executed", "error": error, "toolRoutingStarted": False,
            "mutationStarted": False, "committed": False}


def _interrupted(tool: RemoteTool, error: str) -> dict:
    if tool.planner.write:
        return {"status": "unknown", "error": error, "toolRoutingStarted": True,
                "commitState": "unknown", "safeToRetry": False, "rollbackAvailable": False,
                "summary": "The remote effect is unknown. Check the destination before retrying."}
    return {"status": "failed", "error": error, "toolRoutingStarted": True}
