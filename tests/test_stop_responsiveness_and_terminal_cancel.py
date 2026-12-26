from __future__ import annotations

from contextlib import nullcontext
import json
from pathlib import Path
import socket
import threading
import time
from types import SimpleNamespace

from backend.host.gateway import AgentGateway
import responses_native_protocol
from unity_mcp_core_auth import UnityMcpCoreConnection, UnityMcpCoreError
import unity_mcp_core_client
from unity_mcp_core_client import UnityMcpCoreClient, UnityMcpRuntimeStopped, bind_runtime_core_dispatch


def test_late_cancel_on_terminal_turn_short_circuits_without_duplicate_events(tmp_path: Path) -> None:
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    session_id = "session-replay"
    client_turn_id = "turn-1:question:q-1:feedback:1"
    turn_id = "turn_replay_cancelled"

    gateway.runtime_runs.append({
        "event": "runtime_turn_started",
        "status": "running",
        "sessionId": session_id,
        "turnId": turn_id,
        "clientTurnId": client_turn_id,
    })
    gateway.runtime_runs.append({
        "event": "runtime_turn_completed",
        "status": "cancelled",
        "sessionId": session_id,
        "turnId": turn_id,
        "clientTurnId": client_turn_id,
        "cancellationReason": "user_stop_question_continuation",
        "dispatchStopped": True,
        "unityWriteMayHaveExecuted": False,
    })
    gateway._runtime_session_state.record_final_response(
        session_id=session_id,
        client_turn_id=client_turn_id,
        status="completed",
        response={
            "sessionId": session_id,
            "turnId": turn_id,
            "clientTurnId": client_turn_id,
            "status": "cancelled",
            "dispatchStopped": True,
            "unityWriteMayHaveExecuted": False,
            "plan": {"nextStep": "cancelled"},
        },
    )

    events_before = gateway.runtime_runs.read_events(limit=0)
    for _ in range(3):
        result = gateway.turns.cancellation.request_runtime_cancel({
            "sessionId": session_id,
            "turnId": turn_id,
            "clientTurnId": client_turn_id,
            "reason": "user_stop_question_continuation",
        })
        assert result["ok"] is True
        assert result["alreadyTerminal"] is True
        assert result["status"] == "cancelled"
        assert result["dispatchStopped"] is True

    events_after = gateway.runtime_runs.read_events(limit=0)
    assert len(events_after) == len(events_before)
    assert not any(
        target[0] == session_id and target[2] == client_turn_id
        for target in gateway._runtime_session_state._cancelled_targets
    )


def test_concurrent_stops_acknowledge_one_live_dispatch_and_schedule_one_cleanup(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    owner = {"session_id": "session", "turn_id": "server-turn", "client_turn_id": "client-turn"}
    assert gateway.runtime_sessions.begin_turn(**owner)
    assert gateway.runtime_sessions.admit_core_dispatch(**owner, write=True, settlement_read=False)
    cleanups = []
    barrier = threading.Barrier(2)

    def stop(params):
        barrier.wait(3)
        return gateway.turns.cancellation.request_runtime_cancel(params, defer_cleanup=lambda *a, **kw: cleanups.append(kw))

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(stop, (owner, {"session_id": "session", "client_turn_id": "client-turn"})))
    assert all(r["dispatchStopped"] and r["unityWriteMayHaveExecuted"] for r in results)
    assert len(cleanups) == 1
    assert sum(r["event"] == "runtime_turn_cancel_requested" for r in gateway.runtime_runs.read_events(limit=0)) == 1
    assert not gateway.runtime_sessions.admit_core_dispatch(**owner, write=True, settlement_read=False)
    assert gateway.runtime_sessions.admit_core_dispatch(**owner, write=False, settlement_read=True)


def test_late_cancel_on_ledger_only_terminal_turn_short_circuits(tmp_path: Path) -> None:
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    session_id = "session-ledger"
    client_turn_id = "turn-2:question:q-2"
    turn_id = "turn_ledger_completed"

    gateway.runtime_runs.append({
        "event": "runtime_turn_started",
        "status": "running",
        "sessionId": session_id,
        "turnId": turn_id,
        "clientTurnId": client_turn_id,
    })
    gateway.runtime_runs.append({
        "event": "runtime_turn_completed",
        "status": "completed",
        "sessionId": session_id,
        "turnId": turn_id,
        "clientTurnId": client_turn_id,
        "unityWriteMayHaveExecuted": False,
    })

    result = gateway.turns.cancellation.request_runtime_cancel({
        "sessionId": session_id,
        "turnId": turn_id,
        "clientTurnId": client_turn_id,
        "reason": "user_stop",
    })
    assert result["ok"] is True
    assert result["alreadyTerminal"] is True
    assert result["status"] == "completed"
    assert result["dispatchStopped"] is True
    assert not any(
        ev.get("event") == "runtime_turn_cancel_requested"
        for ev in gateway.runtime_runs.read_events(limit=0)
    )


def test_blocked_turn_is_not_treated_as_already_terminal(tmp_path: Path) -> None:
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    session_id = "session-blocked"
    client_turn_id = "turn-blocked-client"
    turn_id = "turn_blocked"

    created = gateway.questions.create({
        "question": "Continue?",
        "sessionId": session_id,
        "projectRoot": str(tmp_path),
        "_runtimeTaskSeed": {
            "sessionId": session_id,
            "turnId": turn_id,
            "clientTurnId": client_turn_id,
            "projectRoot": str(tmp_path),
        },
        "_runtimeSessionId": session_id,
        "_runtimeClientTurnId": client_turn_id,
    })["question"]

    gateway._runtime_session_state.record_final_response(
        session_id=session_id,
        client_turn_id=client_turn_id,
        status="completed",
        response={
            "sessionId": session_id,
            "turnId": turn_id,
            "clientTurnId": client_turn_id,
            "status": "blocked",
            "plan": {"nextStep": "needs_user_action"},
        },
    )

    result = gateway.turns.cancellation.request_runtime_cancel({
        "sessionId": session_id,
        "turnId": turn_id,
        "clientTurnId": client_turn_id,
        "reason": "user_stop",
    })
    assert result.get("alreadyTerminal") is not True
    assert result["status"] == "cancel_requested"
    refreshed = gateway.questions.get_public(created["questionId"])
    assert refreshed is not None
    assert refreshed["status"] == "cancelled"


def test_question_continuation_transitions_publish_redacted_updates(tmp_path: Path) -> None:
    posted: list[dict] = []
    gateway = AgentGateway(
        tmp_path / "config.json",
        tmp_path / "audit",
        runtime_question_posted=posted.append,
    )
    session_id = "session-q-pub"
    origin_cid = "origin-cid"
    continuation_cid = f"{origin_cid}:question:q-pub:feedback:1"

    created = gateway.questions.create({
        "question": "Check preview?",
        "sessionId": session_id,
        "projectRoot": str(tmp_path),
        "blocking": True,
        "_runtimeTaskSeed": {
            "sessionId": session_id,
            "turnId": "turn-origin",
            "clientTurnId": origin_cid,
            "projectRoot": str(tmp_path),
            "_nativeConversation": {"binding": "secret-binding", "messages": []},
        },
        "_runtimeSessionId": session_id,
        "_runtimeClientTurnId": origin_cid,
    })["question"]
    qid = created["questionId"]

    gateway.questions.record_runtime_continuation(
        qid,
        "queued",
        runtimeContinuationClientTurnId=continuation_cid,
        runtimeContinuationTurnId="",
    )
    cancel_result = gateway.turns.cancellation.request_runtime_cancel({
        "sessionId": session_id,
        "clientTurnId": continuation_cid,
        "reason": "user_stop_question_continuation",
    })
    assert cancel_result["ok"] is True
    assert cancel_result["status"] == "cancelled"
    assert posted
    assert posted[-1]["questionId"] == qid
    assert posted[-1]["runtimeContinuationStatus"] == "cancelled"
    assert "runtimeTaskSeed" not in posted[-1]
    assert "_nativeConversation" not in json.dumps(posted[-1])

    posted.clear()
    settled = gateway.continuations._settle_saved_question_answer(qid)
    assert settled["status"] == "settled_without_dispatch"
    assert posted and posted[-1]["runtimeContinuationStatus"] == "settled_without_dispatch"
    assert "runtimeTaskSeed" not in posted[-1]


def test_unity_business_read_aborts_quickly_on_stop_without_polling_diagnostics(
    tmp_path: Path, monkeypatch,
) -> None:
    probe_calls = 0

    def fake_diagnose(*_args, **_kwargs):
        nonlocal probe_calls
        probe_calls += 1
        return None

    import unity_editor_wait_diagnostics

    monkeypatch.setattr(unity_editor_wait_diagnostics, "diagnose_unity_editor_wait", fake_diagnose)
    monkeypatch.setattr(unity_mcp_core_client, "_EDITOR_WAIT_PROBE_INTERVAL", 3.0)
    monkeypatch.setattr(unity_mcp_core_client, "_READ_STOP_POLL_INTERVAL", 0.05)

    connection = UnityMcpCoreConnection(
        project_root=tmp_path,
        host="127.0.0.1",
        port=12345,
        discovery_token="tok",
        instance_id="inst",
        process_id=999999,
        project_id="proj",
        supported_protocol_versions=("2025-11-25",),
        minimum_protocol_version="2025-11-25",
        maximum_protocol_version="2025-11-25",
        negotiated_protocol_version="2025-11-25",
        transport="tcp-newline-jsonrpc",
        tool_count=1,
        core_identity="vrcforge",
        handshake_protocol="mcp",
        product_version="1.0.0",
        tool_contract_version="1",
    )
    monkeypatch.setattr(unity_mcp_core_client, "load_unity_mcp_core_connection", lambda _root: connection)
    client = UnityMcpCoreClient(tmp_path, timeout_seconds=5.0)

    admitted = True

    def flip_stop() -> None:
        nonlocal admitted
        admitted = False

    stop_timer = threading.Timer(0.12, flip_stop)
    stop_timer.start()
    left, right = socket.socketpair()
    try:
        started = time.monotonic()
        with bind_runtime_core_dispatch(lambda **_kw: admitted):
            try:
                client._receive_business_read(unity_mcp_core_client._CoreStream(left), expected_id=1)
                raise AssertionError("Expected stop interruption")
            except UnityMcpCoreError as exc:
                elapsed = time.monotonic() - started
                assert exc.cause_code == UnityMcpRuntimeStopped.cause_code
                assert elapsed < 0.8, f"Expected fast abort (<0.8s), got {elapsed:.3f}s"
        assert probe_calls == 0
    finally:
        stop_timer.cancel()
        left.close()
        right.close()


def test_responses_stream_cancel_closes_client_immediately() -> None:
    closed = threading.Event()
    cancel_event = threading.Event()

    class BlockingStream:
        def __iter__(self):
            return self

        def __next__(self):
            closed.wait(2.0)
            raise OSError("client closed")

    class FakeClient:
        def __init__(self) -> None:
            self.responses = SimpleNamespace(create=lambda **_kw: BlockingStream())

        def close(self) -> None:
            closed.set()

    timer = threading.Timer(0.08, cancel_event.set)
    timer.start()
    started = time.monotonic()
    try:
        try:
            responses_native_protocol.stream_response(
                FakeClient(),
                {"model": "fixture"},
                cancel_event,
                None,
                None,
                error_factory=lambda msg, _resp: RuntimeError(msg),
            )
            raise AssertionError("Expected cancelled stream")
        except RuntimeError as exc:
            elapsed = time.monotonic() - started
            assert "cancelled" in str(exc).lower()
            assert closed.is_set()
            assert elapsed < 0.5, f"Expected prompt close (<0.5s), got {elapsed:.3f}s"
    finally:
        timer.cancel()


def test_parked_parent_subagent_cancel_reports_dispatch_stopped_only_when_complete(tmp_path: Path) -> None:
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    cancelled_ids: list[str] = []
    gateway.bind_runtime_subagent_control(
        active_parent_task_ids=lambda _session_id, **_kw: ["sub-1", "sub-2"],
        cancel_task=lambda task_id: cancelled_ids.append(task_id) or {"ok": True},
        role_catalog=[],
        worker_turn_settled=lambda *_a, **_kw: None,
        parent_delivery_pending=lambda *_a, **_kw: False,
    )

    clean = gateway.turns.cancellation.request_runtime_cancel({
        "sessionId": "session-parked",
        "turnId": "turn-parked",
        "clientTurnId": "client-parked",
        "reason": "user_stop",
    })
    assert cancelled_ids == ["sub-1", "sub-2"]
    assert clean["ok"] is True
    assert clean["dispatchStopped"] is True
    assert clean["cancelledSubAgentTaskIds"] == ["sub-1", "sub-2"]
    assert clean["event"].get("dispatchStopped") is True

    gateway_partial = AgentGateway(tmp_path / "config2.json", tmp_path / "audit2")
    gateway_partial.bind_runtime_subagent_control(
        active_parent_task_ids=lambda _session_id, **_kw: ["sub-ok", "sub-fail"],
        cancel_task=lambda task_id: {"ok": task_id == "sub-ok"},
        role_catalog=[],
        worker_turn_settled=lambda *_a, **_kw: None,
        parent_delivery_pending=lambda *_a, **_kw: False,
    )
    partial = gateway_partial.turns.cancellation.request_runtime_cancel({
        "sessionId": "session-parked-2",
        "turnId": "turn-parked-2",
        "clientTurnId": "client-parked-2",
        "reason": "user_stop",
    })
    assert partial["ok"] is True
    assert partial["subAgentCancelPartialFailure"] is True
    assert "dispatchStopped" not in partial
    assert "dispatchStopped" not in partial["event"]
