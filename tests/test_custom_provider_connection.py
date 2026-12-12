"""Custom gateway connection contracts, with isolated credentials and no cloud calls."""

import asyncio
import json
from dataclasses import replace

import httpx
import pytest

from backend.providers.vision import main_config, profile_config
from dashboard_api_models import ApiModelListRequest, VisionConfigRequest
from tests.test_agent_configured_provider_loop import _configured_service


@pytest.mark.parametrize("protocol", ["auto", "responses", "chat_completions", "messages", "generate_content"])
def test_custom_discovery_and_vision_keep_their_own_protocol(tmp_path, protocol):
    main = "http://127.0.0.1:9999/main/v1"
    vision = "http://127.0.0.1:9999/vision/v1"
    owner = _configured_service(tmp_path / "settings.json", main, "messages")
    catalog = owner.resolve_api_request(ApiModelListRequest(provider="custom", api_type=protocol), catalog_only=True)
    assert (catalog.api_type, catalog.base_url) == (protocol, main)
    request = VisionConfigRequest(provider="custom", api_type=protocol, api_key="fixture-vision",
                                  model="vendor/image", base_url=vision)
    owner.save_vision_config(owner.resolve_vision_request(request))
    owner.reload_from_disk()
    assert owner.serialize_app_vision_config()["api_type"] == protocol
    assert (profile_config(owner).api_type, main_config(owner).api_type) == (protocol, "messages")
    request.api_key = ""
    assert owner.resolve_vision_request(request).api_key == "fixture-vision"
    request.base_url = main
    with pytest.raises(ValueError, match="credential"):
        owner.resolve_vision_request(request)


def test_custom_profile_without_key_does_not_borrow_runtime_default(tmp_path):
    path = tmp_path / "profile.json"
    owner = _configured_service(path, "http://127.0.0.1:9999/team")
    saved = json.loads(path.read_text(encoding="utf-8"))
    saved["api"]["api_key"] = ""
    path.write_text(json.dumps(saved), encoding="utf-8")
    assert owner.reload_from_disk()[0].api_key == ""


def test_custom_subtask_recovers_saved_protocol_when_main_provider_changed(tmp_path):
    owner = _configured_service(tmp_path / "settings.json", "http://127.0.0.1:9999/prefix", "generate_content")
    original = owner.current_api_config()
    owner.save_api_config(replace(original, provider="openai", model="other", api_type="responses",
                                  api_key="fixture-other", base_url="http://127.0.0.1:9999/other"))
    owner.reload_from_disk()
    selected = owner.resolve_session_config(provider="custom", model="vendor/probe")
    assert (selected.api_type, selected.base_url, selected.api_key) == ("generate_content", original.base_url, original.api_key)


@pytest.mark.parametrize(("protocol", "operation", "header", "auth"), [
    ("responses", "responses", "authorization", "Bearer fixture-loop-key"),
    ("chat_completions", "chat/completions", "authorization", "Bearer fixture-loop-key"),
    ("messages", "messages", "x-api-key", "fixture-loop-key"),
    ("generate_content", "models/manual-model:generateContent", "x-goog-api-key", "fixture-loop-key"),
])
def test_sdk_wire_for_catalog_probe_prediction_and_vision(tmp_path, monkeypatch, protocol, operation, header, auth):
    from backend.host import composition as host
    from chat_input_prediction import request_prediction_text
    from provider_vision_service import ProviderVisionSdkRunner

    base = "http://127.0.0.1:9999/gateway/team/v1/"
    owner = _configured_service(tmp_path / "config.json", base + operation, protocol)
    owner.save_api_config(replace(owner.current_api_config(), model="manual-model"))
    config, _ = owner.reload_from_disk()
    requests = []

    def respond(_transport, request):
        requests.append(request)
        if request.method == "GET":
            body = ({"models": [{"name": "models/manual-model"}]} if protocol == "generate_content"
                    else {"data": [{"id": "manual-model"}]})
        elif protocol == "generate_content":
            body = {"candidates": [{"content": {"parts": [{"text": "ok"}], "role": "model"}}]}
        elif protocol == "messages":
            body = {"type": "message", "stop_reason": "end_turn", "role": "assistant",
                    "content": [{"type": "text", "text": "ok"}]}
        elif protocol == "responses":
            body = {"status": "completed", "output": [{"type": "message", "role": "assistant",
                    "content": [{"type": "output_text", "text": "ok"}]}]}
        else:
            body = {"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}
        return httpx.Response(200, json=body, request=request)

    async def respond_async(transport, request):
        return respond(transport, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond_async)
    catalog = owner.resolve_api_request(ApiModelListRequest(provider="custom", api_type=protocol), catalog_only=True)
    assert host.PROVIDER_MODEL_CATALOG.fetch_provider_models(catalog)[0]["id"].removeprefix("models/") == config.model
    probe = host.PROVIDER_TEXT_PROBE
    assert probe.probe(config, "probe") == "ok"
    assert asyncio.run(request_prediction_text(config, probe.probe_settings(config), "predict", pytest.fail)) == "ok"
    vision = ProviderVisionSdkRunner(host.PROVIDER_VISION_POLICY)
    assert vision.run(main_config(owner), "describe", [{"dataUrl": "data:image/png;base64,YQ=="}])[0] == "ok"
    assert [str(r.url).split("?")[0] for r in requests] == [base + "models"] + [base + operation] * 3
    assert all(r.headers[header] == auth for r in requests)
    image_request = json.loads(requests[-1].content)
    assert "YQ==" in json.dumps(image_request)
    if protocol != "generate_content":
        assert all(json.loads(r.content)["model"] == config.model for r in requests[1:])


def test_auto_probe_and_vision_negotiate_only_on_the_configured_gateway(tmp_path, monkeypatch):
    from backend.host import composition as host
    from provider_test_integration_service import ProviderTestIntegrationService
    from provider_vision_service import ProviderVisionSdkRunner
    from dashboard_api_models import ProviderTestRequest

    base = "http://127.0.0.1:9999/team/v1/"
    owner = _configured_service(tmp_path / "profile.json", base + "responses", "auto")
    urls = []

    def respond(_transport, request):
        urls.append(str(request.url))
        assert request.headers["authorization"] == "Bearer fixture-loop-key"
        assert json.loads(request.content)["model"] == "loop-model"
        if request.url.path.endswith("/responses"):
            return httpx.Response(404, json={"error": {"message": "unsupported endpoint"}}, request=request)
        body = {"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}
        return httpx.Response(200, json=body, request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    service = ProviderTestIntegrationService(
        replace(host.PROVIDER_TESTS._ports, resolve_api_request=owner.resolve_api_request), host.PROVIDER_TEXT_PROBE,
    )
    result = service.run(ProviderTestRequest(provider="custom", model="loop-model", api_key="", base_url=base + "responses", api_type="auto"))
    assert result["ok"] and result["resolvedApiType"] == "chat_completions"
    vision = ProviderVisionSdkRunner(host.PROVIDER_VISION_POLICY)
    assert vision.run(main_config(owner), "describe", [{"dataUrl": "data:image/png;base64,YQ=="}])[0] == "ok"
    assert urls == [base + "responses", base + "chat/completions"] * 2
