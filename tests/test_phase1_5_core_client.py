from __future__ import annotations

import logging
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import unity_mcp_core_client as client_mod
from tests.test_unity_mcp_core_client import (
    _discovery_result,
    _read_line,
    _successful_tool_result,
    _tool_entry,
    _write_descriptor,
    _write_line,
    core_files,  # noqa: F401
)
from tests.test_unity_status_service import make_service
from unity_mcp_tool_contract import EXPECTED_TOOL_NAMES
from unity_mcp_core_client import (
    PRODUCT_VERSION,
    SCAN_SCOPE_TOOL_NAMES,
    TRANSPORT_SCHEMA,
    UnityMcpCoreClient,
    UnityMcpCoreError,
    close_cached_core_connections,
)


class _PersistentFakeCore:
    """Multi-connection, multi-request TCP FakeCore matching real VRCForge Core."""

    def __init__(self, handler_fn: Any) -> None:
        self._handler_fn = handler_fn
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(64)
        self._listener.settimeout(0.2)
        self.port = self._listener.getsockname()[1]
        self.stop_event = threading.Event()
        self.errors: list[Exception] = []
        self.accept_count = 0
        self.discover_count = 0
        self.call_count = 0
        self._lock = threading.Lock()
        self._workers: list[threading.Thread] = []
        self._connections: list[socket.socket] = []
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._accept_thread.start()

    def _accept_loop(self) -> None:
        try:
            while not self.stop_event.is_set():
                try:
                    conn, _ = self._listener.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with self._lock:
                    self.accept_count += 1
                    self._connections.append(conn)
                worker = threading.Thread(
                    target=self._serve_connection,
                    args=(conn,),
                    daemon=True,
                )
                with self._lock:
                    self._workers.append(worker)
                worker.start()
        except Exception as exc:  # pragma: no cover
            self.errors.append(exc)

    def _serve_connection(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(2.0)
            while not self.stop_event.is_set():
                try:
                    envelope = _read_line(conn)
                except RuntimeError as exc:
                    if str(exc) == "connection closed":
                        break
                    raise
                except (OSError, socket.timeout):
                    break
                msg = envelope["message"]
                method = msg["method"]
                req_id = msg["id"]
                params = msg.get("params") or {}
                if method == "server/discover":
                    with self._lock:
                        self.discover_count += 1
                elif method == "tools/call":
                    with self._lock:
                        self.call_count += 1
                should_close = False
                result = self._handler_fn(method, params, self, conn)
                if isinstance(result, tuple):
                    result, should_close = result
                _write_line(
                    conn,
                    {
                        "schema": TRANSPORT_SCHEMA,
                        "message": {"jsonrpc": "2.0", "id": req_id, "result": result},
                    },
                )
                if should_close:
                    break
        except Exception as exc:  # pragma: no cover
            if not self.stop_event.is_set():
                self.errors.append(exc)
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self) -> None:
        self.stop_event.set()
        try:
            self._listener.close()
        except OSError:
            pass
        with self._lock:
            conns = list(self._connections)
            workers = list(self._workers)
        for conn in conns:
            try:
                conn.close()
            except OSError:
                pass
        self._accept_thread.join(3)
        for worker in workers:
            worker.join(3)
        assert not self.errors, self.errors


def test_product_release_difference_keeps_core_tool_and_status_ready(core_files):
    project, descriptor_path, descriptor = core_files
    close_cached_core_connections(project)
    version = "0.9.1" if PRODUCT_VERSION != "0.9.1" else "999.0.0"

    def handle(method, params, _server, _connection):
        if method == "server/discover":
            return {**_discovery_result({"message": {"params": params}}), "productVersion": version}
        if method == "server/core-info":
            return {
                "resultType": "complete", "schema": "vrcforge.core_info.v1",
                "coreVersion": version, "versionSource": "compiled_constant",
                "toolContractVersion": descriptor["toolContractVersion"],
                "coreIdentity": descriptor["coreIdentity"],
                "instanceId": descriptor["instanceId"], "projectId": descriptor["projectId"],
                "projectPath": descriptor["projectPath"],
                "enabledModules": ["core"], "toolNames": sorted(EXPECTED_TOOL_NAMES | {"vrc_alpha", "vrc_beta"}),
            }
        assert method == "tools/call" and params["name"] == "vrc_get_property"
        return _successful_tool_result()

    server = _PersistentFakeCore(handle)
    _write_descriptor(descriptor_path, descriptor, server.port)
    try:
        client = UnityMcpCoreClient(project, timeout_seconds=3.0)
        assert client.call_tool("vrc_get_property", {})["isError"] is False
        status = make_service().build_vrcforge_mcp_core_status(
            project, SimpleNamespace(unity_mcp_timeout_seconds=3),
        )
        assert status["connected"] is True and status["readiness"]["ready"] is True
        assert status["coreVersion"] == version and status["coreVersionMatched"] is False
    finally:
        close_cached_core_connections(project)
        server.close()


def test_active_write_and_waiting_writer_do_not_block_parallel_core_reads_or_another_project(core_files):
    project, descriptor_path, descriptor = core_files
    other_project = project.parent / "SecondProject"
    other_descriptor_path = other_project / "Library" / "VRCForge" / "mcp-core.json"
    other_descriptor_path.parent.mkdir(parents=True)
    first_submitted = threading.Event()
    first_finish = threading.Event()
    second_waiting = threading.Event()
    second_submitted = threading.Event()
    readers = threading.Barrier(2)
    editor_state = {"isCompiling": True, "writeInProgress": True}

    def primary(method, params, _server, _connection):
        if method == "server/discover":
            return _discovery_result({"message": {"params": params}})
        if method == "server/write-operation":
            snapshot = {"schema": "vrcforge.write-operation.v1", "executionId": "first"}
            if first_finish.is_set():
                return {**snapshot, "status": "done", "toolName": "vrc_set_property", "result": _successful_tool_result()}
            return {**snapshot, "status": "running", "retryAfterMs": 250}
        if params["name"] == "vrc_set_property":
            execution = params["_meta"]["io.vrcforge/approvedExecution"]["executionId"]
            if execution == "first":
                first_submitted.set()
                return {"schema": "vrcforge.write-operation.v1", "executionId": "first",
                        "status": "running", "retryAfterMs": 250}
            second_submitted.set()
            return _successful_tool_result()
        readers.wait(3)
        result = _successful_tool_result()
        result["structuredContent"]["editorState"] = editor_state
        return result

    def separate(method, params, _server, _connection):
        if method == "server/discover":
            return _discovery_result({"message": {"params": params}})
        return _successful_tool_result()

    def write(project_root, execution_id):
        return UnityMcpCoreClient(project_root, timeout_seconds=5).call_tool(
            "vrc_set_property", {}, execution_context={"lane": "approved_write", "executionId": execution_id},
        )

    def queued_write():
        second_waiting.set()
        return write(project, "second")

    def read():
        return UnityMcpCoreClient(project, timeout_seconds=5).call_tool("vrc_get_property", {})

    server = _PersistentFakeCore(primary)
    other = _PersistentFakeCore(separate)
    _write_descriptor(descriptor_path, descriptor, server.port)
    _write_descriptor(other_descriptor_path, {**descriptor, "projectPath": str(other_project),
                                              "projectId": sha256(str(other_project).encode()).hexdigest()}, other.port)
    try:
        with ThreadPoolExecutor(max_workers=5) as pool:
            first = pool.submit(write, project, "first")
            try:
                assert first_submitted.wait(2)
                second = pool.submit(queued_write)
                assert second_waiting.wait(2)
                independent = pool.submit(write, other_project, "separate")
                reads = [pool.submit(read) for _ in range(2)]
                for pending in reads:
                    assert pending.result(3)["structuredContent"]["editorState"] == editor_state
                assert independent.result(2)["structuredContent"]["success"] is True
                assert not second_submitted.is_set()
            finally:
                first_finish.set()
            assert first.result(3)["isError"] is False
            assert second.result(3)["isError"] is False
            assert second_submitted.is_set()
    finally:
        close_cached_core_connections(project)
        close_cached_core_connections(other_project)
        server.close()
        other.close()


def test_core_extra_and_missing_tools_keep_connection_and_block_only_missing_tool(
    core_files: tuple[Path, Path, dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    project, descriptor_path, descriptor = core_files
    close_cached_core_connections(project)
    caplog.set_level(logging.WARNING, logger="unity_mcp_core_client")

    missing_tool = "vrc_add_component"
    advertised = sorted(EXPECTED_TOOL_NAMES - {missing_tool}) + ["vrc_extra_plugin_tool"]

    def handle(method: str, params: dict[str, Any], _srv: _PersistentFakeCore, _conn: socket.socket) -> dict[str, Any]:
        if method == "server/discover":
            return _discovery_result({"message": {"params": params}})
        if method == "tools/list":
            entries = []
            for name in advertised:
                entry = _tool_entry(name)
                if name == "vrc_extra_plugin_tool":
                    entry["annotations"] = {"readOnlyHint": True}
                    entry["_meta"] = {"permission": "ReadOnly", "exposureLayer": "execution"}
                entries.append(entry)
            return {"resultType": "complete", "tools": entries}
        if method == "tools/call":
            return _successful_tool_result()
        raise AssertionError(f"Unexpected method: {method}")

    server = _PersistentFakeCore(handle)
    _write_descriptor(descriptor_path, descriptor, server.port)
    try:
        client = UnityMcpCoreClient(project, timeout_seconds=3.0)
        tools = client.list_tools(exposure_layer="execution")
        names = [t["name"] for t in tools]
        assert "vrc_extra_plugin_tool" in names
        assert missing_tool not in names
        extra = next(t for t in tools if t["name"] == "vrc_extra_plugin_tool")
        assert extra["_meta"]["permission"] == "RequiresApproval"
        assert extra["annotations"]["readOnlyHint"] is None

        # Calling missing tool fails closed individually with not_executed, without dropping Core.
        with pytest.raises(UnityMcpCoreError) as unavailable:
            client.call_tool(missing_tool, {})
        assert unavailable.value.status == "not_executed"
        assert unavailable.value.reason == "tool_unavailable"
        assert unavailable.value.details["status"] == "not_executed"
        assert "what" in unavailable.value.details and "why" in unavailable.value.details and "next" in unavailable.value.details

        # Existing advertised tool still works on the live connection!
        ok = client.call_tool("vrc_get_property", {})
        assert ok["structuredContent"]["success"] is True
        assert "differs from packaged contract" in caplog.text
    finally:
        close_cached_core_connections(project)
        server.close()


def test_tool_description_missing_runtime_sections_loads_cleanly(core_files: tuple[Path, Path, dict[str, Any]]) -> None:
    project, descriptor_path, descriptor = core_files
    close_cached_core_connections(project)

    def handle(method: str, params: dict[str, Any], _srv: _PersistentFakeCore, _conn: socket.socket) -> dict[str, Any]:
        if method == "server/discover":
            return _discovery_result({"message": {"params": params}})
        if method == "tools/list":
            entries = []
            for name in sorted(EXPECTED_TOOL_NAMES):
                entry = _tool_entry(name)
                entry["description"] = f"Plain description for {name}"
                entry["_meta"] = {"exposureLayer": "execution"}
                entries.append(entry)
            return {"resultType": "complete", "tools": entries}
        raise AssertionError(f"Unexpected method: {method}")

    server = _PersistentFakeCore(handle)
    _write_descriptor(descriptor_path, descriptor, server.port)
    try:
        tools = UnityMcpCoreClient(project, timeout_seconds=3.0).list_tools(exposure_layer="execution")
        assert len(tools) == len(EXPECTED_TOOL_NAMES)
        assert all("When to use:" not in t["description"] for t in tools)
    finally:
        close_cached_core_connections(project)
        server.close()


def test_twenty_consecutive_calls_reuse_one_connection_and_reconnect_after_drop(
    core_files: tuple[Path, Path, dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    project, descriptor_path, descriptor = core_files
    close_cached_core_connections(project)
    caplog.set_level(logging.INFO, logger="unity_mcp_core_client")
    drop_next = [False]

    def handle(method: str, params: dict[str, Any], _srv: _PersistentFakeCore, _conn: socket.socket) -> Any:
        if method == "server/discover":
            return _discovery_result({"message": {"params": params}})
        if method == "tools/call":
            if drop_next[0]:
                drop_next[0] = False
                return _successful_tool_result(), True
            return _successful_tool_result()
        raise AssertionError(f"Unexpected method: {method}")

    server = _PersistentFakeCore(handle)
    _write_descriptor(descriptor_path, descriptor, server.port)
    try:
        client = UnityMcpCoreClient(project, timeout_seconds=3.0)
        for idx in range(20):
            res = client.call_tool("vrc_get_property", {"idx": idx})
            assert res["structuredContent"]["success"] is True

        assert server.accept_count == 1
        assert server.discover_count == 1
        assert server.call_count == 20
        connect_logs = [r.message for r in caplog.records if "Unity MCP Core connected" in r.message]
        handshake_logs = [r.message for r in caplog.records if "Unity MCP Core handshake completed" in r.message]
        assert len(connect_logs) == 1
        assert len(handshake_logs) == 1

        # Simulate Core dropping TCP connection after call #21 -> call #22 reconnects transparently.
        drop_next[0] = True
        assert client.call_tool("vrc_get_property", {"idx": 20})["structuredContent"]["success"] is True
        assert client.call_tool("vrc_get_property", {"idx": 21})["structuredContent"]["success"] is True
        assert server.accept_count == 2
        assert server.discover_count == 2
        assert server.call_count == 22
    finally:
        close_cached_core_connections(project)
        server.close()


def test_ten_concurrent_reads_and_queued_writes_never_raise_busy_error_and_timeout_cleanly(
    core_files: tuple[Path, Path, dict[str, Any]],
) -> None:
    assert not hasattr(client_mod, "UnityMcpCoreBusyError")
    project, descriptor_path, descriptor = core_files
    close_cached_core_connections(project)

    read_barrier = threading.Barrier(10)
    state_lock = threading.Lock()
    active_reads = [0]
    max_reads = [0]
    active_writes = [0]
    max_writes = [0]
    hold_writer = threading.Event()
    writer_started = threading.Event()
    writer_release = threading.Event()

    def handle(method: str, params: dict[str, Any], _srv: _PersistentFakeCore, _conn: socket.socket) -> dict[str, Any]:
        if method == "server/discover":
            return _discovery_result({"message": {"params": params}})
        if method == "tools/call":
            tool = params["name"]
            if tool == "vrc_get_property":
                mode = (params.get("arguments") or {}).get("mode", "barrier")
                with state_lock:
                    active_reads[0] += 1
                    max_reads[0] = max(max_reads[0], active_reads[0])
                try:
                    if mode == "barrier":
                        read_barrier.wait(3)
                    else:
                        time.sleep(0.02)
                finally:
                    with state_lock:
                        active_reads[0] -= 1
                return _successful_tool_result()
            with state_lock:
                active_writes[0] += 1
                max_writes[0] = max(max_writes[0], active_writes[0])
            try:
                if hold_writer.is_set():
                    writer_started.set()
                    writer_release.wait(3)
                else:
                    time.sleep(0.03)
            finally:
                with state_lock:
                    active_writes[0] -= 1
            return _successful_tool_result()
        raise AssertionError(f"Unexpected method: {method}")

    server = _PersistentFakeCore(handle)
    _write_descriptor(descriptor_path, descriptor, server.port)
    try:
        # 1) 10 concurrent reads run simultaneously with zero busy error.
        read_results: list[dict[str, Any]] = []
        read_errors: list[Exception] = []

        def run_read(idx: int) -> None:
            try:
                c = UnityMcpCoreClient(project, timeout_seconds=5.0)
                read_results.append(c.call_tool("vrc_get_property", {"idx": idx, "mode": "barrier"}))
            except Exception as exc:  # pragma: no cover
                read_errors.append(exc)

        threads = [threading.Thread(target=run_read, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
            assert not t.is_alive()
        assert not read_errors
        assert len(read_results) == 10
        assert max_reads[0] == 10

        # 2) Concurrent reads + writes serialize writes cleanly (never exceeding 1 write, no busy error).
        mixed_errors: list[Exception] = []
        mixed_ok: list[str] = []

        def run_mixed_read(idx: int) -> None:
            try:
                c = UnityMcpCoreClient(project, timeout_seconds=5.0)
                c.call_tool("vrc_get_property", {"idx": idx, "mode": "mixed"})
                mixed_ok.append(f"r{idx}")
            except Exception as exc:  # pragma: no cover
                mixed_errors.append(exc)

        def run_mixed_write(idx: int) -> None:
            try:
                c = UnityMcpCoreClient(project, timeout_seconds=5.0)
                c.call_tool(
                    "vrc_set_property",
                    {"idx": idx},
                    execution_context={"lane": "approved_write", "executionId": f"w-{idx}"},
                )
                mixed_ok.append(f"w{idx}")
            except Exception as exc:  # pragma: no cover
                mixed_errors.append(exc)

        mixed_threads = [
            threading.Thread(target=run_mixed_read, args=(0,)),
            threading.Thread(target=run_mixed_write, args=(1,)),
            threading.Thread(target=run_mixed_read, args=(2,)),
            threading.Thread(target=run_mixed_write, args=(3,)),
            threading.Thread(target=run_mixed_read, args=(4,)),
        ]
        for t in mixed_threads:
            t.start()
        for t in mixed_threads:
            t.join(5)
            assert not t.is_alive()
        assert not mixed_errors
        assert len(mixed_ok) == 5
        assert max_writes[0] == 1

        # 3) Write exceeding its own call timeout waiting in queue fails with not_executed (queue_timeout).
        hold_writer.set()
        holder_errors: list[Exception] = []

        def run_long_write() -> None:
            try:
                UnityMcpCoreClient(project, timeout_seconds=5.0).call_tool(
                    "vrc_set_property",
                    {"long": True},
                    execution_context={"lane": "approved_write", "executionId": "long-1"},
                )
            except Exception as exc:  # pragma: no cover
                holder_errors.append(exc)

        holder = threading.Thread(target=run_long_write)
        holder.start()
        assert writer_started.wait(3)

        with pytest.raises(UnityMcpCoreError) as queue_err:
            UnityMcpCoreClient(project, timeout_seconds=0.1).call_tool(
                "vrc_set_property",
                {"queued": True},
                execution_context={"lane": "approved_write", "executionId": "queued-2"},
            )
        err = queue_err.value
        assert err.cause_code == "unity_core_queue_timeout"
        assert err.status == "not_executed"
        assert err.reason == "queue_timeout"
        assert err.retryable is True
        assert err.request_sent is False
        assert err.details["status"] == "not_executed"
        assert err.details["reason"] == "queue_timeout"
        assert "排队超时" in err.details["why"]
        assert "next" in err.details

        writer_release.set()
        holder.join(5)
        assert not holder_errors
    finally:
        close_cached_core_connections(project)
        server.close()
