"""Real OAuth exchanges over local sockets. No browser, account, or external server."""

import asyncio
from contextlib import nullcontext
import os
from urllib.parse import urlsplit

import httpx
import pytest

from backend.tools.mcp_client import oauth, transport
from tests.fixtures.mcp_oauth_server import oauth_server


def _store(tmp_path, server, name="local"):
    return oauth.OAuthStore(tmp_path / "mcp-client.json", name, server.url, nullcontext)


async def _request(store, interactive):
    async with oauth.authorization(store, interactive=interactive) as auth:
        async with httpx.AsyncClient(auth=auth, trust_env=False, follow_redirects=False) as client:
            return await client.get(store.url)


async def _closed(url):
    target = urlsplit(url)
    with pytest.raises(OSError):
        await asyncio.open_connection(target.hostname, target.port)


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")
def test_login_reconnect_refresh_and_logout(tmp_path, monkeypatch):
    async def run():
        async with oauth_server(tmp_path, monkeypatch) as server:
            store = _store(tmp_path, server)
            server.mode = "wrong_state"
            server.expires = 0
            async with oauth.authorization(store, interactive=True) as auth:
                async with httpx.AsyncClient(auth=auth, trust_env=False) as client:
                    assert (await client.get(server.url)).is_success
                    await _closed(server.callback)
            assert store.has_tokens() and server.exchanges == 1
            assert not _store(tmp_path, server, "other").has_tokens()
            other_url = oauth.OAuthStore(tmp_path / "mcp-client.json", "local", server.url + "/", nullcontext)
            assert not other_url.has_tokens()
            assert b"fixture-" not in store.path.read_bytes()
            async with oauth.authorization(_store(tmp_path, server), interactive=False) as auth:
                async with transport.connect(server.config, auth=auth) as client:
                    assert [tool["name"] for tool in await client.list_tools()] == ["echo", "wait"]
                    result = await client.call_tool("echo", {"text": "signed in"})
                    assert result["structuredContent"] == {"echo": "signed in"}
            assert server.refreshes == 1 and server.opens == server.registrations == 1
            assert (await _request(store, False)).is_success
            assert server.refreshes == 1
            server.token = None
            assert (await _request(store, False)).status_code == 401
            assert server.opens == 1 and server.registrations == 1
            other = _store(tmp_path, server, "other")
            assert (await _request(other, True)).is_success
            store.clear()
            assert other.has_tokens() and not store.has_tokens()
            other.clear()
            assert not other.has_tokens()

    asyncio.run(asyncio.wait_for(run(), 20))


@pytest.mark.parametrize("mode", ["deny", "error", "cancel", "timeout"])
def test_failed_login_closes_callback_without_persisting(tmp_path, monkeypatch, mode, caplog):
    async def run():
        async with oauth_server(tmp_path, monkeypatch) as server:
            store = _store(tmp_path, server)
            server.mode = "pause" if mode in ("cancel", "timeout") else mode
            if mode == "timeout":
                monkeypatch.setattr(oauth, "_LOGIN_SECONDS", 1)
            task = asyncio.create_task(_request(store, True))
            if mode == "cancel":
                while not server.callback:
                    await asyncio.sleep(0.01)
                task.cancel()
            error = {"cancel": asyncio.CancelledError, "timeout": TimeoutError}.get(mode, ValueError)
            with pytest.raises(error) as exc:
                await task
            assert "fixture-error-secret" not in str(exc.value) + caplog.text
            await _closed(server.callback)
            assert not store.has_tokens() and server.opens == 1

    asyncio.run(asyncio.wait_for(run(), 10))


def test_refuses_unrelated_token_endpoint_and_insecure_http(tmp_path, monkeypatch):
    async def run():
        async with oauth_server(tmp_path, monkeypatch) as server:
            store = _store(tmp_path, server)
            server.token_target = server.url + "/unrelated"
            with pytest.raises(ValueError, match="authorization failed"):
                await _request(store, True)
            assert not store.has_tokens() and server.exchanges == 0
            store.url = "http://example.invalid/mcp"
            with pytest.raises(ValueError, match="HTTPS"):
                await _request(store, True)

    asyncio.run(asyncio.wait_for(run(), 10))
