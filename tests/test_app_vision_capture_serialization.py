"""App HTTP capture requests retain public aliases at the approval boundary."""

from __future__ import annotations


from dataclasses import replace
from functools import partial
import json
import os
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from approved_unity_execution import current_approved_unity_execution
from backend.application.capture import request_supervised_vision_capture
from backend.transport.http.vision import build_vision_http_router
from backend.unity import capture, shaders
from backend.common import values as backend_values
from backend.host import composition as dashboard
import backend.unity.results as unity_results
from backend.host.gateway import AgentGateway
from prepared_unity_execution import prepared_call


@pytest.fixture
def app_capture_client(tmp_path, monkeypatch):
    """Use production routes, service, transactions and preparers; never execute Core."""
    production_handlers = dashboard.AGENT_GATEWAY._write_handlers
    gateway = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "approval"
    gateway.external_config.save_config(config)
    for name in ("vrcforge_capture_screenshot", "vrcforge_capture_multi_screenshot"):
        gateway._write_handlers[name] = production_handlers[name]
    service = dashboard.SHADER_VISION_PROTECTION
    request_capture = partial(request_supervised_vision_capture, approvals=gateway.approval_transactions)
    monkeypatch.setattr(service, "_vision", replace(
        service._vision, request_supervised_capture=request_capture, request_supervised_multi_capture=request_capture,
    ))
    monkeypatch.setattr(unity_results, "DASHBOARD_ARTIFACTS_DIR", tmp_path / "artifacts")

    def unexpected_core(*_args, **_kwargs):
        pytest.fail("Capture approval creation must not execute Unity")

    monkeypatch.setattr(dashboard, "invoke_unity_mcp", unexpected_core)
    # Mount the production endpoint functions without unrelated desktop auth/lifespan.
    app = FastAPI()
    app.include_router(build_vision_http_router(lambda: service))
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client, gateway


def _capture_approval(client, gateway, payload, *, multi=False):
    response = client.post("/api/vision/capture-multi" if multi else "/api/vision/capture", json=payload)
    assert response.status_code == 200, response.text
    body = response.json()
    approval = gateway._approvals[body["approval"]["id"]]
    assert approval["status"] == "pending"
    return approval["arguments"]


FRAMED_REQUEST = {
    "projectPath": "E:/Unity/AvatarProject",
    "avatarPath": "TestAvatar",
    "captureScope": "face",
    "angle": "front",
    "captureMode": "scene_view",
    "requirePlayMode": False,
    "width": 960,
    "height": 960,
}


def test_app_framed_capture_replays_observed_reserved_field_failure(app_capture_client):
    client, gateway = app_capture_client
    prepared = _capture_approval(client, gateway, FRAMED_REQUEST)
    tool, call = prepared_call(prepared)
    assert tool == "vrc_capture_scene_view"
    assert call["avatarPath"] == FRAMED_REQUEST["avatarPath"]
    assert call["captureScope"] == "face"
    assert call["captureMode"] == "scene_view"
    assert call["requirePlayMode"] is False
    assert call["width"] == call["height"] == 960
    assert call["pitch"] == call["yaw"] == call["roll"] == 0


def test_app_capture_original_local_request_replay(app_capture_client):
    replay_path = os.environ.get("VRCFORGE_VISION_CAPTURE_REQUEST_REPLAY")
    if not replay_path:
        pytest.skip("Original machine-local request replay is opt-in")
    raw = Path(replay_path).read_bytes()
    client, gateway = app_capture_client
    prepared = _capture_approval(client, gateway, json.loads(raw))
    _, call = prepared_call(prepared)
    assert call["captureScope"] == "face"
    assert call["captureMode"] == "scene_view"
    assert Path(replay_path).read_bytes() == raw


@pytest.mark.parametrize("options, size, mode", [
    ({}, (960, 960), "auto"),
    ({"cameraMode": "framed", "captureMode": "game_view", "width": 1280, "height": 720},
     (1280, 720), "game_view"),
])
def test_app_default_avatar_capture_uses_the_approved_target_framing(
    app_capture_client, tmp_path, monkeypatch, options, size, mode,
):
    client, gateway = app_capture_client
    project = tmp_path / "Project"
    for folder in ("Assets", "Packages", "ProjectSettings"):
        (project / folder).mkdir(parents=True)
    target = "Nested/Fixture Character"
    dispatched = []

    def core_peer(settings, tool, arguments, *, preserve_tool_error):
        assert settings.unity_project_path == str(project)
        current_approved_unity_execution().claim(tool, arguments, str(project)).complete()
        dispatched.append((tool, arguments))
        return backend_values.McpResult(exit_code=1, stdout="", stderr="", payload={"data": {
            "ok": False, "status": "failed", "error": "offline fixture", "mutationStarted": False, "committed": False,
        }})

    monkeypatch.setattr(capture, "load_dashboard_settings",
                        lambda request: SimpleNamespace(unity_project_path=request.project_path))
    monkeypatch.setattr(capture, "invoke_unity_mcp", core_peer)
    prepared = _capture_approval(client, gateway, {"projectPath": str(project), "avatarPath": target, **options})
    assert not dispatched
    approval_id, = gateway._approvals
    gateway.approval_transactions.approve(approval_id, expected_project_root=str(project))
    result = gateway.approval_transactions.apply_approved({"approval_id": approval_id, "expected_project_root": str(project)})
    assert dispatched == [prepared_call(prepared)], result
    tool, arguments = dispatched[0]
    assert tool == "vrc_capture_scene_view"
    assert arguments["cameraMode"] == "framed" and arguments["captureMode"] == mode
    assert arguments["avatarPath"] == target and arguments["captureScope"] == "avatar"
    assert arguments["setRotation"] is True and arguments["restoreView"] is True
    assert (arguments["width"], arguments["height"]) == size


@pytest.mark.parametrize("payload, expected", [
    ({}, {"captureScope": "avatar", "cameraMode": "framed", "setRotation": False}),
    ({"avatarPath": "  "}, {"captureScope": "avatar", "setRotation": False}),
    ({"captureScope": "face", "pitch": -12, "yaw": 4, "roll": 3},
     {"captureScope": "face", "pitch": -12, "yaw": 4, "roll": 3}),
    ({"cameraMode": "free", "captureScope": "scene", "cameraPosition": {"x": 0, "y": 2, "z": -3},
      "targetPosition": {"x": 0, "y": 1, "z": 0}, "upVector": {"x": 0, "y": 1, "z": 0},
      "projection": "perspective", "fieldOfView": 60},
     {"cameraMode": "free", "captureScope": "scene", "avatarPath": ""}),
    ({"cameraMode": "free", "cameraPosition": {"x": 1, "y": 2, "z": 3},
      "targetPosition": {"x": 0, "y": 1, "z": 0}, "upVector": {"x": 0, "y": 1, "z": 0},
      "projection": "perspective", "fieldOfView": 42, "captureScope": "avatar"},
     {"cameraMode": "free", "fieldOfView": 42, "cameraPosition": {"x": 1, "y": 2, "z": 3},
      "targetPosition": {"x": 0, "y": 1, "z": 0}, "upVector": {"x": 0, "y": 1, "z": 0}}),
    ({"cameraMode": "free", "cameraPosition": {"x": 1, "y": 2, "z": 3},
      "targetPosition": {"x": 0, "y": 1, "z": 0}, "upVector": {"x": 0, "y": 1, "z": 0},
      "projection": "orthographic", "orthographicSize": 1.75},
     {"cameraMode": "free", "projection": "orthographic", "orthographicSize": 1.75}),
])
def test_app_single_capture_alias_families_reach_real_preparer(app_capture_client, payload, expected):
    client, gateway = app_capture_client
    prepared = _capture_approval(client, gateway, {"projectPath": "E:/Unity/AvatarProject", **payload})
    _, call = prepared_call(prepared)
    for key, value in expected.items():
        assert call[key] == value


def test_app_multi_capture_preserves_aliases_and_both_angles(app_capture_client):
    client, gateway = app_capture_client
    prepared = _capture_approval(client, gateway, {
        "projectPath": "E:/Unity/AvatarProject", "avatarPath": "TestAvatar",
        "angles": ["front", "back"], "framing": "avatar", "width": 800, "height": 600,
        "requirePlayMode": True, "captureMode": "game_view",
    }, multi=True)
    for index, yaw in enumerate((0, 180)):
        tool, call = prepared_call(prepared, index)
        assert tool == "vrc_capture_scene_view"
        assert call["avatarPath"] == "TestAvatar"
        assert call["captureScope"] == "avatar"
        assert call["requirePlayMode"] is True
        assert call["captureMode"] == "game_view"
        assert (call["width"], call["height"], call["yaw"]) == (800, 600, yaw)


def test_app_capture_status_preserves_aliases_without_approval(app_capture_client, monkeypatch):
    client, gateway = app_capture_client
    seen = []
    monkeypatch.setattr(capture, "load_dashboard_settings", lambda request: SimpleNamespace())

    def core_status(_settings, tool, arguments):
        seen.append((tool, arguments))
        return backend_values.McpResult(exit_code=0, stdout="", stderr="", payload={"data": {"statusOnly": True}})

    monkeypatch.setattr(shaders, "invoke_unity_mcp", core_status)
    response = client.post("/api/vision/capture-status", json={
        "projectPath": "E:/Unity/AvatarProject", "requirePlayMode": True, "captureMode": "game_view",
    })
    assert response.status_code == 200, response.text
    assert seen == [("vrc_capture_scene_view", {"statusOnly": True, "requirePlayMode": True, "captureMode": "game_view"})]
    assert not gateway._approvals
