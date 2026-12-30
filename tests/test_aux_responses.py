"""Offline Responses receipts for summaries and candidate extraction."""

from types import SimpleNamespace

import pytest

from chatgpt_integration.adapter import CHATGPT_RESPONSES_BASE_URL, ChatGPTResponsesAdapter
from provider_runtime_adapters import OpenAIResponsesAdapter, ProviderRuntimeRequest


CALL = {"type": "function_call", "name": "vrcforge_plan_action", "arguments": '{"action":"enter_execution"}'}
PARTIAL = "A 已完成，B 和"


def receipt(text, *, truncated=False):
    response = {
        "status": "completed", "model": "reported",
        "output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}],
        "usage": {"input_tokens": 30, "output_tokens": 5, "input_tokens_details": {"cached_tokens": 12}},
    }
    if truncated:
        response.update(status="incomplete", incomplete_details={"reason": "max_output_tokens"})
    return response


def send(route, mode, response, *events):
    payloads, deltas = [], []

    def create(**payload):
        payloads.append(payload)
        if not payload.get("stream"):
            return response
        if response is None:
            return iter(events)
        terminal = {"type": "response." + response["status"], "response": response}
        return iter([*events, terminal])

    client = SimpleNamespace(responses=SimpleNamespace(create=create))
    if route == "chatgpt":
        adapter = ChatGPTResponsesAdapter(
            api_key="fixture-account", base_url=CHATGPT_RESPONSES_BASE_URL,
            access_token_provider={"fixture-account": "offline-token"}.__getitem__,
            client_factory=lambda **kwargs: client,
        )
    else:
        adapter = OpenAIResponsesAdapter(
            api_key="fixture-key", base_url="https://provider.invalid", client_factory=lambda **kwargs: client,
        )
    result = adapter.send_request(ProviderRuntimeRequest(
        model="fixture", prompt="same prompt", instructions="Return JSON when requested.",
        mode=mode, max_output_tokens=512, stream_callback=deltas.append if route != "blocking" else None,
    ))
    payload, = payloads
    return result, payload, deltas


@pytest.mark.parametrize("route", ["chatgpt", "stream", "blocking"])
@pytest.mark.parametrize(("mode", "text"), [
    ("summary", "A 已完成，B 和 C 待做。"),
    ("summary", '{"summary":"已完成","nextAction":"复验"}'),
    ("memory", '{"candidates":[]}'),
])
def test_auxiliary_output_is_tool_free_and_keeps_its_format(route, mode, text):
    result, payload, _ = send(route, mode, receipt(text))
    assert "tools" not in payload and "tool_choice" not in payload
    if route == "chatgpt":
        assert "max_output_tokens" not in payload
    else:
        assert payload["max_output_tokens"] == 512
    assert payload.get("text") == ({"format": {"type": "json_object"}} if mode == "memory" else None)
    assert (result.text, result.finish_reason, result.model) == (text, "stop", "reported")
    assert result.usage["input_tokens_details"]["cached_tokens"] == 12


@pytest.mark.parametrize("route", ["chatgpt", "stream", "blocking"])
@pytest.mark.parametrize("mode", ["summary", "memory"])
def test_auxiliary_tool_mixed_with_text_is_rejected_with_usage(route, mode):
    response = receipt('{"candidates":[]}')
    response["output"].append(CALL)
    with pytest.raises(RuntimeError, match="unexpected tool") as error:
        send(route, mode, response)
    assert error.value.usage["output_tokens"] == 5


@pytest.mark.parametrize("route", ["chatgpt", "stream"])
def test_tool_activity_cannot_disappear_behind_a_text_terminal(route):
    with pytest.raises(RuntimeError, match="unexpected tool") as error:
        send(route, "summary", receipt("ok"), {"type": "response.output_item.added", "item": CALL, "output_index": 0})
    assert error.value.usage["output_tokens"] == 5


@pytest.mark.parametrize("route", ["chatgpt", "stream"])
@pytest.mark.parametrize("truncated", [True, False])
def test_sparse_terminal_keeps_delta_and_protocol_outcome(route, truncated):
    response = receipt("", truncated=truncated)
    response["output"] = []
    result, _, deltas = send(route, "summary", response, {"type": "response.output_text.delta", "delta": PARTIAL})
    assert deltas == [PARTIAL]
    assert result.text == PARTIAL
    assert result.finish_reason == ("length" if truncated else "stop")


@pytest.mark.parametrize("route", ["chatgpt", "stream"])
def test_no_terminal_does_not_complete_partial_text(route):
    with pytest.raises(ConnectionError, match="before response.completed") as error:
        send(route, "summary", None, {"type": "response.output_text.delta", "delta": PARTIAL})
    assert error.value.stream_started


def test_nonstream_text_without_status_has_no_finish_reason():
    response = receipt(PARTIAL)
    del response["status"]
    result = OpenAIResponsesAdapter(api_key="fixture", base_url="https://provider.invalid").parse_response(
        response, planner_mode=False,
    )
    assert result.finish_reason == ""
