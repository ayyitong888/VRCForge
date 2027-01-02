"""Exact durable public timeline readback, independent of global ledger churn."""
from dashboard_api_models import AgentRuntimeMessageRequest
from backend.transport.http import turns as turn_routes

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_agent_runtime_run_ledger import make_ledger
from agent_runtime_event_projection import project_runtime_turn_event


def add_timeline(ledger, sequence, *, session="session", client="client", turn="turn", **extra):
    ledger.append_timeline_event(
        session_id=session, turn_id=turn, client_turn_id=client,
        event={"id": f"event-{sequence}", "sequence": sequence, "kind": "assistant",
               "timestamp": "2026-10-23T13:00:00Z",
               "payload": {"summary": f"Visible {sequence}", "status": "streaming", **extra}},
    )


def test_long_timeline_keeps_first_page_and_run_start(tmp_path):
    ledger, _ = make_ledger(tmp_path)
    rows = [{"event": "runtime_turn_started", "status": "running",
             "sessionId": "session", "turnId": "turn", "clientTurnId": "client",
             "createdAt": "2026-10-23T13:00:00Z"}]
    for sequence in range(10_005):
        rows.append({"event": "runtime_turn_timeline_event", "sessionId": "session",
                     "turnId": "turn", "clientTurnId": "client",
                     "timelineEvent": {"id": f"event-{sequence}", "sequence": sequence,
                                       "kind": "assistant", "payload": {"summary": str(sequence)}}})
    ledger.log_path.parent.mkdir(parents=True, exist_ok=True)
    ledger.log_path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    first = ledger.read_timeline(session_id="session", client_turn_id="client", limit=2)
    assert [row["sequence"] for row in first["events"]] == [0, 1]
    assert first["run"]["startedAt"] == rows[0]["createdAt"]
    last = ledger.read_timeline(session_id="session", client_turn_id="client", after_sequence=10_003)
    assert [row["sequence"] for row in last["events"]] == [10_003, 10_004]


def test_terminal_projection_preserves_truncation_across_redispatch():
    event = {"continuationSource": "sub_agent_finished", "sessionId": "session", "turnId": "turn",
             "clientTurnId": "client", "plan": {"nextStep": "needs_user_action"}, "timeline": [
                 {"id": f"event-{i}", "sequence": i, "kind": "tool_result", "payload": {"status": "partial"}}
                 for i in range(260)
             ]}
    projected = project_runtime_turn_event(event)
    assert projected["timelineTruncated"] is True
    assert len(projected["timeline"]) < len(event["timeline"])
    assert project_runtime_turn_event(projected)["timelineTruncated"] is True
    assert "timelineTruncated" not in project_runtime_turn_event({**event, "timeline": event["timeline"][:2]})


def test_early_blocker_and_final_remain_visible_through_both_preview_limits():
    from chat_display_projection import PREVIEW_EVENTS, project_response

    rows = [{"id": f"result-{i}", "sequence": i, "kind": "tool_result", "payload": {"status": "ok"}}
            for i in range(600)]
    rows[260]["payload"] = {"status": "rollback_failed", "actionId": "write"}
    rows[261].update(kind="assistant", payload={"phase": "final_answer", "summary": "Blocked."})
    turn = project_runtime_turn_event({"continuationSource": "sub_agent_finished", "sessionId": "session",
                                       "turnId": "turn", "clientTurnId": "client", "plan": {}, "timeline": rows})
    preview = project_response(turn)["timeline"]
    assert len(preview) == PREVIEW_EVENTS
    assert [row["id"] for row in preview][-2:] == ["result-260", "result-261"]


def test_reused_client_turn_id_readback_selects_latest_server_turn(tmp_path):
    ledger, _ = make_ledger(tmp_path)
    ledger.append({"event": "runtime_turn_started", "status": "running", "sessionId": "session",
                   "turnId": "old-turn", "clientTurnId": "reused"})
    add_timeline(ledger, 0, client="reused", turn="old-turn")
    ledger.append({"event": "runtime_turn_completed", "status": "completed", "sessionId": "session",
                   "turnId": "old-turn", "clientTurnId": "reused"})
    ledger.append({"event": "runtime_turn_started", "status": "running", "sessionId": "session",
                   "turnId": "new-turn", "clientTurnId": "reused"})
    ledger.append_timeline_event(
        session_id="session", turn_id="new-turn", client_turn_id="reused",
        event={"id": "new-event", "sequence": 0, "kind": "assistant",
               "payload": {"summary": "New turn"}},
    )

    result = ledger.read_timeline(session_id="session", client_turn_id="reused")
    assert result["run"]["turnId"] == "new-turn"
    assert [event["id"] for event in result["events"]] == ["new-event"]
    old = ledger.read_timeline(session_id="session", client_turn_id="reused", turn_id="old-turn")
    assert old["run"]["turnId"] == "old-turn" and [event["id"] for event in old["events"]] == ["event-0"]


def test_exact_timeline_pages_survive_unrelated_global_churn(tmp_path):
    ledger, _ = make_ledger(tmp_path)
    ledger.append({"event": "runtime_turn_started", "status": "running", "sessionId": "session",
                   "turnId": "turn", "clientTurnId": "client", "model": "model"})
    for sequence in range(5):
        add_timeline(ledger, sequence)
    for sequence in range(150):
        add_timeline(ledger, sequence, session="other")
    first = ledger.read_timeline(session_id="session", client_turn_id="client", limit=2)
    assert [event["sequence"] for event in first["events"]] == [0, 1]
    assert first["nextSequence"] == 2 and first["hasMore"] is True
    assert first["run"]["status"] == "running"
    assert first["run"]["startedAt"] == "2026-08-09T00:00:00+00:00"
    second = ledger.read_timeline(session_id="session", client_turn_id="client", after_sequence=2, limit=2)
    last = ledger.read_timeline(session_id="session", client_turn_id="client", after_sequence=4, limit=2)
    assert [e["sequence"] for e in first["events"] + second["events"] + last["events"]] == list(range(5))
    assert last["nextSequence"] == 5 and last["hasMore"] is False
    empty = ledger.read_timeline(session_id="session", client_turn_id="client", after_sequence=5)
    assert empty["events"] == [] and empty["nextSequence"] == 5
    assert empty["run"]["status"] == "running"
    add_timeline(ledger, 5)
    assert ledger.read_timeline(session_id="session", client_turn_id="client", after_sequence=5)["events"][0]["sequence"] == 5


def test_timeline_append_uses_cached_byte_cursor(tmp_path, monkeypatch):
    ledger, _ = make_ledger(tmp_path)
    ledger.append({"event": "runtime_turn_started", "status": "running", "sessionId": "session",
                   "turnId": "turn", "clientTurnId": "client"})
    add_timeline(ledger, 0)
    ledger.read_timeline(session_id="session", client_turn_id="client", limit=2)
    add_timeline(ledger, 1)
    assert ledger._run_scope_index is not None
    offset = ledger._run_scope_index.offset

    original_open = Path.open
    reads = []

    class SpyHandle:
        def __init__(self, handle): self.handle = handle
        def __enter__(self): return self
        def __exit__(self, *args): return self.handle.__exit__(*args)
        def seek(self, *args): return self.handle.seek(*args)
        def tell(self): return self.handle.tell()
        def fileno(self): return self.handle.fileno()
        def readline(self, size=-1):
            position = self.handle.tell()
            value = self.handle.readline(size)
            reads.append((position, len(value), "scan"))
            return value
        def read(self, size=-1):
            reads.append((self.handle.tell(), size, "selected"))
            return self.handle.read(size)

    def spy_open(path, *args, **kwargs):
        handle = original_open(path, *args, **kwargs)
        mode = args[0] if args else kwargs.get("mode", "r")
        return SpyHandle(handle) if path == ledger.log_path and "b" in mode else handle

    monkeypatch.setattr(Path, "open", spy_open)
    page = ledger.read_timeline(session_id="session", client_turn_id="client", after_sequence=1)
    assert [event["sequence"] for event in page["events"]] == [1]
    incremental_reads = [(position, size) for position, size, kind in reads if kind == "scan"]
    assert incremental_reads and incremental_reads[0][0] == offset
    assert all(size > 0 for _, size in incremental_reads)
    assert sum(size for _, size in incremental_reads) == ledger.log_path.stat().st_size - offset


@pytest.mark.parametrize("filters", [{"session_id": "session"}, {"client_turn_id": "client"},
                                    {"session_id": "session", "client_turn_id": "client"}])
def test_run_discovery_filters_before_global_tail(tmp_path, filters):
    ledger, _ = make_ledger(tmp_path)
    ledger.append({"event": "runtime_turn_started", "status": "running", "sessionId": "session",
                   "turnId": "turn", "clientTurnId": "client"})
    for sequence in range(150):
        add_timeline(ledger, sequence, session="other", client="other-client")
    assert ledger.list_runs(limit=1, **filters)["runs"][0]["clientTurnId"] == "client"


def test_timeline_readback_is_exact_bounded_public_and_read_only(tmp_path):
    ledger, _ = make_ledger(tmp_path)
    ledger.append({"event": "runtime_turn_started", "status": "running", "sessionId": "session",
                   "turnId": "turn", "clientTurnId": "client", "runtimeOwnerNonce": "PRIVATE",
                   "reasoning": "COT", "arguments": {"secret": "RAW"}})
    add_timeline(ledger, 0, arguments={"secret": "RAW"}, reasoning="COT")
    add_timeline(ledger, 0, session="session-prefix")
    add_timeline(ledger, 0, client="client-prefix")
    size = ledger.log_path.stat().st_size
    result = ledger.read_timeline(session_id="session", client_turn_id="client", limit=5000)
    assert len(result["events"]) == 1
    assert result["run"]["turnId"] == "turn"
    assert not any(private in json.dumps(result) for private in ("PRIVATE", "COT", "RAW", "arguments", "runtimeOwnerNonce"))
    assert ledger.log_path.stat().st_size == size
    assert ledger.read_timeline(session_id="unknown", client_turn_id="client")["run"] is None
    with pytest.raises(Exception):
        ledger.read_timeline(session_id="", client_turn_id="client")


def test_terminal_state_survives_later_cancel_and_has_exact_public_continuation(tmp_path):
    ledger, _ = make_ledger(tmp_path)
    identity = {"sessionId": "session", "turnId": "turn", "clientTurnId": "client"}
    ledger.append({**identity, "event": "runtime_turn_started", "status": "running"})
    add_timeline(ledger, 0)
    terminal = ledger.append({**identity, "event": "runtime_turn_completed", "status": "completed",
                             "continuationEvent": {**identity, "schema": "vrcforge.runtime_turn_event.v1",
                                 "continuationSource": "foreground_completed", "plan": {"nextStep": "done", "reply": "Finished"}}})
    ledger.append({**identity, "event": "runtime_turn_cancel_requested", "status": "cancel_requested"})
    result = ledger.read_timeline(session_id="session", client_turn_id="client", after_sequence=1)
    assert result["run"]["status"] == "completed"
    assert result["run"]["completedAt"] == terminal["createdAt"]
    continuation = ledger.read_terminal_continuation(session_id="session", client_turn_id="client", turn_id="turn")
    assert continuation["schema"] == "vrcforge.runtime_turn_event.v1"
    assert continuation["continuationSource"] == "foreground_completed"
    assert continuation["completedAt"] == terminal["createdAt"]
    assert ledger.read_terminal_continuation(session_id="session", client_turn_id="client", turn_id="other") is None


@pytest.mark.parametrize("terminal_status", ["completed", "awaiting_question"])
def test_app_broadcast_reuses_persisted_terminal_without_mutating_response(tmp_path, monkeypatch, terminal_status):
    from backend.host import composition
    ledger, _ = make_ledger(tmp_path)
    identity = {"sessionId": "session", "turnId": "turn", "clientTurnId": "client"}
    memory = {"id": "mem-language", "text": "Use Japanese for the release notes."}
    terminal = ledger.append({**identity, "event": "runtime_turn_completed", "status": terminal_status,
        **({"continuationEvent": {**identity, "schema": "vrcforge.runtime_turn_event.v1",
            "memoryUsage": [{**memory, "internal": "omitted"}],
            "continuationSource": "foreground_completed", "plan": {"nextStep": "done", "reply": "Finished"}}}
           if terminal_status == "completed" else {})})
    response = {**identity, "ok": True, "plan": {"nextStep": "done", "reply": "Finished"}}
    published = []
    async def broadcast(name, payload):
        published.append((name, payload))
    monkeypatch.setattr(composition.APP_TURNS, "engine", SimpleNamespace(run_turn=lambda *_args, **_kwargs: response))
    monkeypatch.setattr(composition.APP_TURNS, "runs", ledger)
    monkeypatch.setattr(composition.APP_TURNS, "approvals", SimpleNamespace(list_approvals=lambda: []))
    monkeypatch.setattr(composition.APP_TURNS, "events", SimpleNamespace(broadcast=broadcast))
    monkeypatch.setattr(composition.APP_TURNS, "notify_foreground", lambda _: None)
    monkeypatch.setattr(composition.TURN_COMPLETION, "attach", lambda value: value)
    returned = asyncio.run(turn_routes.app_agent_runtime_message(
        AgentRuntimeMessageRequest(message="Finish", session_id="session", client_turn_id="client")))
    event = next(payload for name, payload in published if name == "agentRuntimeTurn")
    if terminal_status == "completed":
        assert event.get("memoryUsage") == [memory]
    else:
        assert "memoryUsage" not in event
    assert event == (project_runtime_turn_event(terminal["continuationEvent"])
                     if terminal_status == "completed" else response)
    assert returned is response and "continuationSource" not in response and "schema" not in response


def test_authenticated_app_route_uses_exact_ledger_readback(tmp_path, monkeypatch):
    from backend.host import composition
    ledger, _ = make_ledger(tmp_path)
    add_timeline(ledger, 0)
    monkeypatch.setattr(composition, "AGENT_GATEWAY", SimpleNamespace(runtime_runs=ledger))
    route = next(route for route in composition.app.routes if route.path == "/api/app/agent/runs/timeline")
    assert route.endpoint(sessionId="session", clientTurnId="client")["events"][0]["sequence"] == 0


def test_timeline_route_inherits_existing_app_auth(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from backend.host import composition
    ledger, _ = make_ledger(tmp_path)
    add_timeline(ledger, 0)
    monkeypatch.setattr(composition, "AGENT_GATEWAY", SimpleNamespace(runtime_runs=ledger))
    monkeypatch.setattr(composition.APP_AUTH, "required", True)
    monkeypatch.setattr(composition.APP_AUTH, "session_token", "fixture-session-token")
    monkeypatch.setattr(composition.DASHBOARD_LOGS, "record_debug_interaction", lambda *_args, **_kwargs: None)
    # No lifespan context: the request must not bootstrap any live services.
    client = TestClient(composition.app, client=("127.0.0.1", 51000))
    url = "/api/app/agent/runs/timeline?sessionId=session&clientTurnId=client"
    assert client.get(url).status_code == 401
    authorized = client.get(url, headers={"Authorization": "Bearer fixture-session-token"})
    assert authorized.status_code == 200
    assert authorized.json()["events"][0]["sequence"] == 0
    assert client.get(url, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get(url + "-unknown", headers={"Authorization": "Bearer fixture-session-token"}).json()["run"] is None
    client.close()


def test_native_retry_and_call_identity_survive_reopen(tmp_path, monkeypatch):
    from tests.test_native_runtime_gateway import setup_gateway, run, call, finish
    from tests.test_plain_http_503_retry import error
    from backend.agent import failures

    def unavailable(_request):
        raise error()

    monkeypatch.setattr(failures, "provider_retry_delay", lambda *_: 0)
    gateway, _, invoked = setup_gateway(tmp_path, [
        unavailable, call("read", "vrcforge_read_text_file", {"path": "folder/item.txt"}), finish,
    ])
    receipt = run(gateway, tmp_path)
    events = gateway.runtime_runs.read_timeline(session_id="native-session", client_turn_id="native-turn")["events"]
    retries = [e["payload"] for e in events if e["payload"].get("phase") == "provider_retry"]
    assert [row["status"] for row in retries] == ["retrying", "recovered"]
    assert retries[0]["actionId"] == retries[1]["actionId"]
    assert len(invoked) == 1
    for timeline in [receipt["timeline"], events]:
        request = next(e for e in timeline if e["kind"] == "tool_call")
        result = next(e for e in timeline if e["kind"] == "tool_result")
        assert result["payload"]["callEventId"] == request["id"]
        assert request["payload"]["targetLabel"] == "item.txt"
        assert "arguments" not in request["payload"]


def test_unbound_failed_detail_reads_the_public_timeline_summary():
    from backend.application.runtime_timeline import read_tool_detail
    raw = 'HTTP 503 {"error":{"message":"service unavailable"},"trace":"private"}'
    event = {"id": "result", "kind": "tool_result", "payload": {"tool": "probe", "status": "failed", "summary": raw}}
    ledger = SimpleNamespace(read_chat_turn=lambda *args, **kwargs: {"timeline": [event]})
    detail = read_tool_detail({"sessionId": "session", "clientTurnId": "client", "turnId": "turn", "eventId": "result"},
                              runtime_ledger=lambda: ledger, live_tool_step=lambda: None)
    assert detail["step"] == {"tool": "probe", "status": "failed", "summary": "HTTP 503 service unavailable"}
    assert event["payload"]["summary"] == raw


def test_batch_detail_reuses_child_receipts_live_completed_and_archived(tmp_path, monkeypatch):
    from backend.application.runtime_timeline import read_tool_detail
    from backend.sessions import transcripts

    ledger, _ = make_ledger(tmp_path)
    owner = {"sessionId": "session", "clientTurnId": "client", "turnId": "turn"}
    batch_id = "opaque/read/7"
    events, steps = [], []

    def emit(key, kind, **payload):
        event = {"id": key, "kind": kind, "sequence": len(events), "payload": payload}
        events.append(event)
        link = {"callEventId": payload["callEventId"], "index": len(steps)} if "callEventId" in payload else None
        ledger.append_timeline_event(session_id="session", client_turn_id="client", turn_id="turn",
                                     event=event, chat_tool_step=link)
        if link:
            steps.append({**link, "resultEventId": key, "tool": payload["tool"], "result": {"value": key}})

    for i, (identity, reply, status) in enumerate([
        (batch_id + "/read/1", 1, "ok"), (batch_id + "/read/1", 2, "ok"),
        (batch_id + "0/read/2", 2, "ok"), (batch_id + "/read/2", 2, "truncated"),
    ]):
        trace = dict(tool="reader", toolCallId=identity, modelReplyOrdinal=reply, actionId="same")
        emit(f"call-{i}", "tool_call", status="started", arguments={"path": "private-input"}, **trace)
        emit(f"result-{i}", "tool_result", status=status, callEventId=f"call-{i}", **trace)
        if reply == 1:
            emit("previous", "tool_result", tool="call_batch", actionId="group", toolCallId=batch_id,
                 modelReplyOrdinal=reply, dispatchStarted=False, status="ok")
    emit("batch", "tool_result", tool="call_batch", actionId="group", toolCallId=batch_id, modelReplyOrdinal=2,
         dispatchStarted=False, status="ok")
    from chat_display_projection import display_events

    visible = display_events(events, steps, owner)
    assert [e["id"] for e in visible if e["payload"].get("batchActionId") == "group"] == [
        "call-0", "result-0", "call-1", "result-1", "call-3", "result-3",
    ]

    def detail(ref):
        return read_tool_detail(ref, runtime_ledger=lambda: ledger,
                                live_tool_step=lambda: lambda *args: steps[args[-1]])["step"]

    def check(source):
        group = detail({**source, "eventId": "batch"})
        children = group["batchEvents"]
        assert [e["id"] for e in children] == ["call-1", "result-1", "call-3", "result-3"]
        assert [e["payload"]["status"] for e in children[1::2]] == ["ok", "truncated"]
        assert "private-input" not in json.dumps(group) and batch_id not in json.dumps(group)
        for child in children[1::2]:
            ref = child["payload"]["detailRef"]
            assert all(ref[key] == value for key, value in source.items())
            assert detail(ref)["result"] == {"value": child["id"]}

    check(owner)
    ledger.append({**owner, "event": "runtime_turn_completed", "steps": steps})
    check(owner)
    monkeypatch.setattr(transcripts, "_archived_display_item", lambda *_: {
        "type": "agent", "response": {"timeline": events, "steps": steps},
    })
    check({"chatId": "chat", "itemId": "item", "projectPath": "project"})


def test_tool_details_follow_explicit_call_identity_even_out_of_order():
    from backend.sessions.display_projection import paired_tool_calls
    events = [
        {"id": key, "kind": "tool_call", "payload": {"actionId": "same"}} for key in ("a", "b")
    ] + [
        {"id": "end-" + key, "kind": "tool_result", "payload": {"actionId": "same", "callEventId": key}}
        for key in ("b", "a")
    ]
    assert paired_tool_calls(events) == {"end-a": events[0], "end-b": events[1]}
    del events[2]["payload"]["callEventId"]
    assert paired_tool_calls(events, explicit_only=True) == {"end-a": events[0]}
