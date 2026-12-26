"""Exercise transport through the planning worker using offline, synthetic provider events."""
import json
from types import SimpleNamespace as NS

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from agent_native_history_store import NativeHistoryStore, project_native_binding
from backend.application.chats import read_request_details
from backend.diagnostics.request_details import chat_scope
from backend.host import composition as host
from backend.providers.configuration_service import ProviderApiConfig
from backend.providers.turn_model import ProviderWorkers, RuntimePlannerProviderCancelledError
from backend.sessions import handoff
from backend.sessions.request_details import request_details
from backend.transport.http.diagnostics import RequestDetailsQuery
from provider_request_ledger import ProviderRequestLedger
from provider_runtime_adapters import DeepSeekResponsesAdapter
from tests.test_native_responses_protocol import CALL, MESSAGE, TOOLS, FakeClient


def dispatch(tmp_path, monkeypatch, events, *, protocol="responses", index=1, cancelled=lambda: False):
    workers = ProviderWorkers(host.PROVIDER_TEXT_PROBE, host.PROVIDER_MODEL_CATALOG)
    ledger = ProviderRequestLedger(tmp_path / "provider-requests.jsonl")
    config = ProviderApiConfig("deepseek", "fixture", "https://offline.invalid", "deepseek-v4-pro", api_type=protocol)
    monkeypatch.setattr(DeepSeekResponsesAdapter, "_client", lambda *args, **kwargs: FakeClient(events))
    client = NS(chat=NS(completions=NS(create=lambda **kwargs: iter(events))), close=lambda: None)
    monkeypatch.setattr("vrchat_blendshape_agent.openai_client", lambda *args, **kwargs: client)
    emitted = []
    with chat_scope({"chatId": "chat"}):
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
        assert row["availability"] == "text" and row["opaque"]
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
    ({"content": []}, "not_returned"),
])
def test_only_returned_parts_are_available(tmp_path, monkeypatch, item, expected):
    dispatch(tmp_path, monkeypatch, events_for({"type": "reasoning", "id": "r", **item}))
    row, = records(tmp_path)
    assert row["availability"] == expected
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
        dispatch(tmp_path, monkeypatch, events(), cancelled=stop.is_set)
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
    assert row["status"] == "refused"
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
