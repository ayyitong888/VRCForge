"""Harmless, two-page MCP server for real stdio and loopback HTTP tests."""

import asyncio
import base64
import io
import os
from pathlib import Path
import site
import socket
import sys
import wave
from contextlib import asynccontextmanager

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.stdio import stdio_server


def media_blocks():
    from PIL import Image

    image = io.BytesIO()
    Image.new("RGB", (2, 2), "teal").save(image, "PNG")
    sound = io.BytesIO()
    with wave.open(sound, "wb") as audio:
        audio.setparams((1, 2, 8000, 0, "NONE", ""))
        audio.writeframes(b"\0\0" * 32)
    return [
        types.ImageContent(type="image", mimeType="image/png", data=base64.b64encode(image.getvalue()).decode()),
        types.AudioContent(type="audio", mimeType="audio/wav", data=base64.b64encode(sound.getvalue()).decode()),
    ]


def make_server(directory: Path, on_refresh=None) -> Server:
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
        if on_refresh and wait_name == "wait_updated":
            await on_refresh()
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
        if text == "media":
            return media_blocks()
        if text == "text only":
            return [types.TextContent(type="text", text="The title is Moonlight")]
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


def content_server() -> Server:
    """A legitimate service with no tools/call or tools/list implementation."""
    server = Server("library")

    @server.list_resources()
    async def list_resources():
        return [types.Resource(name="Verse", uri="score://music/verse")]

    @server.list_resource_templates()
    async def list_templates():
        return [types.ResourceTemplate(name="Part", uriTemplate="score://music/{part}")]

    @server.read_resource()
    async def read_resource(uri):
        if str(uri) == "score://music/binary":
            return [ReadResourceContents(b"score\0bytes", "application/octet-stream")]
        if str(uri) != "score://music/verse":
            raise ValueError("Unknown part")
        return [ReadResourceContents("Verse in F minor", "text/plain")]

    @server.list_prompts()
    async def list_prompts():
        return [types.Prompt(name="arrange", arguments=[types.PromptArgument(name="part", required=True)])]

    @server.get_prompt()
    async def get_prompt(name, arguments):
        if name != "arrange":
            raise ValueError("Unknown template")
        if arguments["part"] == "media":
            return types.GetPromptResult(messages=[
                types.PromptMessage(role="user", content=part) for part in media_blocks() * 3
            ])
        text = f"Arrange {arguments['part']} for piano"
        return types.GetPromptResult(messages=[types.PromptMessage(
            role="user", content=types.TextContent(type="text", text=text))])

    return server


def stdio_config(directory: Path) -> dict:
    return {
        "type": "stdio", "command": sys.executable, "args": [str(Path(__file__).resolve()), str(directory)],
        # pytest isolates APPDATA. Preserve access to the installed SDK on Windows.
        "env": {"PYTHONUSERBASE": site.getuserbase(), "FIXTURE_VALUE": "fixture-only"},
    }


async def run_stdio(directory: Path):
    if os.environ.get("FIXTURE_PAUSE_STARTUP"):
        await asyncio.Event().wait()
    if "MCP_FIXTURE_HOST_SECRET" in os.environ or os.environ.get("FIXTURE_VALUE") != "fixture-only":
        raise RuntimeError("Unexpected child environment")
    print(os.environ["FIXTURE_VALUE"], file=sys.stderr, flush=True)
    server = content_server() if os.environ.get("FIXTURE_CONTENT_ONLY") else make_server(directory)
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())
    (directory / "closed").touch()


@asynccontextmanager
async def loopback(directory: Path, *, on_refresh=None):
    from unittest.mock import patch
    import uvicorn
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from sse_starlette.sse import AppStatus
    from starlette.responses import RedirectResponse, Response

    sessions = StreamableHTTPSessionManager(make_server(directory, on_refresh))
    requests = []

    async def app(scope, receive, send):
        requests.append((scope["method"], scope["path"]))
        if dict(scope["headers"]).get(b"authorization") != b"Bearer local-fixture":
            await Response(status_code=401)(scope, receive, send)
        elif scope["path"] == "/redirect":
            await RedirectResponse("/mcp")(scope, receive, send)
        else:
            await sessions.handle_request(scope, receive, send)

    # Each fixture owns one server. SSE remembers a previous server's
    # shutdown across event loops and would immediately close new streams.
    with patch.object(AppStatus, "should_exit", False), socket.socket() as sock:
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
