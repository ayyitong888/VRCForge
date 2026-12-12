"""Run both compatible OpenAI paths through the installed SDK, without a network."""
from __future__ import annotations

import json
from threading import Event

import httpx
import pytest

from backend.agent.failures import planner_provider_error_details, provider_retry_reason
from backend.providers.errors import upstream_detail
from backend.providers.gateway import Gateway
from tests.test_deepseek_native_runtime import _settings
from vrchat_blendshape_agent import request_llm_plan_with_metadata


def _wire(value, label=""):
    prefix = f"event: {label}\r\n" if label else ""
    return f"{prefix}data: {json.dumps(value)}\r\n\r\n".encode()


def _text_frames(protocol, text):
    if protocol == "chat_completions":
        return ({"choices": [{"index": 0, "delta": {"content": text}}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
    return ({"type": "response.output_text.delta", "delta": text},
            {"type": "response.completed", "response": {"status": "completed", "output": [
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]},
            ]}})


def _tool_frames(protocol):
    if protocol == "chat_completions":
        tool = {"index": 0, "id": "call_1", "type": "function",
                "function": {"name": "inspect_fixture", "arguments": "{}"}}
        return ({"choices": [{"index": 0, "delta": {"tool_calls": [tool]}}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]})
    item = {"type": "function_call", "name": "inspect_fixture", "call_id": "call_1", "id": "fc_1",
            "arguments": "{}", "status": "completed"}
    return ({"type": "response.output_item.added", "output_index": 0, "item": {**item, "status": "in_progress"}},
            {"type": "response.completed", "response": {"status": "completed", "output": [item]}})


class _Wire(httpx.SyncByteStream):
    def __init__(self, frames):
        self.frames = frames
        self.sends = self.closed = self.reads = 0

    def __iter__(self):
        for frame in self.frames:
            self.reads += 1
            yield frame
        yield b"data: [DONE]\n\n"

    def close(self):
        self.closed += 1


def _invoke(monkeypatch, protocol, wire, *, callback=lambda _: None, stop=None):
    def deliver(_transport, _request):
        wire.sends += 1
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=wire)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", deliver)
    settings = _settings(provider="custom", api_type=protocol)
    settings.gateway = Gateway("bearer", (("x-test", "private-header-canary"),))
    return request_llm_plan_with_metadata(
        settings, "check", stream_callback=callback, cancel_event=stop,
        native_messages=[{"role": "user", "content": "check"}],
        native_tools=[{"type": "function", "function": {"name": "inspect_fixture", "parameters": {"type": "object"}}}],
    )


@pytest.mark.parametrize("protocol", ["chat_completions", "responses"])
@pytest.mark.parametrize("prior,code", [("none", "rate_limit_exceeded"), ("text", "rate_limit_exceeded"),
                                         ("text", "context_length_exceeded"), ("tool", "renamed_lane_closed")])
def test_error_label_ends_the_stream_before_a_misleading_success(monkeypatch, protocol, prior, code):
    before, terminal = _tool_frames(protocol) if prior == "tool" else _text_frames(protocol, "partial")
    error = _wire({"code": code, "message": "No lane. stream_options unsupported. safe-key private-header-canary",
                   "request": "private-input"}, "error")
    chunks = [] if prior == "none" else [_wire(before)]
    wire = _Wire([*chunks, error[:4], error[4:], _wire(terminal)])
    with pytest.raises(RuntimeError) as caught:
        _invoke(monkeypatch, protocol, wire)
    detail = planner_provider_error_details(caught.value)
    assert detail["streamStarted"] is (prior != "none")
    assert provider_retry_reason(caught.value) == ("rate_limit" if prior == "none" else "")
    public = upstream_detail(detail)
    assert public["providerCode"] == code
    assert public["providerMessage"].startswith("No lane. stream_options unsupported.")
    for secret in ("safe-key", "private-header-canary", "private-input"):
        assert secret not in str(detail)
    assert (wire.sends, wire.closed, wire.reads) == (1, 1, len(chunks) + 2)


@pytest.mark.parametrize("protocol", ["chat_completions", "responses"])
def test_matching_unlabeled_data_and_generated_text_are_not_protocol_errors(monkeypatch, protocol):
    text = 'event: error\n{"code":"lane","message":"example"}'
    before, terminal = _text_frames(protocol, text)
    received = []
    def frames():
        yield _wire(before)
        assert received == [text]
        yield _wire({"code": "lane", "message": "example"})
        yield _wire(terminal)
    wire = _Wire(frames())
    assert _invoke(monkeypatch, protocol, wire, callback=received.append).text == text
    assert (wire.sends, wire.closed) == (1, 1)


@pytest.mark.parametrize("protocol", ["chat_completions", "responses"])
def test_cancel_before_error_takes_precedence_and_closes_stream(monkeypatch, protocol):
    before, terminal = _text_frames(protocol, "early")
    stop = Event()
    wire = _Wire([_wire(before), _wire({"code": "late", "message": "too late"}, "error"), _wire(terminal)])
    with pytest.raises(RuntimeError, match="cancel"):
        _invoke(monkeypatch, protocol, wire, callback=lambda _: stop.set(), stop=stop)
    assert (wire.sends, wire.closed) == (1, 1)
