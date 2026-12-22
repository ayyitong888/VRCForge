"""Harmless, two-page MCP server for real stdio and loopback HTTP tests."""

import asyncio
import os
from pathlib import Path
import site
import socket
import sys
from contextlib import asynccontextmanager

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server


def make_server(directory: Path) -> Server:
    server = Server("local-fixture")
    wait_name = "wait"

    @server.list_tools()
    async def list_tools(request: types.ListToolsRequest):
        cursor = request.params.cursor if request and request.params else None
        if cursor is None:
            return types.ListToolsResult(tools=[
                types.Tool(
                    name="echo", description="Return text",
                    inputSchema={"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
                    annotations=types.ToolAnnotations(readOnlyHint=True),
                ),
            ], nextCursor="next/page")
        if cursor != "next/page":
            raise ValueError("Unexpected cursor")
        return types.ListToolsResult(tools=[
            types.Tool(name=wait_name, description="Wait until cancelled", inputSchema={"type": "object"}),
        ])

    @server.call_tool()
    async def call_tool(name: str, arguments: dict):
        nonlocal wait_name
        if name == "wait":
            suffix = "-second" if arguments.get("second") else ""
            (directory / f"waiting{suffix}").touch()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                (directory / f"cancelled{suffix}").touch()
                raise
        text = arguments["text"]
        if text == "switch catalog":
            wait_name = "wait_updated"
            await server.request_context.session.send_tool_list_changed()
        if text == "disconnect" and os.environ.get("FIXTURE_VALUE") == "fixture-only" and __name__ == "__main__":
            (directory / "dispatched").touch()
            os._exit(0)  # Simulate loss of the isolated child after receiving tools/call.
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=text)],
            structuredContent={"echo": text},
            _meta={"fixture": True},
        )

    return server


def stdio_config(directory: Path) -> dict:
    return {
        "type": "stdio", "command": sys.executable, "args": [str(Path(__file__).resolve()), str(directory)],
        # pytest isolates APPDATA. Preserve access to the installed SDK on Windows.
        "env": {"PYTHONUSERBASE": site.getuserbase(), "FIXTURE_VALUE": "fixture-only"},
    }


async def run_stdio(directory: Path):
    if "MCP_FIXTURE_HOST_SECRET" in os.environ or os.environ.get("FIXTURE_VALUE") != "fixture-only":
        raise RuntimeError("Unexpected child environment")
    print(os.environ["FIXTURE_VALUE"], file=sys.stderr, flush=True)
    server = make_server(directory)
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())
    (directory / "closed").touch()


@asynccontextmanager
async def loopback(directory: Path):
    import uvicorn
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from starlette.responses import RedirectResponse, Response

    sessions = StreamableHTTPSessionManager(make_server(directory))
    requests = []

    async def app(scope, receive, send):
        requests.append((scope["method"], scope["path"]))
        if dict(scope["headers"]).get(b"authorization") != b"Bearer local-fixture":
            await Response(status_code=401)(scope, receive, send)
        elif scope["path"] == "/redirect":
            await RedirectResponse("/mcp")(scope, receive, send)
        else:
            await sessions.handle_request(scope, receive, send)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", ws="none", access_log=False, log_config=None))
        async with sessions.run():
            task = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("Loopback server failed to start")
                    await asyncio.sleep(0.01)
                yield {
                    "type": "http", "url": f"http://127.0.0.1:{port}/mcp",
                    "headers": {"Authorization": "Bearer local-fixture"},
                }, requests
            finally:
                server.should_exit = True
                await task


if __name__ == "__main__":
    asyncio.run(run_stdio(Path(sys.argv[1])))
