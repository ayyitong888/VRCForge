from __future__ import annotations
from backend.context import assembly as context_assembly

import base64
import hashlib
import json
import os
import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest

from backend.host.gateway import AgentGateway
from unity_mcp_core_client import (
    MAX_FRAME_BYTES,
    MODERN_PROTOCOL_VERSION,
    TRANSPORT_SCHEMA,
    UnityMcpCoreClient,
    UnityMcpCoreError,
    _project_core_rw_lock,
    _queue_timeout_error,
    close_cached_core_connections,
    probe_unity_mcp_core_diagnostics,
)
from unity_mcp_tool_contract import (
    CORE_CONTRACT_UNKNOWN_CAUSE,
    CORE_IDENTITY,
    CORE_UPDATE_REQUIRED_CAUSE,
    EXPECTED_TOOL_COUNT,
    EXPECTED_TOOL_NAMES,
    HANDSHAKE_PROTOCOL,
    PLANNING_TOOL_NAMES,
    PREVIOUS_CORE_TOOL_CONTRACT_VERSION,
    PREVIOUS_CORE_TOOL_COUNT,
    PREVIOUS_CORE_TOOL_NAMES,
    PRODUCT_VERSION,
    READ_ONLY_TOOL_NAMES,
    SCAN_SCOPE_TOOL_NAMES,
    TOOL_CONTRACT_VERSION,
)


@pytest.mark.parametrize("invalid, cause_type", [
    ({1}, TypeError), ("\udcff", UnicodeEncodeError), (float("nan"), ValueError),
])
def test_invalid_request_frame_preserves_serialization_error_before_send(invalid, cause_type):
    connection = Mock(spec=socket.socket)

    with pytest.raises(UnityMcpCoreError, match="request is invalid") as caught:
        UnityMcpCoreClient._write_line(connection, {"invalid": invalid})

    failure = caught.value
    assert failure.cause_code == "unity_core_serialization_failed"
    assert isinstance(failure.__cause__, cause_type)
    assert failure.details == {
        "kind": failure.cause_code,
        "exceptionType": cause_type.__name__,
        "message": str(failure.__cause__),
    }
    connection.sendall.assert_not_called()


def test_internal_stop_ack_keeps_live_receipt_and_blocks_next_core_dispatch(core_files, tmp_path):
    from unity_mcp_core_client import (
        UnityMcpRuntimeStopped, bind_runtime_core_dispatch, bind_runtime_core_write_settlement,
        runtime_core_write_settlement,
    )

    project, descriptor_path, descriptor = core_files
    gateway = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit")
    owner = {"session_id": "session", "turn_id": "turn", "client_turn_id": "client"}
    state = gateway.runtime_sessions
    assert state.begin_turn(**owner)
    seen = []
    submitted = threading.Event()
    release = threading.Event()
    errors = []
    receipts = []
    cleanup = []

    def serve(connection, requests):
        discover = _read_line(connection)
        _write_line(connection, {"schema": TRANSPORT_SCHEMA, "message": {
            "jsonrpc": "2.0", "id": discover["message"]["id"], "result": _discovery_result(discover),
        }})
        try:
            request = _read_line(connection)["message"]
        except RuntimeError as exc:
            assert str(exc) == "connection closed"
            return
        requests.append(request)
        if request["method"] == "tools/call":
            if request["params"]["name"] == "vrc_set_property":
                submitted.set()
                assert release.wait(5)
            result = _successful_tool_result()
        else:
            result = {"schema": "vrcforge.write-operation.v1", "status": "done", "executionId": "submitted"}
        _write_line(connection, {"schema": TRANSPORT_SCHEMA, "message": {
            "jsonrpc": "2.0", "id": request["id"], "result": result,
        }})

    def run():
        try:
            with bind_runtime_core_dispatch(lambda **kwargs: state.admit_core_dispatch(
                **owner, **kwargs, write_settlement=runtime_core_write_settlement(),
            )):
                client = UnityMcpCoreClient(project, timeout_seconds=5)
                context = {"lane": "approved_write", "executionId": "submitted"}
                with bind_runtime_core_write_settlement():
                    receipts.append(client._request("tools/call", {"name": "vrc_set_property", "arguments": {}},
                                                    execution_context=context))
                    receipts.append(client._request("server/write-operation", {"executionId": "submitted"}))
                    receipts.append(client._request("tools/call", {"name": "vrc_get_property", "arguments": {}}))
                    receipts.append(client.call_tool("vrc_build_and_upload_avatar", {"jobId": "a" * 32},
                                                     execution_context={"lane": "app_avatar_upload_poll"}))
                    with pytest.raises(ValueError, match="exact jobId"):
                        client.call_tool("vrc_build_and_upload_avatar", {"jobId": "a" * 32, "uploadMode": "new"},
                                         execution_context={"lane": "app_avatar_upload_poll"})
                    with pytest.raises(UnityMcpRuntimeStopped):
                        client._request("tools/call", {"name": "vrc_set_property", "arguments": {}},
                                        execution_context={**context, "executionId": "must-not-send"})
                client._request("tools/call", {"name": "vrc_get_property", "arguments": {}})
        except Exception as exc:
            errors.append(exc)

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.settimeout(5)
    _write_descriptor(descriptor_path, descriptor, listener.getsockname()[1])
    server_errors = []

    def run_server():
        try:
            for _ in range(5):
                connection, _ = listener.accept()
                with connection:
                    connection.settimeout(5)
                    serve(connection, seen)
        except Exception as exc:
            server_errors.append(exc)

    server = threading.Thread(target=run_server, daemon=True)
    server.start()
    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    try:
        assert submitted.wait(2), errors
        acknowledged = gateway.turns.cancellation.request_runtime_cancel(owner, defer_cleanup=lambda *args, **kwargs: cleanup.append((args, kwargs)))
        assert acknowledged["dispatchStopped"] is True
        assert acknowledged["unityWriteMayHaveExecuted"] is True
        assert len(cleanup) == 1 and worker.is_alive()
        notified = gateway.runtime_runs.list_runs(notification_only=True)["runs"][0]
        assert notified["dispatchStopped"] is True
        assert notified["unityWriteMayHaveExecuted"] is True
        live = gateway.turns.cancellation.try_signal_owned_stop(owner, defer_cleanup=lambda *args: None)
        assert live["waitingForStep"] is True
    finally:
        release.set()
        worker.join(5)
        listener.close()
        server.join(5)
    assert not worker.is_alive() and not server.is_alive() and not server_errors
    assert len(receipts) == 4
    assert [(request["method"], request["params"].get("name")) for request in seen] == [
        ("tools/call", "vrc_set_property"), ("server/write-operation", None), ("tools/call", "vrc_get_property"),
        ("tools/call", "vrc_build_and_upload_avatar"),
    ]
    assert len(errors) == 1
    assert errors[0].cause_code == "runtime_core_dispatch_stopped"
    settled = gateway.turns.cancellation.try_signal_owned_stop(owner, defer_cleanup=lambda *args: None)
    assert settled["unityWriteMayHaveExecuted"] and not settled.get("waitingForStep")


def test_project_core_rw_lock_allows_concurrent_reads_and_times_out_queued_write(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    project.mkdir()
    read_barrier = threading.Barrier(10)
    read_errors: list[Exception] = []

    def concurrent_read() -> None:
        try:
            with _project_core_rw_lock(project, write=False, timeout_seconds=2.0):
                read_barrier.wait(2)
        except Exception as exc:  # pragma: no cover
            read_errors.append(exc)

    readers = [threading.Thread(target=concurrent_read) for _ in range(10)]
    for reader in readers:
        reader.start()
    for reader in readers:
        reader.join(3)
        assert not reader.is_alive()
    assert not read_errors

    writer_entered = threading.Event()
    writer_release = threading.Event()

    def hold_writer() -> None:
        with _project_core_rw_lock(project, write=True, timeout_seconds=2.0):
            writer_entered.set()
            writer_release.wait(2)

    holder = threading.Thread(target=hold_writer)
    holder.start()
    assert writer_entered.wait(2)
    started = time.monotonic()
    with pytest.raises(UnityMcpCoreError) as raised:
        with _project_core_rw_lock(project, write=True, timeout_seconds=0.05):
            pass
    assert time.monotonic() - started < 1.0
    assert raised.value.retryable is True
    assert raised.value.cause_code == "unity_core_queue_timeout"
    assert raised.value.status == "not_executed"
    assert raised.value.reason == "queue_timeout"
    assert raised.value.details["status"] == "not_executed"
    assert raised.value.details["reason"] == "queue_timeout"
    assert "what" in raised.value.details and "why" in raised.value.details and "next" in raised.value.details
    writer_release.set()
    holder.join(2)
    assert not holder.is_alive()


def test_a_queued_write_can_stop_while_reads_and_another_project_proceed(tmp_path):
    from unity_mcp_core_client import UnityMcpRuntimeStopped, bind_runtime_core_dispatch

    project = tmp_path / "First"
    other_project = tmp_path / "Second"
    project.mkdir()
    other_project.mkdir()
    queued = threading.Event()
    stopped = threading.Event()
    outcomes = []

    def admission(*, write, settlement_read):
        assert not write and not settlement_read
        queued.set()
        return not stopped.is_set()

    def queued_write():
        with bind_runtime_core_dispatch(admission):
            try:
                with _project_core_rw_lock(project, write=True, timeout_seconds=3):
                    outcomes.append("dispatched")
            except UnityMcpCoreError as error:
                outcomes.append(error)

    with _project_core_rw_lock(project, write=True, timeout_seconds=1):
        writer = threading.Thread(target=queued_write, daemon=True)
        writer.start()
        assert queued.wait(1)
        with _project_core_rw_lock(project, write=False, timeout_seconds=0.1):
            with _project_core_rw_lock(other_project, write=True, timeout_seconds=0.1):
                assert not outcomes
        stopped.set()
        writer.join(1)
        assert not writer.is_alive()

    assert len(outcomes) == 1 and isinstance(outcomes[0], UnityMcpRuntimeStopped)
    assert outcomes[0].request_sent is outcomes[0].mutation_started is outcomes[0].committed is False


def _read_line(connection: socket.socket) -> dict:
    value = bytearray()
    while True:
        character = connection.recv(1)
        if not character:
            raise RuntimeError("connection closed")
        if character == b"\n":
            return json.loads(bytes(value).decode("utf-8"))
        value.extend(character)


def _write_line(connection: socket.socket, payload: dict) -> None:
    connection.sendall(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n")


def _tool_entry(name: str) -> dict:
    is_read_only = name in READ_ONLY_TOOL_NAMES or name in SCAN_SCOPE_TOOL_NAMES
    return {
        "name": name,
        "description": (
            f"When to use: Use {name} for its exact project operation.\n"
            "When NOT to use: Do not use for unrelated or no-tool requests.\n"
            f"Negative example: Mention {name} without asking for project work."
        ),
        "inputSchema": {"type": "object"},
        "annotations": {"readOnlyHint": True} if is_read_only else {"destructiveHint": True},
        "_meta": {
            "permission": "ReadOnly" if is_read_only else "RequiresApproval",
            "whenToUse": "Use for the exact described project operation.",
            "doNotUse": "Do not use for general conversation or without explicit project intent.",
            "negativeExample": f"Mention {name} without asking for project work.",
            "exposureLayer": "planning" if name in PLANNING_TOOL_NAMES else "execution",
        },
    }


def _successful_tool_result() -> dict:
    return {
        "resultType": "complete",
        "content": [{"type": "text", "text": "ok"}],
        "structuredContent": {"success": True, "message": "ok"},
        "isError": False,
    }


class FakeCore:
    def __init__(self, handler):
        self._handler = handler
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(2)
        self._listener.settimeout(2)
        self.port = self._listener.getsockname()[1]
        self.seen = []
        self.error = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        try:
            connection, _ = self._listener.accept()
            with connection:
                connection.settimeout(2)
                self._handler(connection, self.seen)
        except Exception as error:
            self.error = error
        finally:
            self._listener.close()

    def close(self):
        self._thread.join(3)
        if self._thread.is_alive():
            self._listener.close()
            self._thread.join(1)
        assert not self._thread.is_alive(), "fake Core thread did not stop"
        if self.error:
            raise self.error


@pytest.fixture
def core_files(tmp_path: Path):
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
    return project, descriptor_dir / "mcp-core.json", descriptor


def _write_descriptor(path: Path, descriptor: dict, port: int) -> None:
    descriptor["port"] = port
    path.write_text(json.dumps(descriptor), encoding="utf-8")


def _discovery_result(discover: dict, *, tool_contract_version: str = TOOL_CONTRACT_VERSION) -> dict:
    binding = discover["message"]["params"]["_meta"]["io.vrcforge/projectBinding"]
    return {
        "resultType": "complete",
        "supportedVersions": [MODERN_PROTOCOL_VERSION],
        "coreIdentity": CORE_IDENTITY,
        "handshakeProtocol": HANDSHAKE_PROTOCOL,
        "productVersion": PRODUCT_VERSION,
        "toolContractVersion": tool_contract_version,
        "instanceId": binding["instanceId"],
        "projectId": binding["projectId"],
        "protocolRange": {
            "minimum": MODERN_PROTOCOL_VERSION,
            "maximum": MODERN_PROTOCOL_VERSION,
        },
    }


def _modern_handler(connection, seen):
    discover = _read_line(connection)
    seen.append(discover)
    _write_line(connection, {"schema": TRANSPORT_SCHEMA, "message": {"jsonrpc": "2.0", "id": 1, "result": _discovery_result(discover)}})
    request = _read_line(connection)
    seen.append(request)
    params = request["message"]["params"]
    if request["message"]["method"] == "tools/list":
        names = PLANNING_TOOL_NAMES if params.get("exposureLayer") == "planning" else EXPECTED_TOOL_NAMES
        result = {
            "resultType": "complete",
            "tools": [_tool_entry(name) for name in sorted(names)],
        }
    else:
        result = _successful_tool_result()
    _write_line(connection, {"schema": TRANSPORT_SCHEMA, "message": {"jsonrpc": "2.0", "id": request["message"]["id"], "result": result}})


def test_stop_cancels_a_submitted_queued_write_over_the_core_connection(core_files):
    from unity_mcp_core_client import bind_runtime_core_dispatch

    project, descriptor_path, descriptor = core_files
    stopped = threading.Event()
    execution_id = "queued-execution"
    job_id = "a" * 32
    snapshot = {"schema": "vrcforge.write-operation.v1", "executionId": execution_id, "jobId": job_id}

    def handler(connection, seen):
        def exchange(result):
            message = _read_line(connection)["message"]
            seen.append(message)
            _write_line(connection, {"schema": TRANSPORT_SCHEMA, "message": {
                "jsonrpc": "2.0", "id": message["id"], "result": result,
            }})

        discovery = _read_line(connection)
        _write_line(connection, {"schema": TRANSPORT_SCHEMA, "message": {
            "jsonrpc": "2.0", "id": discovery["message"]["id"],
            "result": {**_discovery_result(discovery), "supportsWriteOperationCancellation": True},
        }})
        exchange({**snapshot, "status": "queued", "retryAfterMs": 1500})
        stopped.set()
        exchange({**snapshot, "status": "failed", "toolName": "vrc_set_property", "result": {
            "resultType": "complete", "content": [{"type": "text", "text": "Queued write cancelled."}],
            "isError": True, "structuredContent": {
                "success": False, "errorCode": "cancelled_by_user", "status": "not_executed",
                "toolRoutingStarted": False, "mutationStarted": False, "committed": False,
            },
        }})

    server = FakeCore(handler)
    _write_descriptor(descriptor_path, descriptor, server.port)
    try:
        with bind_runtime_core_dispatch(lambda **_: not stopped.is_set()):
            receipt = UnityMcpCoreClient(project).call_tool(
                "vrc_set_property", {}, execution_context={"lane": "approved_write", "executionId": execution_id},
            )
    finally:
        server.close()

    assert [message["method"] for message in server.seen] == ["tools/call", "server/cancel-write-operation"]
    cancel = server.seen[-1]["params"]
    assert cancel["executionId"] == execution_id and cancel["jobId"] == job_id
    assert receipt["isError"] is True
    details = receipt["structuredContent"]
    assert details["errorCode"] == "cancelled_by_user" and details["status"] == "not_executed"
    assert details["toolRoutingStarted"] is details["mutationStarted"] is details["committed"] is False



@pytest.mark.parametrize("editor_state", ["modal", "progress", "stopped"])
def test_gameobject_read_reports_a_modal_waits_for_progress_and_honors_stop(core_files, monkeypatch, editor_state):
    from contextlib import nullcontext

    from backend.host import composition as host
    import unity_editor_window_probe as windows
    import unity_mcp_core_client as core
    from agent_task_loop import _bounded_outcome
    from tests.test_unity_mcp_core_routing import _settings

    project, descriptor_path, descriptor = core_files
    project_pid = descriptor["processId"]
    controls = [
        {"className": "Static", "text": "Face tracking addon installed."},
        {"className": "Button", "text": "OK", "windowHandle": 18, "parentWindow": 17,
         "visible": True, "enabled": True, "buttonStyle": 0},
    ]
    if editor_state == "progress":
        controls.append({"className": "msctls_progress32", "text": ""})
    monkeypatch.setattr(windows, "resolve_unity_project_process_id", lambda root: project_pid)
    observed = threading.Event()

    def enumerate_windows(pid):
        assert pid == project_pid
        observed.set()
        return [{"className": "#32770", "title": "Done", "windowHandle": 17,
                 "visible": True, "enabled": True, "controls": controls}]

    def serve(connection, seen):
        discovery = _read_line(connection)
        _write_line(connection, {"schema": TRANSPORT_SCHEMA, "message": {
            "jsonrpc": "2.0", "id": 1, "result": _discovery_result(discovery),
        }})
        request = _read_line(connection)["message"]
        seen.append(request)
        if editor_state == "progress":
            assert observed.wait(1)
            time.sleep(0.15)
            _write_line(connection, {"schema": TRANSPORT_SCHEMA, "message": {
                "jsonrpc": "2.0", "id": request["id"], "result": _successful_tool_result(),
            }})
        else:
            assert connection.recv(1) == b""

    import vrchat_blendshape_agent as bridge
    monkeypatch.setattr(bridge, "probe_unity_reload_dialog", lambda _: {})
    monkeypatch.setattr(windows, "_enumerate_process_windows", enumerate_windows)
    monkeypatch.setattr(core, "_EDITOR_WAIT_PROBE_INTERVAL", 0.04, raising=False)
    settings = _settings(project)
    settings.unity_mcp_timeout_seconds = 1
    monkeypatch.setattr(host, "load_dashboard_settings", lambda _: settings)
    server = FakeCore(serve)
    _write_descriptor(descriptor_path, descriptor, server.port)
    started = time.monotonic()
    tool = "vrcforge_get_gameobject"
    admissions = iter([True, False])

    def admit(*, write, settlement_read):
        assert not write and not settlement_read
        return next(admissions)

    try:
        scope = core.bind_runtime_core_dispatch(admit) if editor_state == "stopped" else nullcontext()
        with scope, core.bind_runtime_core_write_settlement():
            receipt = host.AGENT_GATEWAY.runtime_skills.execute(
                tool, {"projectPath": str(project), "gameObjectPath": "Main Camera"}, "modal-regression",
            )
        elapsed = time.monotonic() - started
    finally:
        server.close()
    assert len(server.seen) == 1
    if editor_state == "progress":
        assert receipt["status"] == "executed", receipt
        assert observed.is_set()
    elif editor_state == "stopped":
        assert receipt["outcome"]["error"]["code"] == core.UnityMcpRuntimeStopped.cause_code
        assert receipt["errorDetails"]["details"]["requestSent"] is True
        assert not observed.is_set()
    else:
        assert elapsed < 0.9
        assert receipt["outcome"]["error"]["code"] == "unity_editor_dialog_waiting"
        editor_wait = receipt["outcome"]["diagnostics"]["editorWait"]
        assert editor_wait["dialog"]["buttons"][0]["text"] == "OK"
        message = context_assembly.complete_model_information(host.RUNTIME_PLANNER.projection, {
            "tool": tool, "outcome": _bounded_outcome(receipt["outcome"]),
        })
        assert "Face tracking addon installed." in message
        assert '"text":"OK"' in message
        assert "exact interaction is authorized" in message


def test_modern_default_discovers_and_sends_metadata_and_bearer_every_request(core_files):
    project, descriptor_path, descriptor = core_files
    server = FakeCore(_modern_handler)
    _write_descriptor(descriptor_path, descriptor, server.port)
    try:
        assert [tool["name"] for tool in UnityMcpCoreClient(project).list_tools()] == sorted(PLANNING_TOOL_NAMES)
    finally:
        server.close()
    assert [item["message"]["method"] for item in server.seen] == ["server/discover", "tools/list"]
    for envelope in server.seen:
        assert envelope["authorization"] == "Bearer " + descriptor["authToken"]
        metadata = envelope["message"]["params"]["_meta"]
        assert metadata["io.modelcontextprotocol/protocolVersion"] == MODERN_PROTOCOL_VERSION
        assert metadata["io.modelcontextprotocol/clientCapabilities"] == {}
        assert metadata["io.modelcontextprotocol/clientInfo"] == {
            "name": "VRCForge FastAPI",
            "version": PRODUCT_VERSION,
        }
        assert metadata["io.vrcforge/projectBinding"] == {
            "projectId": descriptor["projectId"],
            "instanceId": descriptor["instanceId"],
        }
    assert server.seen[1]["message"]["params"]["exposureLayer"] == "planning"


def test_pre_handshake_diagnostics_returns_compiled_identity_and_compile_failure(core_files):
    project, descriptor_path, descriptor = core_files

    def diagnostic_handler(connection, seen):
        core_info = _read_line(connection)
        seen.append(core_info)
        _write_line(
            connection,
            {
                "schema": TRANSPORT_SCHEMA,
                "message": {
                    "jsonrpc": "2.0",
                    "id": 0,
                    "result": {
                        "schema": "vrcforge.core_info.v1",
                        "coreIdentity": CORE_IDENTITY,
                        "coreVersion": "1.7.7",
                        "versionSource": "compiled_constant",
                        "protocolRange": {
                            "minimum": "2026-01-26",
                            "maximum": "2026-01-26",
                        },
                        "toolContractVersion": "68",
                        "instanceId": descriptor["instanceId"],
                        "projectId": descriptor["projectId"],
                        "projectIdSource": "normalized_project_path_sha256",
                        "compileSnapshot": {
                            "isCompiling": False,
                            "captureComplete": True,
                            "errorCount": 1,
                            "warningCount": 0,
                            "capturedAt": "2026-08-22T00:00:01+00:00",
                            "errors": [{"message": "error CS0165"}],
                            "warnings": [],
                        },
                    },
                },
            },
        )
        discover = _read_line(connection)
        seen.append(discover)
        _write_line(
            connection,
            {
                "schema": TRANSPORT_SCHEMA,
                "message": {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "error": {
                        "code": -32022,
                        "message": "No compatible MCP protocol version was negotiated.",
                    },
                },
            },
        )

    server = FakeCore(diagnostic_handler)
    _write_descriptor(descriptor_path, descriptor, server.port)
    try:
        result = probe_unity_mcp_core_diagnostics(project)
    finally:
        server.close()

    assert [entry["message"]["method"] for entry in server.seen] == [
        "server/core-info",
        "server/discover",
    ]
    assert all(entry["authorization"] == "Bearer " + descriptor["authToken"] for entry in server.seen)
    assert result["coreInfo"]["coreVersion"] == "1.7.7"
    assert result["coreInfo"]["versionSource"] == "compiled_constant"
    assert result["compileResult"]["structuredContent"]["data"]["errorCount"] == 1
    assert result["handshakeError"]["code"] == -32022


@pytest.mark.parametrize("mismatch", [None, "projectId", "instanceId"])
def test_diagnostic_read_requires_discovery_to_confirm_the_binding(core_files, mismatch):
    project, descriptor_path, descriptor = core_files

    def diagnostic_handler(connection, seen):
        def request_and_reply(result):
            request = _read_line(connection)
            seen.append(request)
            assert request["authorization"] == "Bearer " + descriptor["authToken"]
            message = request["message"]
            _write_line(connection, {"schema": TRANSPORT_SCHEMA, "message": {
                "jsonrpc": "2.0", "id": message["id"], "result": result,
            }})

        binding = {key: descriptor[key] for key in ("projectId", "instanceId")}
        request_and_reply({"schema": "vrcforge.core_info.v1", **binding})
        if mismatch:
            binding[mismatch] = "different"
        request_and_reply(binding)
        if not mismatch:
            request_and_reply(_successful_tool_result())

    server = FakeCore(diagnostic_handler)
    _write_descriptor(descriptor_path, descriptor, server.port)
    try:
        result = probe_unity_mcp_core_diagnostics(project)
    finally:
        server.close()

    methods = [entry["message"]["method"] for entry in server.seen]
    assert result["handshakeVerified"] is (mismatch is None)
    assert result["compileReplyReceived"] is (mismatch is None)
    assert methods[:2] == ["server/core-info", "server/discover"]
    assert methods[2:] == ([] if mismatch else ["tools/call"])
    assert bool(result["handshakeError"]) is (mismatch is not None)


def test_probe_diagnostics_preserves_structured_retryable_queue_timeout(monkeypatch, core_files):
    project, descriptor_path, descriptor = core_files
    _write_descriptor(descriptor_path, descriptor, 1)

    @contextmanager
    def busy_slot(*_args, **_kwargs):
        raise _queue_timeout_error(project.resolve(), write=False, timeout_seconds=0.25)
        yield

    monkeypatch.setattr("unity_mcp_core_client._project_core_rw_lock", busy_slot)
    result = probe_unity_mcp_core_diagnostics(project)

    assert result["transportErrorCauseCode"] == "unity_core_queue_timeout"
    assert result["transportErrorRetryable"] is True
    assert result["transportErrorDetails"]["status"] == "not_executed"
    assert result["transportErrorDetails"]["reason"] == "queue_timeout"


def test_execution_exposure_returns_the_exact_fixed_64(core_files):
    project, descriptor_path, descriptor = core_files
    server = FakeCore(_modern_handler)
    _write_descriptor(descriptor_path, descriptor, server.port)
    try:
        tools = UnityMcpCoreClient(project).list_tools(exposure_layer="execution")
        assert [tool["name"] for tool in tools] == sorted(EXPECTED_TOOL_NAMES)
    finally:
        server.close()
    assert server.seen[1]["message"]["params"]["exposureLayer"] == "execution"


def test_core_info_binds_product_version_without_listing_tools(core_files):
    project, descriptor_path, descriptor = core_files

    def core_info_handler(connection, seen):
        discover = _read_line(connection)
        seen.append(discover)
        _write_line(connection, {
            "schema": TRANSPORT_SCHEMA,
            "message": {"jsonrpc": "2.0", "id": 1, "result": _discovery_result(discover)},
        })
        request = _read_line(connection)
        seen.append(request)
        _write_line(connection, {
            "schema": TRANSPORT_SCHEMA,
            "message": {
                "jsonrpc": "2.0",
                "id": request["message"]["id"],
                "result": {
                    "schema": "vrcforge.core_info.v1",
                    "coreIdentity": CORE_IDENTITY,
                    "coreVersion": PRODUCT_VERSION,
                    "versionSource": "compiled_constant",
                    "instanceId": descriptor["instanceId"],
                    "projectId": descriptor["projectId"],
                    "resultType": "complete",
                },
            },
        })

    server = FakeCore(core_info_handler)
    _write_descriptor(descriptor_path, descriptor, server.port)
    try:
        info = UnityMcpCoreClient(project).core_info()
    finally:
        server.close()

    assert info["coreVersion"] == PRODUCT_VERSION
    assert [entry["message"]["method"] for entry in server.seen] == [
        "server/discover",
        "server/core-info",
    ]


@pytest.mark.parametrize("different", [None, "projectPath", "projectId", "instanceId"])
def test_pairing_uses_descriptor_binding_and_protocol_instead_of_release(core_files, different):
    project, descriptor_path, descriptor = core_files
    alias = project.parent / "ProjectAlias"
    if os.name == "nt":
        from _winapi import CreateJunction
        CreateJunction(str(project), str(alias))
    else:
        alias.symlink_to(project, target_is_directory=True)
    descriptor.update({
        "projectId": "opaque-editor-project",
        "projectIdSource": "editor_descriptor",
        "executionPolicy": "read-direct-app-approved-writes",
        "productVersion": "0.0.0",
        "projectPath": str(alias) + os.sep,
    })

    def handler(connection, seen):
        discover = _read_line(connection)
        seen.append(discover)
        result = {
            **_discovery_result(discover), "projectPath": str(project), "productVersion": "0.0.0",
            "sessionResumed": True,
        }
        if different:
            result[different] = str(project.parent / "Another") if different == "projectPath" else "wrong-id"
        _write_line(connection, {
            "schema": TRANSPORT_SCHEMA,
            "message": {"jsonrpc": "2.0", "id": 1, "result": result},
        })
        if different:
            return
        request = _read_line(connection)
        seen.append(request)
        _write_line(connection, {
            "schema": TRANSPORT_SCHEMA,
            "message": {
                "jsonrpc": "2.0",
                "id": request["message"]["id"],
                "result": {
                    "schema": "vrcforge.core_info.v1",
                    "coreIdentity": CORE_IDENTITY,
                    "coreVersion": "0.0.0",
                    "versionSource": "compiled_constant",
                    "instanceId": descriptor["instanceId"],
                    "projectId": descriptor["projectId"],
                    "projectPath": str(project),
                    "toolCount": 999,
                    "resultType": "complete",
                },
            },
        })
        tool_request = _read_line(connection)
        seen.append(tool_request)
        _write_line(connection, {
            "schema": TRANSPORT_SCHEMA,
            "message": {"jsonrpc": "2.0", "id": tool_request["message"]["id"], "result": _successful_tool_result()},
        })

    server = FakeCore(handler)
    _write_descriptor(descriptor_path, descriptor, server.port)
    try:
        if different:
            with pytest.raises(UnityMcpCoreError, match="modern discovery failed"):
                UnityMcpCoreClient(project).core_info()
        else:
            client = UnityMcpCoreClient(alias)
            info = client.core_info()
            assert info["coreVersion"] == "0.0.0"
            assert info["projectId"] == descriptor["projectId"]
            original = {"projectPath": str(project), "expectedProjectPath": str(project.parent / "Another")}
            assert client.call_tool("vrc_get_property", original)["isError"] is False
            assert original["projectPath"] == str(project)
            assert server.seen[-1]["message"]["params"]["arguments"] == {
                **original, "projectPath": descriptor["projectPath"],
            }
    finally:
        server.close()

    assert [entry["message"]["method"] for entry in server.seen] == ["server/discover"] + (
        [] if different else ["server/core-info", "tools/call"]
    )


@pytest.mark.parametrize("entry", ["preview", "write_preparation"])
def test_scene_copy_203_reports_breaking_upgrade_before_dispatch(core_files, monkeypatch, entry):
    from backend.host import composition
    from backend.unity import asset_previews, write_previews
    from test_scene_asset_duplicate import wrapper
    import vrchat_blendshape_agent as agent

    project, descriptor_path, descriptor = core_files
    (project / "Assets").mkdir()
    descriptor["toolContractVersion"] = "203"
    settings = Mock(unity_project_path=str(project), unity_mcp_retries=1, unity_mcp_timeout_seconds=3)
    monkeypatch.setattr(asset_previews, "load_dashboard_settings", lambda _: settings)
    monkeypatch.setattr(agent, "probe_unity_reload_dialog", lambda _: {})

    def handler(connection, seen):
        discover = _read_line(connection)
        seen.append(discover["message"]["method"])
        _write_line(connection, {"schema": TRANSPORT_SCHEMA, "message": {
            "jsonrpc": "2.0", "id": discover["message"]["id"],
            "result": _discovery_result(discover, tool_contract_version="203"),
        }})
        try:
            seen.append(_read_line(connection)["message"]["method"])
        except RuntimeError as exc:
            assert "connection closed" in str(exc)

    server = FakeCore(handler)
    _write_descriptor(descriptor_path, descriptor, server.port)
    request = dict(wrapper(), projectPath=str(project))
    try:
        if entry == "preview":
            receipt = composition.AGENT_GATEWAY._tools["vrcforge_preview_scene_asset_duplicate"].handler(request)
        else:
            write = composition.AGENT_GATEWAY._write_handlers["vrcforge_duplicate_scene_asset"]
            with pytest.raises(write_previews.AgentGatewayError) as rejected:
                write.request_preparer(request, None)
            receipt = rejected.value.details
    finally:
        server.close()
    assert server.seen == ["server/discover"]
    assert receipt["errorCode"] == CORE_UPDATE_REQUIRED_CAUSE
    assert "破坏性升级" in receipt["error"] and "同步更新" in receipt["error"]
    assert receipt["mutationStarted"] is False and receipt["commitState"] == "not_started"


def test_previous_core_contract_exposes_compiled_identity_but_does_not_execute(core_files):
    project, descriptor_path, descriptor = core_files
    descriptor["toolCount"] = PREVIOUS_CORE_TOOL_COUNT
    descriptor["toolContractVersion"] = PREVIOUS_CORE_TOOL_CONTRACT_VERSION

    def handler(connection, seen):
        discover = _read_line(connection)
        seen.append(discover["message"]["method"])
        _write_line(connection, {"schema": TRANSPORT_SCHEMA, "message": {
            "jsonrpc": "2.0", "id": discover["message"]["id"],
            "result": _discovery_result(discover, tool_contract_version=PREVIOUS_CORE_TOOL_CONTRACT_VERSION),
        }})
        request = _read_line(connection)["message"]
        seen.append(request["method"])
        _write_line(connection, {"schema": TRANSPORT_SCHEMA, "message": {
            "jsonrpc": "2.0", "id": request["id"], "result": {
                "schema": "vrcforge.core_info.v1", "resultType": "complete",
                "coreIdentity": CORE_IDENTITY, "versionSource": "compiled_constant", "coreVersion": PRODUCT_VERSION,
                "toolContractVersion": PREVIOUS_CORE_TOOL_CONTRACT_VERSION,
                "projectId": descriptor["projectId"], "instanceId": descriptor["instanceId"],
                "projectPath": str(project),
            },
        }})
        with pytest.raises(RuntimeError, match="connection closed"):
            _read_line(connection)

    server = FakeCore(handler)
    _write_descriptor(descriptor_path, descriptor, server.port)
    try:
        client = UnityMcpCoreClient(project)
        assert client.core_info()["toolContractVersion"] == PREVIOUS_CORE_TOOL_CONTRACT_VERSION
        assert "vrc_get_property" in PREVIOUS_CORE_TOOL_NAMES
        with pytest.raises(UnityMcpCoreError) as stopped:
            client.call_tool("vrc_get_property", {})
        assert stopped.value.cause_code == CORE_UPDATE_REQUIRED_CAUSE
        assert stopped.value.status == "not_executed" and stopped.value.request_sent is False
    finally:
        server.close()
    assert server.seen == ["server/discover", "server/core-info"]


@pytest.mark.parametrize(("reported", "described", "cause"), [
    (None, None, CORE_CONTRACT_UNKNOWN_CAUSE),
    ("", "", CORE_CONTRACT_UNKNOWN_CAUSE),
    ("not-a-revision", TOOL_CONTRACT_VERSION, CORE_CONTRACT_UNKNOWN_CAUSE),
    (True, TOOL_CONTRACT_VERSION, CORE_CONTRACT_UNKNOWN_CAUSE),
    (False, TOOL_CONTRACT_VERSION, CORE_CONTRACT_UNKNOWN_CAUSE),
    ("", "198", CORE_UPDATE_REQUIRED_CAUSE),
])
def test_unverified_core_contract_keeps_diagnostics_but_blocks_business(core_files, reported, described, cause):
    project, descriptor_path, descriptor = core_files
    descriptor.pop("toolContractVersion")
    if described is not None:
        descriptor["toolContractVersion"] = described

    def handler(connection, seen):
        discover = _read_line(connection)
        seen.append(discover["message"]["method"])
        discovery = _discovery_result(discover)
        discovery.pop("toolContractVersion")
        if reported is not None:
            discovery["toolContractVersion"] = reported
        _write_line(connection, {"schema": TRANSPORT_SCHEMA, "message": {
            "jsonrpc": "2.0", "id": discover["message"]["id"], "result": discovery,
        }})
        request = _read_line(connection)["message"]
        seen.append(request["method"])
        _write_line(connection, {"schema": TRANSPORT_SCHEMA, "message": {
            "jsonrpc": "2.0", "id": request["id"], "result": {
                "schema": "vrcforge.core_info.v1", "resultType": "complete",
                "coreIdentity": CORE_IDENTITY, "versionSource": "compiled_constant", "coreVersion": PRODUCT_VERSION,
                "toolContractVersion": reported, "projectId": descriptor["projectId"],
                "instanceId": descriptor["instanceId"], "projectPath": str(project),
            },
        }})
        with pytest.raises(RuntimeError, match="connection closed"):
            _read_line(connection)

    server = FakeCore(handler)
    _write_descriptor(descriptor_path, descriptor, server.port)
    try:
        client = UnityMcpCoreClient(project)
        assert client.core_info()["versionSource"] == "compiled_constant"
        with pytest.raises(UnityMcpCoreError) as stopped:
            client.call_tool("vrc_get_property", {})
        assert stopped.value.cause_code == cause
        assert stopped.value.request_sent is False
    finally:
        server.close()
    assert server.seen == ["server/discover", "server/core-info"]


@pytest.mark.parametrize("exposure_layer", ["execution", "planning"])
@pytest.mark.parametrize("truncate", [False, True])
def test_core_190_catalogue_requires_upgrade_regardless_of_advertised_count(core_files, exposure_layer, truncate):
    fixture = json.loads(
        (Path(__file__).parent / "fixtures" / "core_contract_190.json").read_text(encoding="utf-8")
    )
    names = fixture["toolNames"]
    version = fixture["toolContractVersion"]
    # The archived list contains the publicly exposed tools. The Editor's
    # descriptor counts the two backend scan-scope tools as well.
    advertised = sorted([*names, *SCAN_SCOPE_TOOL_NAMES])
    def handler(connection, seen):
        discover = _read_line(connection)
        seen.append(discover)
        _write_line(connection, {"schema": TRANSPORT_SCHEMA, "message": {
            "jsonrpc": "2.0", "id": 1,
            "result": _discovery_result(discover, tool_contract_version=version),
        }})
        with pytest.raises(RuntimeError, match="connection closed"):
            _read_line(connection)

    project, descriptor_path, descriptor = core_files
    descriptor.update(toolCount=len(advertised) - truncate, toolContractVersion=version)
    server = FakeCore(handler)
    _write_descriptor(descriptor_path, descriptor, server.port)
    try:
        client = UnityMcpCoreClient(project)
        with pytest.raises(UnityMcpCoreError) as stopped:
            client.list_tools(exposure_layer=exposure_layer)
        assert stopped.value.cause_code == CORE_UPDATE_REQUIRED_CAUSE
        assert stopped.value.details["toolContractVersion"] == "190"
    finally:
        server.close()


@pytest.mark.parametrize("lane", ["external_mcp_write", "approved_write"])
def test_modern_call_omits_execution_target_meta_envelope(core_files, lane):
    from operation_context import bind_operation_context

    project, descriptor_path, descriptor = core_files
    server = FakeCore(_modern_handler)
    _write_descriptor(descriptor_path, descriptor, server.port)
    target = {"schema": "vrcforge.execution_target.v1", "scope": "project",
              "project": {"root": str(project), "projectId": descriptor["projectId"]}}
    context = {"lane": lane, "executionTarget": target}
    try:
        with bind_operation_context("fixture-operation", target):
            UnityMcpCoreClient(project).call_tool("vrc_write", {}, execution_context=context)
    finally:
        server.close()
    metadata = server.seen[1]["message"]["params"]["_meta"]
    assert metadata["io.vrcforge/toolContractVersion"] == TOOL_CONTRACT_VERSION
    assert metadata["io.vrcforge/approvedExecution"]["executionTarget"] == target
    assert "executionTargetDigest" not in metadata["io.vrcforge/approvedExecution"]
    assert metadata["io.vrcforge/operationId"] == "fixture-operation"
    assert "io.vrcforge/executionTarget" not in metadata
    assert "io.vrcforge/executionTargetDigest" not in metadata


@pytest.mark.parametrize("preserved_binding", [False, True])
def test_modern_call_keeps_execution_context_out_of_arguments(core_files, preserved_binding):
    project, descriptor_path, descriptor = core_files
    server = FakeCore(_modern_handler)
    _write_descriptor(descriptor_path, descriptor, server.port)
    explicit = {"projectId": "explicit-opaque-id", "instanceId": "explicit-instance"} if preserved_binding else {}
    try:
        result = UnityMcpCoreClient(project).call_tool(
            "vrc_write", {"value": "汉字"}, execution_context={"approvalId": "a1", **explicit},
        )
        assert result["content"][0]["text"] == "ok"
    finally:
        server.close()
    params = server.seen[1]["message"]["params"]
    assert params["arguments"] == {"value": "汉字"}
    approved = params["_meta"]["io.vrcforge/approvedExecution"]
    assert approved["approvalId"] == "a1"
    assert approved["clientProcessId"] == os.getpid()
    assert approved["projectId"] == explicit.get("projectId", descriptor["projectId"])
    assert approved["instanceId"] == explicit.get("instanceId", descriptor["instanceId"])
    audit = result["_meta"]["io.vrcforge/callAudit"]
    assert audit["requestId"] == server.seen[1]["message"]["id"]
    assert audit["toolName"] == "vrc_write"
    assert audit["argumentKeys"] == ["value"]
    assert "inputSha256" not in audit
    assert audit["resultSummary"] == "complete"
    assert audit["durationMs"] >= 0


def test_agent_gateway_persists_outer_to_core_request_trace_when_handler_strips_meta(
    core_files, tmp_path: Path
):
    project, descriptor_path, descriptor = core_files
    server = FakeCore(_modern_handler)
    _write_descriptor(descriptor_path, descriptor, server.port)
    gateway = AgentGateway(tmp_path / "config" / "agent_gateway.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)

    def stripped_handler(_params):
        result = UnityMcpCoreClient(project).call_tool("vrc_write", {"value": "trace"})
        return {"ok": result["structuredContent"]["success"]}

    gateway.register_tool(
        "vrcforge_trace_fixture",
        (
            "When to use: Trace one Core call.\n"
            "When NOT to use: Do not use outside this request-correlation fixture.\n"
            "Negative example: Do not use for unrelated project operations."
        ),
        "read/debug",
        stripped_handler,
        write=False,
    )
    try:
        outcome = gateway.tool_calls.call_tool("vrcforge_trace_fixture", {}, agent_name="trace-test")
    finally:
        server.close()

    assert outcome["result"] == {"ok": True}
    trace = outcome["requestTrace"]
    assert trace["gatewayRequestId"] == outcome["requestId"]
    assert len(trace["unityCoreCallAudits"]) == 1
    core_audit = trace["unityCoreCallAudits"][0]
    assert core_audit["requestId"] == server.seen[1]["message"]["id"]
    assert core_audit["toolName"] == "vrc_write"
    assert core_audit["argumentKeys"] == ["value"]
    assert "inputSha256" not in core_audit

    persisted = [
        json.loads(line)
        for line in gateway.audit.path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    tool_event = next(event for event in persisted if event.get("event") == "tool_call")
    assert tool_event["requestId"] == outcome["requestId"]
    assert tool_event["requestTrace"] == trace


@pytest.mark.parametrize(
    ("failure_kind", "expected_error_class"),
    [("transport", "TimeoutError"), ("validation", "UnityMcpCoreError")],
)
def test_agent_gateway_persists_outer_to_core_request_trace_on_core_failure(
    core_files, tmp_path: Path, monkeypatch, failure_kind: str, expected_error_class: str
):
    project, descriptor_path, descriptor = core_files
    _write_descriptor(descriptor_path, descriptor, 1)
    client = UnityMcpCoreClient(project)
    seen: dict[str, int] = {}

    def failing_request(*_args, **kwargs):
        seen["requestId"] = kwargs["request_id"]
        if failure_kind == "transport":
            raise TimeoutError("fixture transport timeout")
        return {"resultType": "complete", "content": []}

    monkeypatch.setattr(client, "_request", failing_request)
    gateway = AgentGateway(tmp_path / "config" / "agent_gateway.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)

    def failing_handler(_params):
        return client.call_tool("vrc_write", {"value": "trace"})

    gateway.register_tool(
        "vrcforge_failure_trace_fixture",
        (
            "When to use: Trace one failing Core call.\n"
            "When NOT to use: Do not use outside this request-correlation fixture.\n"
            "Negative example: Do not use for unrelated project operations."
        ),
        "read/debug",
        failing_handler,
        write=False,
    )

    outcome = gateway.tool_calls.call_tool("vrcforge_failure_trace_fixture", {}, agent_name="trace-test")

    assert outcome["status"] == "failed"
    trace = outcome["requestTrace"]
    assert trace["gatewayRequestId"] == outcome["requestId"]
    assert len(trace["unityCoreCallAudits"]) == 1
    core_audit = trace["unityCoreCallAudits"][0]
    assert core_audit["requestId"] == seen["requestId"]
    assert core_audit["toolName"] == "vrc_write"
    assert core_audit["argumentKeys"] == ["value"]
    assert "inputSha256" not in core_audit
    assert core_audit["resultSummary"] == "error"
    assert core_audit["errorClass"] == expected_error_class

    persisted = [
        json.loads(line)
        for line in gateway.audit.path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    tool_event = next(event for event in persisted if event.get("event") == "tool_call")
    assert tool_event["status"] == "error"
    assert tool_event["requestId"] == outcome["requestId"]
    assert tool_event["requestTrace"] == trace


@pytest.mark.parametrize("result", [
    {"resultType": "complete", "content": [{"type": "text", "text": "ok"}]},
    {"resultType": "complete", "content": [], "structuredContent": {"success": True}, "isError": False},
    {"resultType": "complete", "content": [{"type": "text", "text": "  "}], "structuredContent": {"success": True}, "isError": False},
    {"resultType": "complete", "content": [{"type": "text", "text": "ok"}], "isError": False},
    {"resultType": "complete", "content": [{"type": "text", "text": "ok"}], "structuredContent": {"success": False}, "isError": False},
    {"resultType": "complete", "content": [{"type": "text", "text": "bad"}], "structuredContent": {"success": True}, "isError": True},
])
def test_call_rejects_malformed_or_inconsistent_tool_results(core_files, monkeypatch, result):
    project, descriptor_path, descriptor = core_files
    _write_descriptor(descriptor_path, descriptor, 1)
    client = UnityMcpCoreClient(project)
    monkeypatch.setattr(client, "_request", lambda *_args, **_kwargs: result)

    with pytest.raises(UnityMcpCoreError, match="invalid tool result"):
        client.call_tool("vrc_get_compile_errors", {})


def test_call_accepts_transport_tool_error_without_structured_content(core_files, monkeypatch):
    project, descriptor_path, descriptor = core_files
    _write_descriptor(descriptor_path, descriptor, 1)
    client = UnityMcpCoreClient(project)
    monkeypatch.setattr(client, "_request", lambda *_args, **_kwargs: {
        "resultType": "complete",
        "content": [{"type": "text", "text": "rejected"}],
        "isError": True,
    })

    result = client.call_tool("vrc_get_compile_errors", {})

    assert result["isError"] is True
    assert result["_meta"]["io.vrcforge/callAudit"]["resultSummary"] == "error"


def test_setup_outfit_poll_lane_requires_exact_job_id_shape(core_files, monkeypatch):
    project, descriptor_path, descriptor = core_files
    _write_descriptor(descriptor_path, descriptor, 1)
    client = UnityMcpCoreClient(project)
    monkeypatch.setattr(client, "_request", lambda *_args, **_kwargs: _successful_tool_result())
    context = {"lane": "app_setup_outfit_poll"}

    for name, arguments in (
        ("vrc_setup_outfit", {}),
        ("vrc_setup_outfit", {"jobId": "a" * 32, "avatarPath": "Avatar"}),
        ("vrc_setup_outfit", {"jobId": "not-a-guid"}),
        ("vrc_create_gameobject", {"jobId": "a" * 32}),
    ):
        with pytest.raises(ValueError, match="exact jobId"):
            client.call_tool(name, arguments, execution_context=context)

    result = client.call_tool(
        "vrc_setup_outfit",
        {"jobId": "a" * 32},
        execution_context=context,
    )
    assert result["resultType"] == "complete"
    assert result["_meta"]["io.vrcforge/callAudit"]["resultSummary"] == "complete"


def test_unitypackage_import_poll_lane_requires_exact_job_id_shape(core_files, monkeypatch):
    project, descriptor_path, descriptor = core_files
    _write_descriptor(descriptor_path, descriptor, 1)
    client = UnityMcpCoreClient(project)
    monkeypatch.setattr(client, "_request", lambda *_args, **_kwargs: _successful_tool_result())
    context = {"lane": "app_unitypackage_import_poll"}

    for name, arguments in (
        ("vrc_import_unitypackage", {}),
        ("vrc_import_unitypackage", {"jobId": "a" * 32, "projectPath": "x"}),
        ("vrc_import_unitypackage", {"jobId": "not-a-guid"}),
        ("vrc_setup_outfit", {"jobId": "a" * 32}),
    ):
        with pytest.raises(ValueError, match="exact jobId"):
            client.call_tool(name, arguments, execution_context=context)

    result = client.call_tool(
        "vrc_import_unitypackage",
        {"jobId": "a" * 32},
        execution_context=context,
    )
    assert result["resultType"] == "complete"
    assert result["_meta"]["io.vrcforge/callAudit"]["resultSummary"] == "complete"


def test_build_test_poll_lane_requires_exact_job_id_shape(core_files, monkeypatch):
    project, descriptor_path, descriptor = core_files
    _write_descriptor(descriptor_path, descriptor, 1)
    client = UnityMcpCoreClient(project)
    monkeypatch.setattr(client, "_request", lambda *_args, **_kwargs: _successful_tool_result())
    context = {"lane": "app_build_test_poll"}

    for name, arguments in (
        ("vrc_build_test_avatar", {}),
        ("vrc_build_test_avatar", {"jobId": "a" * 32, "avatarPath": "Avatar"}),
        ("vrc_build_test_avatar", {"jobId": "not-a-guid"}),
        ("vrc_set_play_mode", {"jobId": "a" * 32}),
    ):
        with pytest.raises(ValueError, match="exact jobId"):
            client.call_tool(name, arguments, execution_context=context)

    result = client.call_tool(
        "vrc_build_test_avatar",
        {"jobId": "a" * 32},
        execution_context=context,
    )
    assert result["resultType"] == "complete"
    assert result["_meta"]["io.vrcforge/callAudit"]["resultSummary"] == "complete"


def test_new_client_reconnects_after_core_descriptor_moves_to_a_new_listener(core_files):
    project, descriptor_path, descriptor = core_files
    first = FakeCore(_modern_handler)
    _write_descriptor(descriptor_path, descriptor, first.port)
    try:
        assert len(UnityMcpCoreClient(project).list_tools(exposure_layer="execution")) == EXPECTED_TOOL_COUNT
    finally:
        first.close()

    second = FakeCore(_modern_handler)
    _write_descriptor(descriptor_path, descriptor, second.port)
    try:
        assert len(UnityMcpCoreClient(project).list_tools(exposure_layer="execution")) == EXPECTED_TOOL_COUNT
    finally:
        second.close()


def test_modern_requires_complete_result_and_descriptor_bindings(core_files):
    project, descriptor_path, descriptor = core_files
    descriptor["host"] = "localhost"
    _write_descriptor(descriptor_path, descriptor, 1)
    with pytest.raises(UnityMcpCoreError):
        UnityMcpCoreClient(project)

    descriptor["host"] = "127.0.0.1"
    descriptor["transport"] = "tcp-length-prefixed-jsonrpc"
    _write_descriptor(descriptor_path, descriptor, 1)
    with pytest.raises(UnityMcpCoreError, match="transport"):
        UnityMcpCoreClient(project)
    descriptor["transport"] = "tcp-newline-jsonrpc"

    descriptor["protocolVersion"] = "2025-11-25"
    _write_descriptor(descriptor_path, descriptor, 1)
    with pytest.raises(UnityMcpCoreError, match="protocol"):
        UnityMcpCoreClient(project)
    descriptor["protocolVersion"] = MODERN_PROTOCOL_VERSION

    descriptor["productVersion"] = "0.0.0"
    _write_descriptor(descriptor_path, descriptor, 1)
    assert UnityMcpCoreClient(project)._connection.product_version == "0.0.0"  # noqa: SLF001
    descriptor["productVersion"] = PRODUCT_VERSION

    descriptor["toolCount"] = EXPECTED_TOOL_COUNT - 1
    _write_descriptor(descriptor_path, descriptor, 1)
    assert UnityMcpCoreClient(project)._connection.tool_count == EXPECTED_TOOL_COUNT - 1  # noqa: SLF001
    descriptor["toolCount"] = EXPECTED_TOOL_COUNT

    def incomplete_handler(connection, _seen):
        _read_line(connection)
        _write_line(connection, {"schema": TRANSPORT_SCHEMA, "message": {"jsonrpc": "2.0", "id": 1, "result": {"supportedVersions": [MODERN_PROTOCOL_VERSION]}}})

    server = FakeCore(incomplete_handler)
    _write_descriptor(descriptor_path, descriptor, server.port)
    try:
        with pytest.raises(UnityMcpCoreError, match="incomplete"):
            UnityMcpCoreClient(project).list_tools(exposure_layer="execution")
    finally:
        server.close()


def test_descriptor_bound_to_another_project_is_rejected(core_files, tmp_path: Path):
    project, descriptor_path, descriptor = core_files
    other_project = tmp_path / "other-project"
    other_project.mkdir()
    other_path = str(other_project.resolve())
    descriptor["projectPath"] = other_path
    descriptor["projectId"] = hashlib.sha256(other_path.encode("utf-8")).hexdigest()
    _write_descriptor(descriptor_path, descriptor, 1)

    with pytest.raises(UnityMcpCoreError, match="different project"):
        UnityMcpCoreClient(project)


def test_stale_descriptor_with_dead_listener_fails_closed_without_fallback(core_files):
    project, descriptor_path, descriptor = core_files
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    dead_port = listener.getsockname()[1]
    listener.close()
    descriptor["processId"] = 2_147_483_647
    _write_descriptor(descriptor_path, descriptor, dead_port)

    with pytest.raises(UnityMcpCoreError, match="connection failed"):
        UnityMcpCoreClient(project, timeout_seconds=1).list_tools()


def test_tools_list_accepts_core_inventory_and_tracks_missing_or_extra_tools(core_files, caplog):
    project, descriptor_path, descriptor = core_files
    advertised = sorted(EXPECTED_TOOL_NAMES - {"vrc_add_component"}) + ["vrc_custom_extra"]

    def handler(connection, _seen):
        discover = _read_line(connection)
        _write_line(connection, {"schema": TRANSPORT_SCHEMA, "message": {"jsonrpc": "2.0", "id": 1, "result": _discovery_result(discover)}})
        _read_line(connection)
        _write_line(connection, {"schema": TRANSPORT_SCHEMA, "message": {"jsonrpc": "2.0", "id": 2, "result": {
            "resultType": "complete", "tools": [_tool_entry(name) for name in advertised],
        }}})

    server = FakeCore(handler)
    _write_descriptor(descriptor_path, descriptor, server.port)
    try:
        client = UnityMcpCoreClient(project)
        tools = client.list_tools(exposure_layer="execution")
        assert [tool["name"] for tool in tools] == advertised
        extra_entry = next(tool for tool in tools if tool["name"] == "vrc_custom_extra")
        assert extra_entry["_meta"]["permission"] == "RequiresApproval"
        assert extra_entry["annotations"]["readOnlyHint"] is None
        with pytest.raises(UnityMcpCoreError) as unavailable:
            client.call_tool("vrc_add_component", {})
        assert unavailable.value.status == "not_executed"
        assert unavailable.value.reason == "tool_unavailable"
        assert "differs from packaged contract" in caplog.text
    finally:
        server.close()


def test_tools_list_rejects_duplicate_names(core_files):
    project, descriptor_path, descriptor = core_files
    duplicate_names = ["vrc_add_component"] * EXPECTED_TOOL_COUNT

    def handler(connection, _seen):
        discover = _read_line(connection)
        _write_line(connection, {"schema": TRANSPORT_SCHEMA, "message": {"jsonrpc": "2.0", "id": 1, "result": _discovery_result(discover)}})
        _read_line(connection)
        _write_line(connection, {"schema": TRANSPORT_SCHEMA, "message": {"jsonrpc": "2.0", "id": 2, "result": {
            "resultType": "complete", "tools": [_tool_entry(name) for name in duplicate_names],
        }}})

    server = FakeCore(handler)
    _write_descriptor(descriptor_path, descriptor, server.port)
    try:
        with pytest.raises(UnityMcpCoreError, match="duplicate names"):
            UnityMcpCoreClient(project).list_tools(exposure_layer="execution")
    finally:
        server.close()


def test_tools_list_requires_input_schema_and_normalizes_write_permissions(core_files):
    project, descriptor_path, descriptor = core_files
    entries = [_tool_entry(name) for name in sorted(EXPECTED_TOOL_NAMES)]
    target = next(entry for entry in entries if entry["name"] == "vrc_add_component")
    target["_meta"]["permission"] = "ReadOnly"
    target["annotations"]["readOnlyHint"] = True

    def perm_handler(connection, _seen):
        discover = _read_line(connection)
        _write_line(connection, {"schema": TRANSPORT_SCHEMA, "message": {"jsonrpc": "2.0", "id": 1, "result": _discovery_result(discover)}})
        _read_line(connection)
        _write_line(connection, {"schema": TRANSPORT_SCHEMA, "message": {"jsonrpc": "2.0", "id": 2, "result": {
            "resultType": "complete", "tools": entries,
        }}})

    server = FakeCore(perm_handler)
    _write_descriptor(descriptor_path, descriptor, server.port)
    try:
        tools = UnityMcpCoreClient(project).list_tools(exposure_layer="execution")
        updated = next(entry for entry in tools if entry["name"] == "vrc_add_component")
        assert updated["_meta"]["permission"] == "RequiresApproval"
        assert updated["annotations"]["readOnlyHint"] is None
    finally:
        server.close()
        close_cached_core_connections(project)

    broken = [_tool_entry(name) for name in sorted(EXPECTED_TOOL_NAMES)]
    next(entry for entry in broken if entry["name"] == "vrc_add_component").pop("inputSchema")

    def schema_handler(connection, _seen):
        discover = _read_line(connection)
        _write_line(connection, {"schema": TRANSPORT_SCHEMA, "message": {"jsonrpc": "2.0", "id": 1, "result": _discovery_result(discover)}})
        _read_line(connection)
        _write_line(connection, {"schema": TRANSPORT_SCHEMA, "message": {"jsonrpc": "2.0", "id": 2, "result": {
            "resultType": "complete", "tools": broken,
        }}})

    server2 = FakeCore(schema_handler)
    _write_descriptor(descriptor_path, descriptor, server2.port)
    try:
        with pytest.raises(UnityMcpCoreError, match="metadata"):
            UnityMcpCoreClient(project).list_tools(exposure_layer="execution")
    finally:
        server2.close()


def test_oversized_modern_line_fails_closed(core_files, monkeypatch):
    project, descriptor_path, descriptor = core_files
    monkeypatch.setattr("unity_mcp_core_client.MAX_RESPONSE_FRAME_BYTES", 1024)

    def oversized_handler(connection, _seen):
        _read_line(connection)
        connection.sendall(b"x" * 1025)

    server = FakeCore(oversized_handler)
    _write_descriptor(descriptor_path, descriptor, server.port)
    try:
        with pytest.raises(UnityMcpCoreError, match="invalid"):
            UnityMcpCoreClient(project).list_tools()
    finally:
        server.close()


def test_json_rpc_error_preserves_bounded_code_message_and_data() -> None:
    envelope = {
        "schema": TRANSPORT_SCHEMA,
        "message": {
            "jsonrpc": "2.0", "id": 7,
            "error": {"code": -32001, "message": "rejected", "data": {"phase": "checkpoint"}},
        },
    }
    with pytest.raises(UnityMcpCoreError) as caught:
        UnityMcpCoreClient._validate_response(envelope, 7, require_complete=False)
    assert caught.value.cause_code == "unity_core_jsonrpc_error"
    assert caught.value.details == {
        "kind": "json_rpc_error", "code": -32001, "message": "rejected", "data": {"phase": "checkpoint"},
    }


def test_invalid_modern_result_shape_retains_actual_type() -> None:
    envelope = {
        "schema": TRANSPORT_SCHEMA,
        "message": {"jsonrpc": "2.0", "id": 7, "result": {"resultType": "partial"}},
    }
    with pytest.raises(UnityMcpCoreError) as caught:
        UnityMcpCoreClient._validate_response(envelope, 7, require_complete=True)
    assert caught.value.cause_code == "unity_core_invalid_result_shape"
    assert caught.value.details["resultType"] == "partial"


@pytest.mark.parametrize("field,value", [
    ("host", "192.0.2.1"),
    ("port", True),
    ("port", 65536),
    ("authToken", "not-base64"),
    ("authToken", base64.b64encode(b"short").decode("ascii")),
    ("instanceId", ""),
])
def test_shared_core_auth_rejects_invalid_binding_before_any_connection(core_files, field, value):
    from unity_mcp_core_auth import load_core_diagnostic_binding, load_unity_mcp_core_connection

    project, path, descriptor = core_files
    descriptor[field] = value
    path.write_text(json.dumps(descriptor), encoding="utf-8")
    for load in (load_core_diagnostic_binding, load_unity_mcp_core_connection):
        with pytest.raises(UnityMcpCoreError):
            load(project)


def test_shared_core_auth_reloads_rotated_project_credentials(core_files):
    from unity_mcp_core_auth import load_core_diagnostic_binding, load_unity_mcp_core_connection

    project, path, descriptor = core_files
    _write_descriptor(path, descriptor, 1234)
    first = load_unity_mcp_core_connection(project)
    descriptor["authToken"] = base64.b64encode(b"r" * 32).decode("ascii")
    descriptor["instanceId"] = "restarted-instance"
    _write_descriptor(path, descriptor, 2345)
    second = load_unity_mcp_core_connection(project)
    diagnostic = load_core_diagnostic_binding(project)
    assert first.discovery_token != second.discovery_token
    assert (second.port, second.discovery_token, second.instance_id) == diagnostic[2:5]
    assert second.port == 2345
    assert second.instance_id == "restarted-instance"


def test_session_token_cached_on_discover_and_reused_after_domain_reload_reconnect(core_files):
    from unity_mcp_core_client import clear_cached_session_token, get_cached_session_token

    project, descriptor_path, descriptor = core_files
    clear_cached_session_token(project)
    seen_discovers = []
    seen_calls = []
    phase = {"step": 0}
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)
    listener.settimeout(5)
    port = listener.getsockname()[1]
    _write_descriptor(descriptor_path, descriptor, port)
    server_errors = []

    def serve_loop():
        try:
            # Conn 1: initial pairing issues sessionToken="sess_pair_1"
            conn1, _ = listener.accept()
            with conn1:
                conn1.settimeout(5)
                d1 = _read_line(conn1)
                seen_discovers.append(d1)
                res1 = _discovery_result(d1)
                res1["sessionToken"] = "sess_pair_1"
                res1["sessionResumed"] = False
                _write_line(conn1, {"schema": TRANSPORT_SCHEMA, "message": {"jsonrpc": "2.0", "id": d1["message"]["id"], "result": res1}})
                c1 = _read_line(conn1)
                seen_calls.append(c1)
                _write_line(conn1, {"schema": TRANSPORT_SCHEMA, "message": {"jsonrpc": "2.0", "id": c1["message"]["id"], "result": _successful_tool_result()}})

            # Simulate Unity domain reload: rotate descriptor file's instanceId on a fresh port shortly after first call
            time.sleep(0.2)
            listener2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            listener2.bind(("127.0.0.1", 0))
            listener2.listen(4)
            listener2.settimeout(5)
            new_descriptor = dict(descriptor)
            new_descriptor["instanceId"] = "instance-after-reload"
            _write_descriptor(descriptor_path, new_descriptor, listener2.getsockname()[1])
            try:
                conn2, _ = listener2.accept()
                with conn2:
                    conn2.settimeout(5)
                    d2 = _read_line(conn2)
                    seen_discovers.append(d2)
                    res2 = _discovery_result(d2)
                    # Simulate Core returning SessionState-persisted sessionToken and rotated instanceId while resuming session
                    res2["instanceId"] = "instance-after-reload"
                    res2["sessionToken"] = "sess_pair_1"
                    res2["sessionResumed"] = True
                    _write_line(conn2, {"schema": TRANSPORT_SCHEMA, "message": {"jsonrpc": "2.0", "id": d2["message"]["id"], "result": res2}})
                    c2 = _read_line(conn2)
                    seen_calls.append(c2)
                    _write_line(conn2, {"schema": TRANSPORT_SCHEMA, "message": {"jsonrpc": "2.0", "id": c2["message"]["id"], "result": _successful_tool_result()}})
            finally:
                listener2.close()
        except Exception as exc:
            server_errors.append(exc)

    thread = threading.Thread(target=serve_loop, daemon=True)
    thread.start()
    try:
        # 1) Initial discover + call (not yet cached -> caches "sess_pair_1")
        r1 = UnityMcpCoreClient(project, timeout_seconds=5).call_tool("vrc_get_property", {})
        assert r1["structuredContent"]["success"] is True
        assert get_cached_session_token(project) == "sess_pair_1"

        # Close original listener so second client hits transient disconnect and waits for domain reload
        listener.close()
        phase["step"] = 1

        r2 = UnityMcpCoreClient(project, timeout_seconds=5).call_tool(
            "vrc_write", {}, execution_context={"approvalId": "a1"}
        )
        assert r2["structuredContent"]["success"] is True
    finally:
        listener.close()
        thread.join(5)
        clear_cached_session_token(project)

    assert not server_errors
    assert len(seen_discovers) == 2
    assert "io.vrcforge/sessionToken" not in seen_discovers[0]["message"]["params"]["_meta"]
    assert seen_discovers[1]["message"]["params"]["_meta"]["io.vrcforge/sessionToken"] == "sess_pair_1"
    # Even before the second discover rotated the descriptor in Client 1, Client 2 sent cached sessionToken in both _meta and approvedExecution
    call2_meta = seen_calls[1]["message"]["params"]["_meta"]
    assert call2_meta["io.vrcforge/sessionToken"] == "sess_pair_1"
    assert call2_meta["io.vrcforge/approvedExecution"]["sessionToken"] == "sess_pair_1"


def test_reconnect_wait_honors_caller_timeout_without_10s_cap(core_files, monkeypatch):
    import unity_mcp_core_client as client_mod

    project, descriptor_path, descriptor = core_files
    client_mod.set_cached_session_token(project, "sess_long_wait")
    _write_descriptor(descriptor_path, descriptor, 1)
    clock = {"now": 0.0}
    attempts = {"count": 0}

    def fake_monotonic():
        return clock["now"]

    def fake_sleep(dt):
        clock["now"] += dt

    monkeypatch.setattr(client_mod.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(client_mod.time, "sleep", fake_sleep)

    def connect_after_12s(self, *, timeout=None):
        attempts["count"] += 1
        if clock["now"] < 12.0:
            raise OSError("still compiling")
        raise RuntimeError("stop-at-12s-after-passing-10s")

    monkeypatch.setattr(client_mod.UnityMcpCoreClient, "_open_connection", connect_after_12s)
    try:
        assert not hasattr(client_mod, "_SESSION_RESUME_MAX_WAIT_SECONDS")
        client = client_mod.UnityMcpCoreClient(project, timeout_seconds=15.0)
        with pytest.raises(RuntimeError, match="stop-at-12s-after-passing-10s"):
            client._open_and_discover()
        assert clock["now"] >= 12.0
        assert attempts["count"] > 100
    finally:
        client_mod.clear_cached_session_token(project)


def test_timeout_reports_not_executed_before_send_and_unknown_after_send(core_files):
    from unity_mcp_core_client import clear_cached_session_token, set_cached_session_token

    project, descriptor_path, descriptor = core_files
    # Case 1: Reconnect timeout BEFORE request is sent -> status="not_executed", retryable=True
    unused_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    unused_sock.bind(("127.0.0.1", 0))
    dead_port = unused_sock.getsockname()[1]
    unused_sock.close()
    _write_descriptor(descriptor_path, descriptor, dead_port)
    set_cached_session_token(project, "sess_before_send")
    try:
        client = UnityMcpCoreClient(project, timeout_seconds=0.15)
        with pytest.raises(UnityMcpCoreError) as before_err:
            client.call_tool("vrc_set_property", {}, execution_context={"approvalId": "a1"})
        assert before_err.value.status == "not_executed"
        assert before_err.value.details["status"] == "not_executed"
        assert before_err.value.details["requestSent"] is False
        assert before_err.value.retryable is True
    finally:
        clear_cached_session_token(project)

    # Case 2: Request frame already sent, then Unity disconnects / times out -> status="unknown", next=readback
    def silent_after_call(connection, seen):
        discover = _read_line(connection)
        seen.append(discover)
        _write_line(connection, {"schema": TRANSPORT_SCHEMA, "message": {"jsonrpc": "2.0", "id": discover["message"]["id"], "result": _discovery_result(discover)}})
        call = _read_line(connection)
        seen.append(call)
        time.sleep(0.35)

    server = FakeCore(silent_after_call)
    _write_descriptor(descriptor_path, descriptor, server.port)
    try:
        client = UnityMcpCoreClient(project, timeout_seconds=0.15)
        with pytest.raises(UnityMcpCoreError) as after_err:
            client.call_tool("vrc_set_property", {}, execution_context={"approvalId": "a2"})
        assert after_err.value.status == "unknown"
        assert after_err.value.details["status"] == "unknown"
        assert after_err.value.details["requestSent"] is True
        assert after_err.value.retryable is False
        assert "Read back" in after_err.value.details["next"]["instruction"]
    finally:
        server.close()
