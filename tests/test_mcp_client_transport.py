"""Wire tests against the official SDK on real local pipes and TCP sockets."""

import asyncio
import logging

import httpx
import pytest

from backend.tools.mcp_client.transport import connect
from tests.fixtures.mcp_client_server import loopback, stdio_config


async def exercise(config, tmp_path):
    async with connect(config) as client:
        tools = await client.list_tools()
        assert [tool["name"] for tool in tools] == ["echo", "wait"]
        assert tools[0]["annotations"]["readOnlyHint"] is True
        assert tools[0]["inputSchema"]["required"] == ["text"]

        result = await client.call_tool("echo", {"text": "hello 世界"})
        assert result == {
            "content": [{"type": "text", "text": "hello 世界"}],
            "structuredContent": {"echo": "hello 世界"},
            "_meta": {"fixture": True},
            "isError": False,
        }
        error = await client.call_tool("echo", {})
        assert error["isError"] and "text" in error["content"][0]["text"]

        async def wait_for_marker(name):
            async with asyncio.timeout(2):
                while not (tmp_path / name).exists():
                    await asyncio.sleep(0.01)

        # The server must observe the right cancellation while the session is
        # still open. Closing either transport would also interrupt both tools.
        first = asyncio.create_task(client.call_tool("wait", {}))
        await wait_for_marker("waiting")
        second = asyncio.create_task(client.call_tool("wait", {"second": True}))
        try:
            await wait_for_marker("waiting-second")
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            await wait_for_marker("cancelled")
            assert not (tmp_path / "cancelled-second").exists()
        finally:
            second.cancel()
            await asyncio.gather(second, return_exceptions=True)
        await wait_for_marker("cancelled-second")


def test_stdio_roundtrip_environment_and_shutdown(tmp_path, monkeypatch, capfd):
    monkeypatch.setenv("MCP_FIXTURE_HOST_SECRET", "host-only")
    asyncio.run(asyncio.wait_for(exercise(stdio_config(tmp_path), tmp_path), timeout=20))
    assert (tmp_path / "closed").exists()
    assert "fixture-only" not in capfd.readouterr().err


def test_streamable_http_roundtrip_and_shutdown(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    caplog.set_level(logging.DEBUG, logger="mcp.client.streamable_http")
    caplog.set_level(logging.INFO, logger="httpx")

    async def run():
        async with loopback(tmp_path) as (config, requests):
            config["url"] += "?test=fixture-query"
            await exercise(config, tmp_path)
            assert ("DELETE", "/mcp") in requests

    asyncio.run(asyncio.wait_for(run(), timeout=20))
    assert "fixture-query" not in caplog.text
    assert "Received session ID" not in caplog.text


def test_streamable_http_rejects_redirect_before_forwarding_auth(tmp_path):
    async def run():
        async with loopback(tmp_path) as (config, requests):
            config["url"] = config["url"].replace("/mcp", "/redirect")
            try:
                async with connect(config):
                    pytest.fail("Authenticated redirect was followed")
            except* httpx.HTTPStatusError as exc:
                assert "307" in str(exc.exceptions)
            assert requests == [("POST", "/redirect")]

    asyncio.run(asyncio.wait_for(run(), timeout=20))
