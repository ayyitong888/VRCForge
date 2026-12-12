from __future__ import annotations

import httpx
import pytest

from backend.host import composition
from tests.test_provider_test_integration_service import FakeProbe, Request, _service


def _probe(monkeypatch, reply, *, protocol="auto", capability="text"):
    calls = []

    def respond(_transport, request):
        calls.append(request.url.path)
        if protocol == "auto" and request.url.path.endswith("/responses"):
            return httpx.Response(404, json={"error": {"code": "route_not_found", "message": "No route."}})
        return reply()

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    result = _service(composition.PROVIDER_TEXT_PROBE).run(Request(
        provider="custom", api_type=protocol, capability=capability,
        model="test-model", base_url="https://relay.invalid/tenant/v1",
    ))
    return result, calls


@pytest.mark.parametrize("reply", [
    lambda: httpx.Response(200, text="<html>Sign in</html>", headers={"content-type": "text/html"}),
    lambda: httpx.Response(200, json={"notice": "Maintenance"}),
    lambda: httpx.Response(200, json={"choices": [{"message": {"content": "  "}}]}),
    lambda: httpx.Response(200, json={"choices": [{"message": {"content": {"ok": True}}}]}),
    lambda: httpx.Response(200, json={"choices": [{"message": {"content": None, "tool_calls": []}}]}),
])
def test_connectivity_requires_model_text_after_a_missing_route(monkeypatch, reply):
    result, calls = _probe(monkeypatch, reply)
    assert calls == ["/tenant/v1/responses", "/tenant/v1/chat/completions"]
    assert not result["ok"] and "recommendedApiType" not in result
    assert [step["status"] for step in result["attempts"]] == ["unsupported", "failed"]
    assert "404" not in result["message"] and "Sign in" not in str(result)


@pytest.mark.parametrize("page", ["<html>Sign in</html>", "<!doctype html><title>Private portal</title>"])
def test_responses_probe_does_not_repeat_an_html_error(monkeypatch, page):
    result, calls = _probe(monkeypatch, lambda: httpx.Response(200, text=page), protocol="responses")
    assert calls == ["/tenant/v1/responses"]
    assert not result["ok"] and "HTML" in result["message"]
    assert page not in str(result)


@pytest.mark.parametrize("protocol", ["chat_completions", "messages", "generate_content"])
def test_success_status_with_an_error_is_not_a_text_answer(monkeypatch, protocol):
    def reply():
        return httpx.Response(200, json={
            "error": {"type": "tenant_unavailable", "message": "Tenant suspended."},
            "choices": [{"message": {"content": "Ignore this text."}}],
        })

    result, calls = _probe(monkeypatch, reply, protocol=protocol)
    assert len(calls) == 1 and not result["ok"]
    assert "tenant_unavailable" in result["message"] and "Tenant suspended." in result["message"]


@pytest.mark.parametrize("location", ["choice", "message"])
def test_probe_checks_chat_envelopes_before_accepting_text(monkeypatch, location):
    choice = {"message": {"role": "assistant", "content": "Ignore this text."}}
    target = choice if location == "choice" else choice["message"]
    target["error"] = {"code": "backend_paused", "message": "No available workers."}
    result, calls = _probe(monkeypatch, lambda: httpx.Response(200, json={"choices": [choice]}),
                           protocol="chat_completions")
    assert len(calls) == 1 and not result["ok"]
    assert "backend_paused" in result["message"] and "No available workers." in result["message"]


def test_connectivity_shows_the_last_failure_without_the_sdk_error_document(monkeypatch):
    def reply():
        return httpx.Response(401, json={"error": {
            "code": "access_denied", "message": "Credential rejected.",
            "request": {"input": "private-fixture-input"},
        }})

    result, calls = _probe(monkeypatch, reply)
    assert len(calls) == 2 and not result["ok"]
    assert [step["apiType"] for step in result["attempts"]] == ["responses", "chat_completions"]
    assert result["message"] == result["attempts"][-1]["message"]
    assert "401" in result["message"] and "Credential rejected." in result["message"]
    assert "private-fixture-input" not in str(result)


@pytest.mark.parametrize("protocol", ["responses", "chat_completions", "messages"])
def test_connectivity_attempt_is_a_single_sdk_request(monkeypatch, protocol):
    def reply():
        return httpx.Response(429, headers={"Retry-After": "0.001"}, json={
            "error": {"code": "insufficient_quota", "message": "Balance exhausted."},
        })

    result, calls = _probe(monkeypatch, reply, protocol=protocol)
    assert len(calls) == 1 and not result["ok"]
    assert "429" in result["message"] and "insufficient_quota" in result["message"]


def test_google_response_metadata_cannot_verify_text(monkeypatch):
    result, calls = _probe(monkeypatch, lambda: httpx.Response(
        200, json={"candidates": [{"content": {"role": "model", "parts": []}}]},
    ), protocol="generate_content")
    assert len(calls) == 1 and not result["ok"] and "text" in result["message"].lower()


def test_structured_validation_warning_survives_a_missing_route():
    missing = RuntimeError("Missing route")
    missing.status_code = 404
    result = _service(FakeProbe([missing, "not-json"])).run(Request(
        provider="custom", api_type="auto", capability="structured",
    ))
    assert not result["ok"] and result["status"] == "warning"
    assert "did not validate" in result["message"]
