"""VRCForge-owned MCP 2026-07-28 request boundary.

This module deliberately implements only the small server surface needed by
the desktop agent gateway.  It does not import a third-party MCP runtime and
it does not provide a compatibility mode for older lifecycle negotiation.
Callers supply the tool catalogue and invocation callbacks, so permission and
approval policy remain owned by the gateway that mounts this transport.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import json
import logging
import math
import re
import sys
import secrets
import time
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping, Sequence, TextIO
from urllib.parse import urlsplit

from dashboard_foundation import read_vrcforge_version
from external_tool_result_contract import build_external_tool_error, external_exception_details, external_jsonrpc_error, is_mcp_error_status
from tool_failure_guidance import search_error
from operation_context import public_tool_receipt
from mcp_tool_descriptor import identity_scope
from tool_effect import ToolEffect, descriptor_tool_effect
from external_mcp_result_projection import RESOURCE_SELECTION, TOOL_SELECTION, project_prompt, project_resource, project_result, project_tool, resource_selection, resource_uri_without_selection, result_mode, result_resource_links, select_tools, tool_names


PROTOCOL_VERSION = "2026-07-28"
SERVER_INFO_META_KEY = "io.modelcontextprotocol/serverInfo"
PROTOCOL_VERSION_META_KEY = "io.modelcontextprotocol/protocolVersion"
CLIENT_CAPABILITIES_META_KEY = "io.modelcontextprotocol/clientCapabilities"
CLIENT_INFO_META_KEY = "io.modelcontextprotocol/clientInfo"
DEFAULT_MAX_BODY_BYTES = 1_048_576
DEFAULT_MAX_STDIO_LINE_BYTES = 1_048_576
HTTP_SESSION_IDLE_SECONDS = 15 * 60
MCP_PRESENCE_POLICY_CLOSE_CODE = 1008
HTTP_MAX_SESSIONS = 256
MCP_NAME_FIELDS = {"tools/call": "name", "resources/read": "uri", "prompts/get": "name"}
_BASE64_HEADER_PREFIX = "=?base64?"
_BASE64_HEADER_SUFFIX = "?="
_WRITE_RECEIPT_ALIAS = re.compile(r"vrcforge://operation/[A-Za-z0-9_-]+/receipt")
TOOL_EXECUTION_GUIDANCE = (
    "For an action request, carry out each step supported by your available tools. "
    "Follow the active permission and checkpoint policy. Submit required approvals and continue when approved. "
    "Ask the user only for the specific step that requires them."
)
WRITE_RECEIPT_READBACK_GUIDANCE = {
    "recoveryAction": "read_live_target",
    "safeToRetry": False,
    "nextAction": (
        "Use a read-only Unity tool to read the target's current state in the same project, "
        "compare it with the original request, and decide what remains. Do not resend the previous write."
    ),
}


def is_write_receipt_alias(uri: str) -> bool:
    return _WRITE_RECEIPT_ALIAS.fullmatch(uri) is not None


class McpWriteReceiptUnavailable(ValueError):
    def __init__(self) -> None:
        super().__init__(
            "The operation receipt is unavailable in the current context. A missing receipt does not "
            "establish whether the write took effect. " + WRITE_RECEIPT_READBACK_GUIDANCE["nextAction"]
        )


def encode_mcp_name(value: str) -> str:
    if value == value.strip() and all(char == "\t" or " " <= char <= "~" for char in value) and not (
        value.startswith(_BASE64_HEADER_PREFIX) and value.endswith(_BASE64_HEADER_SUFFIX)
    ):
        return value
    encoded = base64.b64encode(value.encode("utf-8")).decode("ascii")
    return f"{_BASE64_HEADER_PREFIX}{encoded}{_BASE64_HEADER_SUFFIX}"


def _decode_mcp_name(value: str) -> str:
    if value.startswith(_BASE64_HEADER_PREFIX) and value.endswith(_BASE64_HEADER_SUFFIX):
        encoded = value[len(_BASE64_HEADER_PREFIX):-len(_BASE64_HEADER_SUFFIX)]
        return base64.b64decode(encoded, validate=True).decode("utf-8")
    if encode_mcp_name(value) != value:
        raise ValueError("Mcp-Name requires encoding")
    return value
HEADER_MISMATCH = -32020
UNSUPPORTED_PROTOCOL_VERSION = -32022

JsonObject = dict[str, Any]
ToolListCallback = Callable[[Mapping[str, Any]], Sequence[Mapping[str, Any]] | Awaitable[Sequence[Mapping[str, Any]]]]
ToolCallCallback = Callable[[str, Mapping[str, Any]], Any | Awaitable[Any]]
BearerValidator = Callable[[str], bool | Awaitable[bool]]
ToolListRevisionCallback = Callable[[], Any]
ToolNameResolver = Callable[[str], str]
ToolCallCatalogueCallback = Callable[[Mapping[str, Any]], Sequence[Mapping[str, Any]] | Awaitable[Sequence[Mapping[str, Any]]]]
ResourceListCallback = Callable[[Mapping[str, Any]], Mapping[str, Any] | Awaitable[Mapping[str, Any]]]
ResourceTemplatesCallback = Callable[[Mapping[str, Any]], Mapping[str, Any] | Awaitable[Mapping[str, Any]]]
ResourceReadCallback = Callable[[str], Mapping[str, Any] | Awaitable[Mapping[str, Any]]]
PromptListCallback = Callable[[Mapping[str, Any]], Mapping[str, Any] | Awaitable[Mapping[str, Any]]]
PromptGetCallback = Callable[[str, Mapping[str, Any]], Mapping[str, Any] | Awaitable[Mapping[str, Any]]]


@dataclass(frozen=True)
class Mcp2026Error(Exception):
    """A shaped protocol error that can safely cross an HTTP or stdio boundary."""

    code: int
    message: str
    http_status: int = 400
    data: Mapping[str, Any] | None = None


def _error(
    request_id: Any,
    code: int,
    message: str,
    data: Mapping[str, Any] | None = None,
    *,
    failure_phase: str = "protocol_request_validation",
    surface: str = "http",
    tool_routing_started: bool | None = False,
    mutation_started: bool | None = False,
    committed: bool | None = False,
    exception: BaseException | None = None,
) -> JsonObject:
    body: JsonObject = {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}
    context = dict(data) if isinstance(data, Mapping) else {}
    context.setdefault("protocolNamespace", PROTOCOL_VERSION_META_KEY)
    context.setdefault("protocolVersion", PROTOCOL_VERSION)
    error_object = build_external_tool_error(
        error=message,
        error_code=f"mcp_jsonrpc_{code}",
        failure_layer="external_mcp_protocol",
        failure_phase=failure_phase,
        operation_kind="protocol",
        surface=surface,
        tool_routing_started=tool_routing_started,
        **({"mutation_started": mutation_started} if mutation_started is not None else {}),
        **({"committed": committed} if committed is not None else {}),
        exception=exception,
        retryable=False,
        checkpoint_recovery_required=False,
        temporary_cleanup_required=False,
        details=context,
    )
    body["error"]["data"] = {**error_object, **{k: error_object[k] for k in ("what", "why", "next") if k not in context}, **context}
    return body


def _pre_routing_gateway_rejection(
    exception: BaseException,
    *,
    tool: str,
    arguments: Mapping[str, Any] | None = None,
    write: bool = False,
) -> tuple[int, JsonObject] | None:
    """Project exact gateway validation refusals that never entered routing.

    AgentGatewayError is intentionally not imported here: this transport is
    also used by lightweight callers. Require the originating rejection to
    establish that no route, mutation, or commit occurred.
    """

    cause_code = getattr(exception, "cause_code", "")
    source = getattr(exception, "external_error", None)
    if not isinstance(source, Mapping) or any(
        source.get(key) is not False for key in ("toolRoutingStarted", "mutationStarted", "committed")
    ):
        return None
    source_details = source.get("details") if isinstance(source.get("details"), Mapping) else {}

    if cause_code == "execution_target_session_mismatch":
        supplied_arguments = arguments if isinstance(arguments, Mapping) else {}
        project_path = str(
            supplied_arguments.get("projectPath")
            or supplied_arguments.get("projectRoot")
            or source_details.get("projectPath")
            or source_details.get("projectRoot")
            or ""
        ).strip()
        scope = identity_scope(tool, write=write, arguments=supplied_arguments)
        recovery = {
            **source,
            "failureLayer": source.get("failureLayer") or "execution_target",
            "failurePhase": source.get("failurePhase") or "before_unity_core_call",
            "errorCode": source.get("errorCode") or cause_code,
            "tool": tool,
            "recoverable": True,
            "recoveryAction": "rediscover_target",
            "recoveryTool": "vrcforge_list_execution_targets",
        }
        if project_path:
            recovery["nextAction"] = (
                "This call did not start. List exact targets in the same project, "
                "then retry with the exact object/component path or GlobalObjectId."
            )
            recovery["recoveryToolCall"] = {
                "name": "vrcforge_list_execution_targets",
                "arguments": {"projectPath": project_path, "scope": scope},
            }
            recovery["next"] = {"action": "call_tool", "tool": "vrcforge_list_execution_targets",
                                "arguments": recovery["recoveryToolCall"]["arguments"]}
        else:
            recovery["nextAction"] = (
                "This call did not start. Provide arguments.projectPath for the intended Unity project, "
                "or list exact targets in that project and retry with the exact path."
            )
            recovery["requiredInput"] = "arguments.projectPath"
            recovery["next"] = {"action": "follow_instruction", "instruction": recovery["nextAction"]}
        recovery.update(what="The execution target could not be resolved.", why=str(exception))
        return -32602, recovery
    if cause_code in {
        "external_mcp_project_scope_ambiguous", "external_mcp_project_path_required",
        "external_mcp_project_path_conflict", "multiple_projects_connected",
    } and source.get("failurePhase") == "external_mcp_project_scope_validation":
        connected = source_details.get("connectedProjects") if isinstance(source_details.get("connectedProjects"), list) else []
        instruction = (
            f"Choose one connected project from connectedProjects ({', '.join(map(str, connected))}) and pass it in arguments.projectPath."
            if cause_code == "multiple_projects_connected" and connected
            else "Provide arguments.projectPath for the intended Unity project, then retry the call."
        )
        return -32602, {
            **source,
            "tool": tool,
            "reason": source.get("reason") or cause_code,
            "nextAction": instruction,
            "what": "Multiple Unity projects are connected; projectPath is required." if cause_code == "multiple_projects_connected" else "The intended project could not be resolved.",
            "why": str(exception),
            "next": {"action": "follow_instruction", "instruction": instruction},
        }
    if cause_code == "prompt_skill_provenance_mismatch":
        return -32602, {**source, "tool": tool}

    http_status = getattr(exception, "status_code", None)
    if type(http_status) is int and 400 <= http_status < 500:
        rpc_code = source_details.get("jsonRpcErrorCode")
        return (rpc_code if type(rpc_code) is int else -32000), {**source, "tool": tool or source.get("tool", "")}
    return None


def _server_info(name: str, version: str) -> JsonObject:
    return {"name": name, "version": version}


def _success(
    request_id: Any, result: Mapping[str, Any], *, server_name: str,
    server_version: str, cacheable: bool = False,
) -> JsonObject:
    completed = dict(result)
    completed["resultType"] = "complete"
    if cacheable:
        # MCP 2026-07-28 CacheableResult (SEP-2549). Catalogues and resources
        # depend on this session's authorization, exposure and active blocks.
        # Match the SDK default: always fresh-read, never share across users.
        completed["ttlMs"] = 0
        completed["cacheScope"] = "private"
    result_meta = completed.get("_meta")
    if not isinstance(result_meta, Mapping):
        result_meta = {}
    completed["_meta"] = {
        **dict(result_meta),
        SERVER_INFO_META_KEY: _server_info(server_name, server_version),
    }
    return {"jsonrpc": "2.0", "id": request_id, "result": completed}


def _is_nonempty_string(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _tool_result_content_text(structured: Mapping[str, Any]) -> str:
    """Keep discovery text compact; structuredContent remains lossless."""

    if structured.get("schema") == "vrcforge.external_tool_blocks.v2":
        tree = structured.get("tree") if isinstance(structured.get("tree"), Mapping) else {}
        children = tree.get("children") if isinstance(tree.get("children"), Sequence) else []
        blocks = []
        for item in children:
            if not isinstance(item, Mapping):
                continue
            tool_names = item.get("toolNames")
            child_tools = item.get("children")
            tool_count = (
                len(tool_names)
                if isinstance(tool_names, Sequence) and not isinstance(tool_names, (str, bytes))
                else len(child_tools)
                if isinstance(child_tools, Sequence) and not isinstance(child_tools, (str, bytes))
                else 0
            )
            blocks.append(
                {
                    "index": item.get("index"),
                    "name": item.get("name"),
                    "loaded": item.get("loaded"),
                    "whenToUse": item.get("whenToUse"),
                    "whenNotToUse": item.get("whenNotToUse"),
                    "toolCount": tool_count,
                }
            )
        compact = {
            "status": structured.get("status"),
            "schema": structured.get("schema"),
            "selectedBlock": structured.get("selectedBlock"),
            "loadedBlocks": structured.get("loadedBlocks"),
            **({"nextCall": structured["nextCall"]} if "nextCall" in structured else {}),
            **{key: structured[key] for key in (
                "catalogStatus", "manifestComplete", "unavailableLayers", "catalogMessage", "catalogErrors"
            ) if key in structured},
            "blocks": blocks,
            "note": "Full tool-name index is in structuredContent; full descriptions and schemas load only for selected blocks.",
        }
        return json.dumps(compact, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return json.dumps(structured, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _project_explicit_no_write_state(
    structured: dict[str, Any],
    outcome: Mapping[str, Any],
) -> None:
    """Repair an outer write envelope only from an explicit no-write outcome.

    Some gateway preparation failures already carry a precise nested outcome,
    while the outer projection still contains the generic unknown state.  The
    state is safe to copy only when the normalized outcome proves a failed
    before-handler rejection and explicitly reports no route, mutation, or
    commit.  Routed failures and timeouts remain unknown.
    """

    if str(outcome.get("status") or "").strip().casefold() not in {"failed", "not_executed", "denied"}:
        return
    if outcome.get("failurePhase") != "before_write_handler":
        return
    if outcome.get("toolRoutingStarted") is not False:
        return
    if outcome.get("mutationStarted") is not False:
        return
    if outcome.get("committed") is not False:
        return
    for key in ("toolRoutingStarted", "mutationStarted", "committed"):
        if structured.get(key) in (None, "", "unknown"):
            structured[key] = False
    if structured.get("status") in (None, "", "unknown"):
        structured["status"] = outcome.get("status")
    if structured.get("persistenceState") in (None, "", "unknown"):
        structured["persistenceState"] = "not_applicable"
    if structured.get("cleanupState") in (None, "", "unknown"):
        structured["cleanupState"] = "not_applicable"


def _normalise_tool(tool: Mapping[str, Any]) -> JsonObject:
    name = tool.get("name")
    if not _is_nonempty_string(name):
        raise Mcp2026Error(-32603, "Tool catalogue returned a tool without a name", 500)
    schema = tool.get("inputSchema") or tool.get("inputsSchema")
    if not isinstance(schema, Mapping):
        schema = {"type": "object", "additionalProperties": True}
    elif schema.get("type") != "object":
        raise Mcp2026Error(-32603, "Tool catalogue inputSchema must be an object schema", 500)
    supplied_meta = tool.get("_meta") if isinstance(tool.get("_meta"), Mapping) else {}
    effect = descriptor_tool_effect(tool)
    is_write = effect is ToolEffect.WRITE
    summary = str(tool.get("description") or name).strip()
    if not all(section in summary for section in ("When to use:", "When NOT to use:", "Negative example:")):
        when_not = (
            "Do not use while planning, for hypothetical or quoted requests, or without an explicit "
            "project change request. High-risk or destructive calls require an external user confirmation "
            "round trip before the tool can mutate anything."
            if is_write
            else "Do not use for general questions, quoted examples, hypothetical requests, or when the user forbids inspection."
        )
        negative = (
            f"Explain {name} conceptually, but do not modify the project."
            if is_write
            else f"Mention {name} without inspecting the current project."
        )
        summary = f"When to use: {summary}\nWhen NOT to use: {when_not}\nNegative example: {negative}"
    normalised: JsonObject = {
        "name": str(name),
        "description": summary,
        "inputSchema": dict(schema),
        "effect": effect.value,
    }
    title = tool.get("title")
    if _is_nonempty_string(title):
        normalised["title"] = str(title)
    output_schema = tool.get("outputSchema") or tool.get("outputsSchema")
    if isinstance(output_schema, Mapping):
        normalised["outputSchema"] = dict(output_schema)
    normalised["annotations"] = {
        "readOnlyHint": effect is ToolEffect.READ,
        "destructiveHint": False,
        "openWorldHint": False,
    }
    normalised["_meta"] = {
        **dict(supplied_meta),
        "effect": effect.value,
        "permission": "Write" if is_write else "Session" if effect is ToolEffect.SESSION else "ReadOnly",
    }
    for key in (
        "canonicalName", "mcpName", "legacyAliases", "domain", "whenToUse",
        "whenNotToUse", "negativeExamples", "permission", "sideEffects", "idempotency",
        "syncMode", "requiredIdentity", "requiredResources", "producedResources", "approval",
        "checkpoint", "rollback", "freshReadback", "errorModel", "catalogGeneration",
        "definitionDigest", "effectDeclared",
    ):
        if key in tool:
            normalised[key] = tool[key]
    return normalised


def _strict_json_clone(value: Any, *, _seen: set[int] | None = None, _depth: int = 0) -> Any:
    """Return a JSON-only copy without repr fallbacks or non-finite numbers."""
    if _depth > 64:
        raise ValueError("JSON nesting exceeds the supported limit")
    if value is None or type(value) in {bool, int, str}:
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("Non-finite JSON numbers are unsupported")
        return value
    if isinstance(value, Mapping):
        seen = _seen if _seen is not None else set()
        marker = id(value)
        if marker in seen:
            raise ValueError("Cyclic JSON objects are unsupported")
        seen.add(marker)
        try:
            if any(not isinstance(key, str) for key in value):
                raise ValueError("JSON object keys must be strings")
            return {
                key: _strict_json_clone(item, _seen=seen, _depth=_depth + 1)
                for key, item in value.items()
            }
        finally:
            seen.remove(marker)
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        seen = _seen if _seen is not None else set()
        marker = id(value)
        if marker in seen:
            raise ValueError("Cyclic JSON arrays are unsupported")
        seen.add(marker)
        try:
            return [_strict_json_clone(item, _seen=seen, _depth=_depth + 1) for item in value]
        finally:
            seen.remove(marker)
    raise ValueError("Value is not JSON serializable")


def _strict_json_loads(text: str | bytes) -> Any:
    def reject_constant(value: str) -> None:
        raise ValueError(f"Non-finite JSON number is unsupported: {value}")

    return json.loads(text, parse_constant=reject_constant)


def is_jsonrpc_notification(message: Any) -> bool:
    return isinstance(message, Mapping) and message.get("jsonrpc") == "2.0" and "id" not in message and _is_nonempty_string(message.get("method"))


def _validate_request(message: Any) -> tuple[Any, str, JsonObject]:
    if not isinstance(message, Mapping):
        raise Mcp2026Error(-32600, "JSON-RPC request must be an object")
    request_id = message.get("id")
    if message.get("jsonrpc") != "2.0":
        raise Mcp2026Error(-32600, "JSON-RPC version must be 2.0")
    if type(request_id) not in {str, int}:
        raise Mcp2026Error(-32600, "JSON-RPC request id must be a string or integer")
    method = message.get("method")
    if not _is_nonempty_string(method):
        raise Mcp2026Error(-32600, "JSON-RPC method must be a non-empty string")
    params = message.get("params")
    if not isinstance(params, Mapping):
        raise Mcp2026Error(-32602, "MCP request params must be an object")
    meta = params.get("_meta")
    if not isinstance(meta, Mapping):
        raise Mcp2026Error(-32602, "MCP request params._meta must be an object")
    requested_version = meta.get(PROTOCOL_VERSION_META_KEY)
    if not _is_nonempty_string(requested_version) or not isinstance(meta.get(CLIENT_CAPABILITIES_META_KEY), Mapping):
        raise Mcp2026Error(-32602, "MCP requests require protocolVersion and a clientCapabilities object in params._meta")
    if requested_version != PROTOCOL_VERSION:
        raise Mcp2026Error(
            UNSUPPORTED_PROTOCOL_VERSION,
            "Unsupported MCP protocol version",
            data={"supported": [PROTOCOL_VERSION], "requested": requested_version},
        )
    if CLIENT_INFO_META_KEY in meta:
        client_info = meta[CLIENT_INFO_META_KEY]
        if not isinstance(client_info, Mapping) or not _is_nonempty_string(client_info.get("name")) or not _is_nonempty_string(client_info.get("version")):
            raise Mcp2026Error(-32602, "MCP clientInfo must contain non-empty name and version")
    if "exposureLayer" in params:
        exposure_layer = params.get("exposureLayer")
        if not isinstance(exposure_layer, str) or exposure_layer not in {"planning", "execution"}:
            raise Mcp2026Error(-32602, "exposureLayer must be planning or execution")
    if "toolBlocks" in params:
        tool_blocks = params.get("toolBlocks")
        if (
            not isinstance(tool_blocks, Sequence)
            or isinstance(tool_blocks, (str, bytes, bytearray))
            or not all(_is_nonempty_string(item) for item in tool_blocks)
        ):
            raise Mcp2026Error(-32602, "toolBlocks must be an array of non-empty strings")
    return request_id, method, dict(params)


async def _resolve(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def _sample_list_revisions(
    callbacks: Mapping[str, ToolListRevisionCallback | None],
    errors: list[JsonObject],
    sample: str,
) -> JsonObject:
    revisions: JsonObject = {}
    for list_name, callback in callbacks.items():
        if callback is None:
            continue
        try:
            revisions[list_name] = callback()
        except Exception as exc:  # List notifications are independent of the tool outcome.
            error = external_exception_details(exc)
            errors.append({"list": list_name, "sample": sample, "error": error["message"]})
    return revisions


def _receipt_encoding_error_context(receipt: Any) -> JsonObject:
    """Keep serializable execution facts when another receipt field cannot be sent."""
    if not isinstance(receipt, Mapping):
        return {}
    outcome = receipt.get("outcome")
    context: JsonObject = {}
    for source in (receipt, outcome):
        if not isinstance(source, Mapping):
            continue
        for key in ("toolRoutingStarted", "mutationStarted", "committed", "mutationApplied"):
            if isinstance(source.get(key), bool):
                context.setdefault(key, source[key])
        for key, context_key in (("operationId", "operationId"), ("status", "reportedToolStatus")):
            if _is_nonempty_string(source.get(key)):
                context.setdefault(context_key, source[key])
    return context


class Mcp2026Router:
    """Strict, callback-backed MCP 2026-07-28 JSON-RPC router."""

    def __init__(
        self,
        tool_list: ToolListCallback,
        tool_call: ToolCallCallback,
        *,
        server_name: str = "VRCForge",
        server_version: str = read_vrcforge_version(),
        server_instructions: str = TOOL_EXECUTION_GUIDANCE,
        surface: str = "http",
        tool_list_revision: ToolListRevisionCallback | None = None,
        tool_name_resolver: ToolNameResolver | None = None,
        tool_call_catalogue: ToolCallCatalogueCallback | None = None,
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
        self._surface = surface
        self._tool_list_revision = tool_list_revision
        self._tool_name_resolver = tool_name_resolver
        self._tool_call_catalogue = tool_call_catalogue
        self._resource_list = resource_list
        self._resource_templates = resource_templates
        self._resource_read = resource_read
        self._resource_list_revision = resource_list_revision
        self._prompt_list = prompt_list
        self._prompt_get = prompt_get
        self._prompt_list_revision = prompt_list_revision
        self._pending_notifications: list[JsonObject] = []

    def drain_notifications(self) -> list[JsonObject]:
        notifications = list(self._pending_notifications)
        self._pending_notifications.clear()
        return notifications

    async def handle_async(self, message: Any) -> tuple[JsonObject, int]:
        """Return a JSON-RPC response and its transport-appropriate status."""
        request_id = message.get("id") if isinstance(message, Mapping) else None
        params: Mapping[str, Any] = {}
        is_write = False
        tool_dispatched = False
        receipt: Any = None
        failure_phase = "protocol_router_internal"
        try:
            request_id, method, params = _validate_request(message)
            try:
                presentation_mode = result_mode(params)
                selected_names = tool_names(params, method)
                selected_resource = resource_selection(params, method)
            except ValueError as exc:
                raise Mcp2026Error(-32602, str(exc)) from exc
            if method == "server/discover":
                return _success(
                    request_id,
                    {
                        "supportedVersions": [PROTOCOL_VERSION],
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
                        "instructions": self.server_instructions,
                    },
                    server_name=self.server_name,
                    server_version=self.server_version,
                    cacheable=True,
                ), 200
            if method == "resources/list" and self._resource_list is not None:
                supplied = await _resolve(self._resource_list(params))
                if not isinstance(supplied, Mapping) or not isinstance(supplied.get("resources"), Sequence):
                    raise Mcp2026Error(-32603, "Resource registry returned an invalid list", 500)
                return _success(
                    request_id,
                    _strict_json_clone(supplied),
                    server_name=self.server_name,
                    server_version=self.server_version,
                    cacheable=True,
                ), 200
            if method == "resources/templates/list" and self._resource_templates is not None:
                supplied = await _resolve(self._resource_templates(params))
                if not isinstance(supplied, Mapping) or not isinstance(supplied.get("resourceTemplates"), Sequence):
                    raise Mcp2026Error(-32603, "Resource registry returned invalid templates", 500)
                return _success(
                    request_id,
                    _strict_json_clone(supplied),
                    server_name=self.server_name,
                    server_version=self.server_version,
                    cacheable=True,
                ), 200
            if method == "resources/read" and self._resource_read is not None:
                uri = params.get("uri")
                if not _is_nonempty_string(uri):
                    raise Mcp2026Error(-32602, "resources/read requires a non-empty uri")
                try:
                    supplied = await _resolve(self._resource_read(resource_uri_without_selection(str(uri))))
                except McpWriteReceiptUnavailable as exc:
                    raise Mcp2026Error(-32602, str(exc), data=WRITE_RECEIPT_READBACK_GUIDANCE) from exc
                except ValueError as exc:
                    raise Mcp2026Error(-32602, str(exc), data={"uri": uri}) from exc
                if not isinstance(supplied, Mapping) or not isinstance(supplied.get("contents"), Sequence):
                    raise Mcp2026Error(-32603, "Resource registry returned invalid contents", 500)
                try:
                    supplied = project_resource(supplied, selected_resource)
                except ValueError as exc:
                    raise Mcp2026Error(-32602, str(exc)) from exc
                return _success(
                    request_id,
                    _strict_json_clone(supplied),
                    server_name=self.server_name,
                    server_version=self.server_version,
                    cacheable=True,
                ), 200
            if method == "prompts/list" and self._prompt_list is not None:
                supplied = await _resolve(self._prompt_list(params))
                if not isinstance(supplied, Mapping) or not isinstance(supplied.get("prompts"), Sequence):
                    raise Mcp2026Error(-32603, "Prompt registry returned an invalid list", 500)
                return _success(
                    request_id,
                    _strict_json_clone(supplied),
                    server_name=self.server_name,
                    server_version=self.server_version,
                    cacheable=True,
                ), 200
            if method == "prompts/get" and self._prompt_get is not None:
                name = params.get("name")
                arguments = params.get("arguments", {})
                if not _is_nonempty_string(name) or not isinstance(arguments, Mapping):
                    raise Mcp2026Error(-32602, "prompts/get requires a non-empty name and object arguments")
                try:
                    supplied = await _resolve(self._prompt_get(str(name), dict(arguments)))
                except ValueError as exc:
                    raise Mcp2026Error(-32602, str(exc)) from exc
                if not isinstance(supplied, Mapping) or not isinstance(supplied.get("messages"), Sequence):
                    raise Mcp2026Error(-32603, "Prompt registry returned invalid messages", 500)
                supplied = project_prompt(_strict_json_clone(supplied), mode=presentation_mode)
                return _success(
                    request_id,
                    _strict_json_clone(supplied),
                    server_name=self.server_name,
                    server_version=self.server_version,
                ), 200
            if method == "tools/list":
                failure_phase = "tool_catalogue_lookup"
                # Catalogue construction is synchronous in the current Gateway
                # composition and can serialize a multi-megabyte descriptor
                # set. Keep it off the ASGI event loop just like tool calls.
                supplied_tools = await _resolve(
                    await asyncio.to_thread(self._tool_list, params)
                )
                if not isinstance(supplied_tools, Sequence) or isinstance(supplied_tools, (str, bytes, bytearray)):
                    raise Mcp2026Error(-32603, "Tool catalogue must return a sequence", 500)
                tools = [project_tool(_normalise_tool(tool), mode=presentation_mode) for tool in supplied_tools if isinstance(tool, Mapping)]
                if len(tools) != len(supplied_tools):
                    raise Mcp2026Error(-32603, "Tool catalogue must contain only objects", 500)
                tools.sort(key=lambda item: item["name"])
                if len({item["name"] for item in tools}) != len(tools):
                    raise Mcp2026Error(-32603, "Tool catalogue contains duplicate names", 500)
                try:
                    tools = select_tools(tools, selected_names, mode=presentation_mode)
                except ValueError as exc:
                    raise Mcp2026Error(-32602, str(exc)) from exc
                result_payload: dict[str, Any] = {"tools": tools, "_meta": {"io.vrcforge/toolSelection": TOOL_SELECTION, "io.vrcforge/resourceSelection": RESOURCE_SELECTION}}
                if self._tool_list_revision is not None:
                    result_payload["catalogGeneration"] = self._tool_list_revision()
                return _success(
                    request_id,
                    result_payload,
                    server_name=self.server_name,
                    server_version=self.server_version,
                    cacheable=True,
                ), 200
            if method == "tools/call":
                failure_phase = "tool_catalogue_lookup"
                tool_name = params.get("name")
                arguments = params.get("arguments", {})
                if not _is_nonempty_string(tool_name) or not isinstance(arguments, Mapping):
                    raise Mcp2026Error(-32602, "tools/call requires a non-empty name and object arguments")
                # Tool visibility is a discovery concern. Standard MCP clients do
                # not repeat a tools/list exposure hint on tools/call, so validate
                # the call against the explicit execution catalogue by default;
                # the callback still enforces auth, permissions and approval.
                catalogue_params = dict(params)
                catalogue_params.setdefault("exposureLayer", "execution")
                # Block selection limits discovery/context only. Permission and
                # approval remain enforced by the independent external
                # catalogue, so a client that already knows an exact atomic
                # tool may call it without replaying tools/list block hints.
                catalogue_params.setdefault("toolBlocks", ["*"])
                catalogue_callback = self._tool_call_catalogue or self._tool_list
                # The external Gateway callback builds the complete execution
                # catalogue synchronously. Running it inline here blocks every
                # concurrent HTTP request before its own tool handler can be
                # dispatched. The callback remains authoritative per request;
                # only its CPU/serialization work moves to the existing
                # asyncio-managed worker pool.
                try:
                    supplied_tools = await _resolve(
                        await asyncio.to_thread(catalogue_callback, catalogue_params)
                    )
                except Mcp2026Error:
                    raise
                except Exception as exc:
                    supplied_arguments = params.get("arguments")
                    validation_error = _pre_routing_gateway_rejection(
                        exc,
                        tool=str(tool_name),
                        arguments=supplied_arguments if isinstance(supplied_arguments, Mapping) else None,
                    )
                    if validation_error is not None:
                        rpc_code, error_data = validation_error
                        return (
                            _error(
                                request_id, rpc_code, str(exc), error_data,
                                surface=self._surface,
                                failure_phase=error_data["failurePhase"],
                                tool_routing_started=False, mutation_started=False, committed=False,
                            ),
                            int(getattr(exc, "status_code", 409) or 409),
                        )
                    upstream, _ = external_jsonrpc_error(getattr(exc, "raw_result", None))
                    return (
                        _error(
                            request_id, upstream.get("code", -32603),
                            upstream.get("message") or "Tool catalogue is unavailable", {"tool": str(tool_name)},
                            surface=self._surface,
                            failure_phase="tool_catalogue_lookup",
                            tool_routing_started=False, mutation_started=False, committed=False,
                            exception=exc,
                        ),
                        int(getattr(exc, "status_code", 500)) if upstream else 500,
                    )
                if not isinstance(supplied_tools, Sequence) or isinstance(supplied_tools, (str, bytes, bytearray)):
                    raise Mcp2026Error(-32603, "Tool catalogue must return a sequence", 500)
                catalogue = {
                    str(item.get("name")): item
                    for item in supplied_tools
                    if isinstance(item, Mapping) and _is_nonempty_string(item.get("name"))
                }
                allowed_names = set(catalogue)
                resolved_tool_name = (
                    self._tool_name_resolver(tool_name)
                    if self._tool_name_resolver is not None
                    else tool_name
                )
                if tool_name not in allowed_names and resolved_tool_name not in allowed_names:
                    raise Mcp2026Error(-32602, "Unknown or unavailable tool", data={
                        "what": "The requested tool could not be dispatched.",
                        "why": f"{tool_name} is absent from the exposed tool catalogue.",
                        "next": search_error(tool_name, self._surface)})
                revision_callbacks = {
                    "tools": self._tool_list_revision,
                    "resources": self._resource_list_revision,
                    "prompts": self._prompt_list_revision,
                }
                revision_errors: list[JsonObject] = []
                revisions_before = _sample_list_revisions(revision_callbacks, revision_errors, "before")
                descriptor = catalogue.get(str(resolved_tool_name)) or catalogue.get(str(tool_name)) or {}
                is_write = descriptor_tool_effect(descriptor) is ToolEffect.WRITE
                tool_dispatched = True
                failure_phase = "protocol_router_internal"
                receipt = await _resolve(self._tool_call(resolved_tool_name, dict(arguments)))
                failure_phase = "tool_result_encoding"
                callback_result = public_tool_receipt(
                    receipt,
                    write=is_write,
                    tool=str(resolved_tool_name),
                    surface=self._surface,
                )
                revisions_after = _sample_list_revisions(revision_callbacks, revision_errors, "after")
                for list_name, after in revisions_after.items():
                    if list_name in revisions_before and after != revisions_before[list_name]:
                        self._pending_notifications.append(
                            {"jsonrpc": "2.0", "method": f"notifications/{list_name}/list_changed"}
                        )
                _project_explicit_no_write_state(callback_result, callback_result["outcome"])
                structured = _strict_json_clone(callback_result)
                structured = project_result(structured, mode=presentation_mode, resource_readable=self._resource_read is not None)
                result = {
                    "content": [
                        {
                            "type": "text",
                            "text": _tool_result_content_text(structured),
                        },
                        *result_resource_links(structured),
                    ],
                    "structuredContent": structured,
                    "isError": is_mcp_error_status(structured.get("outcome", {}).get("status")),
                }
                if isinstance(params.get("_meta"), Mapping) and params["_meta"].get("io.vrcforge/includeListRevisions") is True:
                    result["_meta"] = {"io.vrcforge/listRevisions": {
                        "resources": revisions_after.get("resources"),
                        "prompts": revisions_after.get("prompts"),
                    }}
                if revision_errors:
                    result.setdefault("_meta", {})["io.vrcforge/listRevisionErrors"] = revision_errors
                return _success(request_id, result, server_name=self.server_name, server_version=self.server_version), 200
            raise Mcp2026Error(-32601, "MCP method not found", 404)
        except Mcp2026Error as exc:
            return _error(
                request_id, exc.code, exc.message, exc.data, surface=self._surface,
                failure_phase=failure_phase if tool_dispatched else "protocol_request_validation",
                tool_routing_started=None if tool_dispatched else False,
                mutation_started=None if tool_dispatched and is_write else False,
                committed=None if tool_dispatched and is_write else False,
            ), exc.http_status
        except Exception as exc:
            tool_name = ""
            if isinstance(params, Mapping):
                tool_name = str(params.get("name") or "").strip()
            supplied_arguments = params.get("arguments") if isinstance(params, Mapping) else None
            validation_error = _pre_routing_gateway_rejection(
                exc, tool=tool_name,
                arguments=supplied_arguments if isinstance(supplied_arguments, Mapping) else None,
                write=is_write,
            )
            if validation_error is not None:
                rpc_code, error_data = validation_error
                return (
                    _error(
                        request_id,
                        rpc_code,
                        str(exc),
                        error_data,
                        surface=self._surface,
                        failure_phase=error_data["failurePhase"],
                        tool_routing_started=False,
                        mutation_started=False,
                        committed=False,
                    ),
                    int(getattr(exc, "status_code", 409) or 409),
                )
            # Preserve a bounded exact cause chain; raw secrets remain redacted.
            encoding_context = _receipt_encoding_error_context(receipt)
            mutation_default = None if tool_dispatched and is_write else False
            upstream, _ = external_jsonrpc_error(getattr(exc, "raw_result", None))
            return _error(
                request_id,
                upstream.get("code", -32603),
                upstream.get("message") or "Internal MCP server error",
                encoding_context,
                surface=self._surface,
                failure_phase=failure_phase,
                tool_routing_started=encoding_context.get("toolRoutingStarted", None if tool_dispatched else False),
                mutation_started=encoding_context.get("mutationStarted", mutation_default),
                committed=encoding_context.get("committed", mutation_default),
                exception=exc,
            ), int(getattr(exc, "status_code", 500)) if upstream else 500

    def handle(self, message: Any) -> tuple[JsonObject, int]:
        """Synchronous helper for ordinary callback implementations and tests."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.handle_async(message))
        raise RuntimeError("Use await router.handle_async() from an active event loop")


def _origin_is_loopback(value: str) -> bool:
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.username
        or parsed.password
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        return False
    return parsed.hostname in {"localhost", "127.0.0.1", "::1"}


def _header_has_media_type(value: str, expected: str) -> bool:
    return any(part.strip().split(";", 1)[0].strip().lower() == expected for part in value.split(","))


def _request_header_values(request: Any, name: str) -> list[str]:
    expected = name.encode("ascii").lower()
    return [
        raw_value.decode("latin-1")
        for raw_name, raw_value in request.scope.get("headers", [])
        if raw_name.lower() == expected
    ]


def _single_header(request: Any, name: str, *, required: bool = True) -> str | None:
    values = _request_header_values(request, name)
    if len(values) != 1 or not values[0].strip():
        if not required and not values:
            return None
        raise Mcp2026Error(HEADER_MISMATCH, f"{name} must appear exactly once", 400)
    return values[0]


def _host_is_loopback(value: str) -> bool:
    try:
        parsed = urlsplit(f"//{value}")
        return (
            parsed.hostname in {"localhost", "127.0.0.1", "::1", "testserver", "test"}
            and parsed.username is None
            and parsed.password is None
            and parsed.path == ""
        )
    except ValueError:
        return False


def _transport_error(message: str, *, request_id: Any = None) -> tuple[JsonObject, int]:
    return _error(request_id, HEADER_MISMATCH, message), 400


def create_asgi_app(
    router: Mcp2026Router,
    *,
    bearer_validator: BearerValidator | None = None,
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    route_path: str = "/",
    request_context: Callable[[str], AbstractContextManager[Any]] | None = None,
    on_connection_changed: Callable[[], None] | None = None,
):
    """Create the VRCForge 2026 extension's loopback HTTP endpoint.

    When a bearer validator is supplied, the endpoint requires a single
    ``Authorization: Bearer <token>`` credential and delegates validation to
    it. The caller owns token issuance and permissions. server/discover issues
    an opaque request-context session, not a project authorization. Sessions
    belong to this app instance and the authenticated bearer, expire after
    fifteen idle minutes, and may be explicitly closed with DELETE. This is
    not the standard MCP initialize/Streamable HTTP lifecycle.
    """
    if max_body_bytes <= 0:
        raise ValueError("max_body_bytes must be positive")
    if not route_path.startswith("/") or (len(route_path) > 1 and route_path.endswith("/")):
        raise ValueError("route_path must be an absolute path without a trailing slash")
    try:
        from starlette.requests import Request
        from starlette.responses import JSONResponse, Response
        from starlette.routing import Route, WebSocketRoute
        from starlette.applications import Starlette
    except ImportError as exc:  # pragma: no cover - package environment error
        raise RuntimeError("Starlette is required for the MCP HTTP transport") from exc

    # Access stays on the ASGI event loop. Active requests are not idle and
    # cannot be reclaimed while their callback is still running.
    sessions: dict[str, dict[str, Any]] = {}
    bridge_connections: dict[Any, int] = {}

    def mcp_connection_status() -> dict[str, Any]:
        """Project live HTTP sessions and bridge sockets without extending their lifetime."""
        now = time.monotonic()
        current = [state for state in tuple(sessions.values())
                   if state.get("connectedAt") is not None
                   and (state["active"] or now - state["lastUsed"] < HTTP_SESSION_IDLE_SECONDS)]
        return {
            "connected": bool(current or bridge_connections),
            "bridgeConnectionCount": len(bridge_connections),
            "sessionCount": len(current),
            "activeRequestCount": sum(state["active"] for state in current),
            "idleTimeoutSeconds": HTTP_SESSION_IDLE_SECONDS,
            "lastConnectedAt": max([state["connectedAt"] for state in current] + list(bridge_connections.values()), default=None),
        }

    def notify_connection_changed() -> None:
        if on_connection_changed is not None:
            try:
                on_connection_changed()
            except Exception:
                logging.getLogger(__name__).warning("MCP connection notification failed", exc_info=True)

    async def connection_endpoint(websocket):
        # Presence only: the gateway bearer grants no App events or tool execution.
        try:
            host = _single_header(websocket, "Host")
            origin = _single_header(websocket, "Origin", required=False)
            authorization = _single_header(websocket, "Authorization")
        except Mcp2026Error:
            # A pre-upgrade policy close is an HTTP 403 on the wire.
            await websocket.close(code=MCP_PRESENCE_POLICY_CLOSE_CODE)
            return
        parts = authorization.split(" ")
        token = parts[1] if len(parts) == 2 and parts[0].lower() == "bearer" else ""
        if (not _host_is_loopback(str(host)) or (origin and not _origin_is_loopback(origin))
                or bearer_validator is None or not token or any(c.isspace() for c in token)
                or not await _resolve(bearer_validator(token))):
            await websocket.close(code=MCP_PRESENCE_POLICY_CLOSE_CODE)
            return
        await websocket.accept()
        bridge_connections[websocket] = int(time.time() * 1000)
        notify_connection_changed()
        try:
            await websocket.send_json({"connected": True})
            while True:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    break
                # This channel has no client-message protocol or tool dispatcher.
                await websocket.close(code=MCP_PRESENCE_POLICY_CLOSE_CODE)
                break
        finally:
            bridge_connections.pop(websocket, None)
            notify_connection_changed()

    async def endpoint(request: Request):
        deleting = request.method == "DELETE" and bool(request.headers.get("Mcp-Session-Id"))
        if request.method != "POST" and not deleting:
            return JSONResponse(_error(None, -32601, "Only POST is supported"), status_code=405, headers={"Allow": "POST"})
        try:
            host = _single_header(request, "Host")
            origin = _single_header(request, "Origin", required=False)
            accept = ",".join(_request_header_values(request, "Accept"))
            protocol_version = _single_header(request, "MCP-Protocol-Version", required=not deleting)
            content_type = _single_header(request, "Content-Type", required=not deleting)
            method_header = _single_header(request, "Mcp-Method", required=not deleting)
            session_id = _single_header(request, "Mcp-Session-Id", required=False)
            content_length_values = _request_header_values(request, "Content-Length")
            if len(content_length_values) > 1:
                raise Mcp2026Error(HEADER_MISMATCH, "Content-Length must appear at most once", 400)
            content_length = content_length_values[0] if content_length_values else None
        except Mcp2026Error as exc:
            return JSONResponse(_error(None, exc.code, exc.message), status_code=exc.http_status)
        if not _host_is_loopback(str(host)):
            return JSONResponse(_error(None, -32600, "MCP endpoint host must be loopback"), status_code=403)
        if origin and not _origin_is_loopback(origin):
            return JSONResponse(_error(None, -32600, "Origin must be a loopback origin"), status_code=403)
        token = ""
        if bearer_validator is not None:
            authorization_values = _request_header_values(request, "Authorization")
            authorization = authorization_values[0] if len(authorization_values) == 1 else ""
            parts = authorization.split(" ")
            token = parts[1] if len(parts) == 2 and parts[0].lower() == "bearer" else ""
            if not token or any(character.isspace() for character in token) or not await _resolve(bearer_validator(token)):
                payload = _error(None, -32000, "Bearer authentication failed")
                return JSONResponse(payload, status_code=401, headers={"WWW-Authenticate": "Bearer"})
        owner = hashlib.sha256(token.encode("utf-8")).hexdigest()
        now = time.monotonic()
        for expired in [key for key, state in sessions.items()
                        if not state["active"] and now - state["lastUsed"] >= HTTP_SESSION_IDLE_SECONDS]:
            sessions.pop(expired, None)
        if session_id:
            state = sessions.get(session_id)
            if state is None:
                guidance = None
                if token and method_header == "resources/read":
                    receipt_names = _request_header_values(request, "Mcp-Name")
                    try:
                        receipt_name = _decode_mcp_name(receipt_names[0]) if len(receipt_names) == 1 else ""
                    except ValueError:
                        receipt_name = ""
                    if is_write_receipt_alias(receipt_name):
                        guidance = WRITE_RECEIPT_READBACK_GUIDANCE
                return JSONResponse(
                    _error(None, -32000, "Unknown or expired MCP session", guidance),
                    status_code=404,
                )
            if not secrets.compare_digest(state["owner"], owner):
                return JSONResponse(_error(None, -32000, "MCP session belongs to another credential"), status_code=403)
        if deleting:
            sessions.pop(session_id, None)
            notify_connection_changed()
            return Response(status_code=204)
        if not (_header_has_media_type(accept, "application/json") and _header_has_media_type(accept, "text/event-stream")):
            payload, status = _transport_error("Accept must include application/json and text/event-stream")
            return JSONResponse(payload, status_code=status)
        if str(content_type).split(";", 1)[0].strip().lower() != "application/json":
            payload, status = _transport_error("Content-Type must be application/json")
            return JSONResponse(payload, status_code=status)
        if content_length:
            try:
                if int(content_length) > max_body_bytes:
                    payload, status = _transport_error("MCP request body exceeds the configured limit")
                    return JSONResponse(payload, status_code=status)
            except ValueError:
                payload, status = _transport_error("Content-Length must be an integer")
                return JSONResponse(payload, status_code=status)
        chunks: list[bytes] = []
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > max_body_bytes:
                payload, status = _transport_error("MCP request body exceeds the configured limit")
                return JSONResponse(payload, status_code=status)
            chunks.append(chunk)
        try:
            message = _strict_json_loads(b"".join(chunks).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
            return JSONResponse(_error(None, -32700, "Invalid JSON"), status_code=400)
        if isinstance(message, list):
            return JSONResponse(_error(None, -32600, "JSON-RPC batch requests are not supported"), status_code=400)
        if not isinstance(message, Mapping):
            return JSONResponse(_error(None, -32600, "JSON-RPC request must be an object"), status_code=400)
        method = message.get("method")
        params = message.get("params")
        meta = params.get("_meta") if isinstance(params, Mapping) else None
        if isinstance(meta, Mapping) and PROTOCOL_VERSION_META_KEY in meta and protocol_version != meta[PROTOCOL_VERSION_META_KEY]:
            payload, status = _transport_error("MCP-Protocol-Version must match params._meta protocolVersion", request_id=message.get("id"))
            return JSONResponse(payload, status_code=status)
        if method_header != method:
            request_id = message.get("id")
            payload, status = _transport_error(
                "Mcp-Method must match JSON-RPC method",
                request_id=request_id if type(request_id) in {str, int} else None,
            )
            return JSONResponse(payload, status_code=status)
        name_values = _request_header_values(request, "Mcp-Name")
        name_field = MCP_NAME_FIELDS.get(method) if isinstance(method, str) else None
        if name_field is not None:
            params = message.get("params")
            body_name = params.get(name_field) if isinstance(params, Mapping) else None
            try:
                decoded_name = _decode_mcp_name(name_values[0]) if len(name_values) == 1 else None
            except ValueError:
                decoded_name = None
            if not decoded_name or decoded_name != body_name:
                payload, status = _transport_error(f"Mcp-Name must appear exactly once and match {method} params.{name_field}", request_id=message.get("id"))
                return JSONResponse(payload, status_code=status)
        elif name_values:
            payload, status = _transport_error("Mcp-Name is only valid for tools/call, resources/read, and prompts/get", request_id=message.get("id"))
            return JSONResponse(payload, status_code=status)
        created = method == "server/discover" and not session_id
        if created and len(sessions) >= HTTP_MAX_SESSIONS:
            return JSONResponse(_error(message.get("id"), -32000, "MCP session capacity reached"), status_code=503)
        context_id = session_id or secrets.token_urlsafe(32)
        if created:
            sessions[context_id] = {"owner": owner, "lastUsed": now, "active": 0, "connectedAt": None}
        state = sessions.get(context_id)
        if state is not None:
            state["active"] += 1
        try:
            with request_context(context_id) if request_context is not None else nullcontext():
                payload, status = await router.handle_async(message)
        except BaseException:
            if created:
                sessions.pop(context_id, None)
            raise
        finally:
            if state is not None:
                state["active"] -= 1
                state["lastUsed"] = time.monotonic()
        if created and (status >= 400 or "error" in payload):
            sessions.pop(context_id, None)
        elif created and context_id in sessions:
            sessions[context_id]["connectedAt"] = int(time.time() * 1000)
            notify_connection_changed()
        response_headers = {"Mcp-Session-Id": context_id} if context_id in sessions else {}
        return JSONResponse(payload, status_code=status, headers=response_headers)

    # DELETE only closes a previously authenticated extension session.
    app = Starlette(routes=[
        Route(route_path, endpoint, methods=["GET", "POST", "DELETE", "HEAD", "OPTIONS"]),
        WebSocketRoute(route_path.rstrip("/") + "/connection", connection_endpoint),
    ])
    app.state.mcp_connection_status = mcp_connection_status
    return app


def create_agent_mcp_2026_asgi_app(
    router: Mcp2026Router,
    *,
    bearer_validator: BearerValidator,
    **kwargs: Any,
):
    """Explicitly named alias for composition sites that host the agent MCP."""
    if bearer_validator is None:
        raise ValueError("The production MCP HTTP endpoint requires bearer authentication")
    return create_asgi_app(router, bearer_validator=bearer_validator, **kwargs)


def _dispatch_stdio_2026_request(router: Mcp2026Router, message: Any) -> JsonObject:
    try:
        response, _status = router.handle(message)
        return response
    except Exception as exc:
        request_id = message.get("id") if isinstance(message, Mapping) else None
        return _error(
            request_id, -32603, "Internal MCP server error", surface="stdio",
            failure_phase="protocol_router_internal",
            tool_routing_started=None, mutation_started=None, committed=None, exception=exc,
        )


def run_stdio_loop(
    router: Mcp2026Router,
    *,
    input_stream: TextIO | None = None,
    output_stream: TextIO | None = None,
    max_line_bytes: int = DEFAULT_MAX_STDIO_LINE_BYTES,
) -> int:
    """Serve one UTF-8 JSON-RPC object per newline; stdout contains responses only."""
    source = input_stream if input_stream is not None else sys.stdin
    sink = output_stream if output_stream is not None else sys.stdout
    if max_line_bytes <= 0:
        raise ValueError("max_line_bytes must be positive")
    while True:
        line = source.readline(max_line_bytes + 2)
        if line == "":
            break
        truncated = len(line) == max_line_bytes + 2 and not line.endswith("\n")
        if truncated:
            while True:
                remainder = source.readline(max_line_bytes + 2)
                if remainder == "" or remainder.endswith("\n"):
                    break
        try:
            encoded = line.encode("utf-8")
        except UnicodeEncodeError:
            encoded = b""
        if truncated or not encoded or len(encoded) > max_line_bytes:
            response = _error(None, -32700, "Invalid or oversized JSON line")
        else:
            try:
                message = _strict_json_loads(line)
            except (json.JSONDecodeError, ValueError, RecursionError):
                response = _error(None, -32700, "Invalid JSON")
            else:
                if isinstance(message, list):
                    response = _error(None, -32600, "JSON-RPC batch requests are not supported")
                elif is_jsonrpc_notification(message):
                    continue
                else:
                    response = _dispatch_stdio_2026_request(router, message)
        sink.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
        for notification in router.drain_notifications():
            sink.write(json.dumps(notification, ensure_ascii=False, separators=(",", ":")) + "\n")
        sink.flush()
    return 0


serve_stdio = run_stdio_loop
