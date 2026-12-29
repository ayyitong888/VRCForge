from __future__ import annotations

from types import SimpleNamespace

import pytest
from google.genai import types

from backend.providers.web_search import native_search_tool
from vrchat_blendshape_agent import (
    _google_native_config,
    _native_gemini_response,
    _native_messages_to_gemini,
    _request_google_native_plan,
)


def _settings(model="gemini-3-flash-preview"):
    return SimpleNamespace(
        native_web_search=True, llm_provider="gemini", llm_api_type="generate_content",
        llm_model=model, gemini_thinking_level="medium", llm_system_instruction="",
        llm_max_output_tokens=0,
    )


def _sdk_supports_server_tools():
    return "include_server_side_tool_invocations" in getattr(types.ToolConfig, "model_fields", {})


def test_generate_content_search_mixed_with_local_function_config_uses_sdk_fields():
    settings = _settings()
    result = _google_native_config(settings, types, None, "", [{
        "type": "function", "function": {"name": "local_tool", "parameters": {"type": "object"}}
    }])

    if not _sdk_supports_server_tools():
        assert native_search_tool(settings) is None
        assert result.tools[0].function_declarations[0].name == "local_tool"
        return

    assert native_search_tool(settings) == {"google_search": {}}
    assert len(result.tools) == 2
    assert result.tools[0].function_declarations[0].name == "local_tool"
    assert result.tools[1].google_search is not None
    assert result.tool_config.include_server_side_tool_invocations is True


def test_gemini_25_uses_existing_local_tool_route():
    settings = _settings("gemini-2.5-flash")
    assert native_search_tool(settings) is None


def test_vertex_search_does_not_send_unsupported_server_tool_flag():
    settings = _settings()
    settings.llm_provider = "vertexai"
    if not _sdk_supports_server_tools():
        assert native_search_tool(settings) is None
        return
    assert native_search_tool(settings) == {"google_search": {}}
    result = _google_native_config(settings, types, None, "", [{
        "type": "function", "function": {"name": "local_tool", "parameters": {"type": "object"}}
    }])
    assert result.tools[1].google_search is not None
    assert not getattr(result.tool_config, "include_server_side_tool_invocations", False)


@pytest.mark.skipif(not _sdk_supports_server_tools(), reason="google-genai lacks server tool parts")
def test_server_tool_call_response_and_grounding_survive_followup_history():
    settings = _settings()
    call = types.Part(tool_call=types.ToolCall(id="search-1", tool_type=types.ToolType.GOOGLE_SEARCH_WEB, args={"query": "recent release"}))
    response_part = types.Part(tool_response=types.ToolResponse(id="search-1", tool_type=types.ToolType.GOOGLE_SEARCH_WEB, response={"results": [{"url": "https://example.test"}]}))
    candidate = types.Candidate(
        finish_reason="STOP", content=types.Content(role="model", parts=[call, response_part, types.Part(text="Answer")]),
        grounding_metadata={"grounding_chunks": [{"web": {"uri": "https://example.test"}}]},
    )
    result = _native_gemini_response(settings, types.GenerateContentResponse(candidates=[candidate]))
    assert result.assistant_message["grounding_metadata"]["grounding_chunks"]

    replay, _ = _native_messages_to_gemini([result.assistant_message])
    assert len(replay[0]["parts"]) == 3
    assert "tool_call" in replay[0]["parts"][0]
    assert "tool_response" in replay[0]["parts"][1]

    # Server-side response parts remain provider history; do not synthesize a
    # local function result/tool dispatch for the server's call id.
    assert not result.assistant_message.get("tool_calls")


@pytest.mark.skipif(not _sdk_supports_server_tools(), reason="google-genai lacks server tool config")
def test_stream_keeps_grounding_from_nonfinal_chunk_and_followup_config_is_clean():
    settings = _settings()
    first = types.GenerateContentResponse(candidates=[types.Candidate(
        content=types.Content(role="model", parts=[types.Part(text="Grounded ")]),
        grounding_metadata={"grounding_chunks": [{"web": {"uri": "https://example.test"}}]},
    )])
    last = types.GenerateContentResponse(candidates=[types.Candidate(
        finish_reason="STOP", content=types.Content(role="model", parts=[types.Part(text="answer")]),
    )], usage_metadata=types.GenerateContentResponseUsageMetadata(prompt_token_count=3, candidates_token_count=2))

    class Models:
        def generate_content_stream(self, **_kwargs):
            return iter([first, last])

    deltas = []
    result = _request_google_native_plan(
        settings, SimpleNamespace(models=Models()), [{"role": "user", "parts": [{"text": "search"}]}],
        _google_native_config(settings, types, None, "", ()), deltas.append, None, None, source="gemini",
    )
    assert "".join(deltas) == "Grounded answer"
    assert result.assistant_message["grounding_metadata"]["grounding_chunks"]

    replay, system = _native_messages_to_gemini([result.assistant_message])
    followup = _google_native_config(settings, types, None, system, ())
    assert replay
    assert not getattr(followup.tool_config, "include_server_side_tool_invocations", False)
