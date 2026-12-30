"""Replay auxiliary replies at the SDK boundary without provider accounts."""
from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
from google.genai import types

from backend.providers.configuration_service import ProviderApiConfig
from provider_test_integration_service import ProviderTextProbeRunner
import vrchat_blendshape_agent as sdk


TEXT = "A 已完成，B 和"


def _settings(provider, protocol):
    probe = ProviderTextProbeRunner(SimpleNamespace(settings_factory=sdk.Settings), SimpleNamespace())
    return probe.probe_settings(ProviderApiConfig(
        provider, "offline-key", "fixture/us-central1" if provider == "vertexai" else "https://example.invalid",
        "deepseek-v4-pro" if provider == "deepseek" else "fixture", protocol,
    ))


def _wire(monkeypatch, response):
    sent = []

    def send(_transport, request):
        sent.append(json.loads(request.content))
        return response

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    return sent


def _sse(events):
    body = "".join((f"event: {e['type']}\n" if "type" in e else "") + f"data: {json.dumps(e)}\n\n"
                   for e in events)
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)


def _chat(reason, streaming):
    usage = {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}
    if not streaming:
        return httpx.Response(200, json={"choices": [
            {"message": {"role": "assistant", "content": TEXT}, "finish_reason": reason}
        ], "usage": usage})
    events = [{"choices": [{"delta": {"content": TEXT}, "finish_reason": None}]}]
    if reason:
        events.append({"choices": [{"delta": {}, "finish_reason": reason}]})
    return _sse([*events, {"choices": [], "usage": usage}])


def _messages(reason, streaming, *, stopped=True):
    message = {"id": "m", "role": "assistant", "type": "message", "model": "fixture",
               "content": [], "stop_reason": None, "stop_sequence": None,
               "usage": {"input_tokens": 7, "output_tokens": 3}}
    if not streaming:
        return httpx.Response(200, json={**message, "stop_reason": reason,
                                        "content": [{"type": "text", "text": TEXT}]})
    events = [
        {"type": "message_start", "message": message},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": TEXT}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": reason, "stop_sequence": None},
         "usage": {"output_tokens": 3}},
    ]
    if stopped:
        events.append({"type": "message_stop"})
    return _sse(events)


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("expected", ["stop", "length", ""])
@pytest.mark.parametrize("provider", ["openai", "anthropic", "gemini", "vertexai"])
def test_auxiliary_text_preserves_terminal_and_usage(monkeypatch, provider, expected, streaming):
    if provider == "openai":
        settings = _settings(provider, "chat_completions")
        _wire(monkeypatch, _chat(expected or None, streaming))
    elif provider == "anthropic":
        settings = _settings(provider, "messages")
        reason = {"stop": "end_turn", "length": "max_tokens", "": None}[expected]
        _wire(monkeypatch, _messages(reason, streaming))
    else:
        settings = _settings(provider, "generate_content")
        reason = {"stop": "STOP", "length": "MAX_TOKENS", "": None}[expected]
        candidate = {"finishReason": reason, "content": {"role": "model", "parts": [{"text": TEXT}]}}
        usage = {"promptTokenCount": 7, "candidatesTokenCount": 3, "totalTokenCount": 10}
        response = types.GenerateContentResponse.model_validate
        models = SimpleNamespace(
            generate_content=lambda **_: response({"candidates": [candidate], "usageMetadata": usage}),
            generate_content_stream=lambda **_: iter([
                response({"candidates": [candidate]}), response({"usageMetadata": usage}),
            ]),
        )
        factory = ("backend.providers.vertex_account.vertex_client" if provider == "vertexai"
                   else "vrchat_blendshape_agent.google_gateway_client")
        monkeypatch.setattr(factory, lambda *a, **kw: SimpleNamespace(models=models))
    settings.request_purpose = "summary"
    settings.llm_max_output_tokens = 80
    chunks = []
    reply = sdk.request_llm_plan_with_metadata(settings, "handoff", stream_callback=chunks.append if streaming else None)
    assert reply.text == TEXT
    assert chunks == ([TEXT] if streaming else [])
    assert reply.usage["outputTokens"] == 3
    assert reply.finish_reason == expected
    assert reply.truncation == ({"maxOutputTokens": 80, "discardedToolCalls": []} if expected == "length" else {})


def test_messages_end_turn_delta_without_message_stop_is_incomplete(monkeypatch):
    _wire(monkeypatch, _messages("end_turn", True, stopped=False))
    settings = _settings("anthropic", "messages")
    settings.request_purpose = "summary"
    reply = sdk.request_llm_plan_with_metadata(settings, "handoff", stream_callback=lambda _: None)
    assert reply.text == TEXT and reply.finish_reason == ""


@pytest.mark.parametrize("provider", ["anthropic", "deepseek", "custom"])
@pytest.mark.parametrize("case", ["world", "avatar", "summary", "memory", "planner"])
def test_messages_system_and_tools_follow_the_caller(monkeypatch, provider, case):
    settings = _settings(provider, "auto" if provider == "anthropic" else "messages")
    sent = _wire(monkeypatch, _messages("end_turn", True))
    options = {}
    if case in {"world", "avatar"}:
        instruction = "Explain a World task in plain language." if case == "world" else "Inspect an Avatar."
        if case == "avatar":
            settings.llm_system_instruction = "Explicit policy."
        options["native_messages"] = [{"role": "system", "content": instruction}, {"role": "user", "content": "work"}]
        options["native_tools"] = [{"type": "function", "function": {"name": "call_tool", "parameters": {"type": "object"}}}]
        expected = ("Explicit policy.\n\n" if case == "avatar" else "") + instruction
    elif case == "planner":
        expected = sdk.DEFAULT_LLM_SYSTEM_INSTRUCTION
    else:
        settings.request_purpose = case
        if case == "memory":
            settings.llm_system_instruction = "Return JSON with candidates."
            settings.llm_max_output_tokens = 777
        expected = settings.llm_system_instruction
    sdk.request_llm_plan_with_metadata(settings, "work", stream_callback=lambda _: None, **options)
    payload, = sent
    assert payload.get("system", "") == expected
    assert [tool["name"] for tool in payload.get("tools", [])] == (["call_tool"] if options else [])
    assert payload["max_tokens"] == (777 if case == "memory" else 1400)


@pytest.mark.parametrize("purpose", ["summary", "memory", "planner"])
def test_chat_format_follows_explicit_purpose(monkeypatch, purpose):
    settings = _settings("openai", "chat_completions")
    settings.request_purpose = purpose
    sent = _wire(monkeypatch, _chat("stop", True))
    sdk.request_llm_plan_with_metadata(settings, "work", stream_callback=lambda _: None)
    payload, = sent
    assert "tools" not in payload
    assert payload.get("response_format") == (None if purpose == "summary" else {"type": "json_object"})
    assert (sdk.DEFAULT_LLM_SYSTEM_INSTRUCTION in str(payload["messages"])) == (purpose == "planner")
