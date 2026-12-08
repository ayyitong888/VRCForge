"""The managed listener serves its handshake while recovery owns runtime state."""

from backend.transport.http.system import APP_INTERNAL_SHUTDOWN_PATH
from backend.host import lifecycle as host_lifecycle
from backend.host import server as host_server
from backend.transport import auth as transport_auth
import asyncio
import hashlib
import hmac
import os
import subprocess
import sys
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException


@pytest.fixture
def managed_runtime(monkeypatch):
    from backend.host import composition as dashboard

    server = SimpleNamespace(should_exit=False)
    monkeypatch.setattr(host_server, "CURRENT_UVICORN_SERVER", server)
    monkeypatch.setattr(host_lifecycle, "DASHBOARD_RUNTIME_STARTUP_TASK", None)
    monkeypatch.setattr(dashboard.APP_AUTH, "required", True)
    monkeypatch.setattr(dashboard.APP_AUTH, "session_token", "offline-startup-token")
    monkeypatch.setattr(dashboard.DASHBOARD_LOGS, "record_debug_interaction", lambda *args, **kwargs: None)
    monkeypatch.setattr(dashboard.DASHBOARD_LOGS, "emit_log", lambda *args, **kwargs: None)
    return dashboard, server


def test_handshake_and_auth_work_while_stateful_requests_wait(managed_runtime, monkeypatch):
    dashboard, _ = managed_runtime

    async def scenario():
        recovery_started = asyncio.Event()
        finish_recovery = asyncio.Event()
        reads = []
        mcp_auth = []

        async def recover():
            recovery_started.set()
            await finish_recovery.wait()

        def read_bootstrap(**_options):
            reads.append("bootstrap")
            return {"ok": True, "runtimeContinuations": ["recovered"]}

        def authenticate_mcp(*_args, **_options):
            mcp_auth.append("checked")
            raise HTTPException(status_code=401, detail="Fixture MCP token rejected")

        monkeypatch.setattr(host_lifecycle, "on_startup", recover)
        monkeypatch.setattr(dashboard.WORKSPACE, "build_agentic_app_bootstrap_payload", read_bootstrap)
        monkeypatch.setattr(transport_auth, "authenticate", authenticate_mcp)
        await asyncio.wait_for(host_lifecycle.start_dashboard_runtime(), 1)
        await asyncio.wait_for(recovery_started.wait(), 1)
        task = host_lifecycle.DASHBOARD_RUNTIME_STARTUP_TASK
        headers = {"Authorization": "Bearer offline-startup-token", "Origin": "tauri://localhost"}
        transport = httpx.ASGITransport(app=dashboard.app, client=("127.0.0.1", 12345))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            waiting = asyncio.create_task(client.get("/api/app/bootstrap", headers=headers))
            waiting_mcp = asyncio.create_task(client.get("/mcp"))
            try:
                challenge = await asyncio.wait_for(client.get(
                    "/api/app/session-challenge?nonce=offline-probe-123",
                    headers={"Origin": "tauri://localhost"},
                ), 1)
                expected = hmac.new(b"offline-startup-token", b"vrcforge.app-session.v1\noffline-probe-123", hashlib.sha256).hexdigest()
                assert challenge.status_code == 200
                assert challenge.json()["signature"] == expected
                assert (await asyncio.wait_for(client.get("/api/health"), 1)).status_code == 200
                assert (await asyncio.wait_for(client.get("/api/app/bootstrap"), 1)).status_code == 401
                assert not waiting.done() and not reads
                assert not waiting_mcp.done() and not mcp_auth
                waiting.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await waiting
                assert not task.done()
                waiting = asyncio.create_task(client.get("/api/app/bootstrap", headers=headers))
            finally:
                finish_recovery.set()
                await task
            response = await asyncio.wait_for(waiting, 1)
            assert response.json() == {"ok": True, "runtimeContinuations": ["recovered"]}
            assert reads == ["bootstrap"]
            assert (await asyncio.wait_for(waiting_mcp, 1)).status_code == 401
            assert mcp_auth == ["checked"]

    asyncio.run(scenario())


def test_authenticated_shutdown_blocks_work_waiting_for_recovery(managed_runtime, monkeypatch):
    dashboard, server = managed_runtime

    async def scenario():
        finish_recovery = asyncio.Event()
        request_is_waiting = asyncio.Event()
        shield = asyncio.shield

        async def recover():
            await finish_recovery.wait()

        def observe_wait(task):
            if task is host_lifecycle.DASHBOARD_RUNTIME_STARTUP_TASK:
                request_is_waiting.set()
            return shield(task)

        def unexpected_read(**_options):
            pytest.fail("Closing runtime admitted a request queued during recovery")

        monkeypatch.setattr(host_lifecycle, "on_startup", recover)
        monkeypatch.setattr(asyncio, "shield", observe_wait)
        monkeypatch.setattr(dashboard.WORKSPACE, "build_agentic_app_bootstrap_payload", unexpected_read)
        await host_lifecycle.start_dashboard_runtime()
        task = host_lifecycle.DASHBOARD_RUNTIME_STARTUP_TASK
        headers = {"Authorization": "Bearer offline-startup-token"}
        path = APP_INTERNAL_SHUTDOWN_PATH
        proof = hmac.new(b"offline-startup-token", f"vrcforge.tauri-ipc-bridge.v1\nPOST\n{path}".encode(), hashlib.sha256).hexdigest()
        transport = httpx.ASGITransport(app=dashboard.app, client=("127.0.0.1", 12345))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            waiting = asyncio.create_task(client.get("/api/app/bootstrap", headers=headers))
            try:
                await asyncio.wait_for(request_is_waiting.wait(), 1)
                response = await asyncio.wait_for(client.post(path, headers={
                    **headers, "X-VRCForge-Transport": "tauri-ipc-bridge", "X-VRCForge-Transport-Proof": proof,
                }), 1)
                assert response.status_code == 202
                assert server.should_exit and not task.done()
            finally:
                finish_recovery.set()
                await task
            assert (await asyncio.wait_for(waiting, 1)).json()["error"]["code"] == "runtime_shutting_down"

    asyncio.run(scenario())


def test_recovery_failure_stops_listener_and_rejects_runtime_requests(managed_runtime, monkeypatch):
    dashboard, server = managed_runtime

    async def scenario():
        async def recover():
            raise RuntimeError("fixture private exception")

        def unexpected_read(**_options):
            pytest.fail("Failed recovery admitted a stateful request")

        monkeypatch.setattr(host_lifecycle, "on_startup", recover)
        monkeypatch.setattr(dashboard.WORKSPACE, "build_agentic_app_bootstrap_payload", unexpected_read)
        await host_lifecycle.start_dashboard_runtime()
        transport = httpx.ASGITransport(app=dashboard.app, client=("127.0.0.1", 12345))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            response = await asyncio.wait_for(client.get(
                "/api/app/bootstrap", headers={"Authorization": "Bearer offline-startup-token"},
            ), 1)
        assert server.should_exit
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "runtime_startup_failed"
        assert "fixture private exception" not in response.text

    asyncio.run(scenario())


@pytest.mark.parametrize("damaged_startup_state", ["project-cache", "diagnostic-config"])
def test_optional_disk_state_does_not_stop_managed_startup(tmp_path, damaged_startup_state):
    env = os.environ.copy()
    for key, relative in {
        "LOCALAPPDATA": "local",
        "APPDATA": "roaming",
        "VRCFORGE_USER_DATA_DIR": "user",
        "VRCFORGE_CONFIG_DIR": "config",
        "VRCFORGE_ARTIFACTS_DIR": "artifacts",
        "VRCFORGE_DATA_DIR": "data",
    }.items():
        isolated = tmp_path / relative
        isolated.mkdir()
        env[key] = str(isolated)
    program = """
import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from backend.host import composition as dashboard
from backend.host import lifecycle as host_lifecycle, server as host_server
from backend.workspace import selection as workspace_selection

case = sys.argv[1]
if case == "project-cache":
    path = workspace_selection.PROJECT_SNAPSHOT_SELECTION.cache_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "schema": "vrcforge.project_snapshot_cache.v1",
        "snapshot": {},
        "durationMs": "corrupt duration",
    }), encoding="utf-8")
    expected_warning = "Project snapshot cache could not be loaded at startup."
else:
    path = Path(sys.argv[2]) / "diagnostics.json"
    path.write_text('{"logLevel":"trace"}', encoding="utf-8")
    logger = dashboard.DASHBOARD_LOGS.manager
    dashboard.DASHBOARD_LOGS.manager = type(logger)(logger.log_dir, path, logger.privacy)
    assert dashboard.DASHBOARD_LOGS.manager.log_level == "trace"
    # A populated directory can't be replaced by a settings file on either platform.
    path.unlink()
    path.mkdir()
    (path / "kept.txt").write_text("keep", encoding="utf-8")
    expected_warning = "Diagnostic trace policy could not be saved at startup."

async def main():
    server = SimpleNamespace(should_exit=False)
    host_server.CURRENT_UVICORN_SERVER = server
    assert await host_lifecycle.initialize_managed_dashboard_runtime(server)
    assert not server.should_exit
    assert any(row["message"] == expected_warning for row in dashboard.DASHBOARD_LOGS.manager.recent_entries)
    if case == "project-cache":
        assert workspace_selection.PROJECT_SNAPSHOT_SELECTION.load_project_snapshot_cache() is None
    else:
        assert dashboard.DASHBOARD_LOGS.manager.log_level == "debug"
        assert (path / "kept.txt").read_text(encoding="utf-8") == "keep"

asyncio.run(main())
"""
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", program, damaged_startup_state, str(tmp_path)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
