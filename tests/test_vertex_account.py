"""Exercise real service-account signing and GenAI serialization without network access."""
import asyncio
import json
import os
from types import SimpleNamespace

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from google.auth.transport import requests as google_requests

from backend.host import composition
from backend.providers import vertex_account
from backend.providers.configuration import resolve_vertex_project_location
from chat_input_prediction import request_prediction_text
from provider_vision_service import ProviderVisionSdkRunner, VisionModelConfig
from tests.provider_http_app import provider_http_app
from tests.test_model_provider_adapters import _config_owner, _ignore_emission
from vrchat_blendshape_agent import request_vertex_ai_plan_with_metadata

ACCOUNT = "/api/config/vertex-account"
PROFILE = dict(provider="vertexai", model="gemini-2.5-flash", api_type="generate_content",
               base_url="project=target-project;location=asia-east1")


def account(project="fixture-project"):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return dict(type="service_account", project_id=project, client_email=f"demo@{project}.iam.gserviceaccount.com",
                token_uri="https://oauth2.googleapis.com/token", private_key_id="abcd1234",
                private_key=key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                              serialization.NoEncryption()).decode())


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(vertex_account.runtime_paths, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(composition.DASHBOARD_LOGS, "emit_log_async", _ignore_emission)
    monkeypatch.setattr(composition.EVENT_BUS, "broadcast", _ignore_emission)
    owner = _config_owner(tmp_path / "profile.json")
    return TestClient(provider_http_app(owner, composition.PROVIDER_MODEL_CATALOG)), owner


def save(http, data):
    return http.post(ACCOUNT, json={"action": "import", "serviceAccountJson": json.dumps(data)})


def test_account_replacement_is_atomic_and_never_falls_back_to_adc(client, tmp_path, monkeypatch):
    http, owner = client
    data = account()
    status = save(http, data).json()
    assert status["projectId"] == "fixture-project" and status["configured"]
    encrypted = (tmp_path / "vertex-account.dpapi").read_bytes()
    assert b"PRIVATE KEY" not in encrypted and b"fixture-project" not in encrypted
    for raw in ["{", "[]", "C:/not-a-credential.json", *[
        json.dumps({**data, **patch}) for patch in (
            {"type": "external_account"}, {"token_uri": "https://oauth2.googleapis.com.invalid/token"},
            {"private_key": "bad-key"}, {"universe_domain": "example.org"}, {"project_id": "bogus/host"},
        )
    ]]:
        failure = http.post(ACCOUNT, json={"action": "import", "serviceAccountJson": raw})
        assert failure.status_code == 400 and "PRIVATE KEY" not in failure.text
        assert http.get("/api/config").json()["apiConfig"]["vertexAccount"] == status
    with owner.bind_runtime_config():
        assert http.post(ACCOUNT, json={"action": "clear"}).status_code == 409
    with monkeypatch.context() as patch:
        def fail(*_):
            raise OSError("simulated write failure")
        patch.setattr(vertex_account, "atomic_write_bytes", fail)
        assert save(http, account()).status_code == 400
    assert (tmp_path / "vertex-account.dpapi").read_bytes() == encrypted
    second = save(http, account("second-project")).json()
    assert second["projectId"] == "second-project" and second["credentialFingerprint"] != status["credentialFingerprint"]
    (tmp_path / "vertex-account.dpapi").write_bytes(b"broken")
    with pytest.raises(RuntimeError, match="Cannot read Vertex"):
        vertex_account.vertex_client("target-project", "global")
    assert not http.post(ACCOUNT, json={"action": "clear"}).json()["configured"]
    assert not (tmp_path / "vertex-account.dpapi").exists()
    from google import genai
    monkeypatch.setattr(genai, "Client", lambda **kwargs: kwargs)
    kwargs = vertex_account.vertex_client("target-project", "global")
    http_options = kwargs.pop("http_options")
    assert set(http_options.pop("client_args")["event_hooks"]) == {"request", "response"}
    assert not http_options  # Clearing the imported account also clears the endpoint override.
    assert kwargs == {
        "vertexai": True, "project": "target-project", "location": "global",
    }


def google_transport(monkeypatch):
    calls = []
    def token(_self, url, method, body, **kwargs):
        assert url == "https://oauth2.googleapis.com/token" and method == "POST"
        assert b"assertion=" in body
        return SimpleNamespace(status=200, data=b'{"access_token":"local-vertex","expires_in":3600}')
    def respond(request):
        calls.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"publisherModels": [{"name": "publishers/google/models/gemini-2.5-flash"}]})
        return httpx.Response(200, json={"candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]},
                                                         "finishReason": "STOP"}]})
    async def async_response(self, request):
        return respond(request)
    monkeypatch.setattr(google_requests.Request, "__call__", token)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, request: respond(request))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", async_response)
    return calls


def test_vertex_routes_use_imported_identity_and_leave_gemini_separate(client, tmp_path, monkeypatch):
    http, owner = client
    calls = google_transport(monkeypatch)
    monkeypatch.setenv("GOOGLE_VERTEX_BASE_URL", "https://untrusted.invalid")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "unopened-adc.json")
    status = save(http, account()).json()
    saved = http.post("/api/config", json={**PROFILE, "api_key": "unrelated-key"}).json()["apiConfig"]
    assert saved["api_key"] == "" and saved["credentialFingerprint"] == status["credentialFingerprint"]
    assert "PRIVATE KEY" not in json.dumps(saved) + (tmp_path / "profile.json").read_text()
    config = _config_owner(tmp_path / "profile.json").current_api_config()
    assert config.base_url == PROFILE["base_url"] and config.api_key == ""
    models = http.post("/api/models", json=PROFILE)
    assert models.is_success, models.text
    probe = http.post("/api/app/provider/test", json=PROFILE).json()
    assert probe["ok"] and probe["credentialFingerprint"] == status["credentialFingerprint"], probe
    settings = composition.PROVIDER_TEXT_PROBE.probe_settings(config)
    request_vertex_ai_plan_with_metadata(settings, "main")
    runner = ProviderVisionSdkRunner(composition.PROVIDER_VISION_POLICY)
    vision = VisionModelConfig("vertexai", "", config.base_url, config.model)
    assert runner.run(vision, "vision", [{"dataUrl": "data:image/png;base64,aW1hZ2U="}])[0] == "ok"
    assert asyncio.run(request_prediction_text(config, settings, "predict", resolve_vertex_project_location)) == "ok"
    assert len(calls) == 5
    for request in calls:
        assert request.url.host == "asia-east1-aiplatform.googleapis.com"
        assert request.headers["authorization"] == "Bearer local-vertex"
        assert "x-goog-api-key" not in request.headers
        if request.method == "POST":
            assert request.url.path.endswith("/projects/target-project/locations/asia-east1/publishers/google/models/gemini-2.5-flash:generateContent")
    assert os.environ["GOOGLE_APPLICATION_CREDENTIALS"] == "unopened-adc.json"
    google = VisionModelConfig("gemini", "gemini-only", "", config.model)
    runner.run(google, "other", [{"dataUrl": "data:image/png;base64,aW1hZ2U="}])
    assert calls[-1].url.host == "generativelanguage.googleapis.com"
    assert calls[-1].headers["x-goog-api-key"] == "gemini-only" and "authorization" not in calls[-1].headers
