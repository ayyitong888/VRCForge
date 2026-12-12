"""Count actual SDK sends for a retryable failure, without contacting a provider."""

import httpx
import pytest
from openai import InternalServerError

from backend.agent.failures import provider_http_status
from tests.test_deepseek_native_runtime import _settings
from tests.test_native_runtime_gateway import call, run, setup_gateway
from vrchat_blendshape_agent import request_llm_plan_with_metadata


@pytest.fixture
def sends(monkeypatch):
    attempts = []

    def unavailable(_transport, request):
        attempts.append((request.method, request.url.path))
        return httpx.Response(
            503, headers={"Retry-After": "0.001"},
            json={"error": {"type": "server_error", "message": "Transient failure"}},
        )

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", unavailable)
    return attempts


def test_native_responses_retry_budget_after_one_completed_tool(tmp_path, sends):
    def request_again(request):
        return request_llm_plan_with_metadata(
            _settings(provider="custom"), request["instructions"],
            native_messages=request["messages"], native_tools=request["tools"],
        )

    gateway, model, invoked = setup_gateway(tmp_path, [
        call("read-1", "vrcforge_read_text_file", {"path": "a.txt"}),
        *([request_again] * 6),
    ])
    plan = run(gateway, tmp_path)["plan"]

    assert len(invoked) == 1
    assert plan["plannerFailure"]["retryAttempts"] == 5
    assert len(model.requests[1:]) == 6
    assert sends == [("POST", "/v1/responses")] * 6


@pytest.mark.parametrize("provider, protocol, native, retries, count", [
    ("custom", "chat_completions", True, None, 1),
    ("custom", "chat_completions", False, None, 1),
    ("custom", "messages", True, None, 1),
    ("custom", "messages", False, None, 1),
    ("deepseek", "responses", False, None, 1),
    ("custom", "responses", True, 1, 2),
])
def test_single_model_attempt_respects_sdk_budget(sends, provider, protocol, native, retries, count):
    settings = _settings(provider=provider, api_type=protocol)
    settings.llm_sdk_max_retries = retries
    messages = [{"role": "user", "content": "check"}] if native else None
    with pytest.raises((RuntimeError, InternalServerError)) as error:
        request_llm_plan_with_metadata(
            settings, "check", stream_callback=lambda _: None, native_messages=messages,
        )
    assert provider_http_status(error.value) == 503
    assert len(sends) == count
