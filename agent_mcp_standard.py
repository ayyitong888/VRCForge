"""Explicit standard MCP 1.x stdio adapter for external agent clients.

The first-party VRCForge MCP boundary remains in :mod:`agent_mcp_2026`.
This adapter exists only at the App-side external-agent edge for clients such
as DeepSeek Harness that use the published MCP 1.x lifecycle.
"""

from __future__ import annotations

import inspect
import json
import sys
from typing import Any, Awaitable, Callable, Mapping, Sequence, TextIO

from backend.external.resource_contract import McpWriteReceiptUnavailable, WRITE_RECEIPT_READBACK_GUIDANCE
from agent_mcp_2026 import (
    PROTOCOL_VERSION as VRCFORGE_2026_PROTOCOL_VERSION,
    TOOL_EXECUTION_GUIDANCE,
    Mcp2026Router,
    _dispatch_stdio_2026_request,
    _normalise_tool,
    _receipt_encoding_error_context,
    _sample_list_revisions,
    _strict_json_clone,
    _strict_json_loads,
    _tool_result_content_text,
    is_jsonrpc_notification,
)
from external_tool_result_contract import build_external_tool_error, external_jsonrpc_error, is_mcp_error_status
from tool_failure_guidance import search_error
from tool_effect import ToolEffect, descriptor_tool_effect
from operation_context import public_tool_receipt
from external_mcp_result_projection import RESOURCE_SELECTION, TOOL_SELECTION, project_prompt, project_resource, project_result, project_tool, resource_selection, resource_uri_without_selection, result_mode, result_resource_links, select_tools, tool_names
from dashboard_foundation import read_vrcforge_version


LATEST_PROTOCOL_VERSION = "2025-11-25"
SUPPORTED_PROTOCOL_VERSIONS = (
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
    "2024-10-07",
)
DEFAULT_MAX_STDIO_LINE_BYTES = 1_048_576

JsonObject = dict[str, Any]
ToolListCallback = Callable[[], Sequence[Mapping[str, Any]] | Awaitable[Sequence[Mapping[str, Any]]]]
ToolCallCallback = Callable[[str, Mapping[str, Any]], Any | Awaitable[Any]]
ToolListRevisionCallback = Callable[[], Any]
ToolNameResolver = Callable[[str], str]
ToolCallCatalogueCallback = Callable[[], Sequence[Mapping[str, Any]] | Awaitable[Sequence[Mapping[str, Any]]]]
ToolCallCatalogueForCallCallback = Callable[[str, Mapping[str, Any]], Sequence[Mapping[str, Any]] | Awaitable[Sequence[Mapping[str, Any]]]]
ResourceListCallback = Callable[[Mapping[str, Any]], Mapping[str, Any] | Awaitable[Mapping[str, Any]]]
ResourceTemplatesCallback = Callable[[Mapping[str, Any]], Mapping[str, Any] | Awaitable[Mapping[str, Any]]]
ResourceReadCallback = Callable[[str], Mapping[str, Any] | Awaitable[Mapping[str, Any]]]
PromptListCallback = Callable[[Mapping[str, Any]], Mapping[str, Any] | Awaitable[Mapping[str, Any]]]
PromptGetCallback = Callable[[str, Mapping[str, Any]], Mapping[str, Any] | Awaitable[Mapping[str, Any]]]


class McpStandardError(Exception):
    def __init__(self, code: int, message: str, data: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = dict(data) if data else None


def resolve_exposed_tool(catalogue, name, resolver=None):
    resolved_name = resolver(name) if resolver else name
    if name not in catalogue and resolved_name not in catalogue:
        raise McpStandardError(-32602, "Tool is not exposed by this MCP server", {
            "what": "The requested tool could not be dispatched.",
            "why": f"{name} is absent from the exposed tool catalogue.",
            "next": search_error(name, "stdio")})
    return resolved_name


def _is_nonempty_string(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _error(
    request_id: Any,
    code: int,
    message: str,
    data: Mapping[str, Any] | None = None,
    *,
    failure_phase: str = "protocol_request_validation",
    tool_routing_started: bool | None = False,
    mutation_started: bool | None = False,
    committed: bool | None = False,
    exception: BaseException | None = None,
) -> JsonObject:
    error: JsonObject = {"code": code, "message": message}
    context = dict(data) if isinstance(data, Mapping) else {}
    context.setdefault("protocolNamespace", "initialize.params.protocolVersion")
    context.setdefault("protocolProfile", "mcp-1x")
    error_object = build_external_tool_error(
        error=message,
        error_code=f"mcp_jsonrpc_{code}",
        failure_layer="external_mcp_protocol",
        failure_phase=failure_phase,
        operation_kind="protocol",
        surface="stdio",
        tool_routing_started=tool_routing_started,
        **({"mutation_started": mutation_started} if mutation_started is not None else {}),
        **({"committed": committed} if committed is not None else {}),
        exception=exception,
        retryable=False,
        checkpoint_recovery_required=False,
        temporary_cleanup_required=False,
        details=context,
    )
    # Preserve protocol-specific facts at their original data keys while the
    # same object also carries the canonical VRCForge rejection contract.
    error["data"] = {**error_object, **context, **{k: error_object[k] for k in ("what", "why", "next")}}
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def _success(request_id: Any, result: Mapping[str, Any]) -> JsonObject:
    return {"jsonrpc": "2.0", "id": request_id, "result": dict(result)}


async def _resolve(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


class McpStandardRouter:
    """Stateful JSON-RPC router for the MCP 1.x initialize/tools lifecycle."""

    def __init__(
        self,
        tool_list: ToolListCallback,
        tool_call: ToolCallCallback,
        *,
        server_name: str = "VRCForge",
        server_version: str = read_vrcforge_version(),
        server_instructions: str = TOOL_EXECUTION_GUIDANCE,
        tool_list_revision: ToolListRevisionCallback | None = None,
        tool_name_resolver: ToolNameResolver | None = None,
        tool_call_catalogue: ToolCallCatalogueCallback | None = None,
        tool_call_catalogue_for_call: ToolCallCatalogueForCallCallback | None = None,
        resource_list: ResourceListCallback | None = None,
        resource_templates: ResourceTemplatesCallback | None = None,
        resource_read: ResourceReadCallback | None = None,
        resource_list_revision: ToolListRevisionCallback | None = None,
        prompt_list: PromptListCallback | None = None,
        prompt_get: PromptGetCallback | None = None,
        prompt_list_revision: ToolListRevisionCallback | None = None,
    ) -> None:
        if not _is_nonempty_string(server_name) or not _is_nonempty_string(server_version):
            raise ValueError("server_name and server_version must be non-empty strings")
        self._tool_list = tool_list
        self._tool_call = tool_call
        self.server_name = server_name
        self.server_version = server_version
        self.server_instructions = server_instructions
        self._tool_list_revision = tool_list_revision
        self._tool_name_resolver = tool_name_resolver
        self._tool_call_catalogue = tool_call_catalogue
        self._tool_call_catalogue_for_call = tool_call_catalogue_for_call
        self._resource_list = resource_list
        self._resource_templates = resource_templates
        self._resource_read = resource_read
        self._resource_list_revision = resource_list_revision
        self._prompt_list = prompt_list
        self._prompt_get = prompt_get
        self._prompt_list_revision = prompt_list_revision
        self._pending_notifications: list[JsonObject] = []
        self._initialized = False
        self._resource_links_supported = False

    def drain_notifications(self) -> list[JsonObject]:
        notifications = list(self._pending_notifications)
        self._pending_notifications.clear()
        return notifications

    def _request(self, message: Any) -> tuple[Any, str, JsonObject, bool]:
        if not isinstance(message, Mapping) or message.get("jsonrpc") != "2.0":
            raise McpStandardError(-32600, "JSON-RPC request must be a 2.0 object")
        notification = "id" not in message
        request_id = message.get("id")
        if not notification and type(request_id) not in {str, int}:
            raise McpStandardError(-32600, "JSON-RPC request id must be a string or integer")
        method = message.get("method")
        if not _is_nonempty_string(method):
            raise McpStandardError(-32600, "JSON-RPC method must be a non-empty string")
        params = message.get("params", {})
        if not isinstance(params, Mapping):
            raise McpStandardError(-32602, "MCP request params must be an object")
        return request_id, str(method), dict(params), notification

    async def handle_async(self, message: Any) -> JsonObject | None:
        request_id = message.get("id") if isinstance(message, Mapping) else None
        tool_dispatched = False
        is_write = False
        receipt: Any = None
        failure_phase = "protocol_router_internal"
        try:
            request_id, method, params, notification = self._request(message)
            try:
                presentation_mode = result_mode(params)
                selected_names = tool_names(params, method)
                selected_resource = resource_selection(params, method)
            except ValueError as exc:
                raise McpStandardError(-32602, str(exc)) from exc
            if method == "initialize":
                if notification:
                    raise McpStandardError(-32600, "initialize must be a request")
                protocol_version = params.get("protocolVersion")
                client_info = params.get("clientInfo")
                if protocol_version not in SUPPORTED_PROTOCOL_VERSIONS:
                    raise McpStandardError(
                        -32602,
                        "Unsupported MCP protocol version",
                        {"supported": list(SUPPORTED_PROTOCOL_VERSIONS), "requested": protocol_version},
                    )
                if not isinstance(params.get("capabilities"), Mapping):
                    raise McpStandardError(-32602, "initialize capabilities must be an object")
                if not isinstance(client_info, Mapping) or not _is_nonempty_string(client_info.get("name")) or not _is_nonempty_string(client_info.get("version")):
                    raise McpStandardError(-32602, "initialize clientInfo must contain non-empty name and version")
                self._initialized = True
                self._resource_links_supported = protocol_version in {"2025-06-18", "2025-11-25"}
                return _success(
                    request_id,
                    {
                        "protocolVersion": protocol_version,
                        "capabilities": {
                            "tools": (
                                {"listChanged": True}
                                if self._tool_list_revision is not None
                                else {}
                            ),
                            **(
                                {"resources": {"listChanged": self._resource_list_revision is not None}}
                                if self._resource_list is not None and self._resource_read is not None
                                else {}
                            ),
                            **(
                                {"prompts": {"listChanged": self._prompt_list_revision is not None}}
                                if self._prompt_list is not None and self._prompt_get is not None
                                else {}
                            ),
                        },
                        "serverInfo": {"name": self.server_name, "version": self.server_version},
                        "instructions": self.server_instructions,
                    },
                )
            if method == "notifications/initialized":
                if not notification or not self._initialized:
                    raise McpStandardError(-32600, "notifications/initialized requires a completed initialize request")
                return None
            if not self._initialized:
                raise McpStandardError(-32002, "MCP server is not initialized")
            if method == "ping":
                return None if notification else _success(request_id, {})
            if method == "resources/list" and self._resource_list is not None:
                if notification:
                    return None
                supplied = await _resolve(self._resource_list(params))
                if not isinstance(supplied, Mapping) or not isinstance(supplied.get("resources"), Sequence):
                    raise McpStandardError(-32603, "Resource registry returned an invalid list")
                return _success(request_id, _strict_json_clone(supplied))
            if method == "resources/templates/list" and self._resource_templates is not None:
                if notification:
                    return None
                supplied = await _resolve(self._resource_templates(params))
                if not isinstance(supplied, Mapping) or not isinstance(supplied.get("resourceTemplates"), Sequence):
                    raise McpStandardError(-32603, "Resource registry returned invalid templates")
                return _success(request_id, _strict_json_clone(supplied))
            if method == "resources/read" and self._resource_read is not None:
                if notification:
                    return None
                uri = params.get("uri")
                if not _is_nonempty_string(uri):
                    raise McpStandardError(-32602, "resources/read requires a non-empty uri")
                try:
                    supplied = await _resolve(self._resource_read(resource_uri_without_selection(str(uri))))
                except McpWriteReceiptUnavailable as exc:
                    raise McpStandardError(-32002, str(exc), WRITE_RECEIPT_READBACK_GUIDANCE) from exc
                except ValueError as exc:
                    raise McpStandardError(-32002, str(exc)) from exc
                if not isinstance(supplied, Mapping) or not isinstance(supplied.get("contents"), Sequence):
                    raise McpStandardError(-32603, "Resource registry returned invalid contents")
                try:
                    supplied = project_resource(supplied, selected_resource)
                except ValueError as exc:
                    raise McpStandardError(-32602, str(exc)) from exc
                return _success(request_id, _strict_json_clone(supplied))
            if method == "prompts/list" and self._prompt_list is not None:
                if notification:
                    return None
                supplied = await _resolve(self._prompt_list(params))
                if not isinstance(supplied, Mapping) or not isinstance(supplied.get("prompts"), Sequence):
                    raise McpStandardError(-32603, "Prompt registry returned an invalid list")
                return _success(request_id, _strict_json_clone(supplied))
            if method == "prompts/get" and self._prompt_get is not None:
                if notification:
                    return None
                name = params.get("name")
                arguments = params.get("arguments", {})
                if not _is_nonempty_string(name) or not isinstance(arguments, Mapping):
                    raise McpStandardError(-32602, "prompts/get requires a non-empty name and object arguments")
                try:
                    supplied = await _resolve(self._prompt_get(str(name), dict(arguments)))
                except ValueError as exc:
                    raise McpStandardError(-32602, str(exc)) from exc
                if not isinstance(supplied, Mapping) or not isinstance(supplied.get("messages"), Sequence):
                    raise McpStandardError(-32603, "Prompt registry returned invalid messages")
                supplied = project_prompt(_strict_json_clone(supplied), mode=presentation_mode)
                return _success(request_id, supplied)
            if method == "tools/list":
                if notification:
                    return None
                failure_phase = "tool_catalogue_lookup"
                supplied = await _resolve(self._tool_list())
                if not isinstance(supplied, Sequence) or isinstance(supplied, (str, bytes, bytearray)):
                    raise McpStandardError(-32603, "Tool catalogue must return a sequence")
                tools = [project_tool(_normalise_tool(tool), mode=presentation_mode) for tool in supplied if isinstance(tool, Mapping)]
                if len(tools) != len(supplied):
                    raise McpStandardError(-32603, "Tool catalogue must contain only objects")
                tools.sort(key=lambda item: item["name"])
                if len({item["name"] for item in tools}) != len(tools):
                    raise McpStandardError(-32603, "Tool catalogue contains duplicate names")
                try:
                    tools = select_tools(tools, selected_names, mode=presentation_mode)
                except ValueError as exc:
                    raise McpStandardError(-32602, str(exc)) from exc
                result_payload: dict[str, Any] = {"tools": tools, "_meta": {"io.vrcforge/toolSelection": TOOL_SELECTION, "io.vrcforge/resourceSelection": RESOURCE_SELECTION}}
                if self._tool_list_revision is not None:
                    result_payload["catalogGeneration"] = self._tool_list_revision()
                return _success(request_id, result_payload)
            if method == "tools/call":
                if notification:
                    return None
                name = params.get("name")
                arguments = params.get("arguments", {})
                if not _is_nonempty_string(name) or not isinstance(arguments, Mapping):
                    raise McpStandardError(-32602, "tools/call requires a non-empty name and object arguments")
                failure_phase = "tool_catalogue_lookup"
                catalogue_callback = self._tool_call_catalogue_for_call
                try:
                    if catalogue_callback is not None:
                        supplied = await _resolve(catalogue_callback(str(name), arguments))
                    else:
                        catalogue_callback = self._tool_call_catalogue or self._tool_list
                        supplied = await _resolve(catalogue_callback())
                except McpStandardError:
                    raise
                except Exception as exc:
                    # The handler has not been selected or called. Preserve
                    # the lookup cause without suggesting an uncertain write.
                    upstream, _ = external_jsonrpc_error(getattr(exc, "raw_result", None))
                    return _error(
                        request_id,
                        upstream.get("code", -32603),
                        upstream.get("message") or "Tool catalogue is unavailable",
                        {"tool": str(name)},
                        failure_phase="tool_catalogue_lookup",
                        tool_routing_started=False,
                        mutation_started=False,
                        committed=False,
                        exception=exc,
                    )
                catalogue = {
                    str(tool.get("name")): tool
                    for tool in supplied
                    if isinstance(tool, Mapping) and _is_nonempty_string(tool.get("name"))
                }
                resolved_name = resolve_exposed_tool(catalogue, name, self._tool_name_resolver)
                revision_callbacks = {
                    "tools": self._tool_list_revision,
                    "resources": self._resource_list_revision,
                    "prompts": self._prompt_list_revision,
                }
                revision_errors: list[JsonObject] = []
                revisions_before = _sample_list_revisions(revision_callbacks, revision_errors, "before")
                descriptor = catalogue.get(str(resolved_name)) or catalogue.get(str(name)) or {}
                is_write = descriptor_tool_effect(descriptor) is ToolEffect.WRITE
                tool_dispatched = True
                failure_phase = "protocol_router_internal"
                receipt = await _resolve(self._tool_call(str(resolved_name), dict(arguments)))
                failure_phase = "tool_result_encoding"
                result = _strict_json_clone(
                    public_tool_receipt(receipt, write=is_write, tool=str(resolved_name), surface="stdio")
                )
                revisions_after = _sample_list_revisions(revision_callbacks, revision_errors, "after")
                for list_name, after in revisions_after.items():
                    if list_name in revisions_before and after != revisions_before[list_name]:
                        self._pending_notifications.append(
                            {"jsonrpc": "2.0", "method": f"notifications/{list_name}/list_changed"}
                        )
                outcome = result["outcome"]
                structured = project_result(result, mode=presentation_mode, resource_readable=self._resource_read is not None)
                return _success(
                    request_id,
                    {
                        "content": [{"type": "text", "text": _tool_result_content_text(structured)},
                                    *(result_resource_links(structured) if self._resource_links_supported else [])],
                        "structuredContent": structured,
                        "isError": is_mcp_error_status(outcome.get("status")),
                        **({"_meta": {"io.vrcforge/listRevisionErrors": revision_errors}} if revision_errors else {}),
                    },
                )
            raise McpStandardError(-32601, "Method not found")
        except McpStandardError as exc:
            return _error(
                request_id, exc.code, exc.message, exc.data,
                failure_phase=failure_phase if tool_dispatched else "protocol_request_validation",
                tool_routing_started=None if tool_dispatched else False,
                mutation_started=None if tool_dispatched and is_write else False,
                committed=None if tool_dispatched and is_write else False,
            )
        except Exception as exc:
            encoding_context = _receipt_encoding_error_context(receipt)
            mutation_default = None if tool_dispatched and is_write else False
            upstream, _ = external_jsonrpc_error(getattr(exc, "raw_result", None))
            return _error(
                request_id,
                upstream.get("code", -32603),
                upstream.get("message") or "Internal MCP server error",
                encoding_context,
                failure_phase=failure_phase,
                tool_routing_started=encoding_context.get("toolRoutingStarted", None if tool_dispatched else False),
                mutation_started=encoding_context.get("mutationStarted", mutation_default),
                committed=encoding_context.get("committed", mutation_default),
                exception=exc,
            )

    def handle(self, message: Any) -> JsonObject | None:
        import asyncio

        return asyncio.run(self.handle_async(message))


def _decode_stdio_message(line: str, max_line_bytes: int) -> tuple[Any, str]:
    try:
        if len(line.encode("utf-8")) > max_line_bytes:
            return None, "JSON-RPC message exceeds the supported size"
        return _strict_json_loads(line), ""
    except (ValueError, RecursionError):
        return None, "Invalid JSON"


def _dispatch_stdio_1x_request(router: McpStandardRouter, message: Any) -> JsonObject | None:
    try:
        return router.handle(message)
    except Exception as exc:
        request_id = message.get("id") if isinstance(message, Mapping) else None
        return _error(
            request_id, -32603, "Internal MCP server error",
            failure_phase="protocol_router_internal",
            tool_routing_started=None, mutation_started=None, committed=None, exception=exc,
        )


def run_standard_stdio_loop(
    router: McpStandardRouter,
    *,
    input_stream: TextIO | None = None,
    output_stream: TextIO | None = None,
    max_line_bytes: int = DEFAULT_MAX_STDIO_LINE_BYTES,
) -> int:
    source = input_stream or sys.stdin
    sink = output_stream or sys.stdout
    for raw_line in source:
        message, parse_error = _decode_stdio_message(raw_line, max_line_bytes)
        if parse_error:
            response = _error(None, -32700, parse_error)
        elif is_jsonrpc_notification(message) and message.get("method") == "notifications/cancelled":
            continue
        else:
            response = _dispatch_stdio_1x_request(router, message)
        if response is None:
            continue
        sink.write(json.dumps(response, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n")
        for notification in router.drain_notifications():
            sink.write(
                json.dumps(notification, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                + "\n"
            )
        sink.flush()
    return 0


def run_negotiated_stdio_loop(
    router_2026: Mcp2026Router,
    router_standard: McpStandardRouter,
    *,
    input_stream: TextIO | None = None,
    output_stream: TextIO | None = None,
    diagnostic_stream: TextIO | None = None,
    max_line_bytes: int = DEFAULT_MAX_STDIO_LINE_BYTES,
) -> int:
    """Select one protocol from the opening request, then freeze it.

    VRCForge 2026 clients advertise their protocol in request metadata. MCP
    1.x clients begin with ``initialize``. No mid-connection profile switch is
    allowed, so a downgrade cannot alter a catalogue after discovery.
    """

    source = input_stream or sys.stdin
    sink = output_stream or sys.stdout
    diagnostics = diagnostic_stream or sys.stderr
    selected_profile: str | None = None
    for raw_line in source:
        message, parse_error = _decode_stdio_message(raw_line, max_line_bytes)
        if parse_error:
            response = _error(None, -32700, parse_error)
        else:
            request_id = message.get("id") if isinstance(message, Mapping) else None
            if selected_profile is None:
                if is_jsonrpc_notification(message):
                    continue
                method = message.get("method") if isinstance(message, Mapping) else None
                params = message.get("params") if isinstance(message, Mapping) else None
                meta = params.get("_meta") if isinstance(params, Mapping) else None
                if isinstance(meta, Mapping) and "io.modelcontextprotocol/protocolVersion" in meta:
                    if meta["io.modelcontextprotocol/protocolVersion"] != VRCFORGE_2026_PROTOCOL_VERSION:
                        response = _dispatch_stdio_2026_request(router_2026, message)
                        sink.write(json.dumps(response, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n")
                        sink.flush()
                        continue
                    selected_profile = "vrcforge-2026"
                elif method == "initialize":
                    selected_profile = "mcp-1x"
                else:
                    response = _error(
                        request_id,
                        -32022,
                        "MCP protocol profile could not be negotiated",
                        {
                            "preferred": "vrcforge-2026",
                            "fallback": "mcp-1x",
                            "protocolProfile": "unnegotiated",
                            "protocolNamespace": "io.modelcontextprotocol/protocolVersion",
                            "protocolMetadataLocation": "params._meta",
                            "protocolVersion": VRCFORGE_2026_PROTOCOL_VERSION,
                            "supported": [VRCFORGE_2026_PROTOCOL_VERSION, *SUPPORTED_PROTOCOL_VERSIONS],
                            "fallbackProtocolNamespace": "initialize.params.protocolVersion",
                            "receivedMethod": method,
                            "receivedProtocolVersion": (
                                meta.get("io.modelcontextprotocol/protocolVersion")
                                if isinstance(meta, Mapping)
                                else None
                            ),
                        },
                    )
                    sink.write(json.dumps(response, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n")
                    sink.flush()
                    continue
                diagnostics.write(
                    json.dumps(
                        {
                            "schema": "vrcforge.mcp.profile_selection.v1",
                            "preferredProfile": "vrcforge-2026",
                            "selectedProfile": selected_profile,
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    + "\n"
                )
                diagnostics.flush()
            if selected_profile == "vrcforge-2026":
                if is_jsonrpc_notification(message):
                    continue
                response = _dispatch_stdio_2026_request(router_2026, message)
            else:
                if is_jsonrpc_notification(message) and message.get("method") == "notifications/cancelled":
                    continue
                response = _dispatch_stdio_1x_request(router_standard, message)
        if response is None:
            continue
        sink.write(json.dumps(response, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n")
        active_router = router_2026 if selected_profile == "vrcforge-2026" else router_standard
        for notification in active_router.drain_notifications():
            sink.write(
                json.dumps(notification, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                + "\n"
            )
        sink.flush()
    return 0


__all__ = [
    "LATEST_PROTOCOL_VERSION",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "McpStandardRouter",
    "run_negotiated_stdio_loop",
    "run_standard_stdio_loop",
]
