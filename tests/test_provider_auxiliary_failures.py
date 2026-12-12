"""The model list and image analysis must honor explicit provider failures."""

from types import SimpleNamespace

import httpx
import pytest

from backend.providers.configuration_service import ProviderApiConfig
from backend.providers.model_catalog_service import ProviderModelCatalogService
from provider_vision_service import (
    ProviderVisionSdkRunner,
    ProviderVisionService,
    ProviderVisionStatePorts,
    VisionModelConfig,
    VisionProfileConfig,
)


GENERATED = '{"error":"text in the image"}'
RESULTS = {
    "catalog": {"data": [{"id": "fixture-model"}]},
    "chat_completions": {"choices": [{"index": 0, "message": {"content": GENERATED}, "finish_reason": "stop"}]},
    "responses": {"output": [{"type": "message", "role": "assistant",
                              "content": [{"type": "output_text", "text": GENERATED}]}]},
}


def request(monkeypatch, lane, status, payload, sends):
    def reply(_transport, req):
        sends.append(req.url.path)
        return httpx.Response(status, json=payload, headers={"retry-after": "0.01"})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", reply)
    policy = SimpleNamespace(
        validate_provider_api_key=lambda _: None, provider_requires_api_key=lambda _: True,
        provider_display_name=lambda _: "Fixture", model_rejects_fixed_temperature=lambda _: False,
    )
    args = ("custom", "fixture-key", "https://relay.invalid/v1", "fixture-model")
    if lane == "catalog":
        config = ProviderApiConfig(*args, api_type="chat_completions")
        return ProviderModelCatalogService(policy).fetch_provider_models(config)
    state = ProviderVisionStatePorts(
        main_config=lambda: VisionModelConfig(*args, api_type=lane),
        profile_config=lambda: VisionProfileConfig("", "", "", ""),
    )
    service = ProviderVisionService(state, policy, ProviderVisionSdkRunner(policy))
    return service.analyze_prompt("inspect", [{"dataUrl": "data:image/png;base64,iVBORw0KGgo="}])


@pytest.mark.parametrize("lane", RESULTS)
@pytest.mark.parametrize("status,partial", [(200, False), (200, True), (503, False)])
def test_provider_error_precedes_payload_and_terminal_failure_is_sent_once(monkeypatch, lane, status, partial):
    error = {"code": "pool_paused", "message": "Service unavailable.", "retryable": False,
             "debug": "internal-detail", "headers": {"x-private": "private-value"}}
    body = {"error": error, **(RESULTS[lane] if partial else {})}
    sends = []
    if lane == "catalog":
        with pytest.raises(RuntimeError) as caught:
            request(monkeypatch, lane, status, body, sends)
        message = str(caught.value)
    else:
        result = request(monkeypatch, lane, status, body, sends)
        assert result["status"] == "error"
        assert result["retryable"] is result["retainImages"] is False
        message = result["error"]
    assert len(sends) == 1
    assert error["code"] in message and error["message"] in message
    assert "internal-detail" not in message and "private-value" not in message


@pytest.mark.parametrize("lane", RESULTS)
def test_successful_catalog_and_generated_json_content_are_preserved(monkeypatch, lane):
    result = request(monkeypatch, lane, 200, {**RESULTS[lane], "error": None}, [])
    if lane == "catalog":
        assert [model["id"] for model in result] == ["fixture-model"]
    else:
        assert result["status"] == "analyzed"
        assert result["text"] == GENERATED


@pytest.mark.parametrize("where", ["choice", "message"])
def test_vision_chat_honors_protocol_errors_next_to_partial_text(monkeypatch, where):
    message = {"content": "partial"}
    choice = {"index": 0, "message": message, "finish_reason": "stop"}
    part = choice if where == "choice" else message
    part.update(error="Unavailable now.", code="worker_stopped")
    result = request(monkeypatch, "chat_completions", 200, {"choices": [choice]}, [])
    assert result["status"] == "error"
    assert "Unavailable now." in result["error"] and "worker_stopped" in result["error"]
