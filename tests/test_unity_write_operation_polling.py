"""Regression tests for the write-operation receipt polling lane.

Root fix under test: a submitted managed write is never replayed; its outcome
is queried by executionId through server/write-operation and bound to the
submitted tool name. An in-flight or unknown receipt never proves failure.
"""
from __future__ import annotations

import base64
import hashlib
import json
import socket
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from unity_mcp_core_auth import UnityMcpCoreConnectionError, UnityMcpCoreError
from unity_mcp_core_client import (
    MODERN_PROTOCOL_VERSION,
    TRANSPORT_SCHEMA,
    UnityMcpCoreClient,
    close_cached_core_connections,
)
from unity_mcp_tool_contract import (
    CORE_IDENTITY,
    EXPECTED_TOOL_COUNT,
    HANDSHAKE_PROTOCOL,
    PRODUCT_VERSION,
    TOOL_CONTRACT_VERSION,
)
from unity_write_operation_polling import write_operation_result


SCHEMA = "vrcforge.write-operation.v1"
EXECUTION_ID = "exec-abc123"
JOB_ID = "job-abc123"
TOOL = "vrc_add_wardrobe_outfit"


def _snapshot(status: str, **extra) -> dict:
    payload = {"schema": SCHEMA, "jobId": JOB_ID, "executionId": EXECUTION_ID, "status": status}
    payload.update(extra)
    return payload


def _tool_result() -> dict:
    return {
        "resultType": "complete",
        "content": [{"type": "text", "text": "ok"}],
        "structuredContent": {"success": True, "message": "ok"},
        "isError": False,
    }


def test_in_flight_receipt_never_proves_failure() -> None:
    for status in ("queued", "running", "unknown", "not_found", "expired"):
        snapshot = _snapshot(status)
        if status in {"queued", "running"}:
            snapshot["retryAfterMs"] = 100
        assert write_operation_result(
            snapshot, execution_id=EXECUTION_ID, tool_name=TOOL,
        ) is None, status


def test_terminal_receipt_binds_to_submitted_tool_name() -> None:
    assert write_operation_result(
        _snapshot("done", toolName=TOOL, result=_tool_result()),
        execution_id=EXECUTION_ID, tool_name=TOOL,
    ) == _tool_result()
    assert write_operation_result(
        _snapshot("failed", toolName=TOOL, result={**_tool_result(), "isError": True}),
        execution_id=EXECUTION_ID, tool_name=TOOL,
    )["isError"] is True


def test_mismatched_or_malformed_receipt_raises() -> None:
    with pytest.raises(UnityMcpCoreError):
        write_operation_result(
            _snapshot("done", toolName="vrc_other_tool", result=_tool_result()),
            execution_id=EXECUTION_ID, tool_name=TOOL,
        )
    with pytest.raises(UnityMcpCoreError):
        write_operation_result(
            _snapshot("done", toolName=TOOL, result=_tool_result()),
            execution_id="exec-other", tool_name=TOOL,
        )
    with pytest.raises(UnityMcpCoreError):
        write_operation_result(
            _snapshot("flying", toolName=TOOL), execution_id=EXECUTION_ID, tool_name=TOOL,
        )
    with pytest.raises(UnityMcpCoreError):
        write_operation_result(
            {"schema": "other", "status": "done"}, execution_id=EXECUTION_ID, tool_name=TOOL,
        )


# --- Client integration: submit once, poll by executionId, never replay. ---


def _discovery(project_id: str) -> dict:
    return {
        "resultType": "complete",
        "supportedVersions": [MODERN_PROTOCOL_VERSION],
        "coreIdentity": CORE_IDENTITY,
        "handshakeProtocol": HANDSHAKE_PROTOCOL,
        "productVersion": PRODUCT_VERSION,
        "toolContractVersion": TOOL_CONTRACT_VERSION,
        "instanceId": "instance-1",
        "projectId": project_id,
        "protocolRange": {"minimum": MODERN_PROTOCOL_VERSION, "maximum": MODERN_PROTOCOL_VERSION},
    }


def _read_message(connection) -> dict | None:
    connection.settimeout(5)
    buffer = bytearray()
    while not buffer.endswith(b"\n"):
        try:
            chunk = connection.recv(65536)
        except (socket.timeout, OSError):
            return None
        if not chunk:
            return None
        buffer.extend(chunk)
    envelope = json.loads(bytes(buffer).decode("utf-8"))
    return envelope.get("message") or {}


def _write_message(connection, payload: dict) -> None:
    connection.sendall(json.dumps(
        {"schema": TRANSPORT_SCHEMA, "message": payload},
        ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8") + b"\n")


class _FakeMultiCore:
    """Serves each connection with discover plus scripted method replies."""

    def __init__(self, replies: dict[str, object]) -> None:
        self._replies = replies
        self.requests: list[str] = []
        self._active_connection: socket.socket | None = None
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(4)
        self.port = self._listener.getsockname()[1]
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        listener = self._listener
        try:
            while True:
                try:
                    connection, _ = listener.accept()
                except OSError:
                    return
                self._active_connection = connection
                try:
                    with connection:
                        self._serve(connection)
                finally:
                    if self._active_connection is connection:
                        self._active_connection = None
        finally:
            listener.close()

    def _serve(self, connection) -> None:
        request = _read_message(connection)
        if not request or request.get("method") != "server/discover":
            return
        self._write(connection, {"jsonrpc": "2.0", "id": request["id"], "result": self._discovery})
        while True:
            request = _read_message(connection)
            if not request:
                return
            method = request.get("method")
            self.requests.append(method)
            payload = self._replies.get(method)
            if isinstance(payload, list):
                payload = payload.pop(0) if payload else None
            if payload is None:
                return  # close without a reply: the response is lost in transit
            self._write(connection, {"jsonrpc": "2.0", "id": request["id"], "result": payload})

    def _write(self, connection, payload: dict) -> None:
        _write_message(connection, payload)

    def close(self) -> None:
        try:
            self._listener.close()
        except OSError:
            pass
        active = self._active_connection
        if active is not None:
            try:
                active.close()
            except OSError:
                pass
        self._thread.join(3)
        assert not self._thread.is_alive(), "fake Core thread did not stop"


@pytest.fixture
def core_endpoint(tmp_path: Path):
    project = tmp_path / "project"
    descriptor_dir = project / "Library" / "VRCForge"
    descriptor_dir.mkdir(parents=True)
    raw_project_path = str(project.resolve())
    descriptor = {
        "schema": TRANSPORT_SCHEMA,
        "transport": "tcp-newline-jsonrpc",
        "protocolVersion": MODERN_PROTOCOL_VERSION,
        "supportedProtocolVersions": [MODERN_PROTOCOL_VERSION],
        "minimumProtocolVersion": MODERN_PROTOCOL_VERSION,
        "maximumProtocolVersion": MODERN_PROTOCOL_VERSION,
        "coreIdentity": CORE_IDENTITY,
        "handshakeProtocol": HANDSHAKE_PROTOCOL,
        "productVersion": PRODUCT_VERSION,
        "toolContractVersion": TOOL_CONTRACT_VERSION,
        "authMode": "bearer-per-request",
        "executionPolicy": "read-direct-app-process-approved-writes",
        "host": "127.0.0.1",
        "port": 1,
        "authToken": base64.b64encode(b"d" * 32).decode("ascii"),
        "instanceId": "instance-1",
        "processId": 123,
        "projectPath": raw_project_path,
        "projectId": hashlib.sha256(raw_project_path.encode("utf-8")).hexdigest(),
        "projectIdSource": "normalized_project_path_sha256",
        "toolCount": EXPECTED_TOOL_COUNT,
    }
    try:
        yield project, descriptor_dir / "mcp-core.json", descriptor
    finally:
        close_cached_core_connections(project)


def _start_core(core_endpoint, replies: dict[str, object]):
    project, descriptor_path, descriptor = core_endpoint
    fake = _FakeMultiCore(replies)
    fake._discovery = _discovery(descriptor["projectId"])
    descriptor["port"] = fake.port
    descriptor_path.write_text(json.dumps(descriptor), encoding="utf-8")
    return fake


def test_call_tool_polls_write_operation_until_done(core_endpoint) -> None:
    fake = _start_core(core_endpoint, {
        "tools/call": _snapshot("queued", retryAfterMs=100),
        "server/write-operation": [_snapshot("done", toolName=TOOL, result=_tool_result())],
    })
    try:
        client = UnityMcpCoreClient(core_endpoint[0], timeout_seconds=5)
        result = client.call_tool(
            TOOL, {"outfitName": "Coat"},
            execution_context={"lane": "approved_write", "executionId": EXECUTION_ID},
        )
        assert {key: value for key, value in result.items() if key != "_meta"} == _tool_result()
        assert fake.requests.count("tools/call") == 1, "submission must not be replayed"
        assert "server/write-operation" in fake.requests
    finally:
        fake.close()


def test_core_wait_timing_does_not_finish_the_inner_job(core_endpoint):
    from backend.diagnostics.dispatch_timing import dispatch_clock

    pending = _tool_result()
    pending["structuredContent"].update(_mcp_status="pending", data={"jobId": "inner", "status": "running"})
    fake = _start_core(core_endpoint, {
        "tools/call": _snapshot("queued", retryAfterMs=100),
        "server/write-operation": _snapshot("done", toolName=TOOL, result=pending),
    })
    try:
        with dispatch_clock() as clock:
            result = UnityMcpCoreClient(core_endpoint[0], timeout_seconds=5).call_tool(
                TOOL, {}, execution_context={"lane": "approved_write", "executionId": EXECUTION_ID},
            )
        assert fake.requests == ["tools/call", "server/write-operation"]
        assert result["structuredContent"] == pending["structuredContent"]
        assert result["_meta"]["io.vrcforge/callAudit"]["resultSummary"] == "pending"
        timing = clock.tool_timing()
        wait, = timing["jobWaits"]
        assert (wait["kind"], wait["jobId"]) == ("coreWrite", JOB_ID)
        assert timing["intervalsMs"]["coreWriteQueue"][0][1] <= wait["startMs"] <= wait["endMs"]
        assert timing["includedCosts"]["coreWriteReadback"]["count"] == 1
    finally:
        fake.close()


def test_lost_submission_response_recovers_by_execution_id_without_replay(core_endpoint) -> None:
    fake = _start_core(core_endpoint, {
        "tools/call": None,
        "server/write-operation": [_snapshot("done", toolName=TOOL, result=_tool_result())],
    })
    try:
        client = UnityMcpCoreClient(core_endpoint[0], timeout_seconds=5)
        result = client.call_tool(
            TOOL, {"outfitName": "Coat"},
            execution_context={"lane": "approved_write", "executionId": EXECUTION_ID},
        )
        assert {key: value for key, value in result.items() if key != "_meta"} == _tool_result()
        assert fake.requests.count("tools/call") == 1, "a lost receipt never justifies a replay"
    finally:
        fake.close()


def test_unknown_operation_raises_with_queryable_guidance(core_endpoint) -> None:
    from backend.diagnostics.dispatch_timing import dispatch_clock

    fake = _start_core(core_endpoint, {"tools/call": _snapshot("unknown")})
    try:
        client = UnityMcpCoreClient(core_endpoint[0], timeout_seconds=2)
        with dispatch_clock() as clock, pytest.raises(UnityMcpCoreConnectionError) as raised:
            client.call_tool(
                TOOL, {"outfitName": "Coat"},
                execution_context={"lane": "approved_write", "executionId": EXECUTION_ID},
            )
        error = raised.value
        assert getattr(error, "cause_code", "") == "unity_write_operation_unresolved"
        assert getattr(error, "details", {}).get("executionId") == EXECUTION_ID
        assert "jobWaits" not in clock.tool_timing()
    finally:
        fake.close()


@pytest.mark.parametrize(("recovery", "action"), [
    ({}, "read_live_target"),
    ({"id": "recovery-example"}, "query_receipt"),
])
def test_unresolved_write_guides_readback_when_no_recovery_record_exists(recovery, action):
    from backend.approval.transactions import _unresolved_write_guidance

    failure = {"errorCode": "unity_write_operation_unresolved", "commitState": "unknown"}
    guidance = _unresolved_write_guidance(failure, recovery)
    assert guidance["recoveryAction"] == action
    assert guidance["safeToRetry"] is False
    if recovery:
        assert guidance["recoveryToolCall"]["arguments"] == {"recoveryId": recovery["id"]}
    else:
        assert "recoveryToolCall" not in guidance


def test_lost_submission_and_unavailable_receipt_preserve_execution_id(core_endpoint):
    fake = _start_core(core_endpoint, {"tools/call": None, "server/write-operation": None})
    try:
        client = UnityMcpCoreClient(core_endpoint[0], timeout_seconds=2)
        with pytest.raises(UnityMcpCoreConnectionError) as raised:
            client.call_tool(
                TOOL, {"outfitName": "Coat"},
                execution_context={"lane": "approved_write", "executionId": EXECUTION_ID},
            )
        assert raised.value.cause_code == "unity_write_operation_unresolved"
        assert raised.value.details["executionId"] == EXECUTION_ID
        assert raised.value.details["commitState"] == "unknown"
        assert fake.requests.count("tools/call") == 1
        assert fake.requests.count("server/write-operation") == 1
    finally:
        fake.close()


@pytest.mark.parametrize("recover_transport_receipt", [False, True])
def test_blendshape_repair_gets_timeout_from_managed_transport(
    core_endpoint, monkeypatch, recover_transport_receipt,
):
    from approved_unity_execution import bind_approved_unity_execution, create_approved_unity_execution_plan
    from backend.unity import blendshape_repair
    import vrchat_blendshape_agent as agent

    project = core_endpoint[0]
    settings = SimpleNamespace(unity_project_path=project, unity_mcp_timeout_seconds=2, unity_mcp_retries=1)
    context = SimpleNamespace(settings=settings, avatar_path="Avatar")
    tool = "vrc_apply_blendshapes"
    arguments = {"avatarPath": "Avatar", "repair": {"jobId": JOB_ID, "scopeToken": "scope-1"}}
    plan = create_approved_unity_execution_plan({
        "lane": "approved_write", "approvalId": "approval-1", "checkpointId": "checkpoint-1",
        "targetTool": "apply-blendshapes", "projectRoot": str(project),
    }, [(tool, arguments)])
    execution_id = plan.diagnostic_context()["executionId"]
    original = {"schema": blendshape_repair.SCHEMA, "jobId": JOB_ID, "avatarPath": "Avatar"}
    observed = {
        **original, "status": "failed", "initialEditSucceeded": True, "runtimeFinding": "overwritten",
        "editReceipt": {"readbackVerified": True, "applied": [
            {"previousWeight": 100, "targetWeight": 0, "currentWeight": 0},
        ]},
        "frames": [{"weights": [{"weight": 100}]}],
    }
    terminal = {**_tool_result(), "structuredContent": {"success": True, "data": observed}}
    pending = {**_tool_result(), "structuredContent": {"success": True, "data": {**original, "status": "pending"}}}
    fake = _start_core(core_endpoint, {
        "tools/call": [_snapshot("queued", executionId=execution_id), terminal],
        "server/write-operation": [_snapshot("done", executionId=execution_id, toolName=tool, result=pending)
                                   if recover_transport_receipt else _snapshot("running", executionId=execution_id)],
    })
    receive = UnityMcpCoreClient._receive_modern_response

    def drop_queued_reply(client, connection, request_id):
        response = receive(client, connection, request_id)
        if response.get("schema") == SCHEMA and response["status"] == "queued":
            raise socket.timeout("Simulated timeout after the approved write was sent")
        return response

    monkeypatch.setattr(UnityMcpCoreClient, "_receive_modern_response", drop_queued_reply)
    monkeypatch.setattr(agent, "probe_unity_reload_dialog", lambda _: {})
    try:
        with bind_approved_unity_execution(plan):
            result = blendshape_repair.run_repair(
                agent.invoke_unity_mcp, context, {}, tool, arguments,
                lambda: pytest.fail("The original job's terminal receipt was available."),
            )
        assert fake.requests == ["tools/call", "server/write-operation", "tools/call"]
        assert result["editMessage"] == "超时但已确认写入"
        assert result["writeTimeoutRecovery"] == ("recovered" if recover_transport_receipt else "unresolved")
        assert result["committed"] is True and result["safeToRetry"] is False and not result["ok"]
        assert "未改住" in result["playMessage"]
        assert result["readback"]["frames"] == observed["frames"]
    finally:
        close_cached_core_connections(project)
        fake.close()

@pytest.mark.parametrize(("hint", "expected"), [
    (100, .1), (1, None), (5000, 2), (None, .5), ("bad", .5), (-1, .5),
    (float("nan"), .5), (float("inf"), .5), (True, .5),
])
def test_write_poll_delay_tracks_receipt(monkeypatch, hint, expected):
    import unity_mcp_core_client as core
    if expected is None:
        expected = core._QUEUED_STOP_INTERVAL
    client = object.__new__(UnityMcpCoreClient)
    client._connection = SimpleNamespace()
    client._timeout_seconds = 8
    clock = [0.]
    monkeypatch.setattr(core, "time", SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda delay: clock.__setitem__(0, clock[0] + delay),
    ))
    polls = []
    def poll(execution_id, job_id):
        polls.append((execution_id, job_id, clock[0]))
        return _snapshot("running") if len(polls) == 1 else _snapshot("done", toolName=TOOL, result=_tool_result())
    monkeypatch.setattr(client, "_query_write_operation", poll)
    assert client._await_write_operation(
        _snapshot("queued", retryAfterMs=hint), TOOL, {"executionId": EXECUTION_ID},
    ) == _tool_result()
    assert polls == [(EXECUTION_ID, JOB_ID, expected), (EXECUTION_ID, JOB_ID, expected + .5)]


def test_deadline_during_poll_wait_keeps_submitted_write_unknown(monkeypatch):
    import unity_mcp_core_client as core
    client = object.__new__(UnityMcpCoreClient)
    client._connection = SimpleNamespace()
    client._timeout_seconds = .02
    clock = [0.]
    monkeypatch.setattr(core, "time", SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda delay: clock.__setitem__(0, clock[0] + delay),
    ))
    monkeypatch.setattr(client, "_query_write_operation",
                        lambda execution_id, job_id: pytest.fail("polled past the deadline"))
    with pytest.raises(UnityMcpCoreConnectionError) as caught:
        client._await_write_operation(_snapshot("queued", retryAfterMs=100), TOOL, {"executionId": EXECUTION_ID})
    assert clock[0] == client._timeout_seconds
    assert caught.value.request_sent and caught.value.commit_state == "unknown"
    assert caught.value.details["safeToRetry"] is False
