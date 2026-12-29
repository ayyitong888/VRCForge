from dataclasses import replace
import json

import httpx
import pytest

from agent_runtime_session_state import AgentRuntimeSessionState
from tests.test_deepseek_native_runtime import _settings
from tests.test_native_responses_protocol import TOOLS
import vrchat_blendshape_agent as agent


@pytest.mark.parametrize("streaming", [True, False])
def test_chat_server_search_joins_final_delta_and_replays_without_local_call(monkeypatch, streaming):
    settings = replace(_settings(api_type="chat_completions"), llm_model="deepseek-flash", native_web_search=True)
    calls = [{"index": 0, "calls": [{"id": "srv_1", "type": "deepseek_web_search", "kind": "search",
              "status": "completed", "action": {"type": "search", "queries": ["topic"]},
              "signature": "opaque-search-signature"}]}]
    annotations = [{"type": "url_citation", "url_citation": {"url": "https://example.org", "title": "Source",
                    "start_index": 0, "end_index": 6}}]
    message = {"role": "assistant", "content": "Answer", "server_tool_calls": calls, "annotations": annotations}
    usage = {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16, "server_tool_use": {"tool_search": 2}}
    payloads = []
    def wire(request):
        payloads.append(json.loads(request.content))
        if not streaming:
            return httpx.Response(200, json={"choices": [{"message": message, "finish_reason": "stop"}], "usage": usage})
        events = [
            {"choices": [{"delta": {}, "server_tool_event": {
                "type": "call_started", "step": 0, "call": calls[0]["calls"][0]}}]},
            {"choices": [{"delta": {"content": "Ans"}, "finish_reason": None}]},
            {"choices": [{"delta": {**message, "content": "wer"}, "finish_reason": "stop"}]},
            {"choices": [], "usage": usage},
        ]
        body = "".join("data: " + json.dumps(event) + "\n\n" for event in events)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body + "data: [DONE]\n\n")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, request: wire(request))
    chunks, activity = [], []
    response = agent.request_llm_plan_with_metadata(
        settings, "", stream_callback=chunks.append if streaming else None,
        stream_activity_callback=activity.append,
        native_messages=[{"role": "user", "content": "Check."}], native_tools=TOOLS,
    )
    assert payloads[0]["tools"] == [*TOOLS, {"type": "deepseek_web_search"}]
    assert response.text == "Answer"
    assert chunks == (["Ans", "wer"] if streaming else [])
    if streaming:
        assert {"kind": "tool_call_activity"} in activity
    assert response.usage["server_tool_use"] == {"tool_search": 2}
    receipt = AgentRuntimeSessionState._validate_native_assistant(response.assistant_message)
    assert not receipt["tool_calls"]
    payload = agent.build_openai_compatible_request_payload(settings, "", native_messages=[receipt])
    assert payload["messages"][0]["server_tool_calls"] == calls
    assert payload["messages"][0]["annotations"] == annotations


@pytest.mark.parametrize("provider,api_type,enabled", [
    ("openrouter", "chat_completions", True),
    ("deepseek", "chat_completions", False),
    ("ollama", "chat_completions", True),
    ("deepseek", "responses", True),
])
def test_chat_keeps_original_functions_across_routes(provider, api_type, enabled):
    settings = replace(_settings(), llm_provider=provider, llm_model="deepseek-flash",
                       llm_api_type=api_type, native_web_search=enabled)
    payload = agent.build_openai_compatible_request_payload(settings, "", native_messages=[], native_tools=TOOLS)
    assert payload["tools"] == TOOLS
