from __future__ import annotations
from backend.transport import models as chat_models


import pytest
from PIL import Image

from backend.transport.auth import app_route_requires_auth
from chat_resource_image import read_chat_scene_image_resource
from backend.external.resource_contract import McpResourceError
from mcp_resource_registry import McpResourceRegistry
from scene_capture_preview import publish_scene_capture_preview
from backend.sessions import handoff as session_handoff_storage
from backend.host import composition as server
from starlette.requests import Request
from fastapi.testclient import TestClient


def _scene_resource(tmp_path):
    project = tmp_path / "UnityProject"
    project.mkdir()
    image_path = tmp_path / "approved" / "capture.png"
    image_path.parent.mkdir()
    Image.new("RGBA", (12, 8), (120, 40, 220, 255)).save(image_path, format="PNG")
    session_id = "session-chat-image"
    client_turn_id = "turn-chat-image"
    registry = McpResourceRegistry(tmp_path / "registry")
    registry_token = registry.context.set(f"runtime:{session_id}")
    try:
        preview = publish_scene_capture_preview(
            registry,
            image_path,
            str(project),
            {"sessionId": session_id, "approvalId": "approval-chat-image"},
            f"runtime:{session_id}",
        )
    finally:
        registry.context.reset(registry_token)
    uri = preview["resourceUri"]
    reply = f"Screenshot:\n\n![preview]({uri})"
    chat = {
        "id": "chat-image",
        "sessionId": session_id,
        "projectPath": str(project),
        "items": [{
            "type": "agent",
            "response": {
                "sessionId": session_id,
                "clientTurnId": client_turn_id,
                "plan": {"reply": reply},
            },
        }],
    }
    return project, registry, uri, session_id, client_turn_id, chat


def test_chat_image_resource_is_read_only_for_exact_chat_turn_and_project(tmp_path):
    project, registry, uri, session_id, client_turn_id, chat = _scene_resource(tmp_path)
    actual = read_chat_scene_image_resource(
        registry,
        uri=uri,
        session_id=session_id,
        client_turn_id=client_turn_id,
        project_path=str(project),
        chat=chat,
    )
    assert actual["uri"] == uri
    assert actual["mimeType"] == "image/png"
    assert len(actual["sha256"]) == 64
    assert actual["pngBase64"]


def test_chat_image_resource_accepts_owned_verified_runtime_frame(tmp_path):
    import hashlib
    from runtime_frame_resources import publish_verified_frames

    project = tmp_path / "UnityProject"
    project.mkdir()
    job = "a" * 32
    image_path = tmp_path / "runtime" / job / "000.png"
    second_path = tmp_path / "runtime" / job / "001.png"
    image_path.parent.mkdir(parents=True)
    Image.new("RGB", (12, 8), (35, 80, 140)).save(image_path, format="PNG")
    Image.new("RGB", (12, 8), (80, 35, 140)).save(second_path, format="PNG")
    session_id, client_turn_id = "session-runtime-image", "turn-runtime-image"
    registry = McpResourceRegistry(tmp_path / "registry")
    context = registry.context.set(f"runtime:{session_id}")
    partition = registry.project.set(str(project))
    try:
        frames = publish_verified_frames(registry, {
            "schema": "vrcforge.runtime_observation.v1", "jobId": job, "avatarPath": "Avatar",
            "coreIdentity": "captured-core", "status": "completed", "verified": True,
            "readback": {"status": "completed"}, "width": 12, "height": 8,
            "frames": [
                {"imagePath": str(image_path), "sha256": hashlib.sha256(image_path.read_bytes()).hexdigest(),
                 "sampleIndex": 0, "viewIndex": 0, "unityFrame": 10, "actualElapsedSeconds": 1.1},
                {"imagePath": str(second_path), "sha256": hashlib.sha256(second_path.read_bytes()).hexdigest(),
                 "sampleIndex": 1, "viewIndex": 0, "unityFrame": 20, "actualElapsedSeconds": 2.2},
            ],
        }, tmp_path / "runtime", {"schema": "target", "project": {"root": str(project)}})
    finally:
        registry.context.reset(context)
        registry.project.reset(partition)
    uri = frames[0]["resourceUri"]
    chat = {"id": "runtime-chat", "sessionId": session_id, "projectPath": str(project), "items": [{
        "type": "agent", "response": {"sessionId": session_id, "clientTurnId": client_turn_id,
                                          "plan": {"reply": f"Review this frame: ![frame]({uri})"}},
    }]}
    result = read_chat_scene_image_resource(registry, uri=uri, session_id=session_id,
        client_turn_id=client_turn_id, project_path=str(project), chat=chat)
    assert result["uri"] == uri and result["pngBase64"]


@pytest.mark.parametrize("change", ["other-turn", "other-session", "other-project", "uri-not-in-reply"])
def test_chat_image_resource_rejects_nonmatching_chat_binding(tmp_path, change):
    project, registry, uri, session_id, client_turn_id, chat = _scene_resource(tmp_path)
    params = {
        "uri": uri,
        "session_id": session_id,
        "client_turn_id": client_turn_id,
        "project_path": str(project),
        "chat": chat,
    }
    if change == "other-turn":
        params["client_turn_id"] = "turn-other"
    elif change == "other-session":
        params["session_id"] = "session-other"
    elif change == "other-project":
        params["project_path"] = str(tmp_path / "OtherProject")
    else:
        params["chat"] = {**chat, "items": []}
    with pytest.raises(ValueError):
        read_chat_scene_image_resource(registry, **params)


def test_chat_image_resource_rejects_untrusted_or_mutated_uri(tmp_path):
    project, registry, uri, session_id, client_turn_id, chat = _scene_resource(tmp_path)
    for untrusted in (
        "https://example.invalid/image.png",
        uri.replace("store=", "store=0"),
        uri + "&extra=1",
        uri.replace("context=runtime%3A", "context=runtime%3Aother-"),
    ):
        with pytest.raises((ValueError, McpResourceError)):
            read_chat_scene_image_resource(
                registry,
                uri=untrusted,
                session_id=session_id,
                client_turn_id=client_turn_id,
                project_path=str(project),
                chat=chat,
            )


def test_authenticated_chat_image_endpoint_uses_scoped_chat_and_registry(tmp_path, monkeypatch):
    project, registry, uri, session_id, client_turn_id, chat = _scene_resource(tmp_path)
    monkeypatch.setattr(server.AGENT_GATEWAY.resources, "registry", registry)
    lookups = []

    def load_chat(chat_id, scope):
        lookups.append((chat_id, scope))
        return chat if chat_id == chat["id"] and scope == str(project) else None

    monkeypatch.setattr(session_handoff_storage, "_load_packed_handoff_chat", load_chat)
    request = chat_models.ChatResourceImageRequest(
        uri=uri,
        chatId=chat["id"],
        projectPath=str(project),
        sessionId=session_id,
        clientTurnId=client_turn_id,
    )
    result = next(route.endpoint for route in server.app.routes if route.name == "app_agent_resource_image")(request)
    assert result["ok"] is True
    assert result["mimeType"] == "image/png"
    assert result["sha256"]
    assert lookups == [(chat["id"], str(project))]
    auth_scope = {
        "type": "http",
        "method": "POST",
        "scheme": "http",
        "path": "/api/app/agent/resource-image",
        "query_string": b"",
        "headers": [],
        "server": ("testserver", 80),
        "client": ("testclient", 1234),
    }
    assert app_route_requires_auth(Request(auth_scope))


def test_chat_image_http_route_is_registered_and_requires_app_auth(tmp_path, monkeypatch):
    project, registry, uri, session_id, client_turn_id, chat = _scene_resource(tmp_path)
    monkeypatch.setattr(server.AGENT_GATEWAY.resources, "registry", registry)
    monkeypatch.setattr(server.APP_AUTH, "required", True)
    monkeypatch.setattr(server.APP_AUTH, "session_token", "isolated-chat-resource-test-token")
    monkeypatch.setattr(session_handoff_storage, "_load_packed_handoff_chat", lambda chat_id, scope: (
        chat if chat_id == chat["id"] and scope == str(project) else None
    ))
    body = {
        "uri": uri,
        "chatId": chat["id"],
        "projectPath": str(project),
        "sessionId": session_id,
        "clientTurnId": client_turn_id,
    }
    # Exercise dispatch, not just the handler: a staged function without its
    # @app.post decorator previously passed the direct-call tests but returned 404.
    client = TestClient(server.app, client=("127.0.0.1", 1234))
    try:
        denied = client.post("/api/app/agent/resource-image", json=body)
        assert denied.status_code == 401
        response = client.post(
            "/api/app/agent/resource-image",
            json=body,
            headers={"Authorization": "Bearer isolated-chat-resource-test-token"},
        )
        assert response.status_code == 200
        assert response.json()["uri"] == uri
        assert response.json()["pngBase64"]
    finally:
        client.close()


def test_read_resource_image_ledger_fast_path_skips_full_archive_decode(tmp_path, monkeypatch):
    project, registry, uri, session_id, client_turn_id, chat = _scene_resource(tmp_path)
    packed_chat = {k: v for k, v in chat.items() if k != "items"}
    packed_chat["items"] = []
    full_decode_called = []

    def fail_full_decode():
        full_decode_called.append(True)
        raise AssertionError("fast path must not decode full archived chat")

    def ledger_reader(*, session_id, client_turn_id, after_sequence=0, limit=200):
        return {
            "run": {"sessionId": session_id, "clientTurnId": client_turn_id, "projectRoot": str(project)},
            "events": [{
                "kind": "tool_result",
                "payload": {
                    "captures": [{
                        "angle": "front",
                        "preview": {
                            "schema": "vrcforge.scene_capture_preview.v1",
                            "mimeType": "image/png",
                            "captureId": uri.split("/")[-1].split("?")[0],
                            "resourceUri": uri,
                        },
                    }],
                },
            }],
            "nextSequence": 1,
            "hasMore": False,
        }

    result = read_chat_scene_image_resource(
        registry,
        uri=uri,
        session_id=session_id,
        client_turn_id=client_turn_id,
        project_path=str(project),
        chat=packed_chat,
        runtime_timeline_reader=ledger_reader,
        load_full_chat=fail_full_decode,
    )
    assert result["uri"] == uri
    assert result["pngBase64"]
    assert full_decode_called == []

    # Multi-continuation child turn (clientTurnId = rootTaskId:subagent:...) is also authorized.
    child_session = "sub-session-worker"
    child_turn = "sub_task_root:subagent:grandchild_1"
    png_path = tmp_path / "approved" / "child.png"
    Image.new("RGBA", (8, 8), (40, 120, 220, 255)).save(png_path, format="PNG")
    token = registry.context.set(f"runtime:{child_session}")
    try:
        child_preview = publish_scene_capture_preview(
            registry, png_path, str(project),
            {"sessionId": child_session, "approvalId": "approval-child-image"}, f"runtime:{child_session}",
        )
    finally:
        registry.context.reset(token)
    child_uri = child_preview["resourceUri"]
    capture_id = child_preview["captureId"]

    child_result = read_chat_scene_image_resource(
        registry,
        uri=child_uri,
        session_id=child_session,
        client_turn_id=child_turn,
        project_path=str(project),
        chat=packed_chat,
        runtime_timeline_reader=lambda *, session_id, client_turn_id, after_sequence=0, limit=200: {
            "run": {"sessionId": session_id, "clientTurnId": client_turn_id, "projectRoot": str(project)},
            "events": [{
                "kind": "tool_result",
                "payload": {"captures": [{"preview": {
                    "schema": "vrcforge.scene_capture_preview.v1",
                    "mimeType": "image/png",
                    "captureId": capture_id,
                    "resourceUri": child_uri,
                }}]},
            }],
            "nextSequence": 1,
            "hasMore": False,
        },
        child_turn_sessions=lambda _cid, _sid, _proj: {"sub_task_root": child_session},
    )
    assert child_result["uri"] == child_uri
