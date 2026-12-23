"""Bounded client for the project-scoped VRCForge Unity MCP Core transport."""

from __future__ import annotations

import json
import logging
import os
import select
import socket
import threading
import time
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

from execution_target import ExecutionTargetError, project_root_key, same_project_root
from unity_mcp_core_auth import (
    TRANSPORT_SCHEMA, MODERN_PROTOCOL_VERSION, MINIMUM_CORE_PROTOCOL_VERSION,
    UnityMcpCoreError, UnityMcpCoreConnectionError, UnityMcpCoreConnection,
    load_unity_mcp_core_connection, load_core_diagnostic_binding,
    authenticated_core_request, _resolve_project_root, _is_protocol_version,
)
from operation_context import current_operation_context

from unity_mcp_tool_contract import (
    CORE_IDENTITY,
    CORE_UPDATE_REQUIRED_CAUSE,
    EXPECTED_TOOL_NAMES,
    HANDSHAKE_PROTOCOL,
    PLANNING_TOOL_NAMES,
    PRODUCT_VERSION,
    READ_ONLY_TOOL_NAMES,
    SCAN_SCOPE_TOOL_NAMES,
    TOOL_CONTRACT_VERSION,
    is_direct_read_call,
    core_tool_contract_blocker,
)


APP_SETUP_OUTFIT_POLL_LANE = "app_setup_outfit_poll"
APP_UNITYPACKAGE_IMPORT_POLL_LANE = "app_unitypackage_import_poll"
APP_BUILD_TEST_POLL_LANE = "app_build_test_poll"
APP_AVATAR_UPLOAD_POLL_LANE = "app_avatar_upload_poll"
MAX_FRAME_BYTES = 1024 * 1024
MAX_RESPONSE_FRAME_BYTES = 8 * 1024 * 1024
DEFAULT_TIMEOUT_SECONDS = 5.0
WRITE_TIMEOUT_RECOVERY_META = "io.vrcforge/writeTimeoutRecovery"
_EDITOR_WAIT_PROBE_INTERVAL = 3.0
_READ_STOP_POLL_INTERVAL = 0.1
_QUEUED_STOP_INTERVAL = 0.05
_MAX_IDLE_CONNECTIONS_PER_PROJECT = 16
logger = logging.getLogger(__name__)
_ACTIVE_CALL_AUDIT_CAPTURE: ContextVar[list[dict[str, Any]] | None] = ContextVar(
    "vrcforge_unity_mcp_call_audit_capture",
    default=None,
)
_RUNTIME_CORE_DISPATCH: ContextVar[Callable[..., bool] | None] = ContextVar(
    "vrcforge_runtime_core_dispatch", default=None,
)


@dataclass
class _RuntimeCoreWriteSettlement:
    write_admitted: bool = False


_RUNTIME_CORE_WRITE_SETTLEMENT: ContextVar[_RuntimeCoreWriteSettlement | None] = ContextVar(
    "vrcforge_runtime_core_write_settlement", default=None,
)


@contextmanager
def bind_runtime_core_dispatch(admit: Callable[..., bool] | None) -> Iterator[None]:
    token = _RUNTIME_CORE_DISPATCH.set(admit)
    try:
        yield
    finally:
        _RUNTIME_CORE_DISPATCH.reset(token)


@contextmanager
def bind_runtime_core_write_settlement() -> Iterator[None]:
    """Permit readback for the same approved handler that already sent a write."""
    token = _RUNTIME_CORE_WRITE_SETTLEMENT.set(_RuntimeCoreWriteSettlement())
    try:
        yield
    finally:
        _RUNTIME_CORE_WRITE_SETTLEMENT.reset(token)


class UnityMcpRuntimeStopped(UnityMcpCoreError):
    """The current runtime stopped before this business request was sent."""

    cause_code = "runtime_core_dispatch_stopped"
    retryable = False
    status = "not_executed"
    reason = "cancelled_by_user"
    request_sent = False
    tool_routing_started = False
    mutation_started = False
    committed = False
    commit_state = "not_started"


class UnityMcpCoreUpgradeRequired(UnityMcpCoreError):
    """A project-bound older Core can be diagnosed but cannot run tools."""

    status = "not_executed"
    request_sent = False
    tool_routing_started = False
    mutation_started = False
    committed = False
    commit_state = "not_started"

    def __init__(self, revision: str, blocker: tuple[str, str]) -> None:
        self.cause_code, message = blocker
        self.reason = self.cause_code
        super().__init__(message)
        self.details = {
            "toolContractVersion": revision if self.cause_code == CORE_UPDATE_REQUIRED_CAUSE else None,
            "requiredToolContractVersion": TOOL_CONTRACT_VERSION,
            "requestSent": False,
        }


class _ProjectCoreRWLock:
    """FIFO admission for writes; read scheduling belongs to the Editor."""

    def __init__(self) -> None:
        self.condition = threading.Condition()
        self.active_writer = False
        self.writers: deque[object] = deque()


_PROJECT_RW_LOCKS_GUARD = threading.Lock()
_PROJECT_RW_LOCKS: dict[str, _ProjectCoreRWLock] = {}
_PROJECT_POOL_LOCK = threading.Lock()
_PROJECT_CONNECTION_POOLS: dict[tuple[str, str, int, str, str], list[socket.socket]] = {}
_PROJECT_TOOL_CATALOG_LOCK = threading.Lock()
_PROJECT_TOOL_CATALOGS: dict[tuple[str, str, int, str, str], dict[str, Any]] = {}
_PROJECT_SESSION_LOCK = threading.Lock()
_PROJECT_SESSION_TOKENS: dict[str, str] = {}
_PROJECT_DISPLAY_ROOTS: dict[str, str] = {}
_SESSION_RESUME_RETRY_SECONDS = 0.1


def _get_project_rw_lock(project_key: str) -> _ProjectCoreRWLock:
    with _PROJECT_RW_LOCKS_GUARD:
        lock = _PROJECT_RW_LOCKS.get(project_key)
        if lock is None:
            lock = _ProjectCoreRWLock()
            _PROJECT_RW_LOCKS[project_key] = lock
        return lock


def _queue_timeout_error(
    project_root: Path,
    *,
    write: bool,
    timeout_seconds: float,
) -> UnityMcpCoreError:
    op = "write" if write else "read"
    err = UnityMcpCoreError(
        f"Unity MCP Core queued {op} timed out after {timeout_seconds:g}s waiting for project '{project_root}'."
    )
    err.cause_code = "unity_core_queue_timeout"
    err.retryable = True
    err.status = "not_executed"
    err.reason = "queue_timeout"
    err.request_sent = False
    err.tool_routing_started = False
    err.mutation_started = False
    err.committed = False
    err.commit_state = "not_started"
    err.details = {
        "kind": "project_queue_timeout",
        "status": "not_executed",
        "reason": "queue_timeout",
        "operation": op,
        "projectPath": str(project_root),
        "timeoutSeconds": timeout_seconds,
        "requestSent": False,
        "safeToRetry": True,
        "commitState": "not_started",
        "what": f"Unity {op} request was not sent because it timed out waiting in the queue.",
        "why": f"排队超时: queued {op} waited {timeout_seconds:g}s while active Unity Core work held the project lock.",
        "next": {
            "action": "follow_instruction",
            "instruction": "The request did not execute; retry after current Unity Core operations finish.",
        },
    }
    return err


def _safe_close_socket(sock: socket.socket | None) -> None:
    if sock is None:
        return
    try:
        sock.close()
    except OSError:
        pass


def _socket_is_closed(sock: socket.socket) -> bool:
    try:
        readable, _, exceptional = select.select([sock], [], [sock], 0)
    except (OSError, ValueError):
        return True
    if exceptional:
        return True
    if not readable:
        return False
    try:
        peek = sock.recv(1, socket.MSG_PEEK)
    except (BlockingIOError, InterruptedError):
        return False
    except OSError:
        return True
    return peek == b""


def close_cached_core_connections(project_root: str | Path | None = None) -> None:
    target_key = _session_cache_key(project_root) if project_root is not None else None
    to_close: list[socket.socket] = []
    with _PROJECT_POOL_LOCK:
        for binding in list(_PROJECT_CONNECTION_POOLS):
            if target_key is None or binding[0] == target_key:
                to_close.extend(_PROJECT_CONNECTION_POOLS.pop(binding, ()))
    for sock in to_close:
        _safe_close_socket(sock)
    with _PROJECT_TOOL_CATALOG_LOCK:
        if target_key is None:
            _PROJECT_TOOL_CATALOGS.clear()
        else:
            for binding in [k for k in _PROJECT_TOOL_CATALOGS if k[0] == target_key]:
                _PROJECT_TOOL_CATALOGS.pop(binding, None)


def _attach_connection_outcome(
    error: UnityMcpCoreError,
    *,
    request_sent: bool,
    timed_out: bool,
) -> UnityMcpCoreError:
    status = "unknown" if request_sent else "not_executed"
    reason = (
        ("unity_core_response_timeout" if request_sent else "unity_core_reconnect_timeout")
        if timed_out
        else ("unity_core_disconnected_after_send" if request_sent else "unity_core_connection_failed")
    )
    what = (
        "Unity tool request was interrupted after dispatch."
        if request_sent
        else "Unity tool request was not sent."
    )
    why = str(error).strip() or reason
    next_step = {
        "action": "follow_instruction",
        "instruction": (
            "Read back the target first to determine whether the change took effect."
            if request_sent
            else "Ensure Unity MCP Core is connected and retry the call."
        ),
    }
    details = dict(error.details) if isinstance(getattr(error, "details", None), dict) else {}
    details.update(
        {
            "status": status,
            "reason": reason,
            "requestSent": request_sent,
            "what": what,
            "why": why,
            "next": next_step,
            "commitState": "unknown" if request_sent else "not_started",
            "safeToRetry": not request_sent,
        }
    )
    error.details = details
    error.status = status
    error.reason = reason
    error.request_sent = request_sent
    error.tool_routing_started = request_sent
    error.mutation_started = None if request_sent else False
    error.committed = None if request_sent else False
    error.commit_state = "unknown" if request_sent else "not_started"
    error.retryable = not request_sent
    return error


def _session_cache_key(project_root: str | Path) -> str:
    return project_root_key(project_root)


def _project_path_matches(path: Any, root: Path) -> bool:
    if path is None:
        return True
    if not isinstance(path, str) or not Path(path).is_absolute():
        return False
    try:
        return same_project_root(path, root)
    except ExecutionTargetError:
        return False


def get_cached_session_token(project_root: str | Path) -> str:
    key = _session_cache_key(project_root)
    with _PROJECT_SESSION_LOCK:
        return _PROJECT_SESSION_TOKENS.get(key, "")


def _display_project_root(project_root: str | Path) -> str:
    try:
        return str(_resolve_project_root(project_root))
    except UnityMcpCoreError:
        return os.path.abspath(os.fspath(project_root))


def set_cached_session_token(project_root: str | Path, token: str | None) -> None:
    key = _session_cache_key(project_root)
    cleaned = str(token or "").strip()
    display = _display_project_root(project_root)
    with _PROJECT_SESSION_LOCK:
        if cleaned:
            _PROJECT_SESSION_TOKENS[key] = cleaned
            _PROJECT_DISPLAY_ROOTS[key] = display
        else:
            _PROJECT_SESSION_TOKENS.pop(key, None)
            _PROJECT_DISPLAY_ROOTS.pop(key, None)


def clear_cached_session_token(project_root: str | Path | None = None) -> None:
    with _PROJECT_SESSION_LOCK:
        if project_root is None:
            _PROJECT_SESSION_TOKENS.clear()
            _PROJECT_DISPLAY_ROOTS.clear()
        else:
            key = _session_cache_key(project_root)
            _PROJECT_SESSION_TOKENS.pop(key, None)
            _PROJECT_DISPLAY_ROOTS.pop(key, None)


def list_connected_project_roots() -> list[str]:
    """Return sorted unique project roots with active pooled Core sockets or session tokens."""

    with _PROJECT_POOL_LOCK:
        pool_keys = [binding[0] for binding, bucket in _PROJECT_CONNECTION_POOLS.items() if bucket]
    with _PROJECT_SESSION_LOCK:
        keys = set(pool_keys) | set(_PROJECT_SESSION_TOKENS)
        roots = {
            _PROJECT_DISPLAY_ROOTS.get(key, key)
            for key in keys
            if _PROJECT_DISPLAY_ROOTS.get(key, key)
        }
    return sorted(roots, key=str.casefold)


@contextmanager
def _project_core_rw_lock(
    project_root: str | Path,
    *,
    write: bool,
    timeout_seconds: float,
) -> Iterator[None]:
    """Serialize full write lifetimes without blocking project reads."""

    if not write:
        yield
        return
    root = _resolve_project_root(project_root)
    rw_lock = _get_project_rw_lock(os.path.normcase(str(root)))
    effective_timeout = max(0.0, float(timeout_seconds))
    deadline = time.monotonic() + effective_timeout
    admit = _RUNTIME_CORE_DISPATCH.get()
    ticket = object()
    with rw_lock.condition:
        rw_lock.writers.append(ticket)
        try:
            while True:
                # A status check must not mark a write as admitted before
                # _send_modern actually dispatches the approved call.
                if admit is not None and not admit(write=False, settlement_read=False):
                    raise UnityMcpRuntimeStopped("The runtime turn stopped before the queued Unity write was sent.")
                if not rw_lock.active_writer and rw_lock.writers[0] is ticket:
                    rw_lock.active_writer = True
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _queue_timeout_error(root, write=True, timeout_seconds=effective_timeout)
                rw_lock.condition.wait(min(remaining, _QUEUED_STOP_INTERVAL) if admit is not None else remaining)
        finally:
            rw_lock.writers.remove(ticket)
            rw_lock.condition.notify_all()
    try:
        yield
    finally:
        with rw_lock.condition:
            rw_lock.active_writer = False
            rw_lock.condition.notify_all()


def probe_unity_mcp_core_diagnostics(
    project_root: str | Path,
    *,
    timeout_seconds: float = 3.0,
    max_errors: int = 30,
) -> dict[str, Any]:
    """Read pre-handshake Core identity and compile state, including legacy Core."""

    root, descriptor, port, token, instance_id, project_id = load_core_diagnostic_binding(project_root)
    descriptor_protocol = descriptor.get("protocolVersion")
    protocol_version = descriptor_protocol if _is_protocol_version(descriptor_protocol) else MODERN_PROTOCOL_VERSION
    metadata = {
        "io.modelcontextprotocol/protocolVersion": protocol_version,
        "io.modelcontextprotocol/clientCapabilities": {},
        "io.modelcontextprotocol/clientInfo": {"name": "VRCForge FastAPI", "version": PRODUCT_VERSION},
        "io.vrcforge/protocolRange": {
            "minimum": MINIMUM_CORE_PROTOCOL_VERSION,
            "maximum": MODERN_PROTOCOL_VERSION,
        },
        "io.vrcforge/projectBinding": {
            "projectId": project_id,
            "instanceId": instance_id,
        },
    }
    result: dict[str, Any] = {
        "schema": "vrcforge.core_diagnostics.v1",
        "projectPath": str(root),
        "descriptor": {
            "protocolVersion": descriptor_protocol,
            "productVersion": descriptor.get("productVersion"),
            "toolContractVersion": descriptor.get("toolContractVersion"),
            "instanceId": instance_id,
            "projectId": descriptor.get("projectId") or descriptor.get("projectHash") or project_id,
            "projectIdSource": descriptor.get("projectIdSource"),
        },
        "coreInfo": None,
        "compileResult": None,
        "compileReplyReceived": False,
        "businessReadTimedOut": False,
        "handshakeVerified": False,
        "transportError": "",
        "transportErrorCauseCode": "",
        "transportErrorRetryable": False,
        "transportErrorDetails": None,
        "handshakeError": None,
    }
    try:
        with _project_core_rw_lock(root, write=False, timeout_seconds=timeout_seconds):
            with socket.create_connection(("127.0.0.1", port), timeout_seconds) as connection:
                connection.settimeout(timeout_seconds)
                core_info_response = _probe_core_request(connection, token, 0, "server/core-info", {})
                result["coreInfo"] = _probe_result_or_core_info(core_info_response)
                if isinstance(result["coreInfo"], dict) and isinstance(result["coreInfo"].get("compileSnapshot"), dict):
                    result["compileResult"] = {
                        "structuredContent": {"data": result["coreInfo"]["compileSnapshot"]}
                    }

                discover_response = _probe_core_request(
                    connection,
                    token,
                    1,
                    "server/discover",
                    {"_meta": metadata},
                )
                discover_message = discover_response.get("message") if isinstance(discover_response, dict) else None
                discover_error = discover_message.get("error") if isinstance(discover_message, dict) else None
                if isinstance(discover_error, dict):
                    result["handshakeError"] = discover_error
                    if result["coreInfo"] is None:
                        data = discover_error.get("data")
                        if isinstance(data, dict) and isinstance(data.get("coreInfo"), dict):
                            result["coreInfo"] = data["coreInfo"]
                    return result
                discover_info = discover_message.get("result") if isinstance(discover_message, dict) else None
                if (not isinstance(discover_info, dict)
                        or discover_info.get("projectId") != project_id
                        or discover_info.get("instanceId") != instance_id
                        or not _project_path_matches(discover_info.get("projectPath"), root)):
                    result["handshakeError"] = {
                        "message": "Core discovery did not confirm the selected project and instance.",
                    }
                    return result
                result["handshakeVerified"] = True
                compile_response = _probe_core_request(
                    connection,
                    token,
                    2,
                    "tools/call",
                    {
                        "name": "vrc_get_compile_errors",
                        "arguments": {
                            "maxErrors": max(1, min(int(max_errors), 200)),
                            "includeConsoleFallback": True,
                        },
                        "_meta": metadata,
                    },
                )
                compile_message = compile_response.get("message") if isinstance(compile_response, dict) else None
                result["compileReplyReceived"] = True
                if isinstance(compile_message, dict):
                    result["compileResult"] = compile_message.get("result")
    except (OSError, UnicodeError, json.JSONDecodeError, UnityMcpCoreError) as exc:
        result["businessReadTimedOut"] = (
            result["handshakeVerified"] and not result["compileReplyReceived"]
            and (isinstance(exc, TimeoutError) or getattr(exc, "cause_code", "") == "unity_core_timeout")
        )
        result["transportError"] = str(exc)
        result["transportErrorCauseCode"] = str(
            getattr(exc, "cause_code", "unity_core_diagnostics_failed")
        )
        result["transportErrorRetryable"] = bool(getattr(exc, "retryable", False))
        details = getattr(exc, "details", None)
        result["transportErrorDetails"] = dict(details) if isinstance(details, dict) else None
    return result


def _probe_core_request(
    connection: socket.socket,
    token: str,
    request_id: int,
    method: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    payload = authenticated_core_request(token, request_id, method, params)
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8", errors="strict")
    if len(encoded) + 1 > MAX_FRAME_BYTES:
        raise UnityMcpCoreError("Unity MCP Core diagnostics request is too large.")
    connection.sendall(encoded + b"\n")
    data = bytearray()
    while len(data) <= MAX_RESPONSE_FRAME_BYTES:
        value = connection.recv(1)
        if not value:
            raise UnityMcpCoreConnectionError("Unity MCP Core diagnostics connection closed unexpectedly.")
        if value == b"\n":
            decoded = json.loads(bytes(data).decode("utf-8", errors="strict"))
            if not isinstance(decoded, dict):
                raise UnityMcpCoreError("Unity MCP Core diagnostics response is invalid.")
            return decoded
        data.extend(value)
    raise UnityMcpCoreError("Unity MCP Core diagnostics response is too large.")


def _probe_result_or_core_info(response: dict[str, Any]) -> dict[str, Any] | None:
    message = response.get("message") if isinstance(response, dict) else None
    if not isinstance(message, dict):
        return None
    result = message.get("result")
    if isinstance(result, dict) and result.get("schema") == "vrcforge.core_info.v1":
        return result
    error = message.get("error")
    data = error.get("data") if isinstance(error, dict) else None
    core_info = data.get("coreInfo") if isinstance(data, dict) else None
    return core_info if isinstance(core_info, dict) else None


@contextmanager
def capture_unity_mcp_core_call_audits() -> Iterator[list[dict[str, Any]]]:
    """Collect safe Core call-audit records made in the current request context."""
    captured: list[dict[str, Any]] = []
    token = _ACTIVE_CALL_AUDIT_CAPTURE.set(captured)
    try:
        yield captured
    finally:
        _ACTIVE_CALL_AUDIT_CAPTURE.reset(token)


def _record_unity_mcp_core_call_audit(audit: dict[str, Any]) -> None:
    captured = _ACTIVE_CALL_AUDIT_CAPTURE.get()
    if captured is not None:
        captured.append(dict(audit))


def _unavailable_tool_error(name: str, *, required_feature: str = "") -> UnityMcpCoreError:
    unavailable = f"'{name}' with {required_feature}" if required_feature else f"'{name}'"
    err = UnityMcpCoreError(f"Unity MCP Core tool {unavailable} is unavailable in the connected Unity project.")
    err.cause_code = "unity_core_tool_unavailable"
    err.status = "not_executed"
    err.reason = "tool_unavailable"
    err.retryable = False
    err.request_sent = False
    err.tool_routing_started = False
    err.mutation_started = False
    err.committed = False
    err.commit_state = "not_started"
    err.details = {
        "kind": "tool_unavailable",
        "status": "not_executed",
        "reason": "tool_unavailable",
        "tool": name,
        "requestSent": False,
        "safeToRetry": False,
        "commitState": "not_started",
        "what": f"Unity tool {unavailable} was not executed because it is unavailable.",
        "why": f"The connected Unity MCP Core did not advertise {unavailable} in its active tool catalogue.",
        "next": {
            "action": "follow_instruction",
            "instruction": "Update or re-import the VRCForge Unity package in Unity, or inspect tools/list for available tools.",
        },
    }
    return err


class UnityMcpCoreClient:
    """Client for the sole VRCForge MCP 2026-07-28 Core contract."""

    def __init__(
        self,
        project_root: str | Path,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        if not isinstance(timeout_seconds, (int, float)) or isinstance(timeout_seconds, bool) or not 0 < timeout_seconds <= 600:
            raise ValueError("timeout_seconds must be between 0 and 600 seconds.")
        self._timeout_seconds = float(timeout_seconds)
        self._connection = self._load_connection_with_resume_wait(project_root)
        if self._connection.transport != "tcp-newline-jsonrpc":
            raise UnityMcpCoreError("Unity MCP Core transport is not supported.")

    def _load_connection_with_resume_wait(
        self,
        project_root: str | Path,
    ) -> UnityMcpCoreConnection:
        try:
            return load_unity_mcp_core_connection(project_root)
        except UnityMcpCoreConnectionError as first_exc:
            if not get_cached_session_token(project_root):
                raise _attach_connection_outcome(
                    first_exc,
                    request_sent=False,
                    timed_out=False,
                ) from None
            deadline = time.monotonic() + self._timeout_seconds
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _attach_connection_outcome(
                        first_exc,
                        request_sent=False,
                        timed_out=True,
                    ) from None
                time.sleep(min(_SESSION_RESUME_RETRY_SECONDS, remaining))
                try:
                    return load_unity_mcp_core_connection(project_root)
                except UnityMcpCoreConnectionError as exc:
                    if time.monotonic() >= deadline:
                        raise _attach_connection_outcome(
                            exc,
                            request_sent=False,
                            timed_out=True,
                        ) from None

    @property
    def protocol_version(self) -> str:
        return self._connection.negotiated_protocol_version

    def core_info(self) -> dict[str, Any]:
        """Read the compiled version of the paired Core without listing tools."""

        result = self._request("server/core-info", {})
        if not isinstance(result, dict) \
                or result.get("schema") != "vrcforge.core_info.v1" \
                or result.get("coreIdentity") != CORE_IDENTITY \
                or result.get("versionSource") != "compiled_constant" \
                or result.get("instanceId") != self._connection.instance_id \
                or result.get("projectId") != self._connection.project_id \
                or not _project_path_matches(result.get("projectPath"), self._connection.project_root):
            raise UnityMcpCoreError("Unity MCP Core identity or project binding is invalid.")
        return result

    def list_tools(self, *, exposure_layer: str = "planning") -> list[dict[str, Any]]:
        if exposure_layer not in {"planning", "execution"}:
            raise ValueError("exposure_layer must be planning or execution.")
        result = self._request("tools/list", {"exposureLayer": exposure_layer})
        tools = result.get("tools") if isinstance(result, dict) else None
        if not isinstance(tools, list) or not all(isinstance(tool, dict) for tool in tools):
            raise UnityMcpCoreError("Unity MCP Core returned an invalid tools list.")
        names = [tool.get("name") for tool in tools]
        if not all(isinstance(name, str) and name for name in names):
            raise UnityMcpCoreError("Unity MCP Core returned an invalid tools list.")
        returned_names = set(names)
        if len(returned_names) != len(names):
            raise UnityMcpCoreError("Unity MCP Core returned duplicate names in its tools list.")
        internal = returned_names & SCAN_SCOPE_TOOL_NAMES
        public = returned_names - internal

        expected_scope = EXPECTED_TOOL_NAMES & PLANNING_TOOL_NAMES if exposure_layer == "planning" else EXPECTED_TOOL_NAMES
        missing = sorted(expected_scope - public)
        extra = sorted(public - EXPECTED_TOOL_NAMES)
        if missing or extra:
            logger.warning(
                "Unity MCP Core %s tool catalogue differs from packaged contract "
                "(missing=%s, extra=%s); keeping Core connection active.",
                exposure_layer,
                missing,
                extra,
            )

        input_schemas = {}
        normalized_tools: list[dict[str, Any]] = []
        for tool in tools:
            name = tool["name"]
            input_schema = tool.get("inputSchema")
            if not isinstance(input_schema, dict) or input_schema.get("type") != "object":
                raise UnityMcpCoreError("Unity MCP Core tool metadata is invalid.")
            if name in SCAN_SCOPE_TOOL_NAMES:
                continue
            input_schemas[name] = input_schema
            item = dict(tool)
            annotations = dict(tool["annotations"]) if isinstance(tool.get("annotations"), dict) else {}
            metadata = dict(tool["_meta"]) if isinstance(tool.get("_meta"), dict) else {}
            is_read_only = name in READ_ONLY_TOOL_NAMES
            if not is_read_only:
                # Undeclared/extra Core tools stay write-classified and go through approval.
                annotations["readOnlyHint"] = None
                annotations["destructiveHint"] = True
                metadata["permission"] = "RequiresApproval"
            elif "permission" not in metadata:
                metadata["permission"] = "ReadOnly"
            item["annotations"] = annotations
            item["_meta"] = metadata
            if exposure_layer == "execution" or name in PLANNING_TOOL_NAMES or metadata.get("exposureLayer") == "planning":
                normalized_tools.append(item)
        binding = self._binding_key()
        with _PROJECT_TOOL_CATALOG_LOCK:
            entry = _PROJECT_TOOL_CATALOGS.setdefault(binding, {})
            if exposure_layer == "execution":
                entry["full"] = True
                entry["available"] = public
                entry["inputSchemas"] = input_schemas
            elif entry.get("full") is not True:
                entry["inputSchemas"] = {**entry.get("inputSchemas", {}), **input_schemas}
        return normalized_tools

    def _require_tool_feature(self, name: str, *, feature: str, required_fields: tuple[str, ...]) -> None:
        binding = self._binding_key()
        with _PROJECT_TOOL_CATALOG_LOCK:
            catalog = _PROJECT_TOOL_CATALOGS.get(binding, {})
            schema = catalog.get("inputSchemas", {}).get(name)
            full = catalog.get("full") is True
        if schema is None and not full:
            self.list_tools(exposure_layer="execution")
            binding = self._binding_key()
            with _PROJECT_TOOL_CATALOG_LOCK:
                schema = _PROJECT_TOOL_CATALOGS.get(binding, {}).get("inputSchemas", {}).get(name)
        properties = schema.get("properties") if isinstance(schema, dict) else None
        if not isinstance(properties, dict) or not all(field in properties for field in required_fields):
            raise _unavailable_tool_error(name, required_feature=feature)
        if feature == "action=update":
            action = properties["action"]
            allowed = action.get("enum") if isinstance(action, dict) else None
            if isinstance(allowed, list) and "update" not in allowed:
                raise _unavailable_tool_error(name, required_feature=feature)

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None,
                  *, execution_context: dict[str, Any] | None = None) -> dict[str, Any]:
        if not isinstance(name, str) or not name:
            raise ValueError("tool name is required.")
        if arguments is not None and not isinstance(arguments, dict):
            raise ValueError("tool arguments must be an object.")
        if execution_context is not None and not isinstance(execution_context, dict):
            raise ValueError("execution_context must be an object.")
        if name not in SCAN_SCOPE_TOOL_NAMES:
            binding = self._binding_key()
            with _PROJECT_TOOL_CATALOG_LOCK:
                catalog = _PROJECT_TOOL_CATALOGS.get(binding, {})
            if catalog.get("full") is True and name not in catalog.get("available", ()):
                raise _unavailable_tool_error(name)
        if isinstance(execution_context, dict) and execution_context.get("lane") == APP_SETUP_OUTFIT_POLL_LANE:
            if name != "vrc_setup_outfit" or not _is_strict_job_id_poll(arguments):
                raise ValueError("Setup Outfit job polling requires exact jobId arguments.")
        if isinstance(execution_context, dict) and execution_context.get("lane") == APP_UNITYPACKAGE_IMPORT_POLL_LANE:
            if name != "vrc_import_unitypackage" or not _is_strict_job_id_poll(arguments):
                raise ValueError("UnityPackage import job polling requires exact jobId arguments.")
        if isinstance(execution_context, dict) and execution_context.get("lane") == APP_BUILD_TEST_POLL_LANE:
            if not is_readonly_job_poll(name, arguments, execution_context):
                raise ValueError("Build & Test job polling requires exact jobId arguments.")
        if isinstance(execution_context, dict) and execution_context.get("lane") == APP_AVATAR_UPLOAD_POLL_LANE:
            if not is_readonly_job_poll(name, arguments, execution_context):
                raise ValueError("Avatar upload job polling requires exact jobId arguments.")
        call_arguments = arguments or {}
        if name == "vrc_add_modular_avatar_component" and call_arguments.get("action") == "update":
            self._require_tool_feature(
                name, feature="action=update",
                required_fields=("action", "componentIndex", "expectedComponentGlobalObjectId"),
            )
        if name == "vrc_reparent_gameobject" and "siblingIndex" in call_arguments:
            self._require_tool_feature(name, feature="siblingIndex", required_fields=("siblingIndex",))
        request_id = _new_request_id()
        started_at = time.perf_counter()
        audit_base = {
            "requestId": request_id,
            "toolName": name,
            "argumentKeys": sorted(call_arguments),
        }
        try:
            result = self._request(
                "tools/call",
                {"name": name, "arguments": call_arguments},
                execution_context=execution_context,
                request_id=request_id,
            )
            if not isinstance(result, dict):
                raise UnityMcpCoreError("Unity MCP Core returned an invalid tool result.")
            _validate_tool_result(result)
        except Exception as exc:
            _record_unity_mcp_core_call_audit(
                {
                    **audit_base,
                    "resultSummary": "error",
                    "durationMs": round((time.perf_counter() - started_at) * 1000, 3),
                    "errorClass": type(exc).__name__,
                }
            )
            raise
        audited = dict(result)
        metadata = dict(audited.get("_meta") or {}) if isinstance(audited.get("_meta"), dict) else {}
        structured = audited.get("structuredContent")
        operation_context = current_operation_context()
        if operation_context and isinstance(structured, dict):
            structured = dict(structured)
            structured.setdefault("operationId", operation_context.get("operationId"))
            audited["structuredContent"] = structured
        status = "error" if audited.get("isError") is True else (
            "pending" if isinstance(structured, dict) and structured.get("_mcp_status") == "pending" else "complete"
        )
        call_audit = {
            **audit_base,
            "resultSummary": status,
            "durationMs": round((time.perf_counter() - started_at) * 1000, 3),
        }
        metadata["io.vrcforge/callAudit"] = call_audit
        _record_unity_mcp_core_call_audit(call_audit)
        audited["_meta"] = metadata
        return audited

    def _request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        execution_context: dict[str, Any] | None = None,
        request_id: int | None = None,
    ) -> Any:
        if method in {"tools/call", "server/wait-build-test"} and os.name == "nt" and _RUNTIME_CORE_DISPATCH.get() is not None:
            from backend.unity.window_captures import observe_invocation_windows
            return observe_invocation_windows(self._connection.process_id, lambda: self._modern_request(
                method, params, execution_context=execution_context, request_id=request_id), tool_result=method == "tools/call")
        return self._modern_request(method, params, execution_context=execution_context, request_id=request_id)

    def _modern_request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        execution_context: dict[str, Any] | None,
        request_id: int | None = None,
    ) -> Any:
        is_business_read = method == "tools/call" and is_direct_read_call(
            params.get("name"), params.get("arguments") or {},
        )
        is_write = (method == "tools/call" and not is_business_read and isinstance(execution_context, dict)
                    and execution_context.get("lane") in {"approved_write", "external_mcp_write"})
        with _project_core_rw_lock(
            self._connection.project_root, write=is_write, timeout_seconds=self._timeout_seconds,
        ):
            try:
                result = self._single_modern_request(
                    method, params, execution_context=execution_context, request_id=request_id,
                    is_write=is_write, is_business_read=is_business_read,
                )
            except UnityMcpCoreConnectionError as exc:
                if not is_write or getattr(exc, "request_sent", None) is False:
                    raise
                # The submission response can be lost after acceptance. Recover only
                # by its existing execution id; never replay the tools/call message.
                result = self.recover_write_operation(
                    params["name"], execution_context=execution_context,
                )
                timed_out = getattr(exc, "reason", "") == "unity_core_response_timeout"
                if result is None:
                    raise self._unresolved_write_operation(execution_context, timed_out=timed_out) from exc
                if timed_out:
                    metadata = result.get("_meta")
                    return {**result, "_meta": {
                        **(metadata if isinstance(metadata, dict) else {}),
                        WRITE_TIMEOUT_RECOVERY_META: "recovered",
                    }}
                return result
            if is_write and isinstance(result, dict) and result.get("schema") == "vrcforge.write-operation.v1":
                return self._await_write_operation(result, params["name"], execution_context)
            return result

    def _query_write_operation(
        self, execution_id: str, job_id: str | None = None, *, cancel: bool = False,
    ) -> dict[str, Any]:
        # Re-read the descriptor: a package import can reload Core and replace
        # its instance while this same operation remains in Unity SessionState.
        reader = UnityMcpCoreClient(
            self._connection.project_root, timeout_seconds=min(self._timeout_seconds, 5.0),
        )
        arguments = {"executionId": execution_id}
        if job_id:
            arguments["jobId"] = job_id
        method = "server/cancel-write-operation" if cancel else "server/write-operation"
        return reader._request(method, arguments)

    def stop_build_test(self, *, session_id: str, turn_id: str, client_turn_id: str) -> bool:
        result = self._request(
            "server/stop-build-test",
            {"sessionId": session_id, "turnId": turn_id, "clientTurnId": client_turn_id},
            execution_context={"lane": "app_build_test_stop"},
        )
        return isinstance(result, dict) and result.get("stopRequested") is True

    def recover_write_operation(
        self, tool_name: str, *, execution_context: dict[str, Any],
    ) -> dict[str, Any] | None:
        """One read-only reconciliation of a lost receipt, without replaying a write."""
        from unity_write_operation_polling import write_operation_result
        execution_id = str(execution_context.get("executionId") or "")
        if not execution_id:
            return None
        try:
            snapshot = self._query_write_operation(execution_id)
            result = write_operation_result(snapshot, execution_id=execution_id, tool_name=tool_name)
            if result is not None:
                _validate_tool_result(result)
            return result
        except (UnityMcpCoreError, OSError, ValueError):
            return None

    @staticmethod
    def _unresolved_write_operation(execution_context, snapshot=None, *, timed_out=False):
        snapshot = snapshot or {}
        error = UnityMcpCoreConnectionError(
            "The submitted Unity write outcome is unknown. Check its receipt before taking any further action."
        )
        error.cause_code = "unity_write_operation_unresolved"
        error.status = "unknown"
        error.reason = "unity_write_operation_unresolved"
        error.request_sent = True
        error.retryable = False
        error.tool_routing_started = True
        error.mutation_started = None
        error.committed = None
        error.commit_state = "unknown"
        error.details = {
            "status": "unknown",
            "reason": "unity_write_operation_unresolved",
            "requestSent": True,
            "what": "Submitted Unity write outcome is unknown.",
            "why": "The write request was sent to Unity, but its completion receipt could not be confirmed before timeout or disconnect.",
            "next": {
                "action": "follow_instruction",
                "instruction": "Read back the target first to determine whether the change took effect.",
            },
            "executionId": str(execution_context.get("executionId") or ""),
            "jobId": snapshot.get("jobId"),
            "operationStatus": snapshot.get("status"),
            "commitState": "unknown",
            "recoveryAction": "query_receipt",
            "safeToRetry": False,
            **({"writeTimeoutRecovery": "unresolved"} if timed_out else {}),
        }
        return error

    def _await_write_operation(self, snapshot, tool_name, execution_context):
        from unity_write_operation_polling import write_operation_result
        execution_id = str(execution_context.get("executionId") or "")
        deadline = time.monotonic() + self._timeout_seconds
        job_id = snapshot.get("jobId")
        admit = _RUNTIME_CORE_DISPATCH.get()
        binding = self._binding_key()
        with _PROJECT_TOOL_CATALOG_LOCK:
            can_cancel = _PROJECT_TOOL_CATALOGS.get(binding, {}).get("supportsWriteOperationCancellation") is True
        check_stop = admit if can_cancel else None
        while True:
            result = write_operation_result(snapshot, execution_id=execution_id, tool_name=tool_name)
            if result is not None:
                _validate_tool_result(result)
                return result
            timed_out = time.monotonic() >= deadline
            if snapshot.get("status") in {"unknown", "not_found", "expired", "failed", "done"} or timed_out:
                raise self._unresolved_write_operation(execution_context, snapshot, timed_out=timed_out)
            delay = max(0.25, min(float(snapshot.get("retryAfterMs", 500)) / 1000, 2.0))
            poll_at = min(deadline, time.monotonic() + delay)
            cancelled = None
            while (remaining := poll_at - time.monotonic()) > 0:
                if check_stop is not None and not check_stop(write=False, settlement_read=False):
                    check_stop = None
                    try:
                        cancelled = self._query_write_operation(execution_id, job_id, cancel=True)
                    except UnityMcpCoreError:
                        # A lost cancellation reply leaves the ordinary receipt
                        # authoritative. Never replay the approved tool call.
                        pass
                    break
                time.sleep(min(remaining, _QUEUED_STOP_INTERVAL) if check_stop is not None else remaining)
            if cancelled is not None:
                snapshot = cancelled
                continue
            try:
                snapshot = self._query_write_operation(execution_id, job_id)
            except UnityMcpCoreConnectionError as exc:
                # A domain reload temporarily removes/replaces the descriptor.
                # The next step is another status read, never another write.
                if time.monotonic() >= deadline:
                    raise self._unresolved_write_operation(execution_context, snapshot, timed_out=True) from exc

    def _binding_key(self) -> tuple[str, str, int, str, str]:
        project_root = getattr(self._connection, "project_root", None) or getattr(self, "_project_root", "") or ""
        return (
            _session_cache_key(project_root) if project_root else "",
            str(getattr(self._connection, "host", "") or ""),
            int(getattr(self._connection, "port", 0) or 0),
            str(getattr(self._connection, "instance_id", "") or ""),
            str(getattr(self._connection, "discovery_token", "") or ""),
        )

    def _evict_project_bindings(self, *, keep_binding: tuple[str, str, int, str, str] | None = None) -> None:
        project_root = getattr(self._connection, "project_root", None) or getattr(self, "_project_root", "") or ""
        if not project_root:
            return
        project_key = _session_cache_key(project_root)
        to_close: list[socket.socket] = []
        with _PROJECT_POOL_LOCK:
            for existing in list(_PROJECT_CONNECTION_POOLS):
                if existing[0] == project_key and existing != keep_binding:
                    to_close.extend(_PROJECT_CONNECTION_POOLS.pop(existing, ()))
        for sock in to_close:
            _safe_close_socket(sock)
        with _PROJECT_TOOL_CATALOG_LOCK:
            for existing in list(_PROJECT_TOOL_CATALOGS):
                if existing[0] == project_key and existing != keep_binding:
                    _PROJECT_TOOL_CATALOGS.pop(existing, None)

    def _checkout_connection(self) -> tuple[socket.socket, bool]:
        binding = self._binding_key()
        self._evict_project_bindings(keep_binding=binding)
        while True:
            sock: socket.socket | None = None
            with _PROJECT_POOL_LOCK:
                bucket = _PROJECT_CONNECTION_POOLS.get(binding)
                if bucket:
                    sock = bucket.pop()
                    if not bucket:
                        _PROJECT_CONNECTION_POOLS.pop(binding, None)
            if sock is None:
                break
            if not _socket_is_closed(sock):
                try:
                    sock.settimeout(self._timeout_seconds)
                    return sock, True
                except OSError:
                    _safe_close_socket(sock)
                    continue
            _safe_close_socket(sock)
        return self._open_and_discover(), False

    def _checkin_connection(self, sock: socket.socket) -> None:
        if _socket_is_closed(sock):
            _safe_close_socket(sock)
            return
        binding = self._binding_key()
        display = _display_project_root(self._connection.project_root)
        with _PROJECT_SESSION_LOCK:
            _PROJECT_DISPLAY_ROOTS.setdefault(binding[0], display)
        with _PROJECT_POOL_LOCK:
            bucket = _PROJECT_CONNECTION_POOLS.setdefault(binding, [])
            if len(bucket) >= _MAX_IDLE_CONNECTIONS_PER_PROJECT:
                _safe_close_socket(sock)
                return
            bucket.append(sock)

    def _validate_discovery_response(self, discovery: Any) -> None:
        supported = discovery.get("supportedVersions") if isinstance(discovery, dict) else None
        if not isinstance(supported, list) or not all(isinstance(version, str) for version in supported) \
                or self._connection.negotiated_protocol_version not in supported \
                or discovery.get("coreIdentity") != self._connection.core_identity \
                or discovery.get("instanceId") != self._connection.instance_id \
                or discovery.get("projectId") != self._connection.project_id \
                or not _project_path_matches(discovery.get("projectPath"), self._connection.project_root):
            raise UnityMcpCoreError("Unity MCP Core modern discovery failed.")
        binding = self._binding_key()
        with _PROJECT_TOOL_CATALOG_LOCK:
            entry = _PROJECT_TOOL_CATALOGS.setdefault(binding, {})
            entry["toolContractVersion"] = discovery.get("toolContractVersion")
            if discovery.get("supportsWriteOperationCancellation") is True:
                entry["supportsWriteOperationCancellation"] = True
        discovered_token = discovery.get("sessionToken") if isinstance(discovery, dict) else None
        if isinstance(discovered_token, str) and discovered_token.strip():
            set_cached_session_token(self._connection.project_root, discovered_token.strip())

    def _open_and_discover(self) -> socket.socket:
        cached_token = get_cached_session_token(self._connection.project_root)
        deadline = (
            time.monotonic() + self._timeout_seconds
            if cached_token
            else None
        )
        while True:
            connection: socket.socket | None = None
            try:
                remaining = (
                    self._timeout_seconds
                    if deadline is None
                    else max(0.05, deadline - time.monotonic())
                )
                connection = self._open_connection(timeout=remaining)
                logger.info(
                    "Unity MCP Core connected (%s:%s, project=%s)",
                    self._connection.host,
                    self._connection.port,
                    self._connection.project_root,
                )
                self._send_modern(connection, 1, "server/discover", {})
                discovery = self._receive_modern_response(connection, 1)
                self._validate_discovery_response(discovery)
                logger.info(
                    "Unity MCP Core handshake completed (project=%s, version=%s)",
                    self._connection.project_root,
                    discovery.get("coreVersion") or discovery.get("productVersion") or self._connection.product_version,
                )
                return connection
            except (OSError, UnicodeError, json.JSONDecodeError, UnityMcpCoreConnectionError) as exc:
                _safe_close_socket(connection)
                if deadline is None or time.monotonic() >= deadline:
                    timed_out = (
                        deadline is not None
                        or isinstance(exc, TimeoutError)
                        or "timed out" in str(exc).lower()
                        or getattr(exc, "cause_code", "") == "unity_core_timeout"
                    )
                    if isinstance(exc, UnityMcpCoreConnectionError):
                        raise _attach_connection_outcome(
                            exc, request_sent=False, timed_out=timed_out,
                        ) from None
                    failure = UnityMcpCoreConnectionError(
                        _bounded_error_message("Unity MCP Core connection failed.", exc)
                    )
                    failure.cause_code = "unity_core_timeout" if timed_out else "unity_core_connection_failed"
                    raise _attach_connection_outcome(
                        failure, request_sent=False, timed_out=timed_out,
                    ) from exc
                time.sleep(min(_SESSION_RESUME_RETRY_SECONDS, max(0.0, deadline - time.monotonic())))
                try:
                    self._connection = load_unity_mcp_core_connection(
                        self._connection.project_root,
                    )
                except UnityMcpCoreConnectionError:
                    pass
            except Exception:
                _safe_close_socket(connection)
                raise

    def _single_modern_request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        execution_context: dict[str, Any] | None,
        request_id: int | None = None,
        is_write: bool,
        is_business_read: bool,
    ) -> Any:
        def receive(connection: socket.socket, call_id: int) -> Any:
            if is_business_read or method == "server/wait-build-test":
                return self._receive_business_read(connection, call_id)
            return self._receive_modern_response(connection, call_id)

        sent_state = {"sent": False}
        try:
            connection, reused = self._checkout_connection()
            call_id = request_id if request_id is not None else 2
            try:
                self._send_modern(
                    connection,
                    call_id,
                    method,
                    params,
                    execution_context=execution_context,
                    mark_sent=lambda: sent_state.__setitem__("sent", True),
                )
                response = receive(connection, call_id)
            except (OSError, UnityMcpCoreConnectionError):
                _safe_close_socket(connection)
                if not reused or (is_write and sent_state["sent"]):
                    raise
                logger.info(
                    "Unity MCP Core pooled connection closed; reconnecting (%s)",
                    self._connection.project_root,
                )
                self._evict_project_bindings()
                try:
                    self._connection = load_unity_mcp_core_connection(
                        self._connection.project_root,
                    )
                except UnityMcpCoreConnectionError:
                    pass
                sent_state["sent"] = False
                fresh = self._open_and_discover()
                try:
                    self._send_modern(
                        fresh,
                        call_id,
                        method,
                        params,
                        execution_context=execution_context,
                        mark_sent=lambda: sent_state.__setitem__("sent", True),
                    )
                    response = receive(fresh, call_id)
                except Exception:
                    _safe_close_socket(fresh)
                    raise
                self._checkin_connection(fresh)
                return response
            except Exception:
                _safe_close_socket(connection)
                raise
            self._checkin_connection(connection)
            return response
        except UnityMcpCoreConnectionError as exc:
            timed_out = (
                isinstance(exc, TimeoutError)
                or "timed out" in str(exc).lower()
                or getattr(exc, "cause_code", "") == "unity_core_timeout"
            )
            raise _attach_connection_outcome(
                exc, request_sent=sent_state["sent"], timed_out=timed_out,
            ) from None
        except UnityMcpCoreError:
            raise
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            timed_out = isinstance(exc, TimeoutError) or "timed out" in str(exc).lower()
            failure = UnityMcpCoreConnectionError(_bounded_error_message("Unity MCP Core connection failed.", exc))
            failure.cause_code = "unity_core_timeout" if timed_out else "unity_core_connection_failed"
            failure.details = _bounded_cause(failure.cause_code, exc)
            raise _attach_connection_outcome(
                failure, request_sent=sent_state["sent"], timed_out=timed_out,
            ) from exc

    def _open_connection(self, *, timeout: float | None = None) -> socket.socket:
        effective_timeout = self._timeout_seconds if timeout is None else max(0.05, float(timeout))
        connection = socket.create_connection((self._connection.host, self._connection.port), effective_timeout)
        connection.settimeout(effective_timeout)
        return connection

    def _send_modern(self, connection: socket.socket, request_id: int, method: str, params: dict[str, Any],
                     *, execution_context: dict[str, Any] | None = None,
                     mark_sent: Callable[[], None] | None = None) -> None:
        if method in {"tools/call", "tools/list"}:
            binding = self._binding_key()
            with _PROJECT_TOOL_CATALOG_LOCK:
                catalog = _PROJECT_TOOL_CATALOGS.get(binding, {})
                revision = catalog.get("toolContractVersion")
            if revision is None or revision == "":
                revision = getattr(self._connection, "tool_contract_version", "")
            if blocker := core_tool_contract_blocker(revision):
                raise UnityMcpCoreUpgradeRequired(str(revision), blocker)
        request_params = dict(params)
        tool_arguments = params.get("arguments")
        editor_path = self._connection.descriptor_project_path
        if method == "tools/call" and isinstance(tool_arguments, dict) and editor_path:
            # Unity tools can compare these arguments against Application.dataPath.
            # Preserve its spelling after confirming the caller selected the same project.
            aliases = {}
            for key in ("projectPath", "expectedProjectPath"):
                path = tool_arguments.get(key)
                if isinstance(path, str) and path != editor_path and _project_path_matches(path, self._connection.project_root):
                    aliases[key] = editor_path
            if aliases:
                request_params["arguments"] = {**tool_arguments, **aliases}
        session_token = get_cached_session_token(self._connection.project_root)
        metadata: dict[str, Any] = {
            "io.modelcontextprotocol/protocolVersion": self._connection.negotiated_protocol_version,
            "io.modelcontextprotocol/clientCapabilities": {},
            "io.modelcontextprotocol/clientInfo": {"name": "VRCForge FastAPI", "version": PRODUCT_VERSION},
            "io.vrcforge/protocolRange": {
                "minimum": MINIMUM_CORE_PROTOCOL_VERSION,
                "maximum": MODERN_PROTOCOL_VERSION,
            },
            "io.vrcforge/projectBinding": {
                "projectId": self._connection.project_id,
                "instanceId": self._connection.instance_id,
            },
        }
        if session_token:
            metadata["io.vrcforge/sessionToken"] = session_token
        if execution_context is not None:
            metadata["io.vrcforge/toolContractVersion"] = TOOL_CONTRACT_VERSION
            approved_execution = _json_object_copy(execution_context)
            approved_execution["clientProcessId"] = os.getpid()
            approved_execution.setdefault("projectId", self._connection.project_id)
            approved_execution.setdefault("instanceId", self._connection.instance_id)
            if session_token:
                approved_execution["sessionToken"] = session_token
            metadata["io.vrcforge/approvedExecution"] = approved_execution
            if execution_context.get("lane") in {"approved_write", "external_mcp_write"}:
                metadata["io.vrcforge/asyncWrite"] = True
        operation_context = current_operation_context()
        if operation_context is not None:
            metadata["io.vrcforge/operationId"] = operation_context.get("operationId")
        request_params["_meta"] = metadata
        frame = authenticated_core_request(
            self._connection.discovery_token, request_id, method, request_params,
        )
        admit = _RUNTIME_CORE_DISPATCH.get()
        if admit is not None and method in {"tools/call", "server/wait-build-test"}:
            lane = (execution_context or {}).get("lane")
            name = str(params.get("name") or "")
            arguments = params.get("arguments") or {}
            if lane != "app_safety_control":
                read = method == "server/wait-build-test" or is_direct_read_call(name, arguments) or is_readonly_job_poll(name, arguments, execution_context)
                write = lane in {"approved_write", "external_mcp_write"} and not read
                settlement = _RUNTIME_CORE_WRITE_SETTLEMENT.get()
                settlement_read = bool(read and settlement and settlement.write_admitted)
                if not admit(write=write, settlement_read=settlement_read):
                    raise UnityMcpRuntimeStopped("The runtime turn stopped before sending this Unity tool call.")
                if settlement is not None and write:
                    settlement.write_admitted = True
        self._write_line(connection, frame)
        if mark_sent is not None:
            mark_sent()

    def _receive_modern_response(self, connection: socket.socket, expected_id: int) -> Any:
        return self._validate_response(self._read_line(connection), expected_id, require_complete=True)

    def _receive_business_read(self, connection: socket.socket, expected_id: int) -> Any:
        from unity_editor_wait_diagnostics import diagnose_unity_editor_wait

        deadline = time.monotonic() + self._timeout_seconds
        admit = _RUNTIME_CORE_DISPATCH.get()
        poll_interval = _READ_STOP_POLL_INTERVAL if admit is not None else _EDITOR_WAIT_PROBE_INTERVAL
        next_editor_probe = time.monotonic() + _EDITOR_WAIT_PROBE_INTERVAL
        connection.settimeout(min(poll_interval, _EDITOR_WAIT_PROBE_INTERVAL, self._timeout_seconds))

        def after_idle() -> None:
            nonlocal next_editor_probe
            current_admit = _RUNTIME_CORE_DISPATCH.get()
            settlement = _RUNTIME_CORE_WRITE_SETTLEMENT.get()
            if current_admit is not None and not current_admit(
                write=False, settlement_read=bool(settlement and settlement.write_admitted),
            ):
                failure = UnityMcpCoreError("The runtime turn stopped while waiting for this Unity read.")
                failure.cause_code = UnityMcpRuntimeStopped.cause_code
                failure.details = {"requestSent": True}
                raise failure
            now = time.monotonic()
            timed_out = now >= deadline
            if not timed_out and now < next_editor_probe:
                connection.settimeout(max(0.001, min(poll_interval, next_editor_probe - now, deadline - now)))
                return
            next_editor_probe = now + _EDITOR_WAIT_PROBE_INTERVAL
            editor = diagnose_unity_editor_wait(
                self._connection.project_root, {"processId": self._connection.process_id},
                modal_only=not timed_out,
            )
            if editor is None:
                after = time.monotonic()
                connection.settimeout(max(0.001, min(poll_interval, next_editor_probe - after, deadline - after)))
                return
            failure = UnityMcpCoreError(editor["reason"])
            failure.cause_code = (
                "unity_editor_dialog_waiting" if editor["state"] == "native_dialog" else "unity_core_timeout"
            )
            failure.details = {
                "requestSent": True,
                "handshakeVerified": True,
                "what": "Unity did not return a result for the requested read.",
                "why": editor["reason"],
                "editorDiagnostics": editor,
                "next": editor["next"],
            }
            raise failure

        frame = self._read_line(connection, after_idle=after_idle)
        return self._validate_response(frame, expected_id, require_complete=True)

    @staticmethod
    def _validate_response(envelope: Any, expected_id: int, *, require_complete: bool) -> Any:
        if not isinstance(envelope, dict) or envelope.get("schema") != TRANSPORT_SCHEMA:
            raise UnityMcpCoreError("Unity MCP Core returned an invalid transport response.")
        message = envelope.get("message")
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or message.get("id") != expected_id:
            raise UnityMcpCoreError("Unity MCP Core returned an invalid JSON-RPC response.")
        if "error" in message:
            error = message.get("error")
            code = error.get("code") if isinstance(error, dict) else None
            error_message = error.get("message") if isinstance(error, dict) else None
            data = error.get("data") if isinstance(error, dict) else None
            core_info = data.get("coreInfo") if isinstance(data, dict) else None
            summary = ""
            if isinstance(core_info, dict):
                summary = (
                    f" core={str(core_info.get('coreIdentity', ''))[:100]}"
                    f" version={str(core_info.get('coreVersion', ''))[:80]}"
                    f" protocol={str(core_info.get('protocolRange', ''))[:120]}"
                    f" instance={str(core_info.get('instanceId', ''))[:100]}"
                )
            failure = UnityMcpCoreError(
                f"Unity MCP Core rejected the request (code={code}): "
                f"{str(error_message or 'request rejected')[:240]}.{summary}"
            )
            failure.cause_code = "unity_core_jsonrpc_error"
            failure.details = {
                "kind": "json_rpc_error",
                "code": code,
                "message": str(error_message or "")[:240],
                "data": _bounded_json_value(data),
            }
            raise failure
        if "result" not in message:
            failure = UnityMcpCoreError("Unity MCP Core returned an invalid JSON-RPC response.")
            failure.cause_code = "unity_core_jsonrpc_missing_result"
            failure.details = {"kind": "invalid_json_rpc", "missing": "result"}
            raise failure
        result = message["result"]
        # Write-operation receipts are a distinct modern shape (submit-once,
        # poll-by-executionId), not tool results; recognize them explicitly.
        if require_complete and not (isinstance(result, dict) and (
                result.get("resultType") == "complete"
                or result.get("schema") == "vrcforge.write-operation.v1")):
            failure = UnityMcpCoreError("Unity MCP Core returned an incomplete modern result.")
            failure.cause_code = "unity_core_invalid_result_shape"
            failure.details = {
                "kind": "invalid_result_shape",
                "resultType": str(result.get("resultType") or "")[:80] if isinstance(result, dict) else None,
                "actualType": type(result).__name__[:80],
            }
            raise failure
        return result

    @staticmethod
    def _write_line(connection: socket.socket, payload: dict[str, Any]) -> None:
        encoded = _encode_payload(payload, "request")
        if b"\n" in encoded or len(encoded) + 1 > MAX_FRAME_BYTES:
            raise UnityMcpCoreError("Unity MCP Core request is too large.")
        connection.sendall(encoded + b"\n")

    @staticmethod
    def _read_line(connection: socket.socket, *, after_idle: Callable[[], None] | None = None) -> dict[str, Any]:
        data = bytearray()
        while len(data) <= MAX_RESPONSE_FRAME_BYTES:
            try:
                byte = connection.recv(1)
            except TimeoutError:
                if after_idle is None:
                    raise
                after_idle()
                continue
            if not byte:
                raise UnityMcpCoreConnectionError("Unity MCP Core connection closed unexpectedly.")
            if byte == b"\n":
                if not data:
                    raise UnityMcpCoreError("Unity MCP Core response is invalid.")
                return _decode_payload(bytes(data), "response")
            data.extend(byte)
        raise UnityMcpCoreError("Unity MCP Core response is invalid.")




def _validate_tool_result(result: dict[str, Any]) -> None:
    content = result.get("content")
    if not isinstance(result.get("isError"), bool) \
            or not isinstance(content, list) or not content \
            or not all(
                isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
                and bool(block["text"].strip())
                for block in content
            ):
        raise UnityMcpCoreError("Unity MCP Core returned an invalid tool result.")

    structured = result.get("structuredContent")
    if result["isError"] is False:
        if not isinstance(structured, dict) or structured.get("success") is not True:
            raise UnityMcpCoreError("Unity MCP Core returned an invalid tool result.")
    elif structured is not None \
            and (not isinstance(structured, dict) or structured.get("success") is not False):
        raise UnityMcpCoreError("Unity MCP Core returned an invalid tool result.")


def is_readonly_job_poll(name: str, arguments: Any, execution_context: Any) -> bool:
    """Recognize exact status queries, including the Core's read-only job tool."""
    if name == "vrc_poll_job":
        return _is_strict_job_poll(arguments, "job_id")
    if not isinstance(execution_context, dict):
        return False
    tools = {
        APP_SETUP_OUTFIT_POLL_LANE: ("vrc_setup_outfit",),
        APP_UNITYPACKAGE_IMPORT_POLL_LANE: ("vrc_import_unitypackage",),
        APP_BUILD_TEST_POLL_LANE: ("vrc_build_test_avatar", "vrc_build_test_world"),
        APP_AVATAR_UPLOAD_POLL_LANE: ("vrc_build_and_upload_avatar",),
    }.get(execution_context.get("lane"), ())
    return name in tools and _is_strict_job_id_poll(arguments)


def _is_strict_job_id_poll(arguments: Any) -> bool:
    return _is_strict_job_poll(arguments, "jobId")


def _is_strict_job_poll(arguments: Any, key: str) -> bool:
    if not isinstance(arguments, dict) or set(arguments) != {key}:
        return False
    job_id = arguments.get(key)
    if not isinstance(job_id, str) or len(job_id) != 32:
        return False
    return all(character in "0123456789abcdefABCDEF" for character in job_id)


def _encode_payload(payload: dict[str, Any], direction: str) -> bytes:
    try:
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        failure = UnityMcpCoreError("Unity MCP Core " + direction + " is invalid.")
        failure.cause_code = "unity_core_serialization_failed"
        failure.details = _bounded_cause(failure.cause_code, exc)
        raise failure from exc
    if not 0 < len(encoded) <= MAX_FRAME_BYTES:
        failure = UnityMcpCoreError("Unity MCP Core " + direction + " is too large.")
        failure.cause_code = "unity_core_frame_too_large"
        failure.details = {"kind": "frame_too_large", "maxBytes": MAX_FRAME_BYTES}
        raise failure
    return encoded


def _new_request_id() -> int:
    return 2 + int.from_bytes(os.urandom(8), "big") % (2**63 - 3)


def _decode_payload(data: bytes, direction: str) -> dict[str, Any]:
    try:
        value = json.loads(data.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        failure = UnityMcpCoreError("Unity MCP Core " + direction + " is invalid.")
        failure.cause_code = "unity_core_deserialization_failed"
        failure.details = _bounded_cause(failure.cause_code, exc)
        raise failure from exc
    if not isinstance(value, dict):
        raise UnityMcpCoreError("Unity MCP Core " + direction + " is invalid.")
    return value


def _bounded_error_message(prefix: str, error: BaseException) -> str:
    detail = str(error).replace("\r", " ").replace("\n", " ").strip()[:180]
    return f"{prefix}: {detail}" if detail else prefix


def _bounded_cause(kind: str, error: BaseException) -> dict[str, str]:
    return {
        "kind": kind,
        "exceptionType": type(error).__name__[:80],
        "message": str(error).replace("\r", " ").replace("\n", " ").strip()[:240],
    }


def _bounded_json_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:500]
    if isinstance(value, list):
        return [_bounded_json_value(item) for item in value[:20]]
    if isinstance(value, dict):
        return {str(key)[:80]: _bounded_json_value(item) for key, item in list(value.items())[:30]}
    return type(value).__name__[:80]


def _json_object_copy(value: dict[str, Any]) -> dict[str, Any]:
    try:
        copied = json.loads(json.dumps(value, ensure_ascii=False))
    except (TypeError, ValueError, UnicodeError):
        raise ValueError("execution_context must be JSON-compatible.") from None
    if not isinstance(copied, dict):
        raise ValueError("execution_context must be an object.")
    return copied
