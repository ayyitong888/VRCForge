"""Exercise the real worker and protocol paths with isolated SDK responses."""
import json
import time
from contextlib import nullcontext
from dataclasses import replace
from threading import Event
from types import SimpleNamespace as NS

import httpx
import pytest

from backend.compaction.summary import RuntimePlannerCompactor
from backend.diagnostics.request_details import bind_visible_timeline, chat_scope
from backend.providers.configuration_service import ProviderApiConfig
from backend.providers.turn_model import PreparedModel, ProviderWorkers, RuntimePlannerProviderCancelledError
from backend.sessions.usage import UsageHistory
from chatgpt_integration.adapter import CHATGPT_RESPONSES_BASE_URL, ChatGPTResponsesAdapter
from provider_request_ledger import ProviderRequestLedger
from provider_runtime_adapters import ProviderRuntimeRequest
from provider_test_integration_service import ProviderProbeSdkPorts, ProviderTextProbeRunner
from tests.test_native_responses_protocol import CALL, MESSAGE, TOOLS
from tests.test_provider_test_integration_service import _probe_policy
import vrchat_blendshape_agent as sdk


@pytest.fixture
def run(tmp_path, monkeypatch):
    state = NS(ledger=ProviderRequestLedger(tmp_path / "provider-requests.jsonl"),
               metrics=[], visible=[], receipts=[], stop=Event(), calls=[])
    state.daily = UsageHistory(lambda: tmp_path / "runtime-runs.jsonl")
    signals = NS(cancelled=state.stop.is_set, steer_pending=lambda: False)
    context = dict(sessionId="session", turnId="turn", clientTurnId="client")
    scope = NS(context=context, signals=signals, next_index=lambda: len(state.receipts) + 1)
    workers = ProviderWorkers(ProviderTextProbeRunner(NS(settings_factory=sdk.Settings)), NS())
    state.config = ProviderApiConfig("deepseek", "fixture", "https://offline.invalid",
                                    "fixture-model", api_type="chat_completions")
    state.model = PreparedModel(NS(current_config=lambda: state.config), workers, scope, state.ledger,
                                NS(publish=state.visible.append, delta=state.visible.append), state.metrics.append)

    def create(**kwargs):
        state.calls.append(kwargs)
        return state.respond()

    client = NS(chat=NS(completions=NS(create=create)), responses=NS(create=create), close=lambda: None)
    monkeypatch.setattr(sdk, "openai_client", lambda *args, **kwargs: client)
    monkeypatch.setattr(ChatGPTResponsesAdapter, "_client", lambda _self: (client, None))

    def request(*, compact=True, chat=False):
        with chat_scope({"chatId": "chat"}) if chat else nullcontext():
            if chat:
                bind_visible_timeline(lambda kind, **data: state.visible.append(data))
            return state.model.plan("private-prompt", _purpose="summary" if compact else "planner",
                                    _deadline=time.monotonic() + 10 if compact else None,
                                    _usage_callback=state.receipts.append if compact else None)

    state.request = request
    yield state
    assert workers.shutdown()["ok"]
    assert not (tmp_path / "native-history").exists()
    assert "private-" not in json.dumps([state.metrics, state.visible, state.ledger.read_rows()])


def chat_chunks():
    yield {"id": "response", "choices": [{"delta": {"reasoning_content": "private-reasoning",
                                                     "content": "private-summary"}, "finish_reason": "stop"}]}
    yield {"id": "response", "choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 4,
            "total_tokens": 24, "prompt_cache_hit_tokens": 0, "completion_tokens_details": {"reasoning_tokens": 2}}}


@pytest.mark.parametrize("compact,chat", [(True, True), (True, False), (False, False)])
def test_physical_usage_is_independent_of_private_chat_details(run, compact, chat):
    run.respond = chat_chunks
    assert run.request(compact=compact, chat=chat).text == "private-summary"
    row, = run.ledger.read_rows()
    assert row["runtimePhase"] == ("compaction" if compact else "planner")
    assert row["status"] == "completed" and row["tokenUsage"]["reasoningTokens"] == 2
    assert row["tokenUsage"]["cacheReadTokens"] == 0 and row["providerRequestId"] == "response"
    start, terminal = [r["metrics"] for r in run.metrics]
    assert start["localDispatchId"] == row["localDispatchId"] == terminal["localDispatchId"]
    assert start["preRequestMs"]["worker.setup"] >= 0 and terminal["latencyMs"] >= 0
    bucket, = run.daily.snapshot()["buckets"]
    assert (bucket["requests"], bucket["inputTokens"], bucket["outputTokens"]) == (1, 20, 4)


def test_stream_retry_has_a_new_physical_identity_and_no_invented_usage(run):
    def respond():
        if len(run.calls) == 1:
            error = RuntimeError("unsupported stream_options private-error")
            error.status_code = 400
            raise error
        return iter([next(chat_chunks())])

    run.respond = respond
    run.request()
    first, second = run.ledger.read_rows()
    assert first["status"] == "failed" and first["statusCode"] == 400
    assert second["status"] == "completed"
    assert first["localDispatchId"] != second["localDispatchId"]
    assert second["retryOfLocalDispatchId"] == first["localDispatchId"]
    assert all(not r["usagePresent"] and r["tokenUsage"]["outputTokens"] is None for r in (first, second))
    bucket, = run.daily.snapshot()["buckets"]
    assert bucket["requests"] == 2 and "outputTokens" in bucket["missing"]


@pytest.mark.parametrize("cancelled", [False, True])
def test_interrupted_stream_keeps_only_received_usage_and_terminal_cause(run, cancelled):
    def respond():
        yield {"id": "response", "choices": [], "usage": {"prompt_tokens": 17}}
        if cancelled:
            run.stop.set()
            yield next(chat_chunks())
        raise ConnectionResetError("private-error")

    run.respond = respond
    with pytest.raises(RuntimePlannerProviderCancelledError if cancelled else RuntimeError):
        run.request()
    row, = run.ledger.read_rows()
    assert row["status"] == ("cancelled" if cancelled else "failed")
    if not cancelled:
        assert row["failureClass"] == "ConnectionResetError"
    assert row["tokenUsage"]["inputTokens"] == 17 and row["tokenUsage"]["outputTokens"] is None
    assert len(run.calls) == 1


@pytest.mark.parametrize("reason", ["error", "aborted", "insufficient_system_resource"])
def test_chat_interruption_with_usage_in_the_same_frame(run, reason):
    run.respond = lambda: iter([{"id": "partial", "choices": [{
        "delta": {"content": "private-partial"}, "finish_reason": reason}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 3}}])
    with pytest.raises(RuntimeError):
        run.request()
    row, = run.ledger.read_rows()
    assert row["status"] == "failed" and row["providerRequestId"] == "partial"
    assert row["tokenUsage"]["inputTokens"] == 11 and row["tokenUsage"]["outputTokens"] == 3


def test_interrupted_messages_stream_retains_latest_cumulative_usage(run, monkeypatch):
    run.config = replace(run.config, provider="anthropic", api_type="messages")

    def messages():
        yield NS(type="message_start", message=NS(id="msg", usage={"input_tokens": 8, "output_tokens": 1}))
        yield NS(type="message_delta", usage={"output_tokens": 4})
        yield NS(type="message_delta", usage={"output_tokens": 7})
        raise ConnectionResetError("private-interruption")

    client = NS(close=lambda: None, messages=NS(stream=lambda **kwargs: nullcontext(messages())))
    monkeypatch.setattr("anthropic.Anthropic", lambda **kwargs: client)
    with pytest.raises(RuntimeError):
        run.request()
    row, = run.ledger.read_rows()
    assert row["status"] == "failed" and row["providerRequestId"] == "msg"
    assert (row["tokenUsage"]["inputTokens"], row["tokenUsage"]["outputTokens"]) == (8, 7)


def test_approval_review_is_independent_of_chat_and_connectivity_probe(run):
    response = NS(id="review", usage={"prompt_tokens": 9, "completion_tokens": 2},
                  choices=[NS(message=NS(content="private-decision"))])
    client = NS(close=lambda: None, chat=NS(completions=NS(create=lambda **kwargs: response)))
    ports = ProviderProbeSdkPorts(responses_adapter=None, google_client=None, google_types=None,
                                  anthropic_client=None, openai_client=lambda *args, **kwargs: client)
    probe = ProviderTextProbeRunner(_probe_policy({}), ports)
    workers = ProviderWorkers(probe, NS(), review_config=lambda config: replace(config, model="review-model"))
    model = replace(run.model, workers=workers)
    with chat_scope({"chatId": "chat"}):
        assert model.review("private-evidence").text == "private-decision"
    assert probe.probe(run.config, "private-probe", connectivity_test=True) == "private-decision"
    row, = run.ledger.read_rows()
    assert (row["runtimePhase"], row["model"], row["tokenUsage"]["outputTokens"]) == ("approval_review", "review-model", 2)
    assert "requestOrdinal" not in row and "retryOfLocalDispatchId" not in row
    assert workers.shutdown()["ok"]


@pytest.mark.parametrize("protocol", ["chat_completions", "responses", "messages"])
def test_approval_sdk_retry_counts_real_sends_without_recording_the_error_body(run, monkeypatch, protocol):
    sends = []

    def handle_request(_transport, request):
        sends.append(request.url.path)
        if len(sends) == 1:
            return httpx.Response(503, headers={"retry-after-ms": "1"},
                                  json={"error": {"type": "server_error", "message": "private-upstream-error"}})
        message = {"role": "assistant", "content": "ok"}
        usage = {"input_tokens": 17, "output_tokens": 5, "total_tokens": 22}
        if protocol == "chat_completions":
            return httpx.Response(200, json={"id": "chatcmpl", "choices": [{"index": 0, "message": message,
                "finish_reason": "stop"}], "usage": {"prompt_tokens": 17, "completion_tokens": 5, "total_tokens": 22}})
        if protocol == "messages":
            return httpx.Response(200, json={"id": "msg", "type": "message", "role": "assistant",
                "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn", "usage": usage})
        return httpx.Response(200, json={"id": "resp", "status": "completed", "usage": usage,
            "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}]})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle_request)
    run.config = replace(run.config, provider="custom", api_type=protocol)
    policy = replace(_probe_policy({}), settings_factory=sdk.Settings, runtime_request_factory=ProviderRuntimeRequest,
                     build_openai_compatible_request_payload=sdk.build_openai_compatible_request_payload,
                     build_anthropic_request_payload=sdk.build_anthropic_request_payload)
    workers = ProviderWorkers(ProviderTextProbeRunner(policy), NS())
    try:
        assert replace(run.model, workers=workers).review("private-evidence").text == "ok"
    finally:
        assert workers.shutdown()["ok"]
    assert len(sends) == 2
    first, retry = run.ledger.read_rows()
    assert first["status"] == "failed" and first["statusCode"] == 503 and not first["usagePresent"]
    assert retry["status"] == "completed" and retry["retryOfLocalDispatchId"] == first["localDispatchId"]
    assert retry["localDispatchId"] != first["localDispatchId"]
    bucket, = run.daily.snapshot()["buckets"]
    assert (bucket["requests"], bucket["outputTokens"]) == (2, 5)


@pytest.mark.parametrize("route", ["responses", "custom", "gemini", "vertexai"])
@pytest.mark.parametrize("retry", [True, False])
def test_native_sdk_attempts_match_wire_and_daily_usage(run, monkeypatch, route, retry):
    sends = []

    def handle_request(_transport, request):
        sends.append(request.url.path)
        if retry and len(sends) == 1:
            return httpx.Response(503, headers={"retry-after-ms": "1"},
                                  json={"error": {"code": 503, "status": "UNAVAILABLE", "message": "private-error"}})
        if route == "responses":
            event = {"type": "response.completed", "response": {
                "id": "resp", "status": "completed", "output": [CALL, MESSAGE],
                "usage": {"input_tokens": 17, "output_tokens": 5, "total_tokens": 22}}}
        else:
            event = {"candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]}, "finishReason": "STOP"}],
                     "usageMetadata": {"promptTokenCount": 17, "candidatesTokenCount": 5, "totalTokenCount": 22}}
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=f"data: {json.dumps(event)}\n\n")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle_request)
    if route == "responses":
        run.config = replace(run.config, provider="custom", api_type="responses")
        if retry:
            monkeypatch.setattr(run.model.workers.probe._policy, "settings_factory",
                                lambda **kw: sdk.Settings(**kw, llm_sdk_max_retries=1))
    else:
        from google import genai
        from google.auth.credentials import AnonymousCredentials
        factory = genai.Client

        def client(**kwargs):
            if route == "vertexai":
                kwargs["credentials"] = AnonymousCredentials()
                kwargs["credentials"].token = "fixture"
            if retry:
                options = kwargs.setdefault("http_options", genai.types.HttpOptions())
                options.retry_options = genai.types.HttpRetryOptions(attempts=2, max_delay=0.001)
            return factory(**kwargs)

        monkeypatch.setattr(genai, "Client", client)
        monkeypatch.setattr("backend.providers.vertex_account._read", lambda: None)
        run.config = replace(run.config, provider=route, model="gemini-test", api_type="generate_content",
                             base_url="test-project/global" if route == "vertexai" else "https://offline.invalid/v1")

    run.model.plan("private-prompt", native_request={"messages": [{"role": "user", "content": "check"}], "tools": TOOLS})
    rows = run.ledger.read_rows()
    bucket, = run.daily.snapshot()["buckets"]
    assert len(sends) == (2 if retry else 1)
    assert len(rows) == bucket["requests"] == len(sends)
    assert rows[-1]["status"] == "completed" and bucket["outputTokens"] == 5
    if retry:
        first, last = rows
        assert first["status"] == "failed" and first["statusCode"] == 503 and not first["usagePresent"]
        assert first["localDispatchId"] != last["localDispatchId"]
        assert last["retryOfLocalDispatchId"] == first["localDispatchId"]
    if route == "responses":
        assert rows[-1]["toolCalls"] == [{"id": "call_1", "name": "read_file"}]
        assert rows[-1]["output"] == {"functionCallCount": 1, "messageCount": 1}
        assert all(row["payloadMetrics"]["inputCount"] == 2 for row in rows)


def test_subscription_compaction_is_counted_once_even_with_phase_callback(run):
    run.config = ProviderApiConfig("chatgpt", "fixture", CHATGPT_RESPONSES_BASE_URL,
                                   "fixture-model", api_type="responses")
    run.respond = lambda: iter([{"type": "response.completed", "response": {
        "id": "resp", "status": "completed", "output": [{"type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": "private-answer"}]}],
        "usage": {"input_tokens": 42, "output_tokens": 6, "total_tokens": 48}}}])
    run.request(chat=True)
    row, = run.ledger.read_rows()
    assert row["runtimePhase"] == "compaction" and row["tokenUsage"]["outputTokens"] == 6
    assert len(run.calls) == len(run.receipts) == 1 and len(run.metrics) == 2
    bucket, = run.daily.snapshot()["buckets"]
    assert (bucket["requests"], bucket["totalTokens"]) == (1, 48)


def test_compaction_retries_link_across_workers_but_never_across_pages(run):
    def respond():
        if len(run.calls) == 2:
            error = RuntimeError("HTTP 503 temporary private-error")
            error.status_code = 503
            raise error
        return chat_chunks()

    run.respond = respond
    compactor = RuntimePlannerCompactor()
    result = compactor.compact(({"role": "user", "text": "字" * 3000},), {
        "targetTokens": 2000, "realContextLimit": 6000,
        "_recordUsage": lambda _prompt, usage: run.receipts.append(usage)},
        config=run.config, model=run.model, deadline=compactor.deadline(), capture_project_memory=False,
        project_root="", pending_writes=[], recovery_warning="", live_handles=[], goal_bindings=[], goal_acceptances=[])
    assert len(run.calls) == result["providerAttempts"] == 3
    page_one, failure, retry = run.ledger.read_rows()
    assert "retryOfLocalDispatchId" not in page_one and "retryOfLocalDispatchId" not in failure
    assert failure["statusCode"] == 503 and retry["retryOfLocalDispatchId"] == failure["localDispatchId"]
    bucket, = run.daily.snapshot()["buckets"]
    assert (bucket["requests"], bucket["outputTokens"]) == (3, 8)
