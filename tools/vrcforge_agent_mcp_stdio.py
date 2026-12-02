from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.client import IncompleteRead
from pathlib import Path
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Mapping
from urllib.parse import urlsplit, urlunsplit
from websockets.exceptions import ConnectionClosedError, InvalidStatus
from websockets.sync.client import connect as connect_websocket

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from dashboard_foundation import read_vrcforge_version
from agent_mcp_2026 import (
    HTTP_SESSION_IDLE_SECONDS, MCP_NAME_FIELDS, MCP_PRESENCE_POLICY_CLOSE_CODE, PROTOCOL_VERSION, TOOL_EXECUTION_GUIDANCE,
    WRITE_RECEIPT_READBACK_GUIDANCE,
    Mcp2026Router, McpWriteReceiptUnavailable, encode_mcp_name, is_write_receipt_alias,
    run_stdio_loop, _host_is_loopback,
)
from agent_mcp_standard import McpStandardRouter, run_negotiated_stdio_loop, run_standard_stdio_loop
from mcp_tool_descriptor import standardize_tool_descriptor
from external_mcp_result_projection import project_tool
from external_tool_result_contract import build_external_tool_error, strip_deleted_status_fields, tool_argument_recovery
from agent_tool_result_contract import normalize_agent_tool_result
from internal_tool_blocks import (
    CANONICAL_TOOL_BLOCKS,
    CANONICAL_TOOL_BLOCK_ALIASES,
    CANONICAL_TOOL_LEAVES,
    canonical_block_routing,
    canonical_external_block,
    canonical_tool_owner,
    group_tool_selection,
)
from tool_discovery_search import QUERY_MAX_CHARS, search_tool_leaves


DEFAULT_BASE_URL = "http://127.0.0.1:8757"
DEFAULT_SERVER_NAME = "VRCForge Agent Bridge"
STDIO_SERVER_INSTRUCTIONS = (
    "For an unfamiliar task, search with vrcforge_list_tool_blocks and a short query naming the "
    "target and operation, or omit arguments to browse the catalogue. Follow the returned loadCall "
    "for the relevant leaf and reuse already loaded definitions. A load returns selected schemas and "
    "an activationHandle for hosts that cannot refresh tools/list. Use the read bridge for previews. "
    "Supply the exact projectPath for Unity calls. Before a write, read current state and preview the "
    "exact change. Verify the result from the write receipt. " + TOOL_EXECUTION_GUIDANCE
)
DEFAULT_TOOL_CALL_TIMEOUT_SECONDS = 360.0
_PRESENCE_REJECT_DELAYS = (5, 15, 30, 60)
_PRESENCE_SETTINGS_CHECK_SECONDS = 1
_PRESENCE_LOG = logging.getLogger(__name__)
DEFAULT_DISCOVERY_TOOLS = frozenset({
    "vrcforge_bridge_preflight", "vrcforge_list_tool_blocks", "vrcforge_load_tool_block",
    "vrcforge_unload_tool_block", "vrcforge_invoke_loaded_read_tool", "vrcforge_invoke_loaded_write_tool",
    "vrcforge_list_execution_targets",
})
HIDDEN_EXTERNAL_TOOLS = {
    "vrcforge_agent_message",
    "vrcforge_apply_approved",
    "vrcforge_execute_approved_shell",
    "vrcforge_execute_shell",
    "vrcforge_request_apply",
}
EXTERNAL_TOOL_BLOCK_INDEXES = {
    str(position): block_id
    for position, block_id in enumerate(CANONICAL_TOOL_BLOCKS, start=1)
}
EXTERNAL_TOOL_BLOCK_LEAF_INDEXES = {
    f"{root_position}.{leaf_position}": f"{root_id}/{leaf_name}"
    for root_position, (root_id, root_spec) in enumerate(CANONICAL_TOOL_BLOCKS.items(), start=1)
    for leaf_position, leaf_name in enumerate(root_spec["children"], start=1)
}
EXTERNAL_TOOL_BLOCK_NAME_INDEXES = {
    name: index
    for index, name in {
        **EXTERNAL_TOOL_BLOCK_INDEXES,
        **EXTERNAL_TOOL_BLOCK_LEAF_INDEXES,
    }.items()
}


def configure_utf8_stdio() -> None:
    """Make the MCP stdio transport UTF-8 even on legacy Windows code pages."""
    for stream, errors in ((sys.stdin, "strict"), (sys.stdout, "strict"), (sys.stderr, "backslashreplace")):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors=errors)
EXTERNAL_TOOL_BLOCK_CONTROL_NAMES = frozenset(
    {
        "vrcforge_list_tool_blocks",
        "vrcforge_load_tool_block",
        "vrcforge_unload_tool_block",
    }
)


class ExternalMcpBridgeError(RuntimeError):
    def __init__(self, message: str, *, raw_result: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.raw_result = dict(raw_result) if isinstance(raw_result, Mapping) else None
        response_error = (
            self.raw_result.get("error")
            if isinstance(self.raw_result, Mapping)
            and isinstance(self.raw_result.get("error"), Mapping)
            else {}
        )
        upstream_data = (
            response_error.get("data")
            if isinstance(response_error.get("data"), Mapping)
            else {}
        )
        self.external_error = build_external_tool_error(
            error=message,
            error_code=str(response_error.get("code") or "external_gateway_error"),
            failure_layer="external_stdio_gateway_bridge",
            failure_phase="gateway_response",
            operation_kind="tool",
            tool_routing_started=None,
            mutation_started=None,
            committed=None,
            raw_result=upstream_data,
            details={"jsonRpcErrorCode": response_error.get("code")},
        )


class ExternalHttpBridgeError(RuntimeError):
    def __init__(self, *, status_code: int, path: str, body: str) -> None:
        try:
            parsed = json.loads(body or "{}")
        except json.JSONDecodeError:
            parsed = {"body": body}
        raw_result = dict(parsed) if isinstance(parsed, Mapping) else {"body": body}
        # A JSON-RPC envelope carries the human-readable reason in
        # error.message; the envelope itself stays in raw_result for
        # provenance instead of becoming the message text.
        error_value = raw_result.get("error")
        if isinstance(error_value, Mapping):
            message = str(error_value.get("message") or f"HTTP {status_code} from {path}")
        else:
            message = str(error_value or raw_result.get("message") or f"HTTP {status_code} from {path}")
        super().__init__(message)
        self.status_code = int(status_code)
        self.raw_result = raw_result
        self.external_error = build_external_tool_error(
            error=message,
            error_code=str(raw_result.get("errorCode") or f"http_{status_code}"),
            failure_layer=str(raw_result.get("failureLayer") or "external_gateway_http"),
            failure_phase=str(raw_result.get("failurePhase") or "gateway_http_rejection"),
            operation_kind="transport",
            tool_routing_started=False,
            mutation_started=False,
            committed=False,
            raw_result=raw_result,
            details={"httpStatus": int(status_code), "path": path},
        )


def external_rejection(
    *,
    status: str,
    error: str,
    error_code: str,
    failure_layer: str,
    failure_phase: str,
    operation_kind: str,
    tool: str = "",
    tool_routing_started: bool | None = False,
    mutation_started: bool | None = False,
    committed: bool | None = False,
    retryable: bool | None = False,
    raw_result: Mapping[str, Any] | None = None,
    exception: BaseException | None = None,
    details: Mapping[str, Any] | None = None,
    **compatibility: Any,
) -> dict[str, Any]:
    error_object = build_external_tool_error(
        error=error,
        error_code=error_code,
        failure_layer=failure_layer,
        failure_phase=failure_phase,
        operation_kind=operation_kind,
        tool=tool,
        tool_routing_started=tool_routing_started,
        mutation_started=mutation_started,
        committed=committed,
        retryable=retryable,
        checkpoint_recovery_required=False if mutation_started is False else None,
        temporary_cleanup_required=False if mutation_started is False else None,
        raw_result=raw_result,
        exception=exception,
        details={**(details or {}), **{key: compatibility[key] for key in ("nextAction", "recoveryToolCall", "recoveryToolCalls") if key in compatibility}},
        surface="stdio",
    )
    error_field = error_object["error"]
    if isinstance(error_field, Mapping):
        # Hosts get one readable line; the structured envelope stays in errorDetails.
        error_field = str(error_field.get("message") or status)
    error_status = str(error_object.get("status") or ("unknown" if operation_kind == "write" else "failed"))
    payload: dict[str, Any] = {
        "status": error_status,
        "error": error_field,
        "errorDetails": error_object,
        "failureLayer": error_object["failureLayer"],
        "errorCode": error_object["errorCode"],
        "mutationStarted": error_object["mutationStarted"],
        "committed": error_object["committed"],
        **({"reason": error_object.get("reason") or str(status)} if error_status in {"not_executed", "denied", "awaiting_approval"} or error_object.get("reason") else {}),
        **compatibility,
        **{key: error_object[key] for key in ("what", "why", "next")},
    }
    payload["outcome"] = normalize_agent_tool_result(
        payload,
        fallback_summary=str(error_object.get("error") or error or status),
        write=operation_kind == "write",
        surface="stdio",
    )
    payload["status"] = str(payload["outcome"].get("status") or payload["status"])
    strip_deleted_status_fields(payload)
    return payload


def gateway_rejection(exc: BaseException, *, operation: str) -> dict[str, Any]:
    """Project a gateway JSON-RPC rejection instead of an opaque internal error."""
    # Prompts/resources method callbacks re-raise gateway rejections as
    # ValueError(str(exc)) from exc; unwrap to keep the structured facts.
    source = exc
    seen = 0
    while getattr(source, "__cause__", None) is not None and seen < 4:
        source = source.__cause__
        seen += 1
    status_code = getattr(source, "status_code", None)
    raw_result = getattr(source, "raw_result", None)
    if raw_result is None:
        raw_result = getattr(exc, "raw_result", None)
    return external_rejection(
        status="gateway_rejection",
        error=str(exc),
        error_code=str(
            getattr(source, "cause_code", "")
            or (f"http_{status_code}" if status_code else "")
            or "external_gateway_error"
        ),
        failure_layer="external_stdio_gateway_bridge",
        failure_phase="gateway_request",
        operation_kind="tool",
        tool=f"vrcforge_{operation}",
        tool_routing_started=False,
        mutation_started=False,
        committed=False,
        retryable=False,
        raw_result=raw_result,
        exception=exc,
        details={"httpStatus": status_code} if status_code else None,
    )


def main() -> int:
    configure_utf8_stdio()
    args = parse_args()
    bridge = VRCForgeBridge(
        base_url=args.base_url.rstrip("/"),
        config_path=Path(args.config).expanduser().resolve() if args.config else None,
        timeout_seconds=args.timeout,
        tool_call_timeout_seconds=args.tool_timeout,
        start_runtime=args.start_runtime and not args.no_start,
    )
    if args.preflight:
        print(json.dumps(bridge.preflight(args.exposure_layer), ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    with bridge.connected_host():
        run_stdio_server(
            bridge,
            protocol_profile=args.protocol_profile,
            exposure_layer=bridge.resolve_exposure_layer(args.exposure_layer),
        )
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the VRCForge external-agent stdio MCP bridge.")
    parser.add_argument("--base-url", default=os.environ.get("VRCFORGE_AGENT_BASE_URL", DEFAULT_BASE_URL))
    parser.add_argument("--config", default=os.environ.get("VRCFORGE_AGENT_GATEWAY_CONFIG", ""))
    parser.add_argument("--timeout", type=float, default=float(os.environ.get("VRCFORGE_AGENT_TIMEOUT", "30")))
    parser.add_argument(
        "--tool-timeout",
        type=float,
        default=float(
            os.environ.get(
                "VRCFORGE_AGENT_TOOL_TIMEOUT",
                str(DEFAULT_TOOL_CALL_TIMEOUT_SECONDS),
            )
        ),
        help="Bounded timeout for tool calls that may wait on Unity domain reload/import work.",
    )
    parser.add_argument("--start-runtime", action="store_true", help="Launch VRCForge Desktop if the runtime is offline.")
    parser.add_argument("--no-start", action="store_true", help="Compatibility flag; runtime auto-launch is disabled by default.")
    parser.add_argument("--preflight", action="store_true", help="Print a JSON preflight report and exit.")
    parser.add_argument("--json", action="store_true", help="Compatibility flag; preflight already prints JSON.")
    parser.add_argument(
        "--protocol-profile",
        choices=("auto", "vrcforge-2026", "mcp-1x"),
        default=os.environ.get("VRCFORGE_MCP_PROTOCOL_PROFILE", "auto"),
        help="Prefer VRCForge 2026 and negotiate MCP 1.x only when the client initializes with it.",
    )
    parser.add_argument(
        "--exposure-layer",
        choices=("planning", "execution"),
        default=os.environ.get("VRCFORGE_MCP_EXPOSURE_LAYER") or None,
        help=(
            "Select planning for a read-only catalogue. The default execution catalogue "
            "uses the App's current permission mode for writes."
        ),
    )
    return parser.parse_args(argv)


def is_write_tool(item: Mapping[str, Any]) -> bool:
    meta = item.get("_meta") if isinstance(item.get("_meta"), Mapping) else {}
    return bool(item.get("write")) or str(meta.get("permission") or "").casefold() == "write"


class VRCForgeBridge:
    @contextmanager
    def connected_host(self):
        """Keep this stdio host attached across desktop restarts, without tool calls.

        The host process owns the worker and its single loopback socket. Only
        the existing gateway bearer is sent; the endpoint exposes presence,
        not dashboard events or tool execution. EOF closes and joins it.
        """
        address = urlsplit(self.base_url)
        if address.scheme not in {"http", "https"} or not _host_is_loopback(address.netloc):
            raise ValueError("The external MCP connection must use a loopback URL.")
        url = urlunsplit(("wss" if address.scheme == "https" else "ws", address.netloc, address.path.rstrip("/") + "/mcp/connection", "", ""))
        stop = threading.Event()
        connection = None

        def wait_for_settings_change(delay: float, settings: tuple[bool, str]) -> None:
            while delay > _PRESENCE_SETTINGS_CHECK_SECONDS:
                if stop.wait(_PRESENCE_SETTINGS_CHECK_SECONDS) or self._presence_settings() != settings:
                    return
                delay -= _PRESENCE_SETTINGS_CHECK_SECONDS
            stop.wait(delay)

        def maintain_connection():
            nonlocal connection
            transport_delay = 0.5
            rejection_count = 0
            last_rejection = None
            while not stop.is_set():
                settings = self._presence_settings()
                enabled, token = settings
                rejection = None
                connected = False
                try:
                    if not enabled:
                        rejection = "the Agent Gateway is disabled"
                    elif not token:
                        rejection = "the Agent Gateway token is missing"
                    else:
                        # The dedicated loopback socket bypasses proxy settings.
                        with socket.create_connection((address.hostname, address.port or (443 if address.scheme == "https" else 80)), timeout=2) as transport:
                            # The TCP connect timeout must not limit an idle presence socket.
                            transport.settimeout(None)
                            with connect_websocket(
                                url, sock=transport, additional_headers={"Authorization": f"Bearer {token}"},
                                open_timeout=2, close_timeout=1, max_size=4096,
                            ) as socket_connection:
                                connection = socket_connection
                                connected = True
                                if stop.is_set():
                                    break
                                for _message in socket_connection:
                                    if stop.is_set():
                                        break
                except InvalidStatus as exc:
                    if exc.response.status_code in (401, 403):
                        rejection = "the Agent Gateway rejected authorization"
                except ConnectionClosedError as exc:
                    if exc.rcvd is not None and exc.rcvd.code == MCP_PRESENCE_POLICY_CLOSE_CODE:
                        rejection = "the Agent Gateway rejected authorization"
                except Exception:
                    # Desktop can be closed or restarting independently. Tool
                    # calls retain their existing detailed error reporting.
                    pass
                finally:
                    connection = None
                if stop.is_set():
                    break
                if rejection is not None:
                    state = (rejection, settings)
                    if state != last_rejection:
                        rejection_count = 0
                        _PRESENCE_LOG.warning("MCP presence paused because %s.", rejection)
                    last_rejection = state
                    wait_for_settings_change(_PRESENCE_REJECT_DELAYS[rejection_count], settings)
                    rejection_count = min(rejection_count + 1, len(_PRESENCE_REJECT_DELAYS) - 1)
                else:
                    last_rejection = None
                    rejection_count = 0
                    if connected:
                        transport_delay = 0.5
                    if stop.wait(transport_delay):
                        break
                    transport_delay = min(transport_delay * 2, 5)

        worker = threading.Thread(target=maintain_connection, name="vrcforge-mcp-connection", daemon=True)
        worker.start()
        try:
            yield
        finally:
            stop.set()
            socket_to_close = connection
            if socket_to_close is not None:
                socket_to_close.close()
            worker.join(timeout=3)

    def __init__(
        self,
        *,
        base_url: str,
        config_path: Path | None,
        timeout_seconds: float,
        start_runtime: bool,
        tool_call_timeout_seconds: float = DEFAULT_TOOL_CALL_TIMEOUT_SECONDS,
    ) -> None:
        self.base_url = base_url
        self.config_path = config_path
        self.timeout_seconds = timeout_seconds
        self.tool_call_timeout_seconds = tool_call_timeout_seconds
        self.start_runtime = start_runtime
        # Notification revisions only; never used for authorization or identity.
        self._response_list_revisions: dict[str, Any] | None = None
        self._listed_tool_effects: dict[str, bool] = {}
        # One authenticated HTTP context per bridge process; never project authority.
        self._mcp_session_id = ""
        self._mcp_session_owner = ""
        self._mcp_session_last_used = 0.0

    def resolve_exposure_layer(self, cli_value: str | None) -> str:
        """An explicit CLI or environment pin selects a catalogue, not write authority."""
        explicit = str(cli_value or os.environ.get("VRCFORGE_MCP_EXPOSURE_LAYER", "") or "").strip().lower()
        if explicit in {"planning", "execution"}:
            return explicit
        return "execution"

    def preflight(self, exposure_layer: str | None = None) -> dict[str, Any]:
        layer = self.resolve_exposure_layer(exposure_layer)
        config_path = self.resolve_config_path()
        config = read_json_file(config_path)
        token = str(os.environ.get("VRCFORGE_AGENT_TOKEN") or config.get("token") or "")
        report: dict[str, Any] = {
            "ok": False,
            "schema": "vrcforge.external_agent_bridge.preflight.v1",
            "baseUrl": self.base_url,
            "configPath": str(config_path) if config_path else "",
            "configFound": bool(config_path and config_path.is_file()),
            "tokenSource": "env" if os.environ.get("VRCFORGE_AGENT_TOKEN") else "config" if token else "missing",
            "tokenConfigured": bool(token),
            "gatewayEnabled": bool(config.get("enabled")),
            "runtimeOnline": False,
            "manifestToolCount": 0,
            "advertisesRequestApply": False,
            "advertisesDirectApply": False,
            "externalMcpExposureLayer": layer,
            "error": "",
        }

        def reject(
            *,
            status: str,
            error: str,
            error_code: str,
            failure_layer: str,
            failure_phase: str,
            exception: BaseException | None = None,
            details: Mapping[str, Any] | None = None,
        ) -> dict[str, Any]:
            report.update(
                external_rejection(
                    status=status,
                    error=error,
                    error_code=error_code,
                    failure_layer=failure_layer,
                    failure_phase=failure_phase,
                    operation_kind="preflight",
                    tool="vrcforge_bridge_preflight",
                    tool_routing_started=False,
                    mutation_started=False,
                    committed=False,
                    retryable=False,
                    exception=exception,
                    details=details,
                )
            )
            return report

        if not token:
            return reject(
                status="gateway_token_missing",
                error="VRCForge Agent Gateway token was not found.",
                error_code="external_gateway_token_missing",
                failure_layer="external_stdio_authentication",
                failure_phase="token_resolution",
            )

        if self.start_runtime and not self.runtime_port_open():
            launch = self.try_launch_runtime()
            report["launch"] = launch

        try:
            planning_manifest = self._mcp_request(
                "tools/list",
                {"exposureLayer": "planning", "toolBlocks": ["*"]},
                token=token,
            )
            manifest = planning_manifest if layer == "planning" else self._mcp_request(
                "tools/list",
                {"exposureLayer": layer, "toolBlocks": ["*"]},
                token=token,
            )
            planning_tools = planning_manifest.get("tools") if isinstance(planning_manifest, dict) else []
            planning_names = {str(tool.get("name") or "") for tool in planning_tools if isinstance(tool, dict)}
            tools = manifest.get("tools") if isinstance(manifest, dict) else []
            tool_names = {str(tool.get("name") or "") for tool in tools if isinstance(tool, dict)}
            actual_write_names = {
                str(tool.get("name") or "")
                for tool in tools
                if isinstance(tool, dict)
                and isinstance(tool.get("_meta"), dict)
                and str(tool["_meta"].get("permission") or "") == "Write"
            }
            report["runtimeOnline"] = True
            report["gatewayEnabled"] = bool(config.get("enabled"))
            report["manifestToolCount"] = len(tool_names)
            report["advertisesRequestApply"] = "vrcforge_request_apply" in tool_names
            report["advertisesDirectApply"] = bool(HIDDEN_EXTERNAL_TOOLS & tool_names)
            report["actualWriteToolCount"] = len(actual_write_names)
            planning_write_names = {
                str(tool.get("name") or "") for tool in planning_tools
                if isinstance(tool, dict) and isinstance(tool.get("_meta"), dict)
                and str(tool["_meta"].get("permission") or "") == "Write"
            }
            report["readReady"] = (
                bool(config.get("enabled"))
                and bool(planning_names)
                and not planning_write_names
                and actual_write_names.isdisjoint(planning_names)
                and not bool(HIDDEN_EXTERNAL_TOOLS & (tool_names | planning_names))
            )
            report["writeReady"] = bool(report["readReady"] and actual_write_names)
            # Read-only/planning clients are fully connected without write
            # authority. Report write readiness separately; never demand a
            # hidden legacy write wrapper as proof of a working connection.
            report["ok"] = report["readReady"]
            if not report["ok"]:
                return reject(
                    status="external_tool_contract_not_ready",
                    error="Gateway is reachable, but the external MCP actual-tool contract is not ready.",
                    error_code="external_tool_contract_not_ready",
                    failure_layer="external_stdio_manifest_contract",
                    failure_phase="tool_manifest_validation",
                    details={
                        "planningToolCount": len(planning_names),
                        "executionToolCount": len(tool_names) if layer == "execution" else 0,
                        "actualWriteToolCount": len(actual_write_names),
                    },
                )
        except Exception as exc:  # noqa: BLE001 - preflight should report actionable failure instead of crashing.
            if isinstance(exc, ExternalHttpBridgeError):
                return reject(
                    status="gateway_http_rejection",
                    error=str(exc),
                    error_code="http_rejection",
                    failure_layer="external_gateway_http",
                    failure_phase="gateway_http_rejection",
                    exception=exc,
                    details={"baseUrl": self.base_url},
                )
            timed_out = isinstance(exc, (TimeoutError, socket.timeout)) or isinstance(
                getattr(exc, "reason", None), (TimeoutError, socket.timeout)
            )
            return reject(
                status="preflight_transport_error",
                error=str(exc),
                error_code="bridge_timeout" if timed_out else "bridge_connection_error",
                failure_layer="external_stdio_http_transport",
                failure_phase="preflight_manifest_request",
                exception=exc,
                details={"baseUrl": self.base_url},
            )
        return report

    def call_tool(self, tool_name: str, params: dict[str, Any] | None = None, agent_name: str = "external-stdio-agent") -> dict[str, Any]:
        if tool_name in HIDDEN_EXTERNAL_TOOLS:
            return external_rejection(
                status="tool_not_exposed",
                error=f"{tool_name} is internal to the VRCForge Agent loop.",
                error_code="external_tool_not_exposed",
                failure_layer="external_stdio_tool_visibility",
                failure_phase="before_gateway_call",
                operation_kind="tool",
                tool=tool_name,
            )
        listed_write = self._listed_tool_effects.get(tool_name)
        try:
            token = self.require_token()
            result = self._mcp_request(
                "tools/call",
                {"name": tool_name, "arguments": params or {}},
                token=token,
            )
        except (TimeoutError, urllib.error.URLError, ConnectionError, IncompleteRead) as exc:
            timed_out = isinstance(exc, (TimeoutError, socket.timeout)) or isinstance(
                getattr(exc, "reason", None), (TimeoutError, socket.timeout)
            )
            confirmation = (params or {}).get("confirmation")
            operation_id = confirmation.get("operationId") if isinstance(confirmation, Mapping) else None
            receipt_uri = f"vrcforge://operation/{operation_id}/receipt" if isinstance(operation_id, str) else ""
            is_write = listed_write if listed_write is not None else bool(operation_id)
            before_call = not self._mcp_session_id or isinstance(getattr(exc, "reason", exc), ConnectionRefusedError)
            if before_call or not is_write:
                return external_rejection(
                    status="transport_error", error=str(exc),
                    error_code="bridge_timeout" if timed_out else "bridge_connection_error",
                    failure_layer="external_stdio_http_transport",
                    failure_phase="before_gateway_call" if before_call else "gateway_request_or_response",
                    operation_kind="write" if is_write else "read", tool=tool_name,
                    tool_routing_started=False if before_call else None,
                    mutation_started=False, committed=False, exception=exc, toolName=tool_name,
                )
            readback = WRITE_RECEIPT_READBACK_GUIDANCE["nextAction"]
            recovery = {
                **WRITE_RECEIPT_READBACK_GUIDANCE,
                "requestMayHaveCommitted": True,
            }
            if (self._mcp_session_id and time.monotonic() - self._mcp_session_last_used < HTTP_SESSION_IDLE_SECONDS
                    and is_write_receipt_alias(receipt_uri)):
                recovery.update({
                    "recoveryAction": "query_receipt",
                    "recoveryResourceRequest": {"method": "resources/read", "params": {"uri": receipt_uri}},
                    "receiptOperationId": operation_id,
                    "nextAction": (
                        f"If still in the original context, use resources/read on {receipt_uri}. A missing receipt "
                        f"does not establish that the write failed. If the context changed or the receipt is unavailable: {readback}"
                    ),
                })
            return external_rejection(
                status="transport_error",
                error=str(exc),
                error_code="bridge_timeout" if timed_out else "bridge_connection_error",
                failure_layer="external_stdio_http_transport",
                failure_phase="gateway_request_or_response",
                operation_kind="write",
                tool=tool_name,
                tool_routing_started=None,
                mutation_started=None,
                committed=None,
                retryable=False,
                exception=exc,
                toolName=tool_name,
                details=recovery,
                **recovery,
            )
        except Exception as exc:  # noqa: BLE001 - preserve upstream structured rejection facts.
            if isinstance(exc, ExternalHttpBridgeError):
                response_error = (
                    exc.raw_result.get("error")
                    if isinstance(exc.raw_result, Mapping)
                    and isinstance(exc.raw_result.get("error"), Mapping)
                    else {}
                )
                upstream_data = (
                    response_error.get("data")
                    if isinstance(response_error.get("data"), Mapping)
                    else {}
                )
                if (
                    exc.status_code == 409
                    and upstream_data.get("errorCode") == "execution_target_session_mismatch"
                ):
                    recovery_fields = {
                        key: upstream_data[key]
                        for key in (
                            "recoverable", "recoveryAction", "nextAction", "recoveryToolCall", "recoveryTool",
                            "recoveryBindingTool", "recoveryBindingNote", "requiredInput",
                        )
                        if key in upstream_data
                    }
                    return external_rejection(
                        status="recovery_required",
                        error=str(upstream_data.get("error") or exc),
                        error_code="execution_target_session_mismatch",
                        failure_layer=str(upstream_data.get("failureLayer") or "execution_target"),
                        failure_phase=str(upstream_data.get("failurePhase") or "before_unity_core_call"),
                        operation_kind=str(upstream_data.get("operationKind") or "tool"),
                        tool=tool_name,
                        tool_routing_started=upstream_data.get("toolRoutingStarted"),
                        mutation_started=upstream_data.get("mutationStarted"),
                        committed=upstream_data.get("committed"),
                        retryable=False,
                        details={"httpStatus": exc.status_code, "path": "/mcp"},
                        **recovery_fields,
                        safeToRetry=False,
                    )
                if (
                    upstream_data.get("errorCode") == "prompt_skill_provenance_mismatch"
                    and upstream_data.get("toolRoutingStarted") is False
                    and upstream_data.get("mutationStarted") is False
                    and upstream_data.get("committed") is False
                    and (
                        (
                            upstream_data.get("commitState") == "not_started"
                            and upstream_data.get("commitStateKnown") is True
                        )
                        or upstream_data.get("status") in {"not_executed", "denied"}
                    )
                ):
                    return external_rejection(
                        status="gateway_http_rejection",
                        error=str(upstream_data.get("error") or exc),
                        error_code="prompt_skill_provenance_mismatch",
                        failure_layer=str(upstream_data.get("failureLayer") or "gateway_validation"),
                        failure_phase=str(upstream_data.get("failurePhase") or "prompt_skill_provenance_validation"),
                        operation_kind="tool",
                        tool=tool_name,
                        tool_routing_started=False,
                        mutation_started=False,
                        committed=False,
                        retryable=False,
                        details={"httpStatus": exc.status_code, "path": "/mcp"},
                    )
            raw_result = getattr(exc, "raw_result", None)
            return external_rejection(
                status="bridge_error",
                error=str(exc),
                error_code=str(getattr(exc, "cause_code", "") or "external_bridge_error"),
                failure_layer="external_stdio_gateway_bridge",
                failure_phase="gateway_request",
                operation_kind="tool",
                tool=tool_name,
                tool_routing_started=None,
                mutation_started=None,
                committed=None,
                retryable=False,
                raw_result=raw_result if isinstance(raw_result, Mapping) else None,
                exception=exc,
            )
        structured = result.get("structuredContent") if isinstance(result, dict) else None
        if isinstance(structured, dict):
            payload = dict(structured)
            payload.setdefault(
                "outcome",
                normalize_agent_tool_result(
                    payload,
                    fallback_summary=f"{tool_name} completed.",
                    write=bool(payload.get("write")),
                ),
            )
            return payload
        return external_rejection(
            status="invalid_gateway_response",
            error="MCP tool response was not structured.",
            error_code="external_gateway_response_invalid",
            failure_layer="external_stdio_gateway_bridge",
            failure_phase="gateway_response_validation",
            operation_kind="tool",
            tool=tool_name,
            tool_routing_started=None,
            mutation_started=None,
            committed=None,
            raw_result=result if isinstance(result, Mapping) else None,
        )

    def manifest(
        self,
        exposure_layer: str = "planning",
        tool_blocks: list[str] | tuple[str, ...] | None = None,
        tool_names: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        if exposure_layer not in {"planning", "execution"}:
            raise ValueError("exposure_layer must be planning or execution")
        token = self.require_token()
        params: dict[str, Any] = {"exposureLayer": exposure_layer}
        if tool_blocks is not None:
            params["toolBlocks"] = list(tool_blocks)
        if tool_names is not None:
            params["_meta"] = {"io.vrcforge/toolNames": list(tool_names)}
        return self._mcp_request(
            "tools/list",
            params,
            token=token,
        )

    def resources(self, *, cursor: str = "", page_size: int = 100) -> dict[str, Any]:
        token = self.require_token()
        params: dict[str, Any] = {"pageSize": page_size}
        if cursor:
            params["cursor"] = cursor
        return self._mcp_request("resources/list", params, token=token)

    def resource_templates(self) -> dict[str, Any]:
        return self._mcp_request("resources/templates/list", {}, token=self.require_token())

    def read_resource(self, uri: str) -> dict[str, Any]:
        try:
            return self._mcp_request("resources/read", {"uri": uri}, token=self.require_token())
        except (ExternalMcpBridgeError, ExternalHttpBridgeError) as exc:
            error = (exc.raw_result or {}).get("error")
            data = error.get("data") if isinstance(error, Mapping) else None
            if isinstance(data, Mapping) and data.get("recoveryAction") == "read_live_target":
                raise McpWriteReceiptUnavailable() from exc
            raise

    def resource_generation(self) -> int:
        if self._response_list_revisions is not None:
            return self._response_list_revisions["resources"]
        return int(self.resources(page_size=1).get("resourceGeneration") or 0)

    def prompts(self, *, cursor: str = "", page_size: int = 100) -> dict[str, Any]:
        token = self.require_token()
        params: dict[str, Any] = {"pageSize": page_size}
        if cursor:
            params["cursor"] = cursor
        return self._mcp_request("prompts/list", params, token=token)

    def get_prompt(self, name: str, arguments: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return self._mcp_request(
            "prompts/get",
            {"name": name, "arguments": dict(arguments or {})},
            token=self.require_token(),
        )

    def prompt_generation(self) -> str:
        if self._response_list_revisions is not None:
            return self._response_list_revisions["prompts"]
        return str(self.prompts(page_size=1).get("promptGeneration") or "")

    def _mcp_request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        token: str,
    ) -> dict[str, Any]:
        owner = hashlib.sha256(token.encode("utf-8")).hexdigest()
        if self._mcp_session_owner != owner or time.monotonic() - self._mcp_session_last_used >= HTTP_SESSION_IDLE_SECONDS:
            self._mcp_session_id = ""
            self._mcp_session_owner = owner
        if method != "server/discover" and not self._mcp_session_id:
            self._mcp_request("server/discover", {}, token=token)
        request_id = f"stdio-{time.time_ns()}"
        meta = {
            "io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
            "io.modelcontextprotocol/clientCapabilities": {},
            "io.modelcontextprotocol/clientInfo": {
                "name": "vrcforge-agent-stdio-bridge",
                "version": read_vrcforge_version(),
            },
        }
        if method in {"tools/call", "tools/list", "prompts/get"}:
            # This is an internal hop; only the outer MCP router chooses presentation.
            meta["io.vrcforge/resultMode"] = "full"
        if method == "tools/call":
            meta["io.vrcforge/includeListRevisions"] = True
            # A failed or older response must fall back to fresh revision reads.
            self._response_list_revisions = None
        request_params = dict(params)
        selection_meta = request_params.pop("_meta", {})
        if not isinstance(selection_meta, Mapping):
            raise ValueError("MCP metadata must be an object")
        payload = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": {"_meta": {**selection_meta, **meta}, **request_params},
        }
        extra_headers = {
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
            "Mcp-Method": method,
        }
        if name_field := MCP_NAME_FIELDS.get(method):
            extra_headers["Mcp-Name"] = encode_mcp_name(str(params.get(name_field) or ""))
        if self._mcp_session_id:
            extra_headers["Mcp-Session-Id"] = self._mcp_session_id
        response_headers: dict[str, str] = {}
        try:
            response = self.request_json(
                "POST",
                "/mcp",
                token=token,
                payload=payload,
                allow_http_error=False,
                extra_headers=extra_headers,
                response_headers=response_headers,
                timeout_seconds=(
                    self.tool_call_timeout_seconds
                    if method == "tools/call"
                    else self.timeout_seconds
                ),
            )
        except ExternalHttpBridgeError as exc:
            error = exc.raw_result.get("error")
            error = error if isinstance(error, Mapping) else {}
            data = error.get("data")
            data = data if isinstance(data, Mapping) else {}
            if (exc.status_code == 404 and exc.raw_result.get("jsonrpc") == "2.0"
                    and error.get("code") == -32000
                    and error.get("message") == "Unknown or expired MCP session"
                    and data.get("schema") == "vrcforge.external_tool_error.v1"
                    and data.get("failureLayer") == "external_mcp_protocol"
                    and data.get("failurePhase") == "protocol_request_validation"
                    and data.get("toolRoutingStarted") is False
                    and data.get("mutationStarted") is False):
                # Invalidate only the rejected context. Surface this failure;
                # the next request rediscovers, never replay this tool call.
                self._mcp_session_id = ""
                self._mcp_session_last_used = 0.0
            raise
        if not isinstance(response, dict):
            raise RuntimeError("VRCForge MCP returned a non-object response.")
        if isinstance(response.get("error"), dict):
            error = response["error"]
            raise ExternalMcpBridgeError(
                str(error.get("message") or "VRCForge MCP request failed."),
                raw_result=response,
            )
        result = response.get("result")
        if not isinstance(result, dict):
            raise RuntimeError("VRCForge MCP response did not contain a result object.")
        if method == "tools/list":
            for item in result.get("tools") or ():
                if isinstance(item, Mapping) and isinstance(item.get("name"), str):
                    self._listed_tool_effects[item["name"]] = is_write_tool(item)
        if method == "server/discover":
            session_id = str(response_headers.get("Mcp-Session-Id") or "").strip()
            if not session_id:
                raise RuntimeError("VRCForge MCP discovery did not issue a session header.")
            self._mcp_session_id = session_id
            self._listed_tool_effects.clear()
        self._mcp_session_last_used = time.monotonic()
        if method == "tools/call":
            result_meta = result.get("_meta")
            revisions = result_meta.get("io.vrcforge/listRevisions") if isinstance(result_meta, Mapping) else None
            if (isinstance(revisions, Mapping)
                and type(revisions.get("resources")) is int
                and revisions["resources"] >= 0
                and isinstance(revisions.get("prompts"), str)):
                self._response_list_revisions = dict(revisions)
        return dict(result)

    def require_token(self) -> str:
        _, token = self._presence_settings()
        if not token:
            raise RuntimeError("VRCForge Agent Gateway token was not found.")
        return token

    def _presence_settings(self) -> tuple[bool, str]:
        config = read_json_file(self.resolve_config_path())
        return config.get("enabled") is not False, str(os.environ.get("VRCFORGE_AGENT_TOKEN") or config.get("token") or "")

    def resolve_config_path(self) -> Path | None:
        if self.config_path is not None:
            return self.config_path
        candidates: list[Path] = []
        user_data = os.environ.get("VRCFORGE_USER_DATA_DIR", "").strip()
        if user_data:
            candidates.append(Path(user_data) / "config" / "agent_gateway.json")
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            candidates.append(Path(local_app_data) / "VRCForge" / "agentic-app" / "config" / "agent_gateway.json")
        candidates.append(Path.cwd() / "agent_gateway.json")
        for candidate in candidates:
            if candidate.is_file():
                return candidate.resolve()
        return candidates[0].resolve() if candidates else None

    def runtime_port_open(self) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", url_port(self.base_url)), timeout=0.35):
                return True
        except OSError:
            return False

    def try_launch_runtime(self) -> dict[str, Any]:
        exe = find_vrcforge_executable()
        if not exe:
            return external_rejection(
                status="runtime_executable_not_found",
                error="VRCForge.exe was not found. Start VRCForge Desktop, then retry.",
                error_code="external_runtime_executable_not_found",
                failure_layer="external_runtime_bootstrap",
                failure_phase="executable_resolution",
                operation_kind="runtime_bootstrap",
            )
        creationflags = 0
        if os.name == "nt":
            # Desktop belongs to the user, not the connector's job. Windows
            # honors the breakaway request only if the hosting job allows it.
            creationflags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_BREAKAWAY_FROM_JOB
        try:
            subprocess.Popen(
                [str(exe)],
                cwd=str(exe.parent),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            )
        except OSError as exc:
            return external_rejection(
                status="runtime_launch_failed",
                error=str(exc),
                error_code="external_runtime_launch_failed",
                failure_layer="external_runtime_bootstrap",
                failure_phase="process_launch",
                operation_kind="runtime_bootstrap",
                exception=exc,
                path=str(exe),
            )
        deadline = time.monotonic() + self.timeout_seconds
        while time.monotonic() < deadline:
            if self.runtime_port_open():
                return {"ok": True, "path": str(exe)}
            time.sleep(0.25)
        return external_rejection(
            status="runtime_start_timeout",
            error="VRCForge runtime did not open its loopback port in time.",
            error_code="external_runtime_start_timeout",
            failure_layer="external_runtime_bootstrap",
            failure_phase="loopback_readiness",
            operation_kind="runtime_bootstrap",
            retryable=True,
            path=str(exe),
        )

    def request_json(
        self,
        method: str,
        path: str,
        *,
        token: str,
        payload: dict[str, Any] | None = None,
        allow_http_error: bool = True,
        extra_headers: dict[str, str] | None = None,
        timeout_seconds: float | None = None,
        response_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=body,
            method=method,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
                **dict(extra_headers or {}),
            },
        )
        try:
            with urllib.request.urlopen(
                request,
                timeout=self.timeout_seconds if timeout_seconds is None else timeout_seconds,
            ) as response:  # noqa: S310 - loopback-only URL.
                if response_headers is not None:
                    session_id = response.headers.get("Mcp-Session-Id")
                    if session_id:
                        response_headers["Mcp-Session-Id"] = session_id
                text = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", errors="replace")
            if not allow_http_error:
                raise ExternalHttpBridgeError(
                    status_code=exc.code,
                    path=path,
                    body=text,
                ) from exc
            return {"ok": False, "status": exc.code, "error": text}
        return json.loads(text or "{}")


def run_stdio_server(
    bridge: VRCForgeBridge,
    *,
    protocol_profile: str = "vrcforge-2026",
    exposure_layer: str = "planning",
) -> None:
    if protocol_profile not in {"auto", "vrcforge-2026", "mcp-1x"}:
        raise ValueError("protocol_profile must be auto, vrcforge-2026 or mcp-1x")
    if exposure_layer not in {"planning", "execution"}:
        raise ValueError("exposure_layer must be planning or execution")

    loaded_blocks = {"core"}
    # None shows a whole leaf; sets are additive display selections, never permission grants.
    displayed_tools: dict[str, set[str] | None] = {}
    tool_list_revision = 0
    requested_layer = {"value": exposure_layer}
    # A failed fresh catalogue lookup makes the backend state unknown for this
    # stdio session.  Local discovery controls may still run, but revision
    # callbacks must not turn that local result into another remote request.
    catalogue_backend_unavailable = False
    # Opaque handles are scoped to this stdio server process, inherit the
    # authenticated transport, and expire when any covered block unloads.
    activation_handles: dict[str, dict[str, Any]] = {}

    def bridge_tool_block(item: Mapping[str, Any]) -> str:
        meta = item.get("_meta") if isinstance(item.get("_meta"), Mapping) else {}
        return str(meta.get("toolBlock") or "").strip().lower()

    def item_owner(item: Mapping[str, Any]) -> str:
        return canonical_tool_owner(
            bridge_tool_block(item),
            str(item.get("name") or "").strip(),
        )

    def resolve_block_selector(value: Any) -> str:
        selector = str(value or "").strip().lower()
        indexed = EXTERNAL_TOOL_BLOCK_INDEXES.get(
            selector, EXTERNAL_TOOL_BLOCK_LEAF_INDEXES.get(selector, "")
        )
        canonical = indexed or canonical_external_block(selector)
        if canonical in CANONICAL_TOOL_BLOCKS or canonical in CANONICAL_TOOL_LEAVES:
            return canonical
        return ""

    def block_controls() -> list[dict[str, Any]]:
        block_enum = [
            *EXTERNAL_TOOL_BLOCK_INDEXES,
            *EXTERNAL_TOOL_BLOCK_LEAF_INDEXES,
            *EXTERNAL_TOOL_BLOCK_NAME_INDEXES,
            *CANONICAL_TOOL_BLOCK_ALIASES,
        ]
        controls = [
            {
                "name": "vrcforge_list_tool_blocks",
                "description": (
                    'When to use: Search available tools by task, for example {"query":"preview material scalar propertyChanges"}. '
                    'Copy a match\'s loadCall or reuse the already loaded tools. Pass {"block":"appearance"} to browse one directory '
                    "or {} to browse the root. Search uses the current exposure layer and does not load tools.\n"
                    "When NOT to use: Inspect or change Unity, or assume a search match authorizes a write.\n"
                    "Negative example: Do not use it to check a material value. Find and call the material reader."
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "block": {
                            "type": "string", "enum": block_enum,
                            "description": "Browse or search within this exact category or leaf.",
                        },
                        "query": {
                            "type": "string", "pattern": "\\S",
                            "description": f"Search by target and operation, a schema field, or an exact tool name. "
                            f"The matcher uses up to {QUERY_MAX_CHARS} characters.",
                        },
                    },
                },
            },
            {
                "name": "vrcforge_load_tool_block",
                "description": (
                    'When to use: Browse one current directory with {"block":"avatar_structure/mesh_shape_data"} or {"block":"avatar_structure/mesh_shape_data","toolNames":[]}; this returns directory and tool names only. Load selected exact names with toolNames:["vrcforge_scan_blendshapes"]. Set "allTools":true only when you need the entire leaf. Use selectedTools and invocationTemplates from the receipt to call the loaded tool.\n'
                    "When NOT to use: Load unrelated blocks, use allTools on a parent directory, or treat loading as write approval.\n"
                    "Negative example: Do not omit names to load a leaf or use allTools to expand every leaf."
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["block"],
                    "properties": {
                        "block": {"type": "string", "enum": block_enum},
                        "toolNames": {"type": "array", "minItems": 0, "maxItems": 32, "uniqueItems": True,
                                      "items": {"type": "string", "pattern": r"^\S(?:[\s\S]*\S)?(?![\s\S])"},
                                      "description": "Omit or pass [] to browse directory and tool names only; no tool definitions are loaded. A non-empty array loads only those exact names. Use allTools:true to load every Tool in one leaf."},
                        "allTools": {"type": "boolean", "default": False,
                                     "description": "Set true only to load ALL tools in this leaf. This does not load parent or sibling directories and does not change call permissions."},
                    },
                },
            },
            {
                "name": "vrcforge_unload_tool_block",
                "description": (
                    "When to use: Hide one finished block.\n"
                    "When NOT to use: Undo, restore, or delete Unity changes.\n"
                    "Negative example: Unloading avatar to revert an edit."
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["block"],
                    "properties": {"block": {"type": "string", "enum": block_enum}},
                },
            },
        ]
        return [
            standardize_tool_descriptor(
                item,
                write=False,
                block="core",
                exposure_layer=requested_layer["value"],
                catalog_generation=tool_list_revision,
            )
            for item in controls
        ]

    def prompt_controls() -> list[dict[str, Any]]:
        """Expose the native prompt registry through bounded read controls."""
        return [
            standardize_tool_descriptor(
                {
                    "name": "vrcforge_list_prompts",
                    "description": (
                        "When to use: List the available VRCForge native .vsk prompts with bounded pagination.\n"
                        "When NOT to use: Execute a prompt, inspect Unity, or change project files.\n"
                        "Negative example: Guessing a prompt name instead of listing the prompt registry."
                    ),
                    "inputSchema": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "cursor": {"type": "string", "maxLength": 512},
                            "pageSize": {"type": "integer", "minimum": 1, "maximum": 100},
                        },
                    },
                },
                write=False,
                block="core",
                exposure_layer=requested_layer["value"],
                catalog_generation=tool_list_revision,
            ),
            standardize_tool_descriptor(
                {
                    "name": "vrcforge_get_prompt",
                    "description": (
                        "When to use: Read one exact native .vsk prompt by name and supply its declared arguments.\n"
                        "When NOT to use: Use arbitrary methods, bypass prompt validation, or mutate Unity.\n"
                        "Negative example: Treating a prompt read as approval to execute its project writes."
                    ),
                    "inputSchema": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["name"],
                        "properties": {
                            "name": {"type": "string", "pattern": "\\S", "maxLength": 240},
                            "arguments": {"type": "object", "additionalProperties": True},
                        },
                    },
                },
                write=False,
                block="core",
                exposure_layer=requested_layer["value"],
                catalog_generation=tool_list_revision,
            ),
        ]

    def activation_tools(requested_exposure: str) -> list[dict[str, Any]]:
        common_schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["activationHandle", "toolName", "arguments"],
            "properties": {
                "activationHandle": {
                    "type": "string",
                    "minLength": 16,
                    "description": "Opaque handle returned by vrcforge_load_tool_block in this MCP session.",
                },
                "toolName": {"type": "string", "minLength": 1},
                "arguments": {"type": "object", "additionalProperties": True},
            },
        }
        tools = [
            standardize_tool_descriptor(
                {
                    "name": "vrcforge_invoke_loaded_read_tool",
                    "description": (
                        "When to use: Invoke one exact read tool with the activationHandle and selected tool name returned by vrcforge_load_tool_block.\n"
                        "When NOT to use: Do not invoke writes, unloaded blocks, guessed Tool names, or reuse a handle after unload/server restart.\n"
                        "Negative example: Calling a material write through the read bridge after loading only the avatar block."
                    ),
                    "inputSchema": common_schema,
                },
                write=False,
                block="core",
                exposure_layer=requested_exposure,
                catalog_generation=tool_list_revision,
            )
        ]
        if requested_exposure == "execution":
            tools.append(standardize_tool_descriptor(
                {
                    "name": "vrcforge_invoke_loaded_write_tool",
                    "description": (
                        "When to use: Invoke one exact supervised write Tool from a block already activated in this execution MCP session; normal approval, checkpoint, identity, and readback rules still apply.\n"
                        "When NOT to use: Do not use during planning, for reads, unloaded blocks, guessed Tool names, or to bypass approval.\n"
                        "Negative example: Treating an activation handle as user approval for a destructive write."
                    ),
                    "inputSchema": common_schema,
                },
                write=True,
                block="core",
                exposure_layer=requested_exposure,
                catalog_generation=tool_list_revision,
            ))
        return tools

    def manifest_items(layer: str) -> list[Mapping[str, Any]]:
        manifest = bridge.manifest(layer, ["*"])
        if not isinstance(manifest, Mapping) or not isinstance(manifest.get("tools"), list):
            raise ValueError("Backend tool inventory is unavailable.")
        return [
            item for item in manifest["tools"]
            if isinstance(item, Mapping)
            and (name := str(item.get("name") or "").strip())
            and name not in HIDDEN_EXTERNAL_TOOLS
            and (layer == "execution" or not is_write_tool(item))
        ]

    def block_inventory(selector: Any = "", query: str | None = None) -> dict[str, Any]:
        selected_block = resolve_block_selector(selector)
        if str(selector or "").strip() and not selected_block:
            return external_rejection(
                status="invalid_tool_block",
                error=f"Unknown external MCP tool block: {str(selector).strip()}",
                error_code="external_tool_block_unknown",
                failure_layer="external_tool_discovery",
                failure_phase="block_selection",
                operation_kind="discovery",
                details={"selector": str(selector).strip()},
                loadedBlocks=sorted(loaded_blocks),
            )
        if query is not None:
            return search_blocks(query, selected_block)
        manifests: dict[str, list[Mapping[str, Any]]] = {"planning": [], "execution": []}
        unavailable_layers: list[str] = []
        for layer in manifests:
            try:
                manifests[layer] = manifest_items(layer)
            except Exception:
                unavailable_layers.append(layer)

        counts = {
            leaf_id: {
                "planningToolCount": None if "planning" in unavailable_layers else sum(item_owner(item) == leaf_id for item in manifests["planning"]),
                "executionToolCount": None if "execution" in unavailable_layers else sum(item_owner(item) == leaf_id for item in manifests["execution"]),
            }
            for leaf_id in CANONICAL_TOOL_LEAVES
        }

        def routing_fields(block_id: str) -> dict[str, Any]:
            routing = canonical_block_routing(block_id)
            def entries(key: str) -> list[str]:
                value = routing.get(key, ())
                return [value] if isinstance(value, str) else list(value)
            return {
                "whenToUse": entries("useWhen"),
                "doNotUse": entries("doNotUse"),
                "provides": entries("provides"),
                "planningExposure": routing.get("planningExposure", ""),
                "executionExposure": routing.get("executionExposure", ""),
            }

        def leaf_node(leaf_id: str, *, expanded: bool) -> dict[str, Any]:
            tools = sorted(
                (item for item in manifests[requested_layer["value"]] if item_owner(item) == leaf_id),
                key=lambda item: str(item.get("name") or ""),
            )
            node: dict[str, Any] = {
                "index": EXTERNAL_TOOL_BLOCK_NAME_INDEXES[leaf_id],
                "name": leaf_id,
                "title": CANONICAL_TOOL_LEAVES[leaf_id]["title"],
                "loaded": leaf_id in loaded_blocks,
                "loadCall": {"name": "vrcforge_load_tool_block", "arguments": {"block": leaf_id}},
                **routing_fields(leaf_id),
                **counts[leaf_id],
            }
            if expanded:
                node["tools"] = [
                    {
                        "index": f"{node['index']}.{position}",
                        "name": str(item.get("name") or ""),
                        "mode": "write" if is_write_tool(item) else "read",
                    }
                    for position, item in enumerate(tools, start=1)
                ]
                if tools:
                    node["nextCall"] = {
                        "name": "vrcforge_load_tool_block",
                        "arguments": {"block": leaf_id, "toolNames": [tools[0]["name"]]},
                    }
            return node

        def root_node(root_id: str, *, expanded: bool) -> dict[str, Any]:
            leaf_ids = [f"{root_id}/{leaf}" for leaf in CANONICAL_TOOL_BLOCKS[root_id]["children"]]
            return {
                "index": EXTERNAL_TOOL_BLOCK_NAME_INDEXES[root_id],
                "name": root_id,
                "title": CANONICAL_TOOL_BLOCKS[root_id]["title"],
                "loaded": any(leaf_id in loaded_blocks for leaf_id in leaf_ids),
                "fullyLoaded": all(leaf_id in loaded_blocks for leaf_id in leaf_ids),
                "expandable": True,
                **routing_fields(root_id),
                "children": [leaf_node(leaf_id, expanded=False) for leaf_id in leaf_ids] if expanded else [],
            }

        if selected_block in CANONICAL_TOOL_LEAVES:
            tree: dict[str, Any] = leaf_node(selected_block, expanded=True)
        elif selected_block in CANONICAL_TOOL_BLOCKS:
            tree = root_node(selected_block, expanded=True)
        else:
            tree = {
                "index": "0",
                "name": "capabilities",
                "children": [root_node(root_id, expanded=False) for root_id in CANONICAL_TOOL_BLOCKS],
            }
        return {
            "ok": True,
            "schema": "vrcforge.external_tool_blocks.v2",
            "catalogStatus": "unavailable" if len(unavailable_layers) == 2 else ("partial" if unavailable_layers else "complete"),
            "manifestComplete": not unavailable_layers,
            "unavailableLayers": unavailable_layers,
            "catalogMessage": (
                "Backend tool inventory is incomplete. Null counts mean unknown, not zero capabilities; "
                "the tree retains local navigation only. Run vrcforge_bridge_preflight to diagnose the connection."
                if unavailable_layers else "Both backend exposure inventories were read successfully."
            ),
            "loadedBlocks": sorted(loaded_blocks),
            "exposureLayer": requested_layer["value"],
            "catalogGeneration": tool_list_revision,
            "selectedBlock": selected_block,
            "selectionHint": (
                'Search by task with vrcforge_list_tool_blocks {"query":"preview material scalar propertyChanges"}. '
                'For directory browsing, use tree.tools[].name for exact named loads in the current exposure layer. '
                'Call vrcforge_load_tool_block with a leaf and a non-empty toolNames array to get selected schemas and an '
                'activationHandle. Omit toolNames or pass [] to browse names only. allTools:true loads all tools in one leaf. '
                'Loading does not grant write approval. tools/list _meta io.vrcforge/toolNames or resultMode=full also remain available.'
            ),
            "tree": tree,
            **({"nextCall": tree["nextCall"]} if "nextCall" in tree else {}),
        }

    def search_blocks(query: str, selected_block: str) -> dict[str, Any]:
        layer = requested_layer["value"]
        try:
            items = manifest_items(layer)
        except Exception:
            return external_rejection(
                status="tool_catalog_unavailable",
                error="The current tool catalogue is unavailable. Call vrcforge_bridge_preflight and retry search.",
                error_code="external_tool_catalog_unavailable",
                failure_layer="external_tool_discovery",
                failure_phase="block_search",
                operation_kind="discovery",
            )
        tools = []
        for item in items:
            owner = item_owner(item)
            if selected_block and owner != selected_block and not owner.startswith(selected_block + "/"):
                continue
            tools.append(SimpleNamespace(
                name=item["name"], runtime_name=item["name"], block=owner,
                description=str(item.get("description") or ""),
                input_schema=item.get("inputSchema") or {}, write=is_write_tool(item),
            ))
        result = search_tool_leaves(query, tools, displayed_tools)
        for match in result["matches"]:
            match.pop("sameLeafToolNames", None)
            load = match["loadCall"]
            if load:
                match["loadCall"] = {
                    "name": "vrcforge_load_tool_block",
                    "arguments": {"block": load["block"], "toolNames": load["tools"][:32]},
                }
                if len(load["tools"]) > 32:
                    result["hasMore"] = True
        return {
            **result,
            "schema": "vrcforge.external_tool_search.v1",
            "exposureLayer": layer,
            "fallbackCall": {
                "name": "vrcforge_list_tool_blocks",
                "arguments": {"block": selected_block} if selected_block else {},
            },
        }

    def list_tools(params: Mapping[str, Any], *, stable: bool = False) -> list[dict[str, Any]]:
        nonlocal catalogue_backend_unavailable
        requested_exposure = str(params.get("exposureLayer") or exposure_layer)
        if stable and exposure_layer == "planning":
            requested_exposure = "planning"
        if requested_exposure not in {"planning", "execution"}:
            raise ValueError("exposureLayer must be planning or execution")
        if not stable and "exposureLayer" in params:
            requested_layer["value"] = requested_exposure
        generation = 0 if stable else tool_list_revision
        tools: list[dict[str, Any]] = [
            standardize_tool_descriptor({
                "name": "vrcforge_bridge_preflight",
                "description": (
                    "When to use: Check whether the local VRCForge App gateway is authenticated and ready.\n"
                    "When NOT to use: Inspect or mutate Unity directly.\n"
                    "Negative example: Treating a reachable bridge as proof that a Unity target is bound."
                ),
                "inputSchema": {"type": "object", "additionalProperties": False},
            }, write=False, block="core", exposure_layer=requested_exposure, catalog_generation=generation)
        ]
        tools.extend(block_controls())
        tools.extend(prompt_controls())
        tools.extend(activation_tools(requested_exposure))
        try:
            # This authenticated, fresh manifest already checks availability.
            # Full preflight remains an explicit tool, not two extra catalog reads.
            lookup_names = params.get("_lookupToolNames")
            manifest = bridge.manifest(requested_exposure, ["*"], lookup_names if isinstance(lookup_names, list) else None)
        except Exception:
            catalogue_backend_unavailable = True
            # A per-call catalogue lookup is an authorization precondition:
            # preserve backend availability failures so the standard router
            # cannot misreport them as a missing/excluded Tool.  Plain
            # tools/list remains usable offline and continues to expose only
            # local discovery controls.
            local_tool_names = {
                str(item.get("name") or "")
                for item in tools
                if isinstance(item, Mapping)
            }
            if (
                isinstance(lookup_names, list)
                and lookup_names
                and any(str(name) not in local_tool_names for name in lookup_names)
            ):
                raise
            return tools
        catalogue_backend_unavailable = False
        manifest_tools = manifest.get("tools") if isinstance(manifest, dict) else []
        for item in manifest_tools:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            block = item_owner(item)
            if (
                not name
                or name in HIDDEN_EXTERNAL_TOOLS
                or not block
                or (
                    bridge_tool_block(item) != "core"
                    and not stable and block not in loaded_blocks
                )
            ):
                continue
            metadata = dict(item.get("_meta") or {})
            selection = displayed_tools.get(block)
            visible = name in DEFAULT_DISCOVERY_TOOLS or (not stable and block in loaded_blocks and (selection is None or name in selection))
            if not visible:
                metadata["io.vrcforge/defaultVisible"] = False
            tools.append(standardize_tool_descriptor(
                {
                    **item,
                    "_meta": metadata,
                    "name": name,
                    "description": str(item.get("description") or name),
                    "inputSchema": item.get("inputSchema")
                    if isinstance(item.get("inputSchema"), dict)
                    else {"type": "object", "additionalProperties": True},
                },
                write=is_write_tool(item),
                block=block,
                exposure_layer=requested_exposure,
                catalog_generation=generation,
            ))
        if stable:
            for item in tools:
                item["catalogGeneration"] = generation
                item["_meta"]["catalogGeneration"] = generation
        return tools

    def invoke_activated_tool(arguments: Mapping[str, Any], *, write: bool) -> dict[str, Any]:
        handle = str(arguments.get("activationHandle") or "").strip()
        delegated_name = str(arguments.get("toolName") or "").strip()
        delegated_arguments = arguments.get("arguments")
        activation = activation_handles.get(handle)
        if activation is None:
            return external_rejection(
                status="invalid_activation_handle",
                error="The activation handle is unknown or expired; load the required Tool block again.",
                error_code="external_tool_activation_handle_invalid",
                failure_layer="external_tool_discovery",
                failure_phase="activated_tool_invocation",
                operation_kind="discovery",
                details={"toolName": delegated_name},
                recoveryAction="rediscover_target",
                recoveryToolCall={"name": "vrcforge_list_tool_blocks", "arguments": {"query": delegated_name} if delegated_name else {}},
                catalogGeneration=tool_list_revision,
                loadedBlocks=sorted(loaded_blocks),
            )
        if not isinstance(delegated_arguments, Mapping) or not delegated_name:
            return external_rejection(
                status="invalid_activated_tool_call",
                error="toolName must be non-empty and arguments must be an object.",
                error_code="external_tool_activation_call_invalid",
                failure_layer="external_tool_discovery",
                failure_phase="activated_tool_invocation",
                operation_kind="discovery",
                catalogGeneration=tool_list_revision,
                loadedBlocks=sorted(loaded_blocks),
            )
        covered_blocks = set(activation.get("blocks") or ())
        if write and activation.get("exposureLayer") != "execution":
            return external_rejection(
                status="planning_activation_cannot_write",
                error="An activation handle minted in planning mode cannot invoke write Tools.",
                error_code="external_tool_activation_planning_write_blocked",
                failure_layer="external_tool_permission",
                failure_phase="activated_tool_invocation",
                operation_kind="write",
                details={"toolName": delegated_name},
                catalogGeneration=tool_list_revision,
                loadedBlocks=sorted(loaded_blocks),
            )
        if not covered_blocks or not covered_blocks.issubset(loaded_blocks):
            activation_handles.pop(handle, None)
            return external_rejection(
                status="expired_activation_handle",
                error="A Tool block covered by the activation handle was unloaded; load it again.",
                error_code="external_tool_activation_handle_expired",
                failure_layer="external_tool_discovery",
                failure_phase="activated_tool_invocation",
                operation_kind="discovery",
                details={"toolName": delegated_name, "blocks": sorted(covered_blocks)},
                recoveryAction="rediscover_target",
                recoveryToolCall={"name": "vrcforge_list_tool_blocks", "arguments": {"query": delegated_name}},
                catalogGeneration=tool_list_revision,
                loadedBlocks=sorted(loaded_blocks),
            )
        manifest = bridge.manifest("execution" if write else requested_layer["value"], ["*"], [delegated_name])
        manifest_tools = manifest.get("tools") if isinstance(manifest, Mapping) else []
        descriptor = next(
            (
                item
                for item in manifest_tools
                if isinstance(item, Mapping)
                and str(item.get("name") or "").strip() == delegated_name
                and item_owner(item) in covered_blocks
            ),
            None,
        )
        if descriptor is None:
            return external_rejection(
                status="tool_not_activated",
                error="The requested Tool is not in the block covered by this activation handle.",
                error_code="external_tool_not_activated",
                failure_layer="external_tool_discovery",
                failure_phase="activated_tool_invocation",
                operation_kind="discovery",
                details={"toolName": delegated_name, "blocks": sorted(covered_blocks)},
                catalogGeneration=tool_list_revision,
                loadedBlocks=sorted(loaded_blocks),
            )
        meta = descriptor.get("_meta") if isinstance(descriptor.get("_meta"), Mapping) else {}
        descriptor_write = bool(descriptor.get("write")) or str(meta.get("permission") or "").strip().casefold() == "write"
        if descriptor_write != write:
            expected = "write" if write else "read"
            return external_rejection(
                status="activated_tool_effect_mismatch",
                error=f"The {expected} activation bridge cannot invoke this Tool effect.",
                error_code="external_tool_activation_effect_mismatch",
                failure_layer="external_tool_discovery",
                failure_phase="activated_tool_invocation",
                operation_kind="discovery",
                details={"toolName": delegated_name, "requestedWrite": write},
                catalogGeneration=tool_list_revision,
                loadedBlocks=sorted(loaded_blocks),
            )
        # Hosts may attach prompt/skill provenance beside the nested delegated
        # arguments. Preserve the older nested form, while refusing to choose
        # silently when both locations disagree.
        forwarded_arguments = dict(delegated_arguments)
        outer_has_provenance = "promptSkillProvenance" in arguments
        nested_has_provenance = "promptSkillProvenance" in delegated_arguments
        outer_provenance = arguments.get("promptSkillProvenance")
        nested_provenance = delegated_arguments.get("promptSkillProvenance")
        if outer_has_provenance and not isinstance(outer_provenance, Mapping):
            return external_rejection(
                status="invalid_activated_tool_provenance",
                error="promptSkillProvenance must be an object when supplied at the activated dispatcher level.",
                error_code="external_tool_provenance_invalid",
                failure_layer="external_tool_provenance",
                failure_phase="activated_tool_invocation",
                operation_kind="discovery",
                tool=delegated_name,
            )
        if outer_has_provenance and nested_has_provenance and outer_provenance != nested_provenance:
            return external_rejection(
                status="activated_tool_provenance_conflict",
                error="promptSkillProvenance was supplied in both dispatcher and delegated arguments with conflicting values.",
                error_code="external_tool_provenance_conflict",
                failure_layer="external_tool_provenance",
                failure_phase="activated_tool_invocation",
                operation_kind="discovery",
                tool=delegated_name,
                details={"sources": ["dispatcher", "delegatedArguments"]},
            )
        if outer_has_provenance and not nested_has_provenance:
            forwarded_arguments["promptSkillProvenance"] = outer_provenance
        result = bridge.call_tool(delegated_name, forwarded_arguments, agent_name="external-stdio-agent")
        if not isinstance(result, Mapping):
            return {"ok": True, "value": result, "delegatedToolName": delegated_name}
        return {
            **dict(result),
            "delegatedToolName": delegated_name,
            "activationCatalogGeneration": activation.get("catalogGeneration"),
            "catalogGeneration": tool_list_revision,
        }

    def call_tool(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if tool_name in {"vrcforge_list_tool_blocks", "vrcforge_load_tool_block", "vrcforge_unload_tool_block",
                         "vrcforge_list_prompts", "vrcforge_get_prompt"}:
            from runtime_planner_service import validate_planner_tool_arguments

            controls = prompt_controls() if tool_name.endswith("prompt") or tool_name.endswith("prompts") else block_controls()
            descriptor = next(item for item in controls if item["name"] == tool_name)
            issues = validate_planner_tool_arguments(descriptor["inputSchema"], arguments)["issues"]
            if issues:
                recovery = tool_argument_recovery(issues)
                if tool_name == "vrcforge_list_tool_blocks" and any(issue["path"] == "query" for issue in issues):
                    recovery["recoveryToolCall"] = {"name": tool_name, "arguments": {}}
                return external_rejection(
                    status="invalid_tool_block" if any(issue["path"] == "block" for issue in issues) else "invalid_tool_arguments",
                    error="Correct the indicated fields or use recoveryToolCall to continue.",
                    error_code="external_tool_arguments_invalid",
                    failure_layer="external_tool_discovery",
                    failure_phase="tool_argument_validation",
                    operation_kind="discovery",
                    tool=tool_name,
                    retryable=True,
                    **{key: value for key, value in recovery.items() if key != "status"},
                )
        nonlocal tool_list_revision
        if tool_name == "vrcforge_bridge_preflight":
            return bridge.preflight(requested_layer["value"])
        if tool_name == "vrcforge_list_prompts":
            cursor = arguments.get("cursor", "")
            page_size = arguments.get("pageSize", 100)
            try:
                return list_prompts({"cursor": cursor, "pageSize": page_size})
            except (ExternalMcpBridgeError, ExternalHttpBridgeError) as exc:
                return gateway_rejection(exc, operation="list_prompts")
            except ValueError as exc:
                # Gateway rejections converted for the prompts/* method surface
                # must still reach tool hosts as structured payloads.
                return gateway_rejection(exc, operation="list_prompts")
        if tool_name == "vrcforge_get_prompt":
            name = arguments.get("name")
            prompt_arguments = arguments.get("arguments", {})
            try:
                return get_prompt(name.strip(), prompt_arguments)
            except (ExternalMcpBridgeError, ExternalHttpBridgeError) as exc:
                return gateway_rejection(exc, operation="get_prompt")
            except ValueError as exc:
                # Gateway rejections converted for the prompts/* method surface
                # must still reach tool hosts as structured payloads.
                return gateway_rejection(exc, operation="get_prompt")
        if tool_name == "vrcforge_list_tool_blocks":
            query = arguments.get("query")
            return block_inventory(arguments.get("block"), query)
        if tool_name == "vrcforge_invoke_loaded_read_tool":
            return invoke_activated_tool(arguments, write=False)
        if tool_name == "vrcforge_invoke_loaded_write_tool":
            if requested_layer["value"] != "execution":
                return external_rejection(
                    status="write_tool_unavailable_in_planning",
                    error="The activated write bridge is unavailable in planning mode.",
                    error_code="external_write_tool_planning_blocked",
                    failure_layer="external_tool_permission",
                    failure_phase="activated_tool_invocation",
                    operation_kind="write",
                    catalogGeneration=tool_list_revision,
                )
            return invoke_activated_tool(arguments, write=True)
        if tool_name in {"vrcforge_load_tool_block", "vrcforge_unload_tool_block"}:
            selector = str(arguments.get("block") or "").strip().lower()
            block = resolve_block_selector(selector)
            if not block:
                return external_rejection(
                    status="invalid_tool_block",
                    error=f"Unknown external MCP tool block: {selector or 'missing'}",
                    error_code="external_tool_block_unknown",
                    failure_layer="external_tool_discovery",
                    failure_phase="block_selection",
                    operation_kind="discovery",
                    details={"selector": selector},
                    loadedBlocks=sorted(loaded_blocks),
                )
            is_load = tool_name == "vrcforge_load_tool_block"
            all_tools = arguments.get("allTools", False) if is_load else False
            supplied_names = is_load and "toolNames" in arguments
            selected_names = arguments.get("toolNames") if supplied_names else None
            nonempty_names = isinstance(selected_names, list) and bool(selected_names)
            if is_load and all_tools and supplied_names and selected_names != []:
                return external_rejection(
                    status="invalid_tool_selection",
                    error="allTools:true only allows toolNames to be omitted or an empty array.",
                    error_code="external_tool_selection_invalid",
                    failure_layer="external_tool_discovery",
                    failure_phase="block_selection",
                    operation_kind="discovery",
                    loadedBlocks=sorted(loaded_blocks),
                )
            browse = is_load and not all_tools and (not supplied_names or selected_names == [])
            if block in CANONICAL_TOOL_BLOCKS and not browse:
                return external_rejection(
                    status="tool_leaf_required",
                    error="A first-level category is routing-only; select and load one second-level Tool leaf.",
                    error_code="external_tool_leaf_required",
                    failure_layer="external_tool_discovery",
                    failure_phase="block_selection",
                    operation_kind="discovery",
                    details={"selector": selector, "category": block},
                    recoveryAction="rediscover_target",
                    recoveryToolCall={"name": "vrcforge_list_tool_blocks", "arguments": {"block": block}},
                    loadedBlocks=sorted(loaded_blocks),
                )
            targets = (block,)
            if browse:
                inventory = block_inventory(block)
                if inventory.get("ok") is False:
                    return inventory
                return {
                    **inventory,
                    "ok": True,
                    "status": "ok",
                    "block": block,
                    "changed": False,
                    "toolListChanged": False,
                    "toolListRevision": tool_list_revision,
                    "catalogGeneration": tool_list_revision,
                    "loadedBlocks": sorted(loaded_blocks),
                }
            if is_load and all_tools:
                manifest = bridge.manifest(requested_layer["value"], ["*"], None)
                selected_names = [
                    str(item.get("name") or "") for item in manifest.get("tools", [])
                    if isinstance(item, Mapping) and item_owner(item) == block
                    and str(item.get("name") or "") not in HIDDEN_EXTERNAL_TOOLS
                ]
            if is_load and supplied_names and not all_tools:
                selection_error = ""
                try:
                    manifest = bridge.manifest(requested_layer["value"], ["*"], selected_names)
                except (ExternalMcpBridgeError, ExternalHttpBridgeError) as exc:
                    if isinstance(exc, ExternalHttpBridgeError) and exc.status_code != 400:
                        raise
                    upstream_error = (exc.raw_result or {}).get("error")
                    if not isinstance(upstream_error, Mapping) or upstream_error.get("code") != -32602:
                        raise
                    selection_error = str(upstream_error.get("message") or exc)
                    items = manifest_items(requested_layer["value"])
                else:
                    items = [item for item in manifest.get("tools", []) if isinstance(item, Mapping)]
                owners = {str(item.get("name") or ""): item_owner(item) for item in items
                          if item.get("name") not in HIDDEN_EXTERNAL_TOOLS
                          and (requested_layer["value"] == "execution" or not is_write_tool(item))}
                groups, unavailable = group_tool_selection(selected_names, owners)
                if selection_error or unavailable or set(groups) != {block}:
                    recovery_calls = [
                        {"name": "vrcforge_load_tool_block", "arguments": {"block": owner, "toolNames": names}}
                        for owner, names in groups.items()
                    ] if unavailable or set(groups) != {block} else []
                    return external_rejection(
                        status="invalid_tool_selection",
                        error=selection_error or "Select exact tool names available in this leaf and exposure layer.",
                        error_code="external_tool_selection_invalid", failure_layer="external_tool_discovery",
                        failure_phase="block_selection", operation_kind="discovery", loadedBlocks=sorted(loaded_blocks),
                        unavailableTools=unavailable,
                        **({"recoveryAction": "load_exact_tool_groups", "recoveryToolCalls": recovery_calls} if recovery_calls else {
                            "recoveryAction": "rediscover_target",
                            "recoveryToolCall": {"name": "vrcforge_list_tool_blocks", "arguments": {"block": block}},
                        }),
                    )
            if is_load:
                was_loaded = block in loaded_blocks
                previous = displayed_tools.get(block)
                selection = (set(selected_names) if not was_loaded else None if previous is None else previous | set(selected_names)) if selected_names is not None else None
                changed = not was_loaded or selection != previous
                loaded_blocks.update(targets)
                displayed_tools[block] = selection
            else:
                changed = any(target in loaded_blocks for target in targets)
                loaded_blocks.difference_update(targets)
                displayed_tools.pop(block, None)
                for handle, activation in list(activation_handles.items()):
                    if set(activation.get("blocks") or ()).intersection(targets):
                        activation_handles.pop(handle, None)
            if changed:
                tool_list_revision += 1
            response = {
                "ok": True,
                "status": "loaded" if tool_name == "vrcforge_load_tool_block" else "unloaded",
                "block": block,
                "blockIndex": EXTERNAL_TOOL_BLOCK_NAME_INDEXES[block],
                "changed": changed,
                "toolListChanged": changed,
                "toolListRevision": tool_list_revision,
                "catalogGeneration": tool_list_revision,
                "loadedBlocks": sorted(loaded_blocks),
            }
            if tool_name == "vrcforge_load_tool_block":
                handle = "vrcforge-act-" + secrets.token_urlsafe(24)
                activation_handles[handle] = {
                    "blocks": tuple(targets),
                    "catalogGeneration": tool_list_revision,
                    "exposureLayer": requested_layer["value"],
                }
                while len(activation_handles) > 64:
                    activation_handles.pop(next(iter(activation_handles)))
                response["activationHandle"] = handle
                response["activation"] = {
                    "handle": handle,
                    "blocks": list(targets),
                    "catalogGeneration": tool_list_revision,
                    "exposureLayer": requested_layer["value"],
                    "expiresWhen": "covered_block_unloaded_or_stdio_server_exits",
                }
                if selected_names is not None:
                    selected = [project_tool(item, mode="full") for item in manifest.get("tools", [])
                                if item.get("name") in selected_names and item_owner(item) == block]
                    response["selectedTools"] = selected
                    response["nextAction"] = (
                        "Choose a selected tool and fill invocationTemplates.arguments.arguments from its inputSchema. "
                        "Copy target references from read results. Write approvals still apply."
                    )
                    response["invocationTemplates"] = [
                        {"name": f"vrcforge_invoke_loaded_{'write' if is_write_tool(item) else 'read'}_tool",
                         "arguments": {"activationHandle": handle, "toolName": item["name"], "arguments": {}}}
                        for item in selected
                    ]
            return response
        return bridge.call_tool(tool_name, arguments, agent_name="external-stdio-agent")

    def list_resources(params: Mapping[str, Any]) -> dict[str, Any]:
        callback = getattr(bridge, "resources", None)
        if not callable(callback):
            return {"resources": [], "resourceGeneration": 0}
        try:
            return callback(
                cursor=str(params.get("cursor") or ""),
                page_size=int(params.get("pageSize") or 100),
            )
        except (ExternalMcpBridgeError, ExternalHttpBridgeError) as exc:
            raise ValueError(str(exc)) from exc

    def list_resource_templates(_params: Mapping[str, Any]) -> dict[str, Any]:
        callback = getattr(bridge, "resource_templates", None)
        return callback() if callable(callback) else {"resourceTemplates": []}

    def read_resource(uri: str) -> dict[str, Any]:
        callback = getattr(bridge, "read_resource", None)
        if not callable(callback):
            raise ValueError("Resource registry is unavailable")
        try:
            return callback(uri)
        except (ExternalMcpBridgeError, ExternalHttpBridgeError) as exc:
            raise ValueError(str(exc)) from exc

    def resource_generation() -> int | None:
        if catalogue_backend_unavailable:
            return None
        callback = getattr(bridge, "resource_generation", None)
        return int(callback()) if callable(callback) else 0

    def list_prompts(params: Mapping[str, Any]) -> dict[str, Any]:
        callback = getattr(bridge, "prompts", None)
        if not callable(callback):
            return {"prompts": [], "promptGeneration": ""}
        try:
            return callback(
                cursor=str(params.get("cursor") or ""),
                page_size=int(params.get("pageSize") or 100),
            )
        except (ExternalMcpBridgeError, ExternalHttpBridgeError) as exc:
            raise ValueError(str(exc)) from exc

    def get_prompt(name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        callback = getattr(bridge, "get_prompt", None)
        if not callable(callback):
            raise ValueError("Prompt registry is unavailable")
        try:
            result = callback(name, arguments)
        except (ExternalMcpBridgeError, ExternalHttpBridgeError) as exc:
            raise ValueError(str(exc)) from exc
        if not isinstance(result, Mapping):
            raise ValueError("Prompt registry returned an invalid response")
        projected = dict(result)
        structured = projected.get("structuredContent")
        native_meta = projected.get("_meta")
        provenance = dict(native_meta) if isinstance(native_meta, Mapping) else {}
        if not provenance and isinstance(structured, Mapping) and isinstance(structured.get("provenance"), Mapping):
            provenance = dict(structured["provenance"])
        if provenance:
            provenance["status"] = "available"
            projected["promptSkillProvenance"] = provenance
            if isinstance(structured, Mapping):
                structured_copy = dict(structured)
                structured_copy["promptSkillProvenance"] = dict(provenance)
                projected["structuredContent"] = structured_copy
        return projected

    def prompt_generation() -> str | None:
        if catalogue_backend_unavailable:
            return None
        callback = getattr(bridge, "prompt_generation", None)
        return str(callback()) if callable(callback) else ""

    router_standard = McpStandardRouter(
        lambda: list_tools({"exposureLayer": requested_layer["value"]}),
        call_tool,
        server_name=DEFAULT_SERVER_NAME,
        server_version=read_vrcforge_version(),
        server_instructions=STDIO_SERVER_INSTRUCTIONS,
        tool_list_revision=lambda: tool_list_revision,
        tool_call_catalogue=lambda: list_tools({"exposureLayer": requested_layer["value"]}),
        tool_call_catalogue_for_call=lambda name, params: list_tools({
            "exposureLayer": requested_layer["value"],
            "_lookupToolNames": [name],
        }),
        resource_list=list_resources,
        resource_templates=list_resource_templates,
        resource_read=read_resource,
        resource_list_revision=resource_generation,
        prompt_list=list_prompts,
        prompt_get=get_prompt,
        prompt_list_revision=prompt_generation,
    )
    if protocol_profile == "mcp-1x":
        run_standard_stdio_loop(router_standard)
        return

    def call_modern_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = call_tool(name, arguments)
        if "toolListChanged" in result and name in {"vrcforge_load_tool_block", "vrcforge_unload_tool_block"}:
            result["toolListChanged"] = False
        return result

    router_2026 = Mcp2026Router(
        lambda params: list_tools(params, stable=True),
        call_modern_tool,
        surface="stdio",
        server_name=DEFAULT_SERVER_NAME,
        server_version=read_vrcforge_version(),
        server_instructions=STDIO_SERVER_INSTRUCTIONS,
        tool_call_catalogue=lambda params: list_tools({"exposureLayer": exposure_layer, "_lookupToolNames": [str(params.get("name") or "")]}, stable=True),
        resource_list=list_resources,
        resource_templates=list_resource_templates,
        resource_read=read_resource,
        prompt_list=list_prompts,
        prompt_get=get_prompt,
    )
    if protocol_profile == "vrcforge-2026":
        run_stdio_loop(router_2026)
        return
    run_negotiated_stdio_loop(router_2026, router_standard)


def read_json_file(path: Path | None) -> dict[str, Any]:
    if path is None or not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def url_port(base_url: str) -> int:
    marker = "://"
    host_part = base_url.split(marker, 1)[1] if marker in base_url else base_url
    host_part = host_part.split("/", 1)[0]
    if ":" in host_part:
        return int(host_part.rsplit(":", 1)[1])
    return 80


def find_vrcforge_executable() -> Path | None:
    env_path = os.environ.get("VRCFORGE_EXE", "").strip()
    candidates: list[Path] = []
    if env_path:
        candidates.append(Path(env_path))
    executable = Path(sys.executable).resolve()
    if getattr(sys, "frozen", False) or executable.name.lower().startswith("vrcforge_backend"):
        candidates.extend(
            [
                executable.parent.parent / "VRCForge.exe",
                executable.parent / "VRCForge.exe",
            ]
        )
    root = Path(__file__).resolve().parents[1]
    candidates.extend(
        [
            root / "VRCForge.exe",
            root / "dist" / "VRCForge_Windows_x64" / "VRCForge.exe",
        ]
    )
    program_files = [os.environ.get("ProgramFiles", ""), os.environ.get("ProgramFiles(x86)", "")]
    for base in program_files:
        if base:
            candidates.append(Path(base) / "VRCForge" / "VRCForge.exe")
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return None


if __name__ == "__main__":
    raise SystemExit(main())
