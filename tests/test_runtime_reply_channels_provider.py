import json

import httpx
from anthropic import APIConnectionError as AnthropicConnectionError, APITimeoutError as AnthropicTimeoutError
from google.genai.errors import APIError as GeminiApiError
from openai import APIConnectionError, APITimeoutError
import pytest

from responses_native_protocol import public_assistant_messages
from runtime_planner_service import PlannerModelResult, RuntimePlannerError
from tests.test_runtime_planner_service import FakeModel, service


def provider_http_error(status_code):
    return httpx.HTTPStatusError(
        "fixture provider response",
        request=httpx.Request("POST", "https://fixture.invalid/responses"),
        response=httpx.Response(status_code),
    )


def wrapped_provider_error(cause):
    wrapped = RuntimeError("formatted SDK error")
    wrapped.__cause__ = cause
    return wrapped


@pytest.mark.parametrize(("failure", "code", "status_code"), [
    (provider_http_error(401), "provider_auth_failed", 401),
    (provider_http_error(403), "provider_auth_failed", 403),
    (provider_http_error(404), "provider_not_found", 404),
    (provider_http_error(408), "provider_timeout", 408),
    (provider_http_error(429), "provider_rate_limited", 429),
    (provider_http_error(500), "provider_server_error", 500),
    (provider_http_error(503), "provider_server_error", 503),
    (provider_http_error(599), "provider_server_error", 599),
    (APITimeoutError(request=httpx.Request("POST", "https://fixture.invalid/responses")), "provider_timeout", None),
    (APIConnectionError(request=httpx.Request("POST", "https://fixture.invalid/responses")), "provider_connection_failed", None),
    (AnthropicTimeoutError(request=httpx.Request("POST", "https://fixture.invalid/messages")), "provider_timeout", None),
    (AnthropicConnectionError(request=httpx.Request("POST", "https://fixture.invalid/messages")), "provider_connection_failed", None),
    (wrapped_provider_error(GeminiApiError(404, {"error": {"message": "SDK fixture"}})), "provider_not_found", 404),
    (wrapped_provider_error(httpx.ReadTimeout("fixture SDK timeout")), "provider_timeout", None),
    (httpx.ReadError("fixture disconnect"), "provider_connection_failed", None),
])
def test_provider_hard_failures_have_a_separate_channel(failure, code, status_code):
    model = FakeModel(PlannerModelResult("unused"), error=failure)
    plan = service(model=model).plan_agent_turn("continue", {}, {})

    assert plan["reply"] == ""
    assert not plan.get("publicMessages")
    assert "businessStatus" not in plan
    assert plan["hardError"]["code"] == code
    assert plan["hardError"]["detail"].get("statusCode") == status_code
    assert "fixture" not in plan["hardError"]["message"]


@pytest.mark.parametrize(("failure", "code"), [
    (provider_http_error(409), "provider_request_failed"),
    (RuntimePlannerError("Only read operations are allowed.", status_code=409), "planner_invalid_response"),
    (RuntimePlannerError("Local invalid route.", status_code=404), "planner_invalid_response"),
    (RuntimeError("incomplete tool args, network keyword, auth and timeout"), "provider_request_failed"),
    (OSError("local file failure"), "provider_request_failed"),
])
def test_non_whitelisted_failures_stay_in_business_status(failure, code):
    model = FakeModel(PlannerModelResult("unused"), error=failure)
    plan = service(model=model).plan_agent_turn("continue", {}, {})

    assert plan["reply"] == ""
    assert "hardError" not in plan
    assert plan["businessStatus"]["code"] == code


def test_provider_configuration_and_local_image_capability_are_business_statuses():
    missing_provider = service().plan_agent_turn("continue", {}, {})
    assert missing_provider["businessStatus"]["code"] == "provider_not_configured"
    assert missing_provider["reply"] == ""
    assert "hardError" not in missing_provider

    model = FakeModel(PlannerModelResult("unused"))
    image = service(model=model).plan_agent_turn("describe image", {}, {"turn": {"directImageInput": True}})
    assert image["businessStatus"]["code"] == "provider_image_transport_unsupported"
    assert image["reply"] == ""
    assert "hardError" not in image
    assert model.prompts == []


def test_invalid_tool_payload_preserves_the_model_reply_exactly():
    reply = "  这些是已经有的结果。\n\n"
    model = FakeModel(PlannerModelResult(json.dumps({
        "action": "skill",
        "reply": reply,
        "skill_params": [],
    })))
    plan = service(model=model).plan_agent_turn("continue", {}, {})

    assert plan["nextStep"] == "planner_failed"
    assert plan["businessStatus"]["code"] == "planner_invalid_response"
    assert plan["reply"] == reply


def test_native_public_receipt_keeps_complete_model_text():
    text = " Header\n\n" + "a" * 32_000 + "\nEnd. "
    receipt = {"responses_output": [{
        "type": "message", "id": "model-final", "phase": "final_answer",
        "content": [{"type": "output_text", "text": text}],
    }]}
    assert public_assistant_messages(receipt)[0]["text"] == text
