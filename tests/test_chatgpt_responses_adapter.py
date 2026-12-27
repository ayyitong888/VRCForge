"""Offline tests for the ChatGPT subscription Responses transport."""

from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from agent_runtime_session_state import AgentRuntimeSessionState
from chatgpt_integration.adapter import (
    CHATGPT_RESPONSES_BASE_URL,
    ChatGPTResponseError,
    ChatGPTResponsesAdapter,
    build_responses_input,
)
from backend.providers.configuration_service import ProviderApiConfig
from provider_runtime_adapters import ProviderRuntimeRequest
from vrchat_blendshape_agent import (
    build_llm_settings,
    default_api_key_env_for_provider,
    extract_llm_token_usage,
    get_provider_defaults,
    normalize_base_url,
    provider_display_name,
    provider_requires_api_key,
    request_llm_plan_with_metadata,
)


class FakeClient:
    def __init__(self, events):
        self.responses = SimpleNamespace(create=lambda **payload: iter(events))
        self.closed = 0

    def close(self):
        self.closed += 1


def make_adapter(events, *, token_calls=None, client_kwargs=None, fast_mode=False):
    client = FakeClient(events)
    seen_kwargs = []

    def factory(**kwargs):
        seen_kwargs.append(kwargs)
        return client

    def token_provider(account_id):
        if token_calls is not None:
            token_calls.append(account_id)
        return "offline-oauth-access-token"

    adapter = ChatGPTResponsesAdapter(
        api_key="selected-account-id",
        base_url=CHATGPT_RESPONSES_BASE_URL,
        access_token_provider=token_provider,
        client_factory=client_kwargs or factory,
        fast_mode=fast_mode,
    )
    return adapter, client, seen_kwargs


def completed(output=None, **response_fields):
    response = {"status": "completed", "output": output or [], **response_fields}
    return {"type": "response.completed", "response": response}


def test_native_preparation_separates_client_setup_before_sdk_call(tmp_path, monkeypatch):
    from provider_request_ledger import ProviderRequestLedger, ledger_scope

    now = [10.0]
    monkeypatch.setattr(time, "perf_counter", lambda: now[0])
    client = FakeClient([completed([{"type": "message", "role": "assistant",
                                    "content": [{"type": "output_text", "text": "ok"}]}])])

    def create(**kwargs):
        now[0] += 0.25
        return client

    adapter, _, _ = make_adapter([], client_kwargs=create)
    events = []
    with ledger_scope(ProviderRequestLedger(tmp_path / "requests.jsonl")):
        adapter.send_native_request(model="account-model", messages=[], tools=[],
                                    stream_activity_callback=events.append)
    start, terminal = [e for e in events if e.get("kind") == "provider_request_metrics"]
    assert start["preRequestMs"]["worker.client"] == 250.0
    assert sum(start["preRequestMs"].values()) == 250.0
    assert "preRequestMs" not in terminal


def test_planner_request_uses_subscription_token_and_siwc_payload():
    token_calls = []
    adapter, client, sdk_kwargs = make_adapter(
        [completed([{
            "type": "function_call",
            "name": "vrcforge_plan_action",
            "arguments": '{"action":"reply","reply":"ready"}',
        }])],
        token_calls=token_calls,
    )

    result = adapter.send_request(ProviderRuntimeRequest(
        model="account-model", prompt="make a plan", instructions="plan only",
    ))

    assert token_calls == ["selected-account-id"]
    assert sdk_kwargs == [{
        "api_key": "offline-oauth-access-token",
        "base_url": CHATGPT_RESPONSES_BASE_URL,
        "max_retries": 0,
    }]
    assert result.text == '{"action": "reply", "reply": "ready"}'
    assert client.closed == 1


def test_planner_oauth_responses_payload_carries_selected_reasoning_effort():
    payloads = []
    client = FakeClient([completed([{
        "type": "function_call", "name": "vrcforge_plan_action",
        "arguments": '{"action":"reply","reply":"ready"}',
    }])])
    client.responses.create = lambda **payload: payloads.append(deepcopy(payload)) or iter([completed([{
        "type": "function_call", "name": "vrcforge_plan_action",
        "arguments": '{"action":"reply","reply":"ready"}',
    }])])
    adapter, _, _ = make_adapter([], client_kwargs=lambda **kwargs: client)

    adapter.send_request(ProviderRuntimeRequest(
        model="gpt-5.6-sol", prompt="plan", instructions="", reasoning_effort="high",
    ))

    assert payloads[0]["reasoning"] == {"effort": "high", "summary": "auto"}
    assert payloads[0]["tools"]


@pytest.mark.parametrize("native", [False, True])
def test_codex_orchestration_effort_is_not_sent_or_silently_downgraded(native):
    token_calls = []
    adapter, client, sdk_kwargs = make_adapter([], token_calls=token_calls)
    with pytest.raises(ValueError, match="direct Responses") as raised:
        if native:
            adapter.send_native_request(model="gpt-6.1-sol", messages=[], tools=[], reasoning_effort="ultra")
        else:
            adapter.send_request(ProviderRuntimeRequest(
                model="gpt-6.1-sol", prompt="plan", instructions="", reasoning_effort="ultra",
            ))
    assert "not changed" in str(raised.value)
    assert token_calls == [] and sdk_kwargs == [] and client.closed == 0


@pytest.mark.parametrize("effort", ["xhigh", "max"])
@pytest.mark.parametrize("fast_mode", [False, True])
def test_native_oauth_responses_payload_keeps_reasoning_and_tools(effort, fast_mode):
    payloads = []
    client = FakeClient([completed([{
        "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}],
    }], output_text="ok")])
    client.responses.create = lambda **payload: payloads.append(deepcopy(payload)) or iter([completed([{
        "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}],
    }], output_text="ok")])
    adapter, _, _ = make_adapter([], client_kwargs=lambda **kwargs: client, fast_mode=fast_mode)
    adapter.send_native_request(
        model="gpt-5.6-sol", messages=[{"role": "user", "content": "hi"}],
        tools=[{"type": "function", "function": {"name": "vrcforge_read", "parameters": {}}}],
        reasoning_effort=effort,
    )
    assert payloads[0]["reasoning"] == {"effort": effort, "summary": "auto"}
    assert payloads[0]["tools"]
    assert payloads[0].get("service_tier") == ("priority" if fast_mode else None)


def test_probe_and_image_content_are_raw_responses_inputs():
    payloads = []
    client = FakeClient([completed(output=[{
        "type": "message", "role": "assistant",
        "content": [{"type": "output_text", "text": "ok"}],
    }], output_text="ok")])
    adapter, _, _ = make_adapter([], client_kwargs=lambda **kwargs: client)
    client.responses.create = lambda **payload: payloads.append(deepcopy(payload)) or iter([
        completed(output=[{
            "type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": "ok"}],
        }], output_text="ok")
    ])
    request = ProviderRuntimeRequest(model="account-model", prompt="inspect", instructions="", mode="probe")

    assert adapter.send_request(request).text == "ok"
    image_content = [
        {"type": "input_text", "text": "inspect"},
        {"type": "input_image", "image_url": "data:image/png;base64,aGVsbG8="},
    ]
    assert adapter.send_content(request, image_content).text == "ok"

    assert payloads[0]["input"] == [{"role": "user", "content": "inspect"}]
    assert payloads[1]["input"] == [{"role": "user", "content": image_content}]
    for payload in payloads:
        assert payload["store"] is False
        assert payload["stream"] is True
        assert payload["include"] == ["reasoning.encrypted_content"]
        assert "tools" not in payload
        assert not {"max_output_tokens", "temperature", "previous_response_id", "prompt_cache_retention"} & set(payload)


def test_structured_probe_is_not_wrapped_in_planner_tool():
    payloads = []
    client = FakeClient([])
    client.responses.create = lambda **payload: payloads.append(payload) or iter([
        completed(output_text='{"healthy":true}')
    ])
    adapter, _, _ = make_adapter([], client_kwargs=lambda **kwargs: client)
    request = ProviderRuntimeRequest(
        model="account-model", prompt="return JSON", instructions="", mode="probe", structured_output=True,
    )

    assert adapter.send_request(request).text == '{"healthy":true}'
    assert payloads[0]["text"] == {"format": {"type": "json_object"}}
    assert "tools" not in payloads[0]


def test_native_replay_preserves_order_namespace_and_cached_usage():
    original_output = [
        {"id": "rs_1", "type": "reasoning", "summary": [], "encrypted_content": "ciphertext"},
        {"id": "msg_1", "type": "message", "role": "assistant", "status": "completed",
         "phase": "commentary", "content": [{"type": "output_text", "text": "Reading."}]},
        {"id": "fc_1", "type": "function_call", "call_id": "call-1", "namespace": "vrcforge",
         "name": "vrcforge_read", "arguments": '{"path":"a.txt"}', "status": "completed"},
    ]
    usage = {
        "input_tokens": 21,
        "output_tokens": 8,
        "total_tokens": 29,
        "input_tokens_details": {"cached_tokens": 13, "text_tokens": 18},
        "output_tokens_details": {"reasoning_tokens": 2},
    }
    adapter, _, _ = make_adapter([completed(original_output, usage=usage)])
    native = adapter.send_native_request(
        model="account-model",
        messages=[{"role": "user", "content": "read this"}],
        tools=[{"type": "function", "function": {"name": "vrcforge_read", "parameters": {}}}],
    )

    assert native.assistant_message["responses_output"] == original_output
    assert native.usage["input_tokens_details"] == usage["input_tokens_details"]
    assert native.usage["output_tokens_details"] == usage["output_tokens_details"]
    assert AgentRuntimeSessionState._validate_native_assistant(native.assistant_message) == native.assistant_message
    trace = extract_llm_token_usage(
        SimpleNamespace(usage=native.usage),
        SimpleNamespace(llm_provider="chatgpt", llm_model="account-model"),
    )
    assert trace["cacheReadTokens"] == 13

    history = [
        {"role": "user", "content": "read this"},
        native.assistant_message,
        {"role": "tool", "tool_call_id": "call-1", "content": "file contents"},
    ]
    replay = build_responses_input(history)
    assert replay[1:4] == original_output
    assert replay[4] == {
        "type": "function_call_output", "call_id": "call-1", "output": "file contents",
    }


def test_chatgpt_native_incomplete_forwards_truncation_through_adapter():
    partial_call = {
        "id": "fc_partial", "type": "function_call", "status": "in_progress",
        "call_id": "call-partial", "namespace": "vrcforge", "name": "vrcforge_read",
        "arguments": '{"path":',
    }
    adapter, client, _ = make_adapter([
        {"type": "response.output_item.added", "output_index": 0, "item": partial_call},
        {"type": "response.incomplete", "response": {
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "output": [partial_call],
            "usage": {},
        }},
    ])
    response = adapter.send_native_request(
        model="account-model", messages=[{"role": "user", "content": "read"}],
        tools=[{"type": "function", "function": {"name": "vrcforge_read", "parameters": {}}}],
    )
    assert response.finish_reason == "length"
    assert response.assistant_message["tool_calls"] == []
    assert response.truncation["discardedToolCalls"][0]["id"] == "call-partial"
    assert client.closed == 1


def test_sdk_output_message_phase_round_trips_without_loss():
    from openai.types.responses import ResponseOutputMessage, ResponseOutputText

    sdk_message = ResponseOutputMessage(
        id="msg_sdk",
        content=[ResponseOutputText(type="output_text", text="done", annotations=[])],
        role="assistant",
        status="completed",
        type="message",
        phase="final_answer",
    )
    expected = sdk_message.model_dump(mode="json", exclude_none=True)
    adapter, _, _ = make_adapter([completed([sdk_message])])
    native = adapter.send_native_request(model="account-model", messages=[], tools=[])

    assert native.assistant_message["responses_output"] == [expected]
    assert native.assistant_message["responses_output"][0]["phase"] == "final_answer"
    assert AgentRuntimeSessionState._validate_native_assistant(native.assistant_message) == native.assistant_message
    assert build_responses_input([native.assistant_message]) == [expected]


@pytest.mark.parametrize("output", [
    [{"type": "message", "role": "user", "content": []}],
    [{"type": "message", "role": "assistant", "content": [{"type": "unknown"}]}],
    [{"type": "function_call", "call_id": "c1", "namespace": "unknown", "name": "f", "arguments": "{}"}],
])
def test_native_response_rejects_invalid_output_and_namespace(output):
    adapter, _, _ = make_adapter([completed(output)])
    with pytest.raises(RuntimeError):
        adapter.send_native_request(
            model="account-model", messages=[],
            tools=[{"type": "function", "function": {"name": "f", "parameters": {}}}],
        )


def test_native_history_rejects_mismatched_calls_and_unknown_namespace():
    base = {
        "role": "assistant", "content": None, "tool_calls": [],
        "responses_output": [{
            "id": "fc_1", "type": "function_call", "call_id": "call-1", "namespace": "vrcforge",
            "name": "f", "arguments": "{}", "status": "completed",
        }],
    }
    with pytest.raises(ValueError, match="do not match"):
        build_responses_input([base])
    unknown = deepcopy(base)
    unknown["responses_output"][0]["namespace"] = "other"
    with pytest.raises(ValueError, match="namespace"):
        build_responses_input([unknown])


@pytest.mark.parametrize("events", [
    [{"type": "response.failed", "response": {"error": {"code": "failed"}}}],
    [{"type": "response.incomplete", "response": {}}],
    [{"type": "error", "error": {"message": "failed"}}],
    [],
    [completed(status="incomplete")],
])
def test_stream_requires_successful_completed_event_and_closes_client(events):
    adapter, client, _ = make_adapter(events)
    failure = pytest.raises(RuntimeError) if events else pytest.raises(ConnectionError, match="before response.completed")
    with failure:
        adapter.send_request(ProviderRuntimeRequest(model="account-model", prompt="hello", instructions="", mode="probe"))
    assert client.closed == 1


def test_native_transport_marks_pre_response_and_partial_stream_state():
    class ConnectFailureClient:
        def __init__(self):
            self.responses = SimpleNamespace(create=self.create)
            self.closed = 0

        def create(self, **payload):
            raise ConnectionError("synthetic native connection failure")

        def close(self):
            self.closed += 1

    client = ConnectFailureClient()
    adapter, _, _ = make_adapter([], client_kwargs=lambda **kwargs: client)
    with pytest.raises(ConnectionError) as caught:
        adapter.send_native_request(model="account-model", messages=[], tools=[])
    assert caught.value.stream_started is False

    class PartialClient(ConnectFailureClient):
        def create(self, **payload):
            def stream():
                yield {"type": "response.output_text.delta", "delta": "partial"}
                raise ConnectionError("synthetic drop after output")
            return stream()

    partial = PartialClient()
    adapter, _, _ = make_adapter([], client_kwargs=lambda **kwargs: partial)
    with pytest.raises(ConnectionError) as caught:
        adapter.send_native_request(model="account-model", messages=[], tools=[])
    assert caught.value.stream_started is True


def test_native_main_request_transmits_image_content_in_same_request():
    captured = {}

    class CapturingClient:
        def __init__(self):
            self.responses = SimpleNamespace(create=self.create)
            self.closed = 0

        def create(self, **payload):
            captured.update(payload)
            return iter([completed([{
                "type": "message", "role": "assistant",
                "content": [{"type": "output_text", "text": "seen"}],
            }])])

        def close(self):
            self.closed += 1

    client = CapturingClient()
    adapter, _, _ = make_adapter([], client_kwargs=lambda **kwargs: client)
    adapter.send_native_request(
        model="account-model",
        messages=[{"role": "user", "content": [
            {"type": "text", "text": "describe this"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        ]}],
        tools=[],
    )
    assert captured["input"][0]["content"] == [
        {"type": "input_text", "text": "describe this"},
        {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
    ]


def test_native_capacity_status_preserves_no_more_retry_signal():
    class CapacityClient:
        def __init__(self):
            self.responses = SimpleNamespace(create=lambda **payload: iter([{
                "type": "response.failed",
                "response": {"headers": {"x-no-more-retry": "true"}, "error": {"code": "capacity"}},
            }]))
            self.closed = 0

        def close(self):
            self.closed += 1

    client = CapacityClient()
    adapter, _, _ = make_adapter([], client_kwargs=lambda **kwargs: client)
    with pytest.raises(RuntimeError) as caught:
        adapter.send_native_request(model="account-model", messages=[], tools=[])
    assert caught.value.stream_started is False
    assert caught.value.no_more_retry is True


@pytest.mark.parametrize("error_code", ["rate_limit_exceeded", "capacity"])
@pytest.mark.parametrize(
    ("event_type", "response_status"),
    [("response.failed", "failed"), ("response.incomplete", "incomplete")],
)
def test_native_stream_failure_preserves_error_code_without_inventing_http_status(
    error_code, event_type, response_status,
):
    class FailedClient:
        def __init__(self):
            self.responses = SimpleNamespace(create=lambda **payload: iter([{
                "type": event_type,
                "response": {
                    "status": response_status,
                    "status_code": 429,
                    "error": {
                        "code": error_code,
                        "message": "capacity is currently unavailable",
                    },
                },
            }]))
            self.closed = 0

        def close(self):
            self.closed += 1

    client = FailedClient()
    adapter, _, _ = make_adapter([], client_kwargs=lambda **kwargs: client)
    with pytest.raises(RuntimeError) as caught:
        adapter.send_native_request(model="account-model", messages=[], tools=[])

    assert caught.value.stream_started is False
    assert caught.value.stream_error_code == error_code
    assert caught.value.stream_error_message == "capacity is currently unavailable"
    assert caught.value.stream_error_status == response_status
    assert caught.value.stream_error_status_code == 429
    # The embedded event status is not the HTTP status of this stream.
    assert not hasattr(caught.value, "status_code")


class _LoopbackResponseHandler(BaseHTTPRequestHandler):
    response_mode = "drop"

    def do_POST(self):  # noqa: N802 - stdlib handler API
        length = int(self.headers.get("content-length", "0"))
        self.rfile.read(length)
        if self.response_mode == "drop":
            self.connection.shutdown(socket.SHUT_RDWR)
            self.connection.close()
            return
        body = json.dumps({
            "error": {
                "message": "loopback rate limit",
                "type": "rate_limit_error",
                "code": "rate_limit_exceeded",
            },
        }).encode("utf-8")
        self.send_response(429)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Retry-After", "1")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        return


def _loopback_openai_factory(mode):
    import httpx
    from openai import OpenAI

    server = ThreadingHTTPServer(("127.0.0.1", 0), _LoopbackResponseHandler)
    server.RequestHandlerClass.response_mode = mode
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    base_url = f"http://127.0.0.1:{server.server_port}/v1"

    def factory(**_kwargs):
        return OpenAI(
            api_key="loopback-test-token",
            base_url=base_url,
            max_retries=0,
            http_client=httpx.Client(timeout=httpx.Timeout(2.0)),
        )

    return server, worker, factory


def test_native_actual_client_loopback_disconnect_is_pre_response_and_bounded():
    server, worker, client_factory = _loopback_openai_factory("drop")
    try:
        adapter = ChatGPTResponsesAdapter(
            api_key="selected-account-id",
            base_url=CHATGPT_RESPONSES_BASE_URL,
            access_token_provider=lambda _account: "offline-oauth-access-token",
            client_factory=client_factory,
        )
        with pytest.raises(Exception) as caught:
            adapter.send_native_request(model="account-model", messages=[], tools=[])
        assert caught.value.stream_started is False
    finally:
        server.shutdown()
        server.server_close()
        worker.join(1)
        assert not worker.is_alive()


def test_native_actual_client_loopback_http_429_keeps_status_code():
    server, worker, client_factory = _loopback_openai_factory("429")
    try:
        adapter = ChatGPTResponsesAdapter(
            api_key="selected-account-id",
            base_url=CHATGPT_RESPONSES_BASE_URL,
            access_token_provider=lambda _account: "offline-oauth-access-token",
            client_factory=client_factory,
        )
        with pytest.raises(Exception) as caught:
            adapter.send_native_request(model="account-model", messages=[], tools=[])
        assert caught.value.status_code == 429
    finally:
        server.shutdown()
        server.server_close()
        worker.join(1)
        assert not worker.is_alive()


def test_cancel_watcher_closes_request_client():
    entered = threading.Event()
    cancel = threading.Event()
    result = []

    class BlockingStream:
        def __iter__(self):
            return self

        def __next__(self):
            entered.set()
            while not client.closed:
                time.sleep(0.005)
            raise OSError("transport closed")

        def close(self):
            return None

    client = FakeClient([])
    client.responses.create = lambda **payload: BlockingStream()
    adapter, _, _ = make_adapter([], client_kwargs=lambda **kwargs: client)

    def run_request():
        try:
            adapter.send_request(ProviderRuntimeRequest(
                model="account-model", prompt="hello", instructions="", mode="probe", cancel_event=cancel,
            ))
        except Exception as exc:
            result.append(exc)

    worker = threading.Thread(target=run_request)
    worker.start()
    assert entered.wait(1)
    cancel.set()
    worker.join(2)
    assert not worker.is_alive()
    assert client.closed >= 1
    assert isinstance(result[0], RuntimeError)
    assert "cancelled" in str(result[0])


def test_chatgpt_registry_uses_account_id_without_api_key_fallback(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-be-used")
    empty = build_llm_settings({"llm": {"provider": "chatgpt"}}, None, None)
    selected = build_llm_settings(
        {"llm": {"provider": "chatgpt", "api_key": "selected-account"}}, None, None,
    )

    assert empty["api_key"] == ""
    assert empty["api_key_env"] == ""
    assert selected["api_key"] == "selected-account"
    assert selected["model"] == ""
    assert get_provider_defaults("chatgpt")["model"] == ""
    assert default_api_key_env_for_provider("chatgpt") == ""
    assert provider_requires_api_key("chatgpt") is True
    assert provider_display_name("chatgpt") == "ChatGPT"
    assert normalize_base_url("https://attacker.invalid/v1", "chatgpt", "") == CHATGPT_RESPONSES_BASE_URL


def test_fixed_url_validation_precedes_token_lookup_and_binding_uses_account_id():
    token_calls = []
    with pytest.raises(ValueError, match="official OpenAI API endpoint"):
        ChatGPTResponsesAdapter(
            api_key="selected-account-id",
            base_url="https://attacker.invalid/v1",
            access_token_provider=lambda account: token_calls.append(account) or "token",
            client_factory=lambda **kwargs: FakeClient([]),
        )
    assert token_calls == []

    first = ProviderApiConfig("chatgpt", "account-one", CHATGPT_RESPONSES_BASE_URL, "model", "responses")
    same = ProviderApiConfig("chatgpt", "account-one", CHATGPT_RESPONSES_BASE_URL, "model", "responses")
    other = ProviderApiConfig("chatgpt", "account-two", CHATGPT_RESPONSES_BASE_URL, "model", "responses")
    assert first.native_binding() == same.native_binding()
    assert first.native_binding() != other.native_binding()


def test_responses_history_cannot_be_sent_through_legacy_chat_route(monkeypatch):
    import vrchat_blendshape_agent

    monkeypatch.setattr(vrchat_blendshape_agent, "normalize_provider_api_type", lambda *args: (
        "chat_completions", "chat_completions",
    ))
    settings = SimpleNamespace(llm_provider="chatgpt", llm_model="account-model", llm_api_type="chat_completions")
    with pytest.raises(ValueError, match="ChatGPT Responses history"):
        request_llm_plan_with_metadata(
            settings,
            "continue",
            native_messages=[{"role": "assistant", "content": None, "responses_output": []}],
            native_tools=[],
        )


@pytest.mark.parametrize("api_type", [None, ""])
@pytest.mark.parametrize("native_field", ["native_messages", "native_tools"])
def test_missing_native_protocol_rejected_before_negotiation(monkeypatch, api_type, native_field):
    import vrchat_blendshape_agent

    def unexpected_negotiation(**kwargs):
        pytest.fail("An unspecified native protocol must not reach provider negotiation")

    monkeypatch.setattr(vrchat_blendshape_agent, "execute_provider_protocol_negotiation", unexpected_negotiation)
    settings = SimpleNamespace(llm_provider="custom", llm_model="fixture-model", llm_api_type=api_type)
    with pytest.raises(ValueError, match="explicit chat_completions"):
        request_llm_plan_with_metadata(settings, "continue", **{native_field: []})


@pytest.mark.parametrize("limit, included", [(None, False), (4096, True)])
def test_native_request_forwards_max_output_tokens(limit, included):
    payloads = []
    client = FakeClient([completed([{
        "type": "message", "role": "assistant", "status": "completed",
        "content": [{"type": "output_text", "text": "done"}],
    }])])
    client.responses.create = lambda **payload: payloads.append(deepcopy(payload)) or iter([completed([{
        "type": "message", "role": "assistant", "status": "completed",
        "content": [{"type": "output_text", "text": "done"}],
    }])])
    adapter, _, _ = make_adapter([], client_kwargs=lambda **_: client)

    adapter.send_native_request(model="account-model", messages=[], tools=[], max_output_tokens=limit)

    assert ("max_output_tokens" in payloads[0]) is included
    if included:
        assert payloads[0]["max_output_tokens"] == limit


def test_native_empty_completion_is_allowed_only_after_hidden_continuation():
    from agent_output_truncation import CONTINUE_MESSAGE

    adapter, _, _ = make_adapter([completed([])])
    history = [
        {"role": "assistant", "content": "partial text"},
        {"role": "user", "content": CONTINUE_MESSAGE, "hidden": True},
    ]
    result = adapter.send_native_request(model="account-model", messages=history, tools=[])
    assert result.finish_reason == "stop"
    assert result.assistant_message == {"role": "assistant", "content": None, "tool_calls": []}

    ordinary, _, _ = make_adapter([completed([])])
    with pytest.raises(ChatGPTResponseError, match="without a message or tool call"):
        ordinary.send_native_request(
            model="account-model", messages=[{"role": "user", "content": CONTINUE_MESSAGE}], tools=[],
        )

def test_chatgpt_client_loads_trust_once_across_proxy_transports(monkeypatch):
    import ssl


    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("NO_PROXY", "localhost")
    for name in ("ALL_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR", "SSLKEYLOGFILE"):
        monkeypatch.delenv(name, raising=False)

    original_load = ssl.SSLContext.load_verify_locations
    loaded_contexts = []

    def record_load(context, *args, **kwargs):
        loaded_contexts.append(context)
        return original_load(context, *args, **kwargs)

    monkeypatch.setattr(ssl.SSLContext, "load_verify_locations", record_load)
    adapter = ChatGPTResponsesAdapter(
        api_key="fixture-account",
        base_url=CHATGPT_RESPONSES_BASE_URL,
        access_token_provider=lambda _account: "fixture-token",
    )
    for _ in range(2):
        with adapter._client()[0]:
            pass

    assert len(loaded_contexts) == 2
    assert loaded_contexts[0] is not loaded_contexts[1]
    assert all(ctx.check_hostname and ctx.verify_mode == ssl.CERT_REQUIRED for ctx in loaded_contexts)


def test_subscription_pool_reuses_only_idle_matching_clients(tmp_path, monkeypatch):
    import openai
    from chatgpt_integration import service

    owner = service.ChatGPTAuthService(tmp_path, http=object())
    monkeypatch.setattr(service, "get_chatgpt_auth_service", lambda: owner)
    token = "first"
    monkeypatch.setattr(owner, "access_token", lambda account: token)
    made = []

    def build(**kwargs):
        client = FakeClient([completed([{"type": "message", "role": "assistant",
                                        "content": [{"type": "output_text", "text": "ok"}]}])])
        client.close = kwargs["http_client"].close
        made.append(kwargs["http_client"])
        return client

    monkeypatch.setattr(openai, "OpenAI", build)

    def send(account="a", cancel=None):
        adapter = ChatGPTResponsesAdapter(api_key=account, base_url=CHATGPT_RESPONSES_BASE_URL)
        adapter.send_native_request(model="offline", messages=[], tools=[], cancel_event=cancel)

    send()
    send()
    assert len(made) == 1 and not made[0].is_closed
    send("b")
    token = "second"
    send("b")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:12345")
    send("b")
    assert len(made) == 4 and all(c.is_closed for c in made[:-1])
    cancel = threading.Event()
    def cancelled(**kwargs):
        cancel.set()
        return iter(())
    owner._idle_response[1].responses.create = cancelled
    with pytest.raises(RuntimeError, match="cancelled"):
        send("b", cancel)
    assert made[-1].is_closed
    send("b")
    owner.close()
    assert len(made) == 5 and made[-1].is_closed
