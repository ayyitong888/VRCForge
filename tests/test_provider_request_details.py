"""Exercise transport through the planning worker using offline, synthetic provider events."""
import json
from types import SimpleNamespace as NS

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from agent_native_history_store import NativeHistoryStore, project_native_binding
from backend.application.chats import read_request_details
from backend.diagnostics.request_details import chat_scope, bind_visible_timeline
from backend.host import composition as host
from backend.providers.configuration_service import ProviderApiConfig
from backend.providers.turn_model import ProviderWorkers, RuntimePlannerProviderCancelledError
from backend.sessions import handoff
from backend.sessions.request_details import request_details
from backend.transport.http.diagnostics import RequestDetailsQuery
from provider_request_ledger import ProviderRequestLedger
from provider_runtime_adapters import DeepSeekResponsesAdapter
from tests.test_native_responses_protocol import CALL, MESSAGE, TOOLS, FakeClient


def dispatch(tmp_path, monkeypatch, events, *, protocol="responses", provider="deepseek", index=1, cancelled=lambda: False, visible=None):
    workers = ProviderWorkers(host.PROVIDER_TEXT_PROBE, host.PROVIDER_MODEL_CATALOG)
    ledger = ProviderRequestLedger(tmp_path / "provider-requests.jsonl")
    base = "project=demo;location=global" if provider == "vertexai" else "https://offline.invalid"
    config = ProviderApiConfig(provider, "fixture", base, "deepseek-v4-pro", api_type=protocol)
    monkeypatch.setattr(DeepSeekResponsesAdapter, "_client", lambda *args, **kwargs: FakeClient(events))
    client = NS(chat=NS(completions=NS(create=lambda **kwargs: iter(events))), close=lambda: None)
    monkeypatch.setattr("vrchat_blendshape_agent.openai_client", lambda *args, **kwargs: client)
    emitted = []
    with chat_scope({"chatId": "chat"}):
        if visible is not None:
            bind_visible_timeline(lambda kind, **data: visible.append((kind, data)))
            emitted = visible
        result = workers.request(
            "fixture", config=config, context={"sessionId": "session", "turnId": "turn", "clientTurnId": "client"},
            request_index=index, signals=NS(cancelled=cancelled, steer_pending=lambda: False),
            request_ledger=ledger, events=NS(publish=emitted.append, delta=emitted.append),
            append_metrics=emitted.append, native_request={"messages": [{"role": "user", "content": "fixture"}],
                "tools": TOOLS, "_requestMetadata": {"toolMetadata": {"read_file": {"permission": "read"}}}},
        )
    assert "private-fixture" not in json.dumps(emitted) + ledger.path.read_text(encoding="utf-8")
    return result


def events_for(item, *, terminal_item=None, response_id="actual", incomplete=False):
    output = [item if terminal_item is None else terminal_item, CALL, MESSAGE]
    response = {"id": response_id, "status": "incomplete" if incomplete else "completed", "output": output}
    if incomplete:
        response["incomplete_details"] = {"reason": "max_output_tokens"}
    return [{"type": "response.output_item.done", "output_index": 0, "item": item},
            {"type": "response." + response["status"], "response": response}]


def records(tmp_path, dispatch_id="", chat="chat", project=""):
    return request_details(tmp_path / "native-history", "session", project, chat, "client", dispatch_id)


def test_repeated_requests_saved_once_per_dispatch_and_restricted_to_current_chat(tmp_path, monkeypatch):
    text = "private-fixture"
    item = {"type": "reasoning", "id": "r", "content": [{"type": "reasoning_text", "text": text}],
            "summary": [], "encrypted_content": "opaque-fixture"}
    meta = {"item_id": "r", "output_index": 0, "content_index": 0}
    fragments = [{"type": "response.reasoning_text.delta", "delta": chunk, **meta}
                 for chunk in ("private-", "fixture")]
    fragments.append({"type": "response.reasoning_text.done", "text": text, **meta})
    for index in (1, 2):
        final = item if index == 1 else {**item, "content": []}
        receipt = dispatch(tmp_path, monkeypatch, fragments + events_for(item, terminal_item=final,
                           response_id=f"actual-{index}"), index=index)
        assert receipt.assistant_message["responses_output"][0] == final
    # Compact the session and reopen the store. Approval snapshots must not inherit the diagnostic record.
    store = NativeHistoryStore(tmp_path / "native-history")
    compacted = {"binding": project_native_binding(""), "messages": [{"role": "user", "content": "summary"}],
                 "compactionEpoch": 1}
    store.save("session", compacted, {})
    approval = store.save_approval("approval", "session", compacted, {})
    assert "private-fixture" not in json.dumps(store.load_approval(approval))
    rows = records(tmp_path)
    assert len(rows) == 2 and all("items" not in row for row in rows)
    ledger = [json.loads(line) for line in (tmp_path / "provider-requests.jsonl").read_text().splitlines()]
    assert len(ledger) == 4
    for index, row in enumerate(rows):
        start, end = ledger[2*index:2*index+2]
        key = row["localDispatchId"]
        assert key == start["localDispatchId"] == end["localDispatchId"]
        assert row["providerRequestId"] == end["requestId"] == f"actual-{index+1}"
        assert row["tools"][0]["id"] == CALL["call_id"]
        assert row["tools"][0]["permission"] == "read"
        assert row["reasoningAvailability"] == "raw" and row["opaque"]
        assert records(tmp_path, key)[0]["items"] == [{"kind": "text", "text": text}]
    assert "opaque-fixture" not in json.dumps(records(tmp_path, key))
    assert not records(tmp_path, key, chat="other") and not records(tmp_path, key, project="other")
    query = RequestDetailsQuery(chatId="chat", sessionId="session", projectPath="", clientTurnId="client")
    settings = NS(developer_options_enabled_for_diagnostics=lambda: False)
    service = NS(settings=settings, runtime_run_path=lambda: tmp_path / "runtime-runs.jsonl", archive=host.DIAGNOSTICS.archive)
    with pytest.raises(HTTPException) as denied:
        read_request_details(query, service)
    assert denied.value.status_code == 403
    settings.developer_options_enabled_for_diagnostics = lambda: True
    monkeypatch.setattr(handoff, "_load_packed_handoff_chat", lambda *args: {"sessionId": "session", "handoffScope": ""})
    assert read_request_details(query, service)["requests"] == rows
    query.export = True
    with pytest.raises(HTTPException):
        read_request_details(query, service)
    query.localDispatchId = key
    exported = read_request_details(query, service)["requests"]
    assert len(exported) == 1 and "private-fixture" in json.dumps(exported)
    monkeypatch.setattr(handoff, "_load_packed_handoff_chat", lambda *args: None)
    with pytest.raises(HTTPException):
        read_request_details(query, service)
    NativeHistoryStore(tmp_path / "native-history").delete("session")
    assert not records(tmp_path)


@pytest.mark.parametrize("item, expected", [
    ({"encrypted_content": "opaque-fixture"}, "opaque"),
    ({"content": [], "summary": [{"type": "summary_text", "text": "private-fixture"}]}, "summary"),
    ({"content": []}, "none"),
])
def test_only_returned_parts_are_available(tmp_path, monkeypatch, item, expected):
    dispatch(tmp_path, monkeypatch, events_for({"type": "reasoning", "id": "r", **item}))
    row, = records(tmp_path)
    assert row["output"]["kind"] == "text_and_tool_calls"
    assert row["reasoningAvailability"] == expected
    body = records(tmp_path, row["localDispatchId"])[0]["items"]
    assert bool(body) == (expected == "summary")


def test_chat_stream_has_separate_private_copy_and_unchanged_continuation(tmp_path, monkeypatch):
    events = [{"id": "chat-request", "choices": [{"delta": {"reasoning_content": value}}]}
              for value in ("private-", "fixture Bearer abcdefghijklmnopqrstuvwxyz")]
    events.append({"id": "chat-request", "choices": [{"delta": {"content": "done"}, "finish_reason": "stop"}]})
    result = dispatch(tmp_path, monkeypatch, events, protocol="chat_completions")
    assert result.assistant_message["reasoning_content"].endswith("xyz")
    row, = records(tmp_path)
    assert row["protocol"] == "chat_completions" and row["providerRequestId"] == "chat-request"
    from vrchat_blendshape_agent import build_openai_compatible_request_payload
    settings = host.PROVIDER_TEXT_PROBE.probe_settings(ProviderApiConfig(
        "deepseek", "fixture", "https://offline.invalid", "deepseek-v4-pro", api_type="chat_completions"))
    for tools in ([], TOOLS):
        history = [result.assistant_message]
        serialized = build_openai_compatible_request_payload(settings, "fixture", native_messages=history, native_tools=tools)
        assert ("reasoning_content" in serialized["messages"][0]) == bool(tools)
        assert "localDispatchId" not in json.dumps(serialized)
    assert result.assistant_message["reasoning_content"].endswith("xyz")
    body = records(tmp_path, row["localDispatchId"])[0]["items"]
    assert len(body) == 1 and body[0]["text"].startswith("private-fixture") and "xyz" not in body[0]["text"]


def test_truncated_delta_survives_without_becoming_continuation(tmp_path, monkeypatch):
    item = {"id": "r", "type": "reasoning", "content": []}
    partial = {"type": "response.reasoning_text.delta", "output_index": 0, "delta": "private-fixture"}
    result = dispatch(tmp_path, monkeypatch, [partial, *events_for(item, incomplete=True)])
    assert "private-fixture" not in json.dumps(result.assistant_message)
    row, = records(tmp_path)
    assert row["status"] == "truncated"
    assert records(tmp_path, row["localDispatchId"])[0]["items"][0]["text"] == "private-fixture"


def test_stop_persists_only_received_partial_text(tmp_path, monkeypatch):
    from threading import Event
    stop = Event()

    def events():
        yield {"type": "response.reasoning_text.delta", "output_index": 0, "delta": "private-fixture"}
        stop.set()
        yield {"type": "response.reasoning_text.delta", "output_index": 0, "delta": "late"}

    with pytest.raises(RuntimePlannerProviderCancelledError):
        visible = []
        dispatch(tmp_path, monkeypatch, events(), cancelled=stop.is_set, visible=visible)
    row_event, = [r[1] for r in visible if isinstance(r, tuple)]
    assert row_event["status"] == "cancelled"
    assert row_event["call_trace"]["summary"] == "private-fixture"
    row, = records(tmp_path)
    assert row["status"] == "cancelled"
    assert records(tmp_path, row["localDispatchId"])[0]["items"] == [{"kind": "text", "text": "private-fixture"}]


def test_refusal_and_unknown_protocol_fields_are_not_reasoning(tmp_path, monkeypatch):
    events = [{"type": "response.refusal.done", "refusal": "private-fixture"},
              {"type": "response.completed", "response": {"id": "denied", "status": "completed",
               "output": [{**MESSAGE, "content": [{"type": "refusal", "refusal": "private-fixture"}]}]}}]
    result = dispatch(tmp_path, monkeypatch, events)
    assert result.assistant_message["content"] == "private-fixture"
    row, = records(tmp_path)
    assert row["status"] == "refused" and row["output"]["kind"] == "refusal"
    assert records(tmp_path, row["localDispatchId"])[0]["items"] == []


def test_authenticated_read_is_developer_only_and_not_cached(tmp_path, monkeypatch):
    dispatch(tmp_path, monkeypatch, events_for({"id": "r", "type": "reasoning",
             "content": [{"type": "reasoning_text", "text": "private-fixture"}]}))
    row, = records(tmp_path)
    monkeypatch.setattr(host.APP_AUTH, "required", True)
    monkeypatch.setattr(host.APP_AUTH, "session_token", "fixture-session")
    monkeypatch.setattr(host.DIAGNOSTICS, "runtime_run_path", lambda: tmp_path / "runtime-runs.jsonl")
    monkeypatch.setattr(handoff, "_load_packed_handoff_chat", lambda *args: {"sessionId": "session", "handoffScope": ""})
    monkeypatch.setattr(host.DIAGNOSTICS.settings, "advanced_state", lambda: {"developerOptionsEnabled": False})
    path = "/api/app/diagnostics/requests"
    query = {"chatId": "chat", "sessionId": "session", "projectPath": "", "clientTurnId": "client"}
    with TestClient(host.app, client=("127.0.0.1", 40000)) as client:
        assert client.post(path, json=query).status_code == 401
        client.headers["Authorization"] = "Bearer fixture-session"
        assert client.post(path, json=query).status_code == 403
        monkeypatch.setattr(host.DIAGNOSTICS.settings, "advanced_state", lambda: {"developerOptionsEnabled": True})
        assert "private-fixture" not in client.post(path, json=query).text
        query["localDispatchId"] = row["localDispatchId"]
        response = client.post(path, json=query)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert "private-fixture" in response.text
        assert client.post(path, json={**query, "sessionId": "other"}).status_code == 404
        assert client.post(path, json={**query, "clientTurnId": "other"}).status_code == 404

@pytest.mark.parametrize("reasoning, expected", [({"reasoning_tokens": 0}, 0),
                                                 ({"output_tokens_details": {"reasoning_tokens": 3}}, 3)])
def test_tool_output_is_independent_of_reasoning_and_preserves_metrics(tmp_path, monkeypatch, reasoning, expected):
    dispatch(tmp_path, monkeypatch, [{"type": "response.completed", "response": {
        "id": "actual", "status": "completed", "output": [CALL], "service_tier": "default",
        "usage": {"input_tokens": 42, "output_tokens": 6, "total_tokens": 48,
                  "input_tokens_details": {"cached_tokens": 0}, **reasoning},
    }}])
    row, = records(tmp_path)
    assert row["output"] == {"kind": "tool_calls", "messageCount": 0, "functionCallCount": 1}
    assert row["reasoningAvailability"] == "none"
    assert row["tokenUsage"] == {"inputTokens": 42, "outputTokens": 6, "totalTokens": 48,
                                  "cacheReadTokens": 0, "cacheWriteTokens": None, "reasoningTokens": expected}
    assert row["latencyMs"] >= 0 and row["createdAt"] > 0 and isinstance(row["preRequestMs"], dict)
    assert row["serviceTier"] == "default"

@pytest.mark.parametrize("provider", ["anthropic", "gemini", "vertexai"])
@pytest.mark.parametrize("mode", ["tools", "text", "error", "nonstream"])
def test_native_diagnostics_through_worker(tmp_path, monkeypatch, provider, mode):
    if mode == "nonstream":
        import vrchat_blendshape_agent as sdk
        original = sdk.request_llm_plan_with_metadata

        def nonstream(*args, **kwargs):
            return original(*args, **{**kwargs, "stream_callback": None})

        monkeypatch.setattr(sdk, "request_llm_plan_with_metadata", nonstream)

    def respond(**kwargs):
        if mode == "error":
            raise RuntimeError("private-fixture")
        return stream

    if provider == "anthropic":
        from anthropic.types import Message
        protocol = "messages"
        blocks = [{"type": "thinking", "thinking": "summary", "signature": "private-signature"},
                  {"type": "tool_use", "id": "tool1", "name": "read_file", "input": {"path": "private-arg"}}
                  if mode == "tools" else {"type": "text", "text": "done"}]
        if mode == "tools":
            blocks[1:1] = [{"type":"thinking", "thinking":"", "signature":"private-empty"},
                           {"type":"redacted_thinking", "data":"private-redacted"}]
        final = Message.model_validate(dict(id="msg1", model="test", type="message", role="assistant",
            stop_reason="tool_use" if mode == "tools" else "end_turn", content=blocks,
            usage={"input_tokens": 7, "output_tokens": 2, "cache_creation_input_tokens": 5, "cache_read_input_tokens": 4}))

        class Stream:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

            def __iter__(self):
                for i, block in enumerate(final.content):
                    if block.type == "thinking":
                        yield NS(type="content_block_start", index=i, content_block={"type":"thinking","thinking":"","signature":""})
                        for key in ("thinking", "signature"):
                            value = getattr(block, key)
                            for fragment in (value[:3], value[3:]):
                                yield NS(type="content_block_delta", index=i, delta={"type":key + "_delta", key:fragment})
                    else:
                        yield NS(type="content_block_start", index=i, content_block=block)
                    yield NS(type="content_block_stop", index=i)
                yield NS(type="message_stop")

            def get_final_message(self):
                return final

        stream = Stream()
        monkeypatch.setattr("anthropic.Anthropic", lambda **kw: NS(messages=NS(stream=respond, create=lambda **kw: final), close=lambda: None))
    else:
        from google.genai import types
        protocol = "generate_content"
        output = types.Part(function_call=types.FunctionCall(name="read_file", args={"path": "private-arg"})) if mode == "tools" else types.Part(text="done")
        stream = [types.GenerateContentResponse(response_id="resp1", candidates=[types.Candidate(
            content=types.Content(parts=[types.Part(thought=True, text="summary", thought_signature=b"private-signature"), output]),
            finish_reason="STOP")], usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=7, candidates_token_count=2, thoughts_token_count=1, cached_content_token_count=4))]
        client = NS(models=NS(generate_content_stream=respond, generate_content=lambda **kw: stream[0]), close=lambda: None)
        monkeypatch.setattr("vrchat_blendshape_agent.google_gateway_client", lambda *a, **kw: client)
        monkeypatch.setattr("backend.providers.vertex_account.vertex_client", lambda *a, **kw: client)

    visible = []

    def run():
        return dispatch(tmp_path, monkeypatch, [], protocol=protocol, provider=provider, visible=visible)

    if mode == "error":
        with pytest.raises(RuntimeError):
            run()
    else:
        result = run()
        parts = [r["reasoningDelta"] for r in visible if "reasoningDelta" in r]
        assert "".join(p.get("delta", "") for p in parts if p["regime"] == "summary") == "summary"
        assert not any(p["regime"] == "raw" for p in parts)
        assert "private-" not in json.dumps(parts) and "summary" not in result.text
        if mode == "tools":
            from vrchat_blendshape_agent import _native_messages_to_anthropic, _native_messages_to_gemini
            if provider == "anthropic":
                assert _native_messages_to_anthropic([result.assistant_message])[0]["content"] == blocks
            else:
                contents, _ = _native_messages_to_gemini([result.assistant_message])
                assert contents[0]["parts"][0]["thought_signature"] == "cHJpdmF0ZS1zaWduYXR1cmU="
    row, = records(tmp_path)
    detail, = records(tmp_path, row["localDispatchId"])
    assert row["protocol"] == protocol
    assert len((tmp_path / "provider-requests.jsonl").read_text().splitlines()) == 2
    assert "private-" not in json.dumps(detail)
    if mode == "error":
        assert row["status"] == "failed" and row["failureClass"]
        return
    assert row["output"]["kind"] == ("tool_calls" if mode == "tools" else "text")
    assert row["reasoningAvailability"] == "summary"
    assert detail["items"] == [{"kind": "summary", "text": "summary"}]
    assert row["tokenUsage"]["cacheReadTokens"] == 4
    assert row["tokenUsage"]["totalTokens"] is None
    assert row["tokenUsage"]["cacheWriteTokens" if provider == "anthropic" else "reasoningTokens"] == (5 if provider == "anthropic" else 1)


def test_compatible_chat_details_preserve_whitespace_and_hide_signatures(tmp_path, monkeypatch):
    chunks = [{"choices": [{"delta": {"reasoning": text}}]} for text in ("hello", " ", "world", "\n", "again")]
    chunks += [{"choices": [{"delta": {"reasoning_details": [
        {"type": "reasoning.encrypted", "data": "private-cipher"},
        {"type": "reasoning.summary", "index": 0, "summary": "one", "signature": "private-signature"}]}}]},
        {"choices": [{"delta": {"reasoning_details": [{"type": "reasoning.summary", "index": 0, "summary": " two"}],
                                 "content": "done"}, "finish_reason": "stop"}]}]
    visible = []
    result = dispatch(tmp_path, monkeypatch, chunks, protocol="chat_completions", provider="openai", visible=visible)
    assert result.assistant_message["reasoning"] == "hello world\nagain"
    assert result.assistant_message["reasoning_details"][1]["summary"] == "one two"
    assert "private-" not in json.dumps(visible)
    row, = records(tmp_path)
    detail, = records(tmp_path, row["localDispatchId"])
    assert detail["reasoningAvailability"] == "raw"
    assert detail["items"] == [{"kind": "text", "text": "hello world\nagain"}, {"kind": "summary", "text": "one two"}]
    assert "private-" not in json.dumps(detail)


def test_visible_worker_stream_deduplicates_final_and_scrubs_history(tmp_path, monkeypatch):
    visible = []
    secret = "api_key=sk-test-123456789012345678901234"
    item = {"type": "reasoning", "id": "r", "content": [{"type": "reasoning_text", "text": secret}],
            "summary": [{"type": "summary_text", "text": "checking"}], "encrypted_content": "cipher-only"}
    events = [{"type": "response.reasoning_text.delta", "output_index": 0, "delta": secret},
              {"type": "response.reasoning_text.done", "output_index": 0, "text": secret}]
    dispatch(tmp_path, monkeypatch, events + events_for(item), visible=visible)
    public = [r["reasoningDelta"] for r in visible if "reasoningDelta" in r]
    assert [p["delta"] for p in public if "delta" in p] == [secret, "checking"]
    assert sum(bool(p.get("done")) for p in public) == 2
    assert "cipher-only" not in json.dumps(visible)
    rows = [r[1]["call_trace"] for r in visible if isinstance(r, tuple)]
    assert [r["regime"] for r in rows] == ["raw", "summary"]
    assert secret not in json.dumps(rows)


def test_opaque_worker_activity_without_timeline(tmp_path, monkeypatch):
    visible = []
    dispatch(tmp_path, monkeypatch, events_for({"type":"reasoning", "id":"r", "encrypted_content":"cipher-only"}), visible=visible)
    part, = [r["reasoningDelta"] for r in visible if "reasoningDelta" in r]
    assert part["regime"] == "opaque" and "delta" not in part
    assert "cipher-only" not in json.dumps(visible)
    assert not any(isinstance(r, tuple) for r in visible)
