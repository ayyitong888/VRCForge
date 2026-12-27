"""Count actual SDK sends for a retryable failure, without contacting a provider."""

from types import SimpleNamespace

import httpx
import pytest
from openai import APITimeoutError, InternalServerError

from backend.agent import retry
from backend.agent.failures import provider_http_status, provider_retry_reason
from backend.providers.configuration_service import ProviderApiConfig
from tests.runtime_model_fixture import make_runtime_model
from tests.test_deepseek_native_runtime import _settings
from tests.test_native_runtime_gateway import call, run, setup_gateway
from vrchat_blendshape_agent import LlmPlanResponse, request_llm_plan_with_metadata


def runtime_model(protocol, *, gateway=None):
    config = ProviderApiConfig("custom", "fixture", "https://fixture.invalid/v1", "fixture-model", api_type=protocol)
    return make_runtime_model(SimpleNamespace(current_config=lambda: config), gateway=gateway)


@pytest.mark.parametrize("outcome", ["recover", "exhaust", "stop"])
def test_silent_idle_timeout_retries_only_the_model_after_a_tool(tmp_path, monkeypatch, outcome):
    waits = []
    original_wait = retry.wait_for_provider_retry

    def wait(delay, **kwargs):
        waits.append(delay)
        if outcome == "stop":
            gateway.turns.cancellation.request_runtime_cancel({"clientTurnId": "native-turn", "reason": "user_stop"})
            return original_wait(delay, **kwargs)
        return True

    def request(_settings, _prompt, *, cancel_event, stream_activity_callback, **kwargs):
        stream_activity_callback({"kind": "provider_request_metrics", "requestPhase": "start"})
        if outcome == "recover" and len(waits) == 2:
            return LlmPlanResponse("", {}, assistant_message={"role": "assistant", "content": "Checked"}, finish_reason="stop")
        assert cancel_event.wait(2)
        raise RuntimeError("transport closed")

    def post_tool(payload):
        return runtime.plan_native(payload).assistant_message

    gateway, model, invoked = setup_gateway(tmp_path, [
        call("read-1", "vrcforge_read_text_file", {"path": "a.txt"}), *([post_tool] * 6),
    ])
    events = []
    gateway.turns._runtime_status_changed = events.append
    runtime = runtime_model("responses", gateway=gateway)
    runtime.workers._IDLE_TIMEOUT_SECONDS = 0.04
    monkeypatch.setattr("vrchat_blendshape_agent.request_llm_plan_with_metadata", request)
    monkeypatch.setattr(retry, "wait_for_provider_retry", wait)
    plan = run(gateway, tmp_path)["plan"]

    assert len(invoked) == 1
    assert runtime.workers.active_call_count() == 0
    if outcome == "recover":
        assert waits == [0.25, 0.5] and len(model.requests[1:]) == 3
        assert [e.get("providerRequestIndex") for e in events if "providerRetry" in e] == [1, 2]
        assert [e["providerRetry"] for e in events if "providerRetry" in e] == [
            {"attempt": attempt, "max": 5, "reason": "timeout"} for attempt in (1, 2)
        ]
        assert plan["nextStep"] == "done" and plan["reply"] == "Checked"
    elif outcome == "exhaust":
        assert waits == [0.25, 0.5, 1, 2, 2] and len(model.requests[1:]) == 6
        failure = plan["plannerFailure"]
        assert failure["code"] == "provider_timeout" and failure["transportPhase"] == "idle"
        assert failure["retryAttempts"] == 5 and failure["retryDecision"] == "NO_MORE_RETRY"
        assert failure["providerError"]["streamStarted"] is False
    else:
        assert waits == [0.25] and len(model.requests[1:]) == 1
        assert plan["nextStep"] == "cancelled"


@pytest.mark.parametrize("protocol", ["responses", "chat_completions", "messages"])
def test_pre_response_sdk_read_timeout_reaches_planner_retry_policy(monkeypatch, protocol):
    sends = []

    def timeout(_transport, request):
        sends.append(request.url.path)
        raise httpx.ReadTimeout("no response", request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", timeout)
    model = runtime_model(protocol)
    with pytest.raises((APITimeoutError, RuntimeError)) as failure:
        model.plan_native({"instructions": "check", "messages": [{"role": "user", "content": "check"}], "tools": []})
    assert len(sends) == 1
    assert provider_retry_reason(failure.value) == "timeout"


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
