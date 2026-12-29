from dataclasses import replace
import json

import httpx
import pytest

from backend.agent.contracts import PlannerModelResult
from tests.test_deepseek_native_runtime import _settings
from tests.test_native_responses_protocol import TOOLS
from tests.test_native_runtime_gateway import setup_gateway, run
from vrchat_blendshape_agent import (
    _native_anthropic_response, _native_messages_to_anthropic, request_llm_plan_with_metadata,
)


@pytest.mark.parametrize("provider", ["anthropic", "deepseek"])
def test_messages_search_stream_is_provider_history_and_never_a_client_call(monkeypatch, provider):
    deepseek = provider == "deepseek"
    name = "deepseek_web_search" if deepseek else "web_search"
    model = "deepseek-flash" if deepseek else "claude-sonnet-4-6"
    settings = replace(_settings(api_type="messages"), llm_provider=provider, llm_model=model, native_web_search=True)
    payloads = []
    tool = {"type": "server_tool_use", "id": "srvtoolu_1", "name": name,
            "input": {"action": "search", "queries": ["release"]} if deepseek else {}}
    results = {"type": "web_search_tool_result", "tool_use_id": tool["id"], "content": [
        {"type": "web_search_result", "title": "Release", "url": "https://example.org",
         "encrypted_content": "opaque", "page_age": None}]}
    def wire(request):
        payloads.append(json.loads(request.content))
        stream = [
            {"type": "message_start", "message": {"id": "m", "role": "assistant", "type": "message",
             "model": model, "content": [], "stop_reason": None, "stop_sequence": None,
             "usage": {"input_tokens": 7, "output_tokens": 1}}},
            {"type": "content_block_start", "index": 0, "content_block": tool},
        ]
        if not deepseek:
            stream.append({"type": "content_block_delta", "index": 0,
                           "delta": {"type": "input_json_delta", "partial_json": '{"query":"release"}'}})
        stream.extend([
            {"type": "content_block_stop", "index": 0},
            {"type": "content_block_start", "index": 1, "content_block": results},
            {"type": "content_block_stop", "index": 1},
            {"type": "content_block_start", "index": 2, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 2, "delta": {"type": "text_delta", "text": "Found."}},
            {"type": "content_block_stop", "index": 2},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
             "usage": {"output_tokens": 5, "server_tool_use": {"web_search_requests": 1}}},
            {"type": "message_stop"},
        ])
        body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in stream)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, request: wire(request))
    chunks = []
    parsed = request_llm_plan_with_metadata(settings, "", native_messages=[{"role": "user", "content": "Check."}],
                                            native_tools=TOOLS, stream_callback=chunks.append)
    assert payloads[0]["tools"][-1] == {"type": name if deepseek else "web_search_20250305", "name": name}
    assert parsed.finish_reason == "stop" and chunks == ["Found."]
    assert parsed.assistant_message["tool_calls"] == []
    assert parsed.usage["server_tool_use"] == {"web_search_requests": 1}
    replay = _native_messages_to_anthropic([parsed.assistant_message])
    assert replay[0]["content"][0]["input"] == (tool["input"] if deepseek else {"query": "release"})
    assert replay[0]["content"][1]["content"][0]["encrypted_content"] == "opaque"


def test_server_pause_resumes_with_preserved_blocks_without_synthetic_user_message(tmp_path, monkeypatch):
    blocks = [{"type": "server_tool_use", "id": "srv1", "name": "web_search", "input": {"query": "example"}}]
    parsed = _native_anthropic_response(_settings(), {"content": blocks, "stop_reason": "pause_turn"}, source="anthropic")
    gateway, model, invoked = setup_gateway(tmp_path, [])
    requests = []
    def reply(request):
        requests.append(request)
        if len(requests) == 1:
            return PlannerModelResult("", assistant_message=parsed.assistant_message, finish_reason=parsed.finish_reason)
        return PlannerModelResult("Done.", assistant_message={"role": "assistant", "content": "Done."}, finish_reason="stop")
    monkeypatch.setattr(model, "plan_native", reply)
    result = run(gateway, tmp_path)
    assert len(requests) == 2 and not invoked
    assert result["plan"]["nextStep"] == "done"
    replay = _native_messages_to_anthropic(requests[1]["messages"])
    assert replay[-1] == {"role": "assistant", "content": blocks}
    assert "srv1" not in json.dumps(result)
