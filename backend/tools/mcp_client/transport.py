"""Desktop-only outbound MCP sessions. The manager owns each context in one task."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from contextvars import ContextVar
from typing import TYPE_CHECKING

from backend.tools.mcp_client.config import DEFAULT_CALL_SECONDS, DEFAULT_STARTUP_SECONDS

if TYPE_CHECKING:
    from mcp import ClientSession
    from mcp.shared.message import SessionMessage

_call_id: ContextVar[int | str | None] = ContextVar("mcp_call_id", default=None)


class _CallWriter:
    """Observe the SDK-assigned ID in the calling task, after a successful send."""

    def __init__(self, stream):
        self._stream = stream
        self.changed = asyncio.Event()
        self.closed = False

    async def __aenter__(self):
        await self._stream.__aenter__()
        return self

    async def __aexit__(self, *exc):
        self.closed = True
        self.changed.set()
        return await self._stream.__aexit__(*exc)

    async def send(self, message: SessionMessage):
        from mcp.types import JSONRPCRequest

        await self._stream.send(message)
        request = message.message.root
        if isinstance(request, JSONRPCRequest):
            _call_id.set(request.id)


class _Client:
    def __init__(self, session: ClientSession, writer: _CallWriter, capabilities):
        self._session = session
        self._writer = writer
        self.capabilities = frozenset(name for name in ("tools", "resources", "prompts")
                                      if getattr(capabilities, name) is not None)

    @property
    def update_pending(self) -> bool:
        return self._writer.changed.is_set()

    async def wait_for_update(self) -> None:
        await self._writer.changed.wait()
        if self._writer.closed:
            raise ConnectionError("MCP transport closed.")
        self._writer.changed.clear()

    async def list_tools(self) -> list[dict]:
        from mcp.types import PaginatedRequestParams

        if "tools" not in self.capabilities:
            return []
        tools = []
        params = None
        while True:
            page = await self._session.list_tools(params=params)
            tools.extend(tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in page.tools)
            if page.nextCursor is None:
                return tools
            params = PaginatedRequestParams(cursor=page.nextCursor)

    async def call_tool(self, name: str, arguments: dict) -> dict:
        async with self._cancellable():
            result = await self._session.call_tool(name, arguments)
            return result.model_dump(mode="json", by_alias=True, exclude_none=True)

    async def read_content(self, operation: str, arguments: dict) -> dict:
        from backend.tools.mcp_client import content

        async with self._cancellable():
            return await content.request(self._session, operation, arguments)

    @asynccontextmanager
    async def _cancellable(self):
        from mcp.types import CancelledNotification, CancelledNotificationParams, ClientNotification

        token = _call_id.set(None)
        try:
            yield
        except asyncio.CancelledError:
            if (request_id := _call_id.get()) is not None:
                # Best effort only. The peer may already have applied changes.
                with suppress(Exception):
                    async with asyncio.timeout(1):
                        await self._session.send_notification(ClientNotification(
                            CancelledNotification(params=CancelledNotificationParams(requestId=request_id))
                        ))
            raise
        finally:
            _call_id.reset(token)


@asynccontextmanager
async def connect(config: dict, *, auth=None):
    from mcp import ClientSession

    async with AsyncExitStack() as stack:
        # SDK tasks log raw frames, session IDs, URLs and response headers.
        # Filter only their context, leaving other HTTP and application logs alone.
        in_sdk = ContextVar("mcp_client_io", default=False)
        stack.callback(in_sdk.reset, in_sdk.set(True))

        def outside_sdk(record):
            return not in_sdk.get()

        for name in ("root", "mcp.client.stdio", "mcp.client.streamable_http", "httpx", "httpcore.http11"):
            logger = logging.getLogger(name)
            logger.addFilter(outside_sdk)
            stack.callback(logger.removeFilter, outside_sdk)

        if config["type"] == "stdio":
            from mcp.client.stdio import StdioServerParameters, stdio_client

            # The SDK merges only its platform allowlist with the explicit env.
            params = StdioServerParameters(command=config["command"], args=config["args"], env=config["env"])
            errlog = stack.enter_context(open(os.devnull, "w"))
            read, write = await stack.enter_async_context(stdio_client(params, errlog=errlog))
        elif config["type"] == "http":
            import httpx
            from mcp.client.streamable_http import streamable_http_client

            startup = config.get("startupTimeoutSeconds", DEFAULT_STARTUP_SECONDS)
            call = config.get("callTimeoutSeconds", DEFAULT_CALL_SECONDS)
            # The session's shared event stream also carries initialization.
            # Individual requests have their own cancellable deadline.
            http = await stack.enter_async_context(httpx.AsyncClient(
                headers=config["headers"], auth=auth, trust_env=False, follow_redirects=False,
                timeout=httpx.Timeout(startup, read=max(startup, call)),
            ))
            read, write, _ = await stack.enter_async_context(streamable_http_client(config["url"], http_client=http))
        else:
            raise ValueError("Unsupported MCP transport")

        from mcp.types import ServerNotification, ToolListChangedNotification

        writer = _CallWriter(write)

        async def on_message(message):
            if isinstance(message, ServerNotification) and isinstance(message.root, ToolListChangedNotification):
                writer.changed.set()

        session = await stack.enter_async_context(ClientSession(read, writer, message_handler=on_message))
        initialized = await session.initialize()
        token = in_sdk.set(False)
        try:
            yield _Client(session, writer, initialized.capabilities)
        finally:
            in_sdk.reset(token)
