"""Chat must reject explicit relay errors before accepting text or tool calls."""
import json

import httpx
import pytest

from backend.agent.failures import planner_provider_error_details
from backend.providers.errors import upstream_detail
from tests.test_deepseek_native_runtime import _settings
from vrchat_blendshape_agent import request_llm_plan_with_metadata


ERROR = {"code": "worker_paused", "message": "No active worker."}
PARTIAL = {"choices": [{"index": 0, "delta": {"content": "partial"}}]}
STOP = {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
TOOL = {"index": 0, "id": "call-1", "type": "function",
        "function": {"name": "read_record", "arguments": '{"error":"generated input"}'}}


def invoke(monkeypatch, payload, sends, *, native=True):
    streaming = isinstance(payload, list)

    def reply(_transport, _request):
        sends.append(1)
        if not streaming:
            return httpx.Response(200, json=payload)
        wire = "".join(f"data: {json.dumps(item)}\n\n" for item in payload) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=httpx.ByteStream(wire.encode()))

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", reply)
    return request_llm_plan_with_metadata(
        _settings(provider="custom", api_type="chat_completions"), "check",
        stream_callback=(lambda _: None) if streaming else None,
        native_messages=[{"role": "user", "content": "check"}] if native else None,
    )


@pytest.mark.parametrize("payload", [
    [PARTIAL, {"type": "error", **ERROR}, STOP],
    [PARTIAL, {"choices": [{"index": 0, "delta": {}, "error": ERROR, "finish_reason": "error"}]}],
    [{"choices": [{"index": 0, "delta": {"tool_calls": [TOOL]}}]},
     {"choices": [{"index": 0, "delta": {"error": ERROR}, "finish_reason": "tool_calls"}]}],
    {"choices": [{"index": 0, "message": {"role": "assistant", "content": "partial", "error": ERROR},
                  "finish_reason": "stop"}]},
    {"choices": [{"index": 0, "message": {"role": "assistant", "content": "partial"},
                  "error": ERROR, "finish_reason": "failed"}]},
    {"type": "error", **ERROR},
    {"error": ERROR["message"], "code": ERROR["code"]},
])
def test_chat_relay_failure_preserves_code_and_text_instead_of_accepting_partial_output(monkeypatch, payload):
    sends = []
    with pytest.raises(RuntimeError) as caught:
        invoke(monkeypatch, payload, sends)
    assert len(sends) == 1
    assert upstream_detail(planner_provider_error_details(caught.value)) == {
        "providerCode": ERROR["code"], "providerMessage": ERROR["message"],
    }


def test_generic_partial_stream_never_replays_a_relay_failure_as_a_non_streaming_request(monkeypatch):
    sends = []
    error = {"code": "upstream_interrupted", "message": "Stream not supported after output began."}
    with pytest.raises(RuntimeError) as caught:
        invoke(monkeypatch, [PARTIAL, {"error": error}], sends, native=False)
    assert len(sends) == 1
    assert upstream_detail(planner_provider_error_details(caught.value))["providerCode"] == error["code"]


def test_generated_error_fields_are_data_in_assistant_content_and_tool_arguments(monkeypatch):
    generated = '{"type":"error","message":"an example"}'
    reply = invoke(monkeypatch, [
        {"choices": [{"index": 0, "delta": {"content": generated, "tool_calls": [TOOL]}, "finish_reason": "tool_calls"}]},
    ], [])
    assert reply.text == generated
    assert reply.assistant_message["tool_calls"][0]["function"]["arguments"] == TOOL["function"]["arguments"]
