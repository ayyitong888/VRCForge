"""The embedded Doctor and the desktop must see one project-scoped connection sample."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
import hashlib
import hmac
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from backend.diagnostics.doctor import agent_report_evidence
from backend.diagnostics.sidebar import DoctorSidebar
from backend.host import composition as host
from backend.host import lifecycle
from backend.workspace import readiness

ACK = "/api/app/doctor/sidebar"


def _ipc_headers(method, path):
    proof = hmac.new(b"sidebar-fixture", f"vrcforge.tauri-ipc-bridge.v1\n{method}\n{path}".encode(), hashlib.sha256)
    return {"X-VRCForge-Transport": "tauri-ipc-bridge", "X-VRCForge-Transport-Proof": proof.hexdigest()}


@pytest.fixture
def desktop(monkeypatch):
    bus = host.EVENT_BUS

    @asynccontextmanager
    async def lifespan(_app):
        bus.set_loop(asyncio.get_running_loop())
        yield

    monkeypatch.setattr(bus, "_clients", set())
    monkeypatch.setattr(bus, "_loop", None)
    monkeypatch.setattr(lifecycle, "DASHBOARD_RUNTIME_STARTUP_TASK", None)
    monkeypatch.setattr(host.APP_AUTH, "required", True)
    monkeypatch.setattr(host.APP_AUTH, "session_token", "sidebar-fixture")
    monkeypatch.setattr(host.app.router, "lifespan_context", lifespan)
    headers = {"Authorization": "Bearer sidebar-fixture", "Origin": "tauri://localhost"}
    with TestClient(host.app, headers=headers) as client:
        yield client


def test_project_doctor_refreshes_visible_sidebar_from_one_probe(desktop, tmp_path, monkeypatch):
    project = str(tmp_path)
    probe = Mock(return_value={
        "projectPath": project, "connected": True, "unityInstanceRegistered": True,
        "coreVersionMatched": True, "readiness": {"ready": True}, "tools": {"vrcForgeToolsCount": 19},
    })
    monkeypatch.setattr(type(host.UNITY_STATUS), "build_unity_status_snapshot", probe)
    global_status = readiness.CURRENT_UNITY_STATUS
    result = desktop.get("/api/app/doctor", params={"projectPath": project}).json()
    snapshot = result["unityReadiness"]
    assert "projectPath" not in snapshot
    assert snapshot["components"]["vrcForgeUnityTools"]["detail"]["readiness"]["ready"]
    instance = next(item for item in result["checks"] if item["id"] == "unity.mcp.instance")
    assert snapshot["components"]["unityMcpInstance"]["status"] == instance["status"] == "ok"
    assert "detail" not in snapshot["components"]["unityMcpBridgeReachable"]
    probe.assert_called_once()
    probe.reset_mock()

    def read_in_turn():
        sessions = host.AGENT_GATEWAY.runtime_sessions
        sessions.set_stream_context({"sessionId": "chat", "turnId": "current", "clientTurnId": "turn"})
        try:
            return host.DIAGNOSTICS.doctor_report_for_agent_sync({"projectPath": project})
        finally:
            sessions.clear_stream_context()
            host.EVENT_BUS.broadcast_from_sync("turnFinished", {})

    with desktop.websocket_connect("/ws", headers=_ipc_headers("GET", "/ws")) as ws, ThreadPoolExecutor(1) as pool:
        assert ws.receive_json()["type"] == "hello"
        turn = pool.submit(read_in_turn)
        event = ws.receive_json()
        assert event["type"] == "doctorUnityReadiness"
        request = event["payload"]
        assert request["projectPath"] == project and request["components"] == snapshot["components"]
        body = {"requestId": request["requestId"], "projectPath": project, "panel": "visible",
                "previousStatus": "warning", "currentStatus": "ok",
                "previousNotice": "unavailable", "currentNotice": "none"}
        headers = _ipc_headers("POST", ACK)
        assert desktop.post(ACK, json=body).status_code == 403
        assert desktop.post(ACK, headers=headers, json={**body, "projectPath": "other"}).json()["ok"] is False
        assert desktop.post(ACK, headers=headers, json=body).json()["ok"] is True
        assert desktop.post(ACK, headers=headers, json=body).json()["ok"] is False
        report = turn.result(timeout=4)
        assert "unityReadiness" not in report
        sidebar = agent_report_evidence(report)["unitySidebar"]
        assert sidebar["panel"] == "visible" and sidebar["instanceMatchesDoctor"] is True
        assert sidebar["previousNotice"] == "unavailable" and sidebar["currentNotice"] == "none"
        assert sidebar["previousStatus"] == "warning" and sidebar["currentStatus"] == sidebar["doctorStatus"] == "ok"
        probe.assert_called_once()
    assert readiness.CURRENT_UNITY_STATUS is global_status
    external = host.DIAGNOSTICS.doctor_report_for_agent_sync({"projectPath": project})
    assert "unitySidebar" not in external and "unityReadiness" not in external


@pytest.mark.parametrize("panel", ["different_project", "hidden", "cancelled", "desktop_unavailable"])
def test_missing_row_must_not_report_a_displayed_status(panel):
    def send(_event, request):
        if panel in {"hidden", "different_project"}:
            sidebar.acknowledge({**request, "panel": panel, "currentStatus": "ok", "currentNotice": "none"})
        return panel != "desktop_unavailable"

    sidebar = DoctorSidebar(send, lambda: {"sessionId": "chat", "turnId": "turn"}, lambda **_: panel == "cancelled")
    status = sidebar.observe({"projectPath": "sample", "components": {
        "unityMcpInstance": {"status": "ok", "message": "Connected"},
        "unityMcpBridgeReachable": {"status": "ok"}, "vrcForgeUnityTools": {"status": "ok"},
    }})
    assert status["doctorStatus"] == "ok" and status.get("reason", status["panel"]) == panel
    assert "currentStatus" not in status and "currentNotice" not in status and "instanceMatchesDoctor" not in status
