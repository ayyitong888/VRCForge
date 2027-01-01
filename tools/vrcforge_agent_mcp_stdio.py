from __future__ import annotations

import argparse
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
from http.client import HTTPConnection, HTTPSConnection, IncompleteRead
from pathlib import Path
from contextlib import closing, contextmanager
from typing import Any, Mapping
from urllib.parse import urlsplit, urlunsplit
from websockets.exceptions import ConnectionClosedError, InvalidStatus
from websockets.sync.client import connect as connect_websocket

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from dashboard_foundation import read_vrcforge_version
from backend.external.resource_contract import McpWriteReceiptUnavailable, WRITE_RECEIPT_READBACK_GUIDANCE, is_write_receipt_alias
from backend.transport.stdio import request_connection
from backend.tools import QUERY_GUIDANCE
from backend.tools.argument_validation import tool_argument_issues, tool_argument_validator
from agent_mcp_2026 import (
    PROTOCOL_VERSION, TOOL_EXECUTION_GUIDANCE,
    Mcp2026Router, run_stdio_loop,
)
from external_mcp_http import (
    CLIENT_CONTEXT_META_KEY, MCP_NAME_FIELDS, MCP_PRESENCE_POLICY_CLOSE_CODE,
    encode_mcp_name, _host_is_loopback,
)
from agent_mcp_standard import McpStandardRouter, resolve_exposed_tool, run_negotiated_stdio_loop, run_standard_stdio_loop
from external_tool_result_contract import (
    build_external_tool_error,
    external_jsonrpc_error,
    strip_deleted_status_fields,
    tool_argument_recovery,
)
from agent_tool_result_contract import normalize_agent_tool_result
from execution_target import reported_prompt_provenance
from external_mcp_stdio_catalog import (
    ACTIVATION_TOOL_NAMES,
    BATCH_TOOL,
    EXTERNAL_TOOL_BLOCK_CONTROL_NAMES,
    HIDDEN_EXTERNAL_TOOLS,
    StdioToolCatalogue,
    is_write_tool,
)


DEFAULT_BASE_URL = "http://127.0.0.1:8757"
DEFAULT_SERVER_NAME = "VRCForge Agent Bridge"
STDIO_SERVER_INSTRUCTIONS = (
    f"Find tools with vrcforge_list_tool_blocks. {QUERY_GUIDANCE} "
    "Pass independent tasks in queries or omit arguments to browse the catalogue. Follow the returned loadCall "
    "or load exact toolNames across leaves without block. Reuse already loaded definitions. "
    "Use each invocationTemplates entry with its own activationHandle and selected schema. "
    "Use the read bridge for previews. "
    "Supply the exact projectPath for Unity calls. Before a write, read current state and preview the "
    "exact change. Verify the result from the write receipt. " + TOOL_EXECUTION_GUIDANCE
)
DEFAULT_TOOL_CALL_TIMEOUT_SECONDS = 360.0
_PRESENCE_REJECT_DELAYS = (5, 15, 30, 60)
_PRESENCE_SETTINGS_CHECK_SECONDS = 1
_PRESENCE_LOG = logging.getLogger(__name__)


def configure_utf8_stdio() -> None:
    """Make the MCP stdio transport UTF-8 even on legacy Windows code pages."""
    for stream, errors in ((sys.stdin, "strict"), (sys.stdout, "strict"), (sys.stderr, "backslashreplace")):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors=errors)


class ExternalMcpBridgeError(RuntimeError):
    def __init__(self, message: str, *, raw_result: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.raw_result = dict(raw_result) if isinstance(raw_result, Mapping) else None
        self.external_error = build_external_tool_error(
            error=message,
            error_code="external_gateway_error",
            failure_layer="external_stdio_gateway_bridge",
            failure_phase="gateway_response",
            operation_kind="tool",
            raw_result=self.raw_result,
        )
        self.cause_code = self.external_error["errorCode"]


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
            message = str(error_value or raw_result.get("message") or raw_result.get("detail") or f"HTTP {status_code} from {path}")
        super().__init__(message)
        self.status_code = int(status_code)
        self.raw_result = raw_result
        self.external_error = build_external_tool_error(
            error=message,
            error_code=f"http_{status_code}",
            failure_layer="external_gateway_http",
            failure_phase="gateway_http_rejection" if status_code < 500 else "gateway_http_error",
            operation_kind="transport",
            raw_result=raw_result,
            details={"httpStatus": int(status_code), "path": path},
        )
        self.cause_code = self.external_error["errorCode"]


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
        "toolRoutingStarted": error_object["toolRoutingStarted"],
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


def gateway_rejection(
    exc: BaseException, *, tool: str, operation_kind: str = "tool",
    before_dispatch: bool = True, details: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Project a gateway JSON-RPC rejection instead of an opaque internal error."""
    upstream = getattr(exc, "external_error", {})
    raw_result = getattr(exc, "raw_result", None)
    upstream_details = upstream.get("details", {})
    routing, mutation, committed = (upstream.get(key) for key in ("toolRoutingStarted", "mutationStarted", "committed"))
    rejected_by_protocol = (
        upstream_details.get("httpStatus") in (401, 403, 404)
        or upstream_details.get("jsonRpcErrorCode") in (-32700, -32600, -32601, -32602)
    ) and True not in (routing, mutation, committed)
    _, upstream_data = external_jsonrpc_error(raw_result)
    if operation_kind == "tool":
        operation_kind = str(upstream_data.get("operationKind") or (
            "write" if mutation is True or committed is True else "tool"
        ))
    timed_out = isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)
    transport_error = isinstance(exc, (TimeoutError, urllib.error.URLError, ConnectionError, IncompleteRead))
    fallback_code = (
        ("bridge_timeout" if timed_out else "bridge_connection_error") if transport_error
        else "external_bridge_error"
    )
    recovery = {
        key: upstream_data[key]
        for key in (
            "recoverable", "recoveryAction", "nextAction", "recoveryToolCall", "recoveryTool",
            "recoveryBindingTool", "recoveryBindingNote", "requiredInput", "safeToRetry",
        )
        if key in upstream_data
    }
    if upstream.get("errorCode") == "execution_target_session_mismatch":
        recovery.setdefault("safeToRetry", False)
    return external_rejection(
        status="gateway_rejection",
        error=str(exc),
        error_code=upstream.get("errorCode") or fallback_code,
        failure_layer=upstream.get("failureLayer") or (
            "external_stdio_http_transport" if transport_error else "external_stdio_gateway_bridge"
        ),
        failure_phase=upstream.get("failurePhase") or "gateway_request",
        operation_kind=operation_kind,
        tool=tool,
        tool_routing_started=False if before_dispatch or rejected_by_protocol else routing,
        mutation_started=False if before_dispatch or rejected_by_protocol or (mutation is None and operation_kind == "read") else mutation,
        committed=False if before_dispatch or rejected_by_protocol or (committed is None and operation_kind == "read") else committed,
        retryable=upstream.get("retryable"),
        raw_result=raw_result,
        exception=exc,
        details={**upstream_details, **(details or {})},
        **recovery,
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
        # Scope application receipts to this bridge. The Gateway binds the
        # opaque context to the authenticated principal on each HTTP request.
        self._client_context = secrets.token_urlsafe(32)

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
            report["gatewayEnabled"] = True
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
                bool(planning_names)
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
            if isinstance(exc, (ExternalHttpBridgeError, ExternalMcpBridgeError)):
                report.update(gateway_rejection(
                    exc, tool="vrcforge_bridge_preflight", operation_kind="preflight",
                    details={"baseUrl": self.base_url},
                ))
                return report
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
            # Absent a known read effect, a lost response could follow a write.
            before_call = isinstance(getattr(exc, "reason", exc), (ConnectionRefusedError, socket.gaierror))
            if before_call or listed_write is False:
                operation_kind = "tool"
                if listed_write is False:
                    operation_kind = "read"
                elif listed_write or operation_id:
                    operation_kind = "write"
                return external_rejection(
                    status="transport_error", error=str(exc),
                    error_code="bridge_timeout" if timed_out else "bridge_connection_error",
                    failure_layer="external_stdio_http_transport",
                    failure_phase="before_gateway_call" if before_call else "gateway_request_or_response",
                    operation_kind=operation_kind, tool=tool_name,
                    tool_routing_started=False if before_call else None,
                    mutation_started=False, committed=False, exception=exc, toolName=tool_name,
                )
            readback = WRITE_RECEIPT_READBACK_GUIDANCE["nextAction"]
            recovery = {
                **WRITE_RECEIPT_READBACK_GUIDANCE,
                "requestMayHaveCommitted": True,
            }
            if is_write_receipt_alias(receipt_uri):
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
        except Exception as exc:  # noqa: BLE001 - report a failed gateway exchange.
            operation_kind = "write" if listed_write else "read" if listed_write is False else "tool"
            return gateway_rejection(exc, tool=tool_name, operation_kind=operation_kind, before_dispatch=False)
        structured = result.get("structuredContent") if isinstance(result, dict) else None
        if isinstance(structured, dict):
            payload = dict(structured)
            if "outcome" not in payload:
                payload["outcome"] = normalize_agent_tool_result(
                    payload,
                    tool_name=tool_name,
                    write=listed_write if listed_write is not None else bool(payload.get("write")),
                    surface="stdio",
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
        try:
            return self._mcp_request("tools/list", params, token=token)
        except OSError:
            # A reconnected Gateway may have different resource and prompt lists.
            self._response_list_revisions = None
            raise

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
            _, data = external_jsonrpc_error(exc.raw_result)
            if data.get("recoveryAction") == "read_live_target":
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
        request_id = f"stdio-{time.time_ns()}"
        meta = {
            "io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
            "io.modelcontextprotocol/clientCapabilities": {},
            CLIENT_CONTEXT_META_KEY: self._client_context,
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
        response = self.request_json(
            "POST",
            "/mcp",
            token=token,
            payload=payload,
            allow_http_error=False,
            extra_headers=extra_headers,
            timeout_seconds=self.tool_call_timeout_seconds if method == "tools/call" else self.timeout_seconds,
        )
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
            raise ExternalMcpBridgeError("VRCForge Agent Gateway token was not found.", raw_result={
                "errorCode": "external_gateway_token_missing",
                "failureLayer": "external_stdio_authentication",
                "failurePhase": "token_resolution",
                "toolRoutingStarted": False,
                "mutationStarted": False,
                "committed": False,
            })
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
        transport = HTTPSConnection if request.type == "https" else HTTPConnection
        timeout = self.timeout_seconds if timeout_seconds is None else timeout_seconds
        with closing(transport(request.host, timeout=timeout)) as connection:
            try:
                connection.connect()
                with request_connection(connection.sock):
                    connection.request(method, request.selector, body, dict(request.header_items()))
                    with connection.getresponse() as response:
                        text = response.read().decode("utf-8", errors="replace")
                        status = response.status
            except OSError as exc:
                raise urllib.error.URLError(exc) from exc
        if status >= 400:
            if not allow_http_error:
                raise ExternalHttpBridgeError(status_code=status, path=path, body=text)
            return {"ok": False, "status": status, "error": text}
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

    catalogue = StdioToolCatalogue(
        bridge, exposure_layer, reject=external_rejection, gateway_rejection=gateway_rejection,
    )

    def call_tool(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if tool_name in {"vrcforge_list_tool_blocks", "vrcforge_load_tool_block", "vrcforge_unload_tool_block",
                         "vrcforge_list_prompts", "vrcforge_get_prompt"}:
            controls = catalogue.prompt_controls() if tool_name.endswith("prompt") or tool_name.endswith("prompts") else catalogue.block_controls()
            descriptor = next(item for item in controls if item["name"] == tool_name)
            issues = tool_argument_issues(tool_argument_validator(descriptor["inputSchema"]), arguments)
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
                    **{key: value for key, value in recovery.items() if key != "status"},
                )
        if tool_name == "vrcforge_bridge_preflight":
            return bridge.preflight(catalogue.requested_layer)
        if tool_name == "vrcforge_list_prompts":
            cursor = arguments.get("cursor", "")
            page_size = arguments.get("pageSize", 100)
            try:
                return list_prompts({"cursor": cursor, "pageSize": page_size})
            except Exception as exc:
                return gateway_rejection(exc, tool=tool_name, operation_kind="read")
        if tool_name == "vrcforge_get_prompt":
            name = arguments.get("name")
            prompt_arguments = arguments.get("arguments", {})
            try:
                return get_prompt(name.strip(), prompt_arguments)
            except Exception as exc:
                return gateway_rejection(exc, tool=tool_name, operation_kind="read")
        if tool_name in EXTERNAL_TOOL_BLOCK_CONTROL_NAMES or tool_name in ACTIVATION_TOOL_NAMES:
            return catalogue.call_control(tool_name, arguments)
        return bridge.call_tool(tool_name, arguments, agent_name="external-stdio-agent")

    def list_resources(params: Mapping[str, Any]) -> dict[str, Any]:
        callback = getattr(bridge, "resources", None)
        if not callable(callback):
            return {"resources": [], "resourceGeneration": 0}
        return callback(
            cursor=str(params.get("cursor") or ""),
            page_size=int(params.get("pageSize") or 100),
        )

    def list_resource_templates(_params: Mapping[str, Any]) -> dict[str, Any]:
        callback = getattr(bridge, "resource_templates", None)
        return callback() if callable(callback) else {"resourceTemplates": []}

    def read_resource(uri: str) -> dict[str, Any]:
        callback = getattr(bridge, "read_resource", None)
        if not callable(callback):
            raise ValueError("Resource registry is unavailable")
        return callback(uri)

    def resource_generation() -> int | None:
        if not catalogue.poll_list_revisions:
            return (getattr(bridge, "_response_list_revisions", None) or {}).get("resources")
        callback = getattr(bridge, "resource_generation", None)
        return int(callback()) if callable(callback) else 0

    def list_prompts(params: Mapping[str, Any]) -> dict[str, Any]:
        callback = getattr(bridge, "prompts", None)
        if not callable(callback):
            return {"prompts": [], "promptGeneration": ""}
        return callback(
            cursor=str(params.get("cursor") or ""),
            page_size=int(params.get("pageSize") or 100),
        )

    def get_prompt(name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        callback = getattr(bridge, "get_prompt", None)
        if not callable(callback):
            raise ValueError("Prompt registry is unavailable")
        result = callback(name, arguments)
        if not isinstance(result, Mapping):
            raise ValueError("Prompt registry returned an invalid response")
        projected = dict(result)
        structured = projected.get("structuredContent")
        provenance = reported_prompt_provenance(
            structured.get("provenance") if isinstance(structured, Mapping) else None
        ) or reported_prompt_provenance(projected.get("_meta"))
        if provenance:
            provenance["status"] = "available"
            projected["promptSkillProvenance"] = provenance
            if isinstance(structured, Mapping):
                structured_copy = dict(structured)
                structured_copy["promptSkillProvenance"] = dict(provenance)
                projected["structuredContent"] = structured_copy
        return projected

    def prompt_generation() -> str | None:
        if not catalogue.poll_list_revisions:
            return (getattr(bridge, "_response_list_revisions", None) or {}).get("prompts")
        callback = getattr(bridge, "prompt_generation", None)
        return str(callback()) if callable(callback) else ""

    def standard_call_catalogue(name, arguments):
        # Ask for all selected members in the same live lookup as the dispatcher.
        # Standard stdio exposes loaded blocks. The stable profile owns a different catalogue.
        target, values = name, arguments
        if name in ACTIVATION_TOOL_NAMES:
            target, values = arguments.get("toolName"), arguments.get("arguments")
        steps = values.get("steps") if target == BATCH_TOOL and isinstance(values, Mapping) else None
        members = {}
        if isinstance(steps, list):
            members = dict.fromkeys(step["tool"] for step in steps
                                    if isinstance(step, Mapping) and isinstance(step.get("tool"), str))
        current = catalogue.list_tools({
            "exposureLayer": catalogue.requested_layer,
            "_lookupToolNames": list(dict.fromkeys([target, *members])) if members else [name],
        })
        if members:
            exposed = {tool["name"] for tool in current}
            for member in members:
                resolve_exposed_tool(exposed, member)
        return current

    router_standard = McpStandardRouter(
        lambda: catalogue.list_tools({"exposureLayer": catalogue.requested_layer}),
        call_tool,
        server_name=DEFAULT_SERVER_NAME,
        server_version=read_vrcforge_version(),
        server_instructions=STDIO_SERVER_INSTRUCTIONS,
        tool_list_revision=lambda: catalogue.tool_list_revision,
        tool_call_catalogue_for_call=standard_call_catalogue,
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
        lambda params: catalogue.list_tools(params, stable=True),
        call_modern_tool,
        surface="stdio",
        server_name=DEFAULT_SERVER_NAME,
        server_version=read_vrcforge_version(),
        server_instructions=STDIO_SERVER_INSTRUCTIONS,
        tool_call_catalogue=lambda params: catalogue.list_tools({"exposureLayer": exposure_layer, "_lookupToolNames": [str(params.get("name") or "")]}, stable=True),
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
