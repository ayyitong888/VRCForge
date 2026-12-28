from backend.sessions import handoff as session_handoff_storage

import copy
import hashlib
import json
import os
from pathlib import Path

import pytest
from PIL import Image
from agent_general_no_progress import visual_review_observations
from chat_resource_image import _matching_chat_response, public_capture_previews, read_chat_scene_image_resource
from mcp_resource_registry import McpResourceRegistry
from scene_capture_preview import publish_scene_capture_preview


def test_verified_scene_observation_without_avatar_identity_projects_and_reads_a_chat_preview(tmp_path):
    from runtime_frame_resources import publish_verified_frames

    job_id = "a" * 32
    session_id = "session-free-camera"
    client_turn_id = "turn-free-camera"
    project = tmp_path / "project"
    project.mkdir()
    artifact_root = tmp_path / "runtime-observations"
    frame_path = artifact_root / job_id / "000.png"
    frame_path.parent.mkdir(parents=True)
    Image.new("RGB", (8, 8), "blue").save(frame_path, format="PNG")
    result = {
        "schema": "vrcforge.scene_observation.v1",
        "status": "completed",
        "verified": True,
        "jobId": job_id,
        "scenePath": "Assets/Review.unity",
        "width": 8,
        "height": 8,
        "readback": {},
        "frames": [{
            "imagePath": str(frame_path),
            "sha256": hashlib.sha256(frame_path.read_bytes()).hexdigest(),
            "mimeType": "image/png",
            "sampleIndex": 0,
            "unityFrame": 1,
            "actualElapsedSeconds": 0.1,
        }],
    }
    registry = McpResourceRegistry(tmp_path / "registry")
    registry.context.set(f"runtime:{session_id}")
    registry.project.set(str(project))
    result["frames"] = publish_verified_frames(
        registry, result, artifact_root, {"project": {"root": str(project)}},
    )
    uri = result["frames"][0]["resourceUri"]

    previews = public_capture_previews(result)
    assert previews == [{"angle": "", "preview": {
        "schema": "vrcforge.runtime_observation_frame.v1",
        "mimeType": "image/png",
        "captureId": f"{job_id}:0",
        "resourceUri": uri,
    }}]
    step = {"actionId": "free-camera", "status": "executed", "result": result}
    observations = visual_review_observations([step])
    preview_rows = [row for row in observations if row.get("previewAvailable")]
    assert len(preview_rows) == 1
    assert preview_rows[0]["resourceUri"] == uri
    assert preview_rows[0]["targetPath"] is None
    response = {"sessionId": session_id, "clientTurnId": client_turn_id, "steps": [step]}
    chat = {"sessionId": session_id, "projectPath": str(project),
            "items": [{"type": "agent", "response": response}]}
    fetched = read_chat_scene_image_resource(
        registry, uri=uri, session_id=session_id, client_turn_id=client_turn_id,
        project_path=str(project), chat=chat,
    )
    assert fetched["sha256"] == result["frames"][0]["sha256"]
    assert fetched["pngBase64"]


def test_capture_result_authorizes_exact_turn_and_projects_only_safe_metadata(tmp_path):
    image = tmp_path / 'capture.png'
    Image.new('RGB', (8, 8), 'red').save(image)
    registry = McpResourceRegistry(tmp_path / 'registry')
    preview = publish_scene_capture_preview(registry, image, str(tmp_path), {'sessionId': 'session', 'approvalId': 'approval'}, 'runtime:session')
    result = {'captures': [{'angle': 'front', 'preview': preview, 'imagePath': 'private/path', 'secret': 'not-public'}]}
    public = public_capture_previews(result)
    assert len(public) == 1
    assert set(public[0]) == {'angle', 'preview'}
    assert set(public[0]['preview']) == {'schema', 'mimeType', 'captureId', 'resourceUri'}
    response = {'sessionId': 'session', 'clientTurnId': 'turn', 'plan': {'reply': 'Review the captured result.'}, 'steps': [{'result': result}]}
    chat = {'sessionId': 'session', 'projectPath': str(tmp_path), 'items': [{'type': 'agent', 'response': response}]}
    params = dict(uri=preview['resourceUri'], session_id='session', client_turn_id='turn', project_path=str(tmp_path), chat=chat)
    assert read_chat_scene_image_resource(registry, **params)['pngBase64']
    chat['items'] = [{'type': 'agent', 'response': {'sessionId': 'session', 'clientTurnId': 'turn'},
                      'timeline': [{'kind': 'tool_result', 'payload': {'captures': public}}]}]
    assert read_chat_scene_image_resource(registry, **params)['uri'] == preview['resourceUri']
    with pytest.raises(ValueError):
        read_chat_scene_image_resource(registry, **{**params, 'client_turn_id': 'another-turn'})
    chat['items'] = [{'type': 'streaming', 'clientTurnId': 'turn', 'timeline': [{'kind': 'tool_result', 'payload': {'captures': public}}]}]
    assert read_chat_scene_image_resource(registry, **params)['pngBase64']
    with pytest.raises(ValueError):
        read_chat_scene_image_resource(registry, **{**params, 'client_turn_id': 'other'})
    chat['items'][0]['timeline'][0]['kind'] = 'assistant'
    with pytest.raises(ValueError):
        read_chat_scene_image_resource(registry, **params)
    assert public_capture_previews({'preview': {**preview, 'schema': 'untrusted'}}) == []
    assert public_capture_previews({'preview': {**preview, 'captureId': 'other'}}) == []
    from agent_runtime_event_projection import project_runtime_turn_event
    event = {'id': 'capture', 'kind': 'tool_result', 'payload': {'captures': public, 'private': 'excluded'}}
    projected = project_runtime_turn_event({'continuationSource': 'foreground_completed', 'sessionId': 'session', 'turnId': 'backend', 'timeline': [event]})
    assert projected['timeline'][0]['payload']['captures'] == public
    assert 'private' not in projected['timeline'][0]['payload']
    chat['items'] = []
    def ledger(**kwargs):
        return {'run': {'sessionId': 'session', 'clientTurnId': 'turn', 'projectRoot': str(tmp_path)}, 'events': projected['timeline'], 'hasMore': False}
    assert read_chat_scene_image_resource(registry, **params, runtime_timeline_reader=ledger)['pngBase64']
    def foreign_ledger(**kwargs):
        page = ledger(**kwargs)
        page['run']['projectRoot'] = str(tmp_path / 'foreign')
        return page
    with pytest.raises(ValueError):
        read_chat_scene_image_resource(registry, **params, runtime_timeline_reader=foreign_ledger)



def test_original_capture_receipt_projects_and_authorizes_without_model_markdown():
    source = os.environ.get('VRCFORGE_CAPTURE_RECEIPT')
    if not source:
        pytest.skip('optional original receipt replay')
    response = json.loads(Path(source).read_text(encoding='utf-8'))['response']
    projected = [capture for step in response['steps'] for capture in public_capture_previews(step.get('result'))]
    uris = {capture['preview']['resourceUri'] for capture in projected}
    assert len(uris) == 12
    assert all(uri not in response['plan']['reply'] for uri in uris)
    chat = {'items': [{'type': 'agent', 'response': response}]}
    assert all(_matching_chat_response(chat, response['sessionId'], response['clientTurnId'], uri) is response for uri in uris)
    wrong = copy.deepcopy(chat)
    wrong['items'][0]['response']['clientTurnId'] = 'other'
    assert all(_matching_chat_response(wrong, response['sessionId'], response['clientTurnId'], uri) is None for uri in uris)

def test_file_route_requires_app_auth_and_exact_stored_tool_result(tmp_path, monkeypatch):
    from backend.host import composition as server
    from fastapi.testclient import TestClient
    project = tmp_path / 'project'
    project.mkdir()
    report = project / 'report.txt'
    report.write_text('inspection result', encoding='utf-8')
    artifact_root = tmp_path / 'artifacts'
    artifact_root.mkdir()
    artifact = artifact_root / 'generated-report.txt'
    artifact.write_text('generated inspection result', encoding='utf-8')
    chat = {'id': 'chat', 'sessionId': 'session', 'projectPath': str(project), 'items': [{'type': 'agent', 'response': {
        'sessionId': 'session', 'clientTurnId': 'turn', 'steps': [{'result': {'filePath': str(path)}} for path in (report, artifact)],
        'plan': {'reply': 'Report ready.'},
    }}]}
    monkeypatch.setattr(server.APP_AUTH, 'required', True)
    monkeypatch.setattr(server.APP_AUTH, 'session_token', 'fixture-file-token')
    monkeypatch.setattr(server, 'ARTIFACTS_DIR', artifact_root)
    monkeypatch.setattr(session_handoff_storage, '_load_handoff_chat', lambda chat_id, scope: chat if chat_id == 'chat' and scope == str(project) else None)
    body = {'path': str(report), 'chatId': 'chat', 'projectPath': str(project), 'sessionId': 'session', 'clientTurnId': 'turn'}
    with TestClient(server.app, client=('127.0.0.1', 1234)) as client:
        assert client.post('/api/app/agent/resource-file', json=body).status_code == 401
        headers = {'Authorization': 'Bearer fixture-file-token'}
        response = client.post('/api/app/agent/resource-file', json=body, headers=headers)
        assert response.status_code == 200
        assert Path(response.json()['path']) == report.resolve()
        response = client.post('/api/app/agent/resource-file', json={**body, 'path': str(artifact)}, headers=headers)
        assert response.status_code == 200, response.text
        assert Path(response.json()['path']) == artifact.resolve()
        assert client.post('/api/app/agent/resource-file', json={**body, 'clientTurnId': 'other'}, headers=headers).status_code == 404
