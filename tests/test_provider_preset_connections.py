"""Representative OpenAI-compatible presets use the production Custom gateway."""

import json
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.host import composition as host
from provider_test_integration_service import ProviderTestIntegrationService
from tests.provider_http_app import provider_http_app
from tests.test_agent_configured_provider_loop import _configured_service, _isolated_gateway


@pytest.mark.parametrize(("vendor", "base_url"), [
    ("Azure OpenAI v1", "https://fixture.openai.azure.com/openai/v1"),
    ("xAI", "https://api.x.ai/v1"),
    ("Qwen / DashScope", "https://fixture.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"),
    ("Moonshot / Kimi", "https://api.moonshot.cn/v1"),
    ("Zhipu GLM", "https://open.bigmodel.cn/api/paas/v4"),
    ("Groq", "https://api.groq.com/openai/v1"),
])
def test_vendor_preset_save_reload_probe_and_chat_wire(tmp_path, monkeypatch, vendor, base_url):
    """Each preset keeps its endpoint and fake credential through the shared protocol path."""
    config_path = tmp_path / "isolated-profile.json"
    owner = _configured_service(config_path, "http://127.0.0.1:9/old/v1")
    monkeypatch.setattr(host, "PROVIDER_TESTS", ProviderTestIntegrationService(
        replace(host.PROVIDER_TESTS._ports, resolve_api_request=owner.resolve_api_request),
        host.PROVIDER_TEXT_PROBE,
    ))
    client = TestClient(provider_http_app(owner, host.PROVIDER_MODEL_CATALOG))
    secret = "fixture-" + vendor.lower().replace(" ", "-").replace("/", "-") + "-key"
    body = dict(provider="custom", model="vendor/model-v1", api_key=secret,
                base_url=base_url, api_type="chat_completions", gateway={"mode": "default", "headers": []})
    rejected = client.post("/api/config", json={**body, "api_key": ""})
    assert rejected.status_code == 400 and "credential" in rejected.text
    saved = client.post("/api/config", json=body)
    assert saved.is_success, f"{vendor}: {saved.text}"
    assert saved.json()["apiConfig"]["base_url"] == base_url
    owner.reload_from_disk()
    assert json.loads(config_path.read_text(encoding="utf-8"))["api"]["api_key"] == secret

    requests = []

    def respond(_transport, request):
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"data": []}, request=request)
        if json.loads(request.content).get("stream"):
            event = {"choices": [{"index": 0, "delta": {"content": "Connected."}, "finish_reason": "stop"}]}
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  text=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n", request=request)
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]}, request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    probe = client.post("/api/app/provider/test", json={**body, "api_key": ""})
    assert probe.is_success and probe.json()["ok"], f"{vendor}: {probe.text}"

    with _isolated_gateway(tmp_path) as gateway:
        monkeypatch.setattr(host._RUNTIME_PLANNER_TURN, "configuration", owner)
        result = gateway.turns.run_turn({
            "message": "Confirm the connection.", "session_id": "preset-session",
            "client_turn_id": "preset-turn", "maxAgenticTurns": 2,
        })
    assert result["plan"]["reply"] == "Connected."
    posts = [request for request in requests if request.method == "POST"]
    assert len(posts) == 2
    assert json.loads(posts[1].content)["stream"] is True
    for request in requests:
        assert request.headers["authorization"] == "Bearer " + secret
        if request.method == "GET":
            assert str(request.url) == base_url + "/models"
        else:
            assert str(request.url) == base_url + "/chat/completions"
            assert json.loads(request.content)["model"] == "vendor/model-v1"
