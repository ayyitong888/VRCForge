"""Desktop-only outbound MCP sessions. The manager owns each context in one task."""

from __future__ import annotations

import logging
import os
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mcp import ClientSession


class _Client:
    def __init__(self, session: ClientSession):
        self._session = session

    async def list_tools(self) -> list[dict]:
        from mcp.types import PaginatedRequestParams

        tools = []
        params = None
        while True:
            page = await self._session.list_tools(params=params)
            tools.extend(tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in page.tools)
            if page.nextCursor is None:
                return tools
            params = PaginatedRequestParams(cursor=page.nextCursor)

    async def call_tool(self, name: str, arguments: dict) -> dict:
        result = await self._session.call_tool(name, arguments)
        return result.model_dump(mode="json", by_alias=True, exclude_none=True)


@asynccontextmanager
async def connect(config: dict):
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

            http = await stack.enter_async_context(httpx.AsyncClient(
                headers=config["headers"], trust_env=False, follow_redirects=False,
                timeout=httpx.Timeout(30, read=300),
            ))
            read, write, _ = await stack.enter_async_context(streamable_http_client(config["url"], http_client=http))
        else:
            raise ValueError("Unsupported MCP transport")

        session = await stack.enter_async_context(ClientSession(read, write))
        await session.initialize()
        token = in_sdk.set(False)
        try:
            yield _Client(session)
        finally:
            in_sdk.reset(token)
