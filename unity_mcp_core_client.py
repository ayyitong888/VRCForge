"""Bounded client for the project-scoped VRCForge Unity MCP Core transport."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import os
import select
import socket
import struct
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

from unity_mcp_core_auth import (
    TRANSPORT_SCHEMA, MODERN_PROTOCOL_VERSION, MINIMUM_CORE_PROTOCOL_VERSION,
    UnityMcpCoreError, UnityMcpCoreConnectionError, UnityMcpCoreConnection,
    load_unity_mcp_core_connection, load_core_diagnostic_binding,
    authenticated_core_request, _resolve_project_root, _is_protocol_version,
)
from operation_context import current_operation_context

from unity_mcp_tool_contract import (
    CORE_IDENTITY,
    EXPECTED_TOOL_NAMES,
    HANDSHAKE_PROTOCOL,
    PLANNING_TOOL_NAMES,
    PREVIOUS_CORE_TOOL_CONTRACT_VERSION,
    PREVIOUS_CORE_TOOL_NAMES,
    PRODUCT_VERSION,
    READ_ONLY_TOOL_NAMES,
    SCAN_SCOPE_TOOL_NAMES,
    TOOL_CONTRACT_VERSION,
    is_direct_read_call,
)


APP_SETUP_OUTFIT_POLL_LANE = "app_setup_outfit_poll"
APP_UNITYPACKAGE_IMPORT_POLL_LANE = "app_unitypackage_import_poll"
APP_BUILD_TEST_POLL_LANE = "app_build_test_poll"
APP_AVATAR_UPLOAD_POLL_LANE = "app_avatar_upload_poll"
SIBLING_ORDER_MINIMUM_CORE_CONTRACT_VERSION = 175
SUPPORTED_PROTOCOL_VERSIONS = (MODERN_PROTOCOL_VERSION,)
MAX_FRAME_BYTES = 1024 * 1024
MAX_RESPONSE_FRAME_BYTES = 8 * 1024 * 1024
DEFAULT_TIMEOUT_SECONDS = 5.0
_EDITOR_WAIT_PROBE_INTERVAL = 3.0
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


class _ProjectCoreRWLock:
    """Writer-preferring per-project RW lock: reads run concurrently, writes queue."""

    def __init__(self) -> None:
        self.condition = threading.Condition()
        self.active_readers = 0
        self.active_writer = False
        self.waiting_writers = 0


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
    try:
        resolved = str(_resolve_project_root(project_root))
    except UnityMcpCoreError:
        resolved = os.path.abspath(os.fspath(project_root))
    return resolved.casefold() if os.name == "nt" else resolved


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
    close_cached_core_connections(project_root)


@contextmanager
def _project_core_rw_lock(
    project_root: str | Path,
    *,
    write: bool,
    timeout_seconds: float,
) -> Iterator[None]:
    """Serialize Core writes per project while allowing concurrent reads."""

    root = _resolve_project_root(project_root)
    key = _session_cache_key(root)
    rw_lock = _get_project_rw_lock(key)
    effective_timeout = max(0.0, float(timeout_seconds))
    deadline = time.monotonic() + effective_timeout

    if write:
        with rw_lock.condition:
            rw_lock.waiting_writers += 1
            decremented = False
            try:
                while rw_lock.active_writer or rw_lock.active_readers > 0:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise _queue_timeout_error(root, write=True, timeout_seconds=effective_timeout)
                    rw_lock.condition.wait(remaining)
                rw_lock.waiting_writers -= 1
                decremented = True
                rw_lock.active_writer = True
            except BaseException:
                if not decremented:
                    rw_lock.waiting_writers = max(0, rw_lock.waiting_writers - 1)
                    rw_lock.condition.notify_all()
                raise
        try:
            yield
        finally:
            with rw_lock.condition:
                rw_lock.active_writer = False
                rw_lock.condition.notify_all()
    else:
        with rw_lock.condition:
            while rw_lock.active_writer or rw_lock.waiting_writers > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _queue_timeout_error(root, write=False, timeout_seconds=effective_timeout)
                rw_lock.condition.wait(remaining)
            rw_lock.active_readers += 1
        try:
            yield
        finally:
            with rw_lock.condition:
                rw_lock.active_readers = max(0, rw_lock.active_readers - 1)
                if rw_lock.active_readers == 0:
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
    minimum = descriptor.get("minimumProtocolVersion")
    maximum = descriptor.get("maximumProtocolVersion")
    minimum = minimum if _is_protocol_version(minimum) else protocol_version
    maximum = maximum if _is_protocol_version(maximum) else protocol_version
    if minimum > maximum:
        minimum = protocol_version
        maximum = protocol_version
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
            "projectIdSource": descriptor.get("projectIdSource") or "legacy_path_sha256",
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
                        or discover_info.get("instanceId") != instance_id):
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


def _version_mismatch_error(actual_version: str) -> UnityMcpCoreError:
    actual_clean = str(actual_version or "").strip()[:80]
    actual_display = actual_clean or "unknown"
    failure = UnityMcpCoreError(
        f"Unity MCP Core version ({actual_display}) does not match VRCForge App version ({PRODUCT_VERSION}). "
        f"Re-import the VRCForge .unitypackage ({PRODUCT_VERSION}) in Unity to update Core."
    )
    failure.cause_code = "unity_core_version_mismatch"
    failure.status = "not_executed"
    failure.reason = "unity_core_version_mismatch"
    failure.retryable = False
    failure.request_sent = False
    failure.tool_routing_started = False
    failure.mutation_started = False
    failure.committed = False
    failure.commit_state = "not_started"
    failure.details = {
        "kind": "core_version_mismatch",
        "status": "not_executed",
        "reason": "unity_core_version_mismatch",
        "expectedVersion": PRODUCT_VERSION,
        "actualVersion": actual_clean,
        "requestSent": False,
        "safeToRetry": False,
        "what": (
            f"Unity MCP Core connection refused due to version mismatch "
            f"(Core {actual_display}, App {PRODUCT_VERSION})."
        ),
        "why": f"Core version '{actual_display}' does not match App version '{PRODUCT_VERSION}'.",
        "next": {
            "action": "follow_instruction",
            "instruction": (
                f"Re-import the bundled VRCForge .unitypackage (v{PRODUCT_VERSION}) in Unity "
                f"or update the App/Core pair so both match."
            ),
        },
    }
    return failure


def _unavailable_tool_error(name: str) -> UnityMcpCoreError:
    err = UnityMcpCoreError(f"Unity MCP Core tool '{name}' is unavailable in the connected Unity project.")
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
        "what": f"Unity tool '{name}' was not executed because it is unavailable.",
        "why": f"The connected Unity MCP Core did not advertise '{name}' in its active tool catalogue.",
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
        allow_previous_contract: bool = False,
    ) -> None:
        if not isinstance(timeout_seconds, (int, float)) or isinstance(timeout_seconds, bool) or not 0 < timeout_seconds <= 600:
            raise ValueError("timeout_seconds must be between 0 and 600 seconds.")
        self._timeout_seconds = float(timeout_seconds)
        self._allow_previous_contract = bool(allow_previous_contract)
        self._connection = self._load_connection_with_resume_wait(
            project_root,
            allow_previous_contract=allow_previous_contract,
        )
        if self._connection.transport != "tcp-newline-jsonrpc":
            raise UnityMcpCoreError("Unity MCP Core transport is not supported.")
        self._expected_tool_names: frozenset[str] | None = EXPECTED_TOOL_NAMES
        if self._connection.tool_contract_version == PREVIOUS_CORE_TOOL_CONTRACT_VERSION:
            self._expected_tool_names = PREVIOUS_CORE_TOOL_NAMES
        elif self.uses_previous_contract:
            # The authenticated descriptor supplies this revision's actual count.
            # Older compatible Cores cannot be expected to implement newer tools.
            self._expected_tool_names = None

    def _load_connection_with_resume_wait(
        self,
        project_root: str | Path,
        *,
        allow_previous_contract: bool = False,
    ) -> UnityMcpCoreConnection:
        try:
            return load_unity_mcp_core_connection(
                project_root,
                allow_previous_contract=allow_previous_contract,
            )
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
                    return load_unity_mcp_core_connection(
                        project_root,
                        allow_previous_contract=allow_previous_contract,
                    )
                except UnityMcpCoreConnectionError as exc:
                    if time.monotonic() >= deadline:
                        raise _attach_connection_outcome(
                            exc,
                            request_sent=False,
                            timed_out=True,
                        ) from None

    @property
    def protocol_version(self) -> str:
        return MODERN_PROTOCOL_VERSION

    @property
    def uses_previous_contract(self) -> bool:
        revision = self._connection.tool_contract_version.lstrip("0")
        return (len(revision) <= len(TOOL_CONTRACT_VERSION)
                and revision.isascii() and revision.isdecimal()
                and int(revision) < int(TOOL_CONTRACT_VERSION))

    def core_info(self) -> dict[str, Any]:
        """Verify the bound Core identity and product version without listing tools."""

        result = self._request("server/core-info", {})
        if not isinstance(result, dict) \
                or result.get("schema") != "vrcforge.core_info.v1" \
                or result.get("coreIdentity") != CORE_IDENTITY \
                or result.get("versionSource") != "compiled_constant" \
                or result.get("instanceId") != self._connection.instance_id \
                or result.get("projectId") != self._connection.project_id:
            raise UnityMcpCoreError("Unity MCP Core identity or project binding is invalid.")
        actual_version = str(result.get("coreVersion") or "")
        if not self._allow_previous_contract and actual_version != PRODUCT_VERSION:
            raise _version_mismatch_error(actual_version)
        return result

    def list_tools(self, *, exposure_layer: str = "planning") -> list[dict[str, Any]]:
        if exposure_layer not in {"planning", "execution"}:
            raise ValueError("exposure_layer must be planning or execution.")
        # For an older revision without a packaged catalogue, fetch execution layer
        # when appropriate and filter on return.
        layer = "execution" if self._expected_tool_names is None else exposure_layer
        result = self._request("tools/list", {"exposureLayer": layer})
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

        expected_base = self._expected_tool_names or EXPECTED_TOOL_NAMES
        expected_scope = expected_base & PLANNING_TOOL_NAMES if layer == "planning" else expected_base
        missing = sorted(expected_scope - public)
        extra = sorted(public - expected_base)
        if missing or extra:
            logger.warning(
                "Unity MCP Core %s tool catalogue differs from packaged contract "
                "(missing=%s, extra=%s); keeping Core connection active.",
                exposure_layer,
                missing,
                extra,
            )

        binding = self._binding_key()
        with _PROJECT_TOOL_CATALOG_LOCK:
            entry = _PROJECT_TOOL_CATALOGS.setdefault(
                binding,
                {"full": False, "available": set(), "unavailable": set()},
            )
            if layer == "execution":
                entry["full"] = True
                entry["available"] = set(public)
                entry["unavailable"] = set(missing)
            else:
                entry["available"] = set(entry["available"]) | set(public)
                entry["unavailable"] = (set(entry["unavailable"]) - set(public)) | set(missing)

        normalized_tools: list[dict[str, Any]] = []
        for tool in tools:
            name = tool["name"]
            input_schema = tool.get("inputSchema")
            if not isinstance(input_schema, dict) or input_schema.get("type") != "object":
                raise UnityMcpCoreError("Unity MCP Core tool metadata is invalid.")
            if name in SCAN_SCOPE_TOOL_NAMES:
                continue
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
            if layer == exposure_layer or (
                name in PLANNING_TOOL_NAMES or metadata.get("exposureLayer") == "planning"
            ):
                normalized_tools.append(item)
        return normalized_tools

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None,
                  *, execution_context: dict[str, Any] | None = None) -> dict[str, Any]:
        if not isinstance(name, str) or not name:
            raise ValueError("tool name is required.")
        if arguments is not None and not isinstance(arguments, dict):
            raise ValueError("tool arguments must be an object.")
        if execution_context is not None and not isinstance(execution_context, dict):
            raise ValueError("execution_context must be an object.")
        if name not in SCAN_SCOPE_TOOL_NAMES:
            with _PROJECT_TOOL_CATALOG_LOCK:
                catalog = _PROJECT_TOOL_CATALOGS.get(self._binding_key())
            if isinstance(catalog, dict) and (
                name in catalog.get("unavailable", ())
                or (catalog.get("full") is True and name not in catalog.get("available", ()))
            ):
                raise _unavailable_tool_error(name)
        if isinstance(execution_context, dict) and execution_context.get("lane") == APP_SETUP_OUTFIT_POLL_LANE:
            if name != "vrc_setup_outfit" or not _is_strict_setup_outfit_job_poll(arguments):
                raise ValueError("Setup Outfit job polling requires exact jobId arguments.")
        if isinstance(execution_context, dict) and execution_context.get("lane") == APP_UNITYPACKAGE_IMPORT_POLL_LANE:
            if name != "vrc_import_unitypackage" or not _is_strict_unitypackage_import_job_poll(arguments):
                raise ValueError("UnityPackage import job polling requires exact jobId arguments.")
        if isinstance(execution_context, dict) and execution_context.get("lane") == APP_BUILD_TEST_POLL_LANE:
            if name != "vrc_build_test_avatar" or not _is_strict_build_test_job_poll(arguments):
                raise ValueError("Build & Test job polling requires exact jobId arguments.")
        if isinstance(execution_context, dict) and execution_context.get("lane") == APP_AVATAR_UPLOAD_POLL_LANE:
            if not is_readonly_job_poll(name, arguments, execution_context):
                raise ValueError("Avatar upload job polling requires exact jobId arguments.")
        call_arguments = arguments or {}
        if name == "vrc_add_modular_avatar_component" and call_arguments.get("action") == "update":
            contract = self._connection.tool_contract_version
            if not contract.isascii() or not contract.isdecimal() or int(contract) < 186:
                raise UnityMcpCoreError("Updating an existing Modular Avatar component requires Core tool contract 186 or newer.")
        if name == "vrc_reparent_gameobject" and "siblingIndex" in call_arguments:
            contract = self._connection.tool_contract_version
            if not contract.isascii() or not contract.isdecimal() \
                    or int(contract) < SIBLING_ORDER_MINIMUM_CORE_CONTRACT_VERSION:
                raise UnityMcpCoreError("siblingIndex requires Core tool contract 175 or newer; update Core before sorting siblings.")
        request_id = _new_request_id()
        started_at = time.perf_counter()
        audit_base = {
            "requestId": request_id,
            "toolName": name,
            "argumentKeys": sorted(call_arguments),
            "inputSha256": canonical_arguments_sha256(call_arguments),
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
        return self._modern_request(method, params, execution_context=execution_context, request_id=request_id)

    def _modern_request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        execution_context: dict[str, Any] | None,
        request_id: int | None = None,
    ) -> Any:
        is_write = (method == "tools/call" and isinstance(execution_context, dict)
                    and execution_context.get("lane") in {"approved_write", "external_mcp_write"})
        try:
            result = self._single_modern_request(
                method, params, execution_context=execution_context, request_id=request_id,
            )
        except UnityMcpCoreConnectionError as exc:
            if not is_write or getattr(exc, "request_sent", None) is False:
                raise
            # The submission response can be lost after acceptance. Recover only
            # by its existing execution id; never replay the tools/call message.
            result = self.recover_write_operation(
                params["name"], params.get("arguments") or {}, execution_context=execution_context,
            )
            if result is None:
                raise self._unresolved_write_operation(execution_context) from exc
            return result
        if is_write and isinstance(result, dict) and result.get("schema") == "vrcforge.write-operation.v1":
            return self._await_write_operation(result, params["name"], params.get("arguments") or {}, execution_context)
        return result

    def _query_write_operation(self, execution_id: str, job_id: str | None = None) -> dict[str, Any]:
        # Re-read the descriptor: a package import can reload Core and replace
        # its instance while this same operation remains in Unity SessionState.
        reader = UnityMcpCoreClient(
            self._connection.project_root, timeout_seconds=min(self._timeout_seconds, 5.0),
        )
        arguments = {"executionId": execution_id}
        if job_id:
            arguments["jobId"] = job_id
        return reader._request("server/write-operation", arguments)

    def recover_write_operation(
        self, tool_name: str, arguments: dict[str, Any], *, execution_context: dict[str, Any],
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
    def _unresolved_write_operation(execution_context, snapshot=None):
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
        }
        return error

    def _await_write_operation(self, snapshot, tool_name, arguments, execution_context):
        from unity_write_operation_polling import write_operation_result
        execution_id = str(execution_context.get("executionId") or "")
        deadline = time.monotonic() + self._timeout_seconds
        job_id = snapshot.get("jobId")
        while True:
            result = write_operation_result(snapshot, execution_id=execution_id, tool_name=tool_name)
            if result is not None:
                _validate_tool_result(result)
                return result
            if snapshot.get("status") in {"unknown", "not_found", "expired", "failed", "done"} or time.monotonic() >= deadline:
                raise self._unresolved_write_operation(execution_context, snapshot)
            delay = max(0.25, min(float(snapshot.get("retryAfterMs", 500)) / 1000, 2.0))
            time.sleep(min(delay, max(0, deadline - time.monotonic())))
            try:
                snapshot = self._query_write_operation(execution_id, job_id)
            except UnityMcpCoreConnectionError as exc:
                # A domain reload temporarily removes/replaces the descriptor.
                # The next step is another status read, never another write.
                if time.monotonic() >= deadline:
                    raise self._unresolved_write_operation(execution_context, snapshot) from exc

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
        session_resumed = isinstance(discovery, dict) and discovery.get("sessionResumed") is True
        if not isinstance(supported, list) or not all(isinstance(version, str) for version in supported) \
                or self._connection.negotiated_protocol_version not in supported \
                or discovery.get("coreIdentity") != self._connection.core_identity \
                or (not session_resumed and discovery.get("instanceId") != self._connection.instance_id) \
                or discovery.get("projectId") != self._connection.project_id:
            raise UnityMcpCoreError("Unity MCP Core modern discovery failed.")
        actual_version = str(discovery.get("coreVersion") or discovery.get("productVersion") or "")
        if not self._allow_previous_contract and actual_version != PRODUCT_VERSION:
            raise _version_mismatch_error(actual_version)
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
                        allow_previous_contract=self._allow_previous_contract,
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
    ) -> Any:
        is_write = (
            method == "tools/call"
            and isinstance(execution_context, dict)
            and execution_context.get("lane") in {"approved_write", "external_mcp_write"}
        )
        is_business_read = method == "tools/call" and not is_write and is_direct_read_call(
            params.get("name"), params.get("arguments") or {},
        )

        def receive(connection: socket.socket, call_id: int) -> Any:
            if is_business_read:
                return self._receive_business_read(connection, call_id)
            return self._receive_modern_response(connection, call_id)

        sent_state = {"sent": False}
        try:
            with _project_core_rw_lock(
                self._connection.project_root,
                write=is_write,
                timeout_seconds=self._timeout_seconds,
            ):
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
                            allow_previous_contract=self._allow_previous_contract,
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
        request_params = dict(params)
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
            approved_execution = _json_object_copy(execution_context)
            approved_execution["clientProcessId"] = os.getpid()
            approved_execution["projectId"] = self._connection.project_id
            approved_execution["instanceId"] = self._connection.instance_id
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
        if admit is not None and method == "tools/call":
            lane = (execution_context or {}).get("lane")
            name = str(params.get("name") or "")
            arguments = params.get("arguments") or {}
            if lane != "app_safety_control":
                read = is_direct_read_call(name, arguments) or is_readonly_job_poll(name, arguments, execution_context)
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
        connection.settimeout(min(_EDITOR_WAIT_PROBE_INTERVAL, self._timeout_seconds))

        def after_idle() -> None:
            admit = _RUNTIME_CORE_DISPATCH.get()
            settlement = _RUNTIME_CORE_WRITE_SETTLEMENT.get()
            if admit is not None and not admit(write=False, settlement_read=bool(settlement and settlement.write_admitted)):
                failure = UnityMcpCoreError("The runtime turn stopped while waiting for this Unity read.")
                failure.cause_code = UnityMcpRuntimeStopped.cause_code
                failure.details = {"requestSent": True}
                raise failure
            timed_out = time.monotonic() >= deadline
            editor = diagnose_unity_editor_wait(
                self._connection.project_root, {"processId": self._connection.process_id},
                modal_only=not timed_out,
            )
            if editor is None:
                connection.settimeout(max(0.001, min(_EDITOR_WAIT_PROBE_INTERVAL, deadline - time.monotonic())))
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
    tool = {
        APP_SETUP_OUTFIT_POLL_LANE: "vrc_setup_outfit",
        APP_UNITYPACKAGE_IMPORT_POLL_LANE: "vrc_import_unitypackage",
        APP_BUILD_TEST_POLL_LANE: "vrc_build_test_avatar",
        APP_AVATAR_UPLOAD_POLL_LANE: "vrc_build_and_upload_avatar",
    }.get(execution_context.get("lane"))
    return tool is not None and name == tool and _is_strict_setup_outfit_job_poll(arguments)


def _is_strict_setup_outfit_job_poll(arguments: Any) -> bool:
    return _is_strict_job_poll(arguments, "jobId")


def _is_strict_job_poll(arguments: Any, key: str) -> bool:
    if not isinstance(arguments, dict) or set(arguments) != {key}:
        return False
    job_id = arguments.get(key)
    if not isinstance(job_id, str) or len(job_id) != 32:
        return False
    return all(character in "0123456789abcdefABCDEF" for character in job_id)


def _is_strict_unitypackage_import_job_poll(arguments: Any) -> bool:
    return _is_strict_setup_outfit_job_poll(arguments)


def _is_strict_build_test_job_poll(arguments: Any) -> bool:
    return _is_strict_setup_outfit_job_poll(arguments)


def _encode_payload(payload: dict[str, Any], direction: str) -> bytes:
    try:
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, UnicodeError):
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


def canonical_arguments_sha256(arguments: dict[str, Any]) -> str:
    """Bind an approved Core execution to the exact JSON tool arguments."""
    if not isinstance(arguments, dict):
        raise ValueError("arguments must be an object.")
    try:
        encoded = _canonical_argument_token(arguments)
    except (TypeError, ValueError, UnicodeError):
        raise ValueError("arguments must be JSON-compatible.") from None
    return hashlib.sha256(encoded).hexdigest()


def _canonical_argument_token(value: Any) -> bytes:
    """Cross-runtime JSON value encoding shared with the Unity Core.

    JSON object order is normalized, and floats are bound by their IEEE-754
    binary64 bits instead of runtime-specific decimal rendering.
    """

    if value is None:
        return b"n;"
    if isinstance(value, bool):
        return b"b1;" if value else b"b0;"
    if isinstance(value, int):
        return b"i" + str(value).encode("ascii") + b";"
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite JSON number")
        # Unity's bundled Newtonsoft parser normalizes JSON -0.0 to +0.0
        # before the Core can validate the managed-execution hash. Bind the
        # value the Core can actually observe so Quaternion/Vector payloads
        # containing a negative zero are not rejected before routing.
        if value == 0.0:
            value = 0.0
        return b"f" + struct.pack(">d", value).hex().encode("ascii") + b";"
    if isinstance(value, str):
        return b"s" + base64.b64encode(value.encode("utf-8")) + b";"
    if isinstance(value, list):
        return b"a[" + b"".join(_canonical_argument_token(item) for item in value) + b"];"
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise TypeError("JSON object keys must be strings")
        return b"o{" + b"".join(
            _canonical_argument_token(key) + _canonical_argument_token(value[key])
            for key in sorted(value, key=lambda item: base64.b64encode(item.encode("utf-8")))
        ) + b"};"
    raise TypeError("unsupported JSON value")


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
