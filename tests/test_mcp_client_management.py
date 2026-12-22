"""Desktop MCP management from app authentication through live server shutdown."""
import asyncio
import json
import os

import httpx
import pytest

from backend.tools.mcp_client.manager import McpClients
from tests.fixtures.mcp_client_server import loopback, stdio_config


async def ready(clients, index=0):
    async with asyncio.timeout(20):
        while True:
            row = clients.status()["servers"][index]
            if row["status"] not in ("connecting", "authorizing"):
                return row
            await asyncio.sleep(0.02)


def test_app_api_controls_real_server_without_external_gateway(tmp_path, monkeypatch):
    from backend.host import composition as host

    clients = host.MCP_CLIENTS
    monkeypatch.setattr(clients, "_path", tmp_path / "connections.json")
    monkeypatch.setattr(host.APP_AUTH, "required", True)
    monkeypatch.setattr(host.APP_AUTH, "session_token", "test-app-session")
    monkeypatch.setattr(clients, "_servers", {})
    route = "/api/app/mcp-client"

    async def run():
        await clients.start()
        try:
            transport = httpx.ASGITransport(app=host.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as app:
                assert (await app.get(route)).status_code in (401, 403)
                assert (await app.post(route, json={"action": "enable", "name": "music"})).status_code in (401, 403)
                app.headers["Authorization"] = "Bearer test-app-session"
                config = {**stdio_config(tmp_path), "enabled": True, "readOnlyTools": ["echo"]}
                body = {"action": "import", "mcpServers": {"music": config}}
                result = await app.post(route, json=body)
                assert result.status_code == 200, result.text
                row = result.json()["servers"][0]
                assert row["status"] == "disabled" and not row["readOnlyTools"]
                assert "fixture-only" not in result.text and "FIXTURE_VALUE" in row["envKeys"]
                assert (await app.post(route, json=body)).status_code == 400
                assert (await app.post(route, json={"action": "enable", "name": "music"})).is_success
                connected = await ready(clients)
                assert connected["status"] == "connected", connected
                assert [t["name"] for t in connected["tools"]] == ["echo", "wait"]
                assert connected["readOnlyTools"] == []
                updated = await app.post(route, json={"action": "trust", "name": "music", "readOnlyTools": ["echo"]})
                assert updated.json()["servers"][0]["readOnlyTools"] == ["echo"]
                result = await app.post(route, json={"action": "disable", "name": "music"})
                assert result.json()["servers"][0]["tools"] == []
                assert (tmp_path / "closed").exists()
                assert (await app.post(route, json={"action": "remove", "name": "music"})).json()["servers"] == []
        finally:
            await clients.close()

    asyncio.run(run())


def test_saved_http_settings_reconnect_without_leaking_auth_to_new_target(tmp_path):
    path = tmp_path / "servers.json"

    async def run():
        async with loopback(tmp_path) as (config, requests):
            clients = McpClients(path)
            await clients.start()
            await clients.change({"action": "save", "name": "docs", "config": config})
            await clients.change({"action": "enable", "name": "docs"})
            try:
                assert (await ready(clients))["status"] == "connected"
                await clients.change({"action": "trust", "name": "docs", "readOnlyTools": ["echo"]})
            finally:
                await clients.close()
            assert ("DELETE", "/mcp") in requests
            clients = McpClients(path)
            await clients.start()
            try:
                row = await ready(clients)
                assert row["status"] == "connected" and row["readOnlyTools"] == ["echo"]
                assert "Bearer" not in json.dumps(row)
                target = {"type": "http", "url": config["url"] + "/other"}
                with pytest.raises(ValueError):
                    await clients.change({"action": "save", "name": "docs", "config": target})
                changed = await clients.change({"action": "save", "name": "docs", "config": {**target, "headers": {}}})
                row = changed["servers"][0]
                assert not row["enabled"] and not row["readOnlyTools"] and not row["headerKeys"]
                assert not any(path.endswith("/other") for _, path in requests)
            finally:
                await clients.close()

    asyncio.run(run())


@pytest.mark.skipif(os.name != "nt", reason="Windows user credential storage")
def test_browser_login_requires_a_click_and_logout_removes_access(tmp_path, monkeypatch):
    from tests.fixtures.mcp_oauth_server import oauth_server

    async def run():
        async with oauth_server(tmp_path, monkeypatch) as service:
            path = tmp_path / "connections.json"
            clients = McpClients(path)
            await clients.start()

            async def change(action, **settings):
                return (await clients.change({"action": action, "name": "music", **settings}))["servers"][0]

            try:
                await change("save", config=service.config)
                await change("enable")
                row = await ready(clients)
                assert row["status"] == "error" and not row["oauthSignedIn"] and not service.opens, row
                assert (await change("login"))["status"] == "authorizing"
                row = await ready(clients)
                assert row["status"] == "connected" and row["oauthSignedIn"], row
                assert service.token not in json.dumps(row) + path.read_text()
                assert clients.lookup("mcp__music__echo").planner.write
                await clients.close()
                clients = McpClients(path)
                await clients.start()
                assert (await ready(clients))["status"] == "connected" and service.opens == 1
                row = await change("logout")
                assert row["status"] == "disabled" and not row["oauthSignedIn"] and not clients.planner_tools()
                await change("enable")
                assert (await ready(clients))["status"] == "error" and service.opens == 1
                service.mode = "pause"
                await change("login")
                async with asyncio.timeout(5):
                    while service.opens < 2:
                        await asyncio.sleep(0.01)
                assert (await change("disable"))["status"] == "disabled"
                assert not clients.planner_tools()
            finally:
                await clients.close()

    asyncio.run(run())


def test_invalid_import_is_atomic_and_one_bad_command_does_not_stop_other_servers(tmp_path):
    path = tmp_path / "mcp-client.json"

    async def run():
        clients = McpClients(path)
        await clients.start()
        bad = {"command": str(tmp_path / "does-not-exist.exe")}
        with pytest.raises(ValueError):
            await clients.change({"action": "import", "mcpServers": {"first": bad, "second": {"url": "file:///x"}}})
        assert not path.exists() and not clients.status()["servers"]
        await clients.change({"action": "import", "mcpServers": {"first": bad, "second": stdio_config(tmp_path)}})
        try:
            for name in ("first", "second"):
                await clients.change({"action": "enable", "name": name})
            assert (await ready(clients))["status"] == "error"
            assert (await ready(clients, 1))["status"] == "connected"
            await clients.change({"action": "retry", "name": "first"})
            await clients.change({"action": "disable", "name": "first"})
            assert (await ready(clients))["status"] == "disabled"
        finally:
            await clients.close()

    asyncio.run(run())
