from __future__ import annotations

from backend.providers.errors import raise_for_reported_error, reported_error
from backend.providers.gateway import Gateway, anthropic_auth, google_gateway_client, google_stream_options, openai_client

import argparse
import base64
import json
import mimetypes
import os
import re
import threading
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Mapping

from pydantic import BaseModel, Field, ValidationError
from backend.common.values import extract_json_block, McpResult
from model_provider_adapters import normalize_provider_api_type, validate_provider_api_key
from provider_endpoint_policy import custom_gemini_http_options, endpoint_for_protocol, normalize_provider_endpoint
from provider_protocol_negotiation import (
    DEEPSEEK_FLASH_MODELS,
    effective_reasoning_effort,
    DEEPSEEK_PRO_MODEL,
    ProviderProtocolCandidate,
)
from provider_protocol_runtime import execute_provider_protocol_negotiation
from responses_native_protocol import RUNTIME_MEDIA_CARRIER, RUNTIME_TURN_CARRIER
from provider_runtime_adapters import (
    DeepSeekResponsesAdapter,
    OpenAIResponsesAdapter,
    ProviderRuntimeRequest,
    ProviderResponseError,
    ProviderNativeToolRejection,
    ProviderTokenLimitError,
)
from chatgpt_integration.adapter import ChatGPTResponseError, ChatGPTResponsesAdapter
from approved_unity_execution import (
    ApprovedUnityExecutionError,
    ApprovedUnityExecutionPlan,
    current_approved_unity_execution,
)
from external_tool_result_contract import build_external_tool_error
from unity_mcp_core_client import (
    UnityMcpCoreClient, UnityMcpCoreError, UnityMcpRuntimeStopped, is_readonly_job_poll,
)
from unity_mcp_tool_contract import READ_ONLY_TOOL_NAMES, is_direct_read_call
from unity_editor_window_probe import probe_unity_reload_dialog


DEFAULT_MIN_CONFIDENCE = 0.65
DEFAULT_MVP_EXPORT_PATH = Path("examples/mvp_blendshapes_export.json")
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
DEFAULT_OPENAI_MODEL = "gpt-4.1-mini"
DEFAULT_CHATGPT_MODEL = ""
DEFAULT_DEEPSEEK_MODEL = "deepseek-auto"
DEFAULT_OPENROUTER_MODEL = "openai/gpt-4.1-mini"
DEFAULT_ANTHROPIC_MODEL = "claude-opus-4-6"
DEFAULT_OLLAMA_MODEL = "llama3.2"
DEFAULT_VERTEX_AI_MODEL = "gemini-2.5-flash"
DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_CHATGPT_BASE_URL = DEFAULT_OPENAI_BASE_URL
DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_DEEPSEEK_BASE_URL = "https://api.deepseek.com"
DEFAULT_OLLAMA_BASE_URL = "http://127.0.0.1:11434/v1"
DEFAULT_VERTEX_AI_BASE_URL = ""
DEFAULT_CUSTOM_BASE_URL = ""
DEFAULT_LLM_PROVIDER = "gemini"
DEFAULT_LLM_SYSTEM_INSTRUCTION = (
    "You are a VRChat blendshape planning assistant. Reply with JSON only and no Markdown."
)
MAX_LLM_OUTPUT_TOKENS = 65_536
SUPPORTED_LLM_PROVIDERS = (
    "gemini",
    "deepseek",
    "openai",
    "chatgpt",
    "openrouter",
    "anthropic",
    "ollama",
    "vertexai",
    "custom",
)
PROVIDER_ALIASES = {
    "google": "gemini",
    "google_ai": "gemini",
    "googleai": "gemini",
    "google-ai": "gemini",
    "google_ai_studio": "gemini",
    "google-ai-studio": "gemini",
    "ai_studio": "gemini",
    "aistudio": "gemini",
    "google_vertex": "vertexai",
    "google-vertex": "vertexai",
    "google_vertex_ai": "vertexai",
    "google-vertex-ai": "vertexai",
    "vertex": "vertexai",
    "vertex_ai": "vertexai",
    "vertex-ai": "vertexai",
}


class BlendshapeAdjustment(BaseModel):
    avatar_path: str = Field(description="Full avatar transform path from the Unity export.")
    renderer_path: str = Field(description="Full renderer transform path from the Unity export.")
    blendshape_name: str = Field(description="Blendshape name selected from the Unity export.")
    target_weight: float = Field(ge=0.0, le=100.0, description="Target blendshape weight in Unity's 0-100 range.")
    reason: str = Field(description="Short human-readable explanation for why this blendshape was chosen.")
    confidence: float = Field(ge=0.0, le=1.0, description="Confidence that this semantic match is correct.")


class BlendshapePlan(BaseModel):
    summary: str = Field(description="One sentence summary of the expression change.")
    warnings: list[str] = Field(default_factory=list, description="Potential risks or ambiguous matches.")
    adjustments: list[BlendshapeAdjustment] = Field(default_factory=list, description="Blendshape edits to apply.")


@dataclass(frozen=True)
class SelectedAvatar:
    avatar_name: str
    avatar_path: str
    scene_name: str
    renderer_count: int
    blendshape_count: int


@dataclass
class Settings:
    llm_provider: str
    llm_api_key: str
    llm_base_url: str
    llm_model: str
    llm_api_key_env: str
    gemini_thinking_level: str
    unity_mcp_command: list[str]
    unity_mcp_host: str
    unity_mcp_port: int
    unity_mcp_instance: str
    unity_mcp_retries: int
    unity_mcp_retry_backoff_seconds: float
    unity_mcp_timeout_seconds: int
    export_tool_name: str
    execute_tool_name: str
    export_path: Path
    min_confidence: float
    llm_system_instruction: str = ""
    llm_max_output_tokens: int | None = None
    llm_sdk_max_retries: int | None = None
    llm_api_type: str | None = None
    unity_project_path: str = ""
    chatgpt_fast_mode: bool = False
    gateway: Gateway = Gateway()


@dataclass
class LlmPlanResponse:
    text: str
    reasoning: dict[str, Any]
    usage: dict[str, Any] = field(default_factory=dict)
    assistant_message: dict[str, Any] = field(default_factory=dict, repr=False)
    finish_reason: str = ""
    model: str = ""
    truncation: dict[str, Any] = field(default_factory=dict, repr=False)


def _provider_finish_reason(value: Any) -> str:
    """Normalize SDK enums and wire strings to the runtime's finish vocabulary."""
    name = getattr(value, "name", None)
    raw = str(name or value or "").rsplit(".", 1)[-1].strip().casefold()
    if raw in {"length", "max_tokens", "max_output_tokens"}:
        return "length"
    if raw in {"end_turn", "stop_sequence", "stop"}:
        return "stop"
    if raw in {"tool_use", "tool_calls"}:
        return "tool_calls"
    return raw


def _gemini_finish_reason(response: Any) -> str:
    candidates = as_list(get_value(response, "candidates"))
    candidate = candidates[0] if candidates else {}
    return _provider_finish_reason(get_value(candidate, "finish_reason"))


def _truncated_tool_call(call: Any) -> dict[str, Any]:
    function = get_value(call, "function") or {}
    return {
        "id": str(get_value(call, "id") or ""),
        "name": str(get_value(function, "name") or ""),
        "arguments": str(get_value(function, "arguments") or ""),
        "reason": "tool_call_truncated",
        "suggestion": "Split the operation into smaller tool calls and send them again.",
    }


def _truncation_metadata(settings: Settings, calls: Sequence[Any] = ()) -> dict[str, Any]:
    result: dict[str, Any] = {"discardedToolCalls": [_truncated_tool_call(call) for call in calls]}
    limit = llm_max_output_tokens(settings)
    if limit is not None:
        result["maxOutputTokens"] = limit
    return result


def _native_inline_media(part: Mapping[str, Any]) -> tuple[str, str] | None:
    is_file = part.get("type") == "file"
    if not is_file and part.get("type") not in {"image_url", "input_image"}:
        return None
    url = part["file"]["file_data"] if is_file else part.get("image_url")
    if isinstance(url, Mapping):
        url = url.get("url")
    if not isinstance(url, str):
        return None
    header, _, data = url.partition(",")
    if header.startswith("data:" if is_file else "data:image/") and header.endswith(";base64") and data:
        return header.removeprefix("data:").removesuffix(";base64"), data
    return None


def _native_turn_carrier(message: Mapping[str, Any], *, chat_completions: bool = False) -> dict[str, Any]:
    media = message.get("runtimeTurnMedia")
    label = RUNTIME_MEDIA_CARRIER if message.get("runtimeToolMedia") else RUNTIME_TURN_CARRIER
    content = [{"type": "text", "text": label}, *media] if media else label
    if chat_completions and media:
        for index, part in enumerate(media, 1):
            if part.get("type") != "file" or not (audio := _native_inline_media(part)):
                continue
            mime, data = audio
            if mime in {"audio/wav", "audio/x-wav", "audio/mp3", "audio/mpeg"}:
                content[index] = {"type": "input_audio", "input_audio": {
                    "format": "wav" if mime.endswith("wav") else "mp3", "data": data,
                }}
    return {"role": "user", "content": content}


def _native_system_instruction_history(messages: Sequence[Mapping[str, Any]]):
    """Keep program task bodies in system instructions on top-level-only protocols."""
    last_role = ""
    trailing_runtime_context = False
    for message in messages:
        yield message
        role = message.get("role")
        if role == "system":
            if message.get("runtimeTurnTrigger") is True or message.get("runtimeTurnMedia"):
                yield _native_turn_carrier(message)
                last_role = "user"
                trailing_runtime_context = False
            else:
                trailing_runtime_context = True
        else:
            last_role = role
            trailing_runtime_context = False
    if trailing_runtime_context and last_role in {"", "assistant"}:
        # Messages/contents need a conversational turn after the previous
        # assistant response. The carrier contains no user text or tool data.
        yield _native_turn_carrier({})


def _native_messages_to_anthropic(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    for message in _native_system_instruction_history(messages):
        role = str(message.get("role") or "")
        if role == "system":
            continue
        if role == "assistant":
            blocks: list[dict[str, Any]] = []
            retained_blocks = message.get("anthropic_content")
            if isinstance(retained_blocks, list):
                blocks.extend(dict(block) for block in retained_blocks if isinstance(block, Mapping))
                if blocks:
                    converted.append({"role": "assistant", "content": blocks})
                    continue
            text = message.get("content")
            if isinstance(text, str) and text:
                blocks.append({"type": "text", "text": text})
            for call in as_list(message.get("tool_calls")):
                function = get_value(call, "function") or {}
                try:
                    arguments = json.loads(str(get_value(function, "arguments") or "{}"))
                except (TypeError, ValueError):
                    arguments = {}
                if not isinstance(arguments, dict):
                    arguments = {}
                blocks.append({"type": "tool_use", "id": str(get_value(call, "id") or ""),
                               "name": str(get_value(function, "name") or ""), "input": arguments})
            if blocks:
                converted.append({"role": "assistant", "content": blocks})
            continue
        if role == "tool":
            result = {"type": "tool_result", "tool_use_id": str(message.get("tool_call_id") or ""),
                      "content": str(message.get("content") or "")}
            if converted and converted[-1]["role"] == "user":
                prior = converted[-1]["content"]
                if not isinstance(prior, list):
                    prior = [{"type": "text", "text": str(prior)}]
                prior.append(result)
                converted[-1]["content"] = prior
            else:
                converted.append({"role": "user", "content": [result]})
            continue
        if role == "user":
            content = message.get("content", "")
            if isinstance(content, list):
                user_blocks = []
                for part in content:
                    if not isinstance(part, Mapping):
                        continue
                    media = _native_inline_media(part)
                    if media:
                        mime_type, data = media
                        user_blocks.append({"type": "document" if part["type"] == "file" else "image", "source": {
                            "type": "base64", "media_type": mime_type, "data": data,
                        }})
                    elif part.get("type") in {"text", "input_text"} and part.get("text"):
                        user_blocks.append({"type": "text", "text": part["text"]})
                if not user_blocks:
                    continue
                content = user_blocks
            if converted and converted[-1]["role"] == "user" and isinstance(converted[-1]["content"], list):
                converted[-1]["content"].extend(
                    content if isinstance(content, list) else [{"type": "text", "text": str(content)}]
                )
            else:
                converted.append({"role": "user", "content": content})
    return converted


def _native_tools_to_anthropic(tools: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    for tool in tools:
        function = tool.get("function") if isinstance(tool.get("function"), Mapping) else tool
        if not isinstance(function, Mapping) or not function.get("name"):
            continue
        converted.append({"name": str(function["name"]),
                          "description": str(function.get("description") or ""),
                          "input_schema": function.get("parameters") or {"type": "object", "properties": {}}})
    return converted


def _native_anthropic_response(
    settings: Settings,
    response: Any,
    *,
    source: str,
    completed_indices: set[int] | None = None,
    partial_calls: Sequence[Mapping[str, Any]] = (),
    raw_tool_arguments: Mapping[str, str] | None = None,
    streamed_text: str = "",
) -> LlmPlanResponse:
    blocks = as_list(get_value(response, "content"))
    completed = set(range(len(blocks))) if completed_indices is None else completed_indices
    calls: list[dict[str, Any]] = []
    retained: list[dict[str, Any]] = []
    visible_text: list[str] = []
    for index, block in enumerate(blocks):
        block_type = str(get_value(block, "type") or "")
        if block_type == "tool_use":
            if index not in completed:
                continue
            name = str(get_value(block, "name") or "")
            call_id = str(get_value(block, "id") or "")
            arguments = get_value(block, "input") or {}
            if name and call_id and isinstance(arguments, Mapping):
                calls.append({"id": call_id, "type": "function", "function": {
                    "name": name, "arguments": (raw_tool_arguments or {}).get(
                        call_id, json.dumps(dict(arguments), ensure_ascii=False, separators=(",", ":"))
                    ),
                }})
            retained.append(dict(block) if isinstance(block, Mapping) else block.model_dump())
        elif block_type in {"thinking", "redacted_thinking", "text"}:
            if index in completed or block_type == "text":
                retained.append(dict(block) if isinstance(block, Mapping) else block.model_dump())
            if block_type == "text":
                value = str(get_value(block, "text") or "")
                if value:
                    visible_text.append(value)
    finish_raw = get_value(response, "stop_reason")
    finish = _provider_finish_reason(finish_raw)
    if calls and finish not in {"tool_calls", "length"}:
        if not finish:
            raise ConnectionError("Messages tool response is missing stop_reason.")
        raise reported_error("Messages", {"code": str(finish_raw)})
    is_truncated = finish == "max_tokens" or finish == "length"
    receipt: dict[str, Any] = {"role": "assistant", "content": (streamed_text or "".join(visible_text)) or None,
                               "tool_calls": calls}
    if retained:
        receipt["anthropic_content"] = retained
    return LlmPlanResponse(
        text=streamed_text or "".join(visible_text),
        reasoning=extract_llm_reasoning_trace(response, settings, source=source),
        usage=extract_llm_token_usage(response, settings, source=source),
        assistant_message=receipt,
        finish_reason=("length" if is_truncated else "tool_calls" if calls else finish),
        model=actual_response_model(response),
        truncation=_truncation_metadata(settings, partial_calls) if is_truncated or partial_calls else {},
    )


def _native_messages_to_gemini(
    messages: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], str]:
    contents: list[dict[str, Any]] = []
    system_parts: list[str] = []
    call_bindings: dict[str, tuple[str, str]] = {}
    for message in _native_system_instruction_history(messages):
        role = str(message.get("role") or "")
        if role == "system":
            if message.get("content"):
                system_parts.append(str(message["content"]))
            continue
        if role == "assistant":
            parts: list[dict[str, Any]] = []
            retained_parts = message.get("gemini_parts")
            replaying = isinstance(retained_parts, list)
            if replaying:
                parts = [dict(part) for part in retained_parts if isinstance(part, Mapping)]
            elif message.get("content"):
                parts.append({"text": str(message["content"])})
            # The normalized calls and retained function parts are recorded in the
            # same order. Only the retained parts contain provider-issued IDs.
            native_calls = iter(filter(None, (
                get_value(part, "function_call") or get_value(part, "functionCall")
                for part in parts
            )))
            for call in as_list(message.get("tool_calls")):
                function = get_value(call, "function") or {}
                name = str(get_value(function, "name") or "")
                call_id = str(get_value(call, "id") or uuid.uuid4().hex)
                if not name or not call_id:
                    continue
                native_call = next(native_calls, None)
                provider_id = str(get_value(native_call, "id") or "") if native_call else ""
                call_bindings[call_id] = name, provider_id if replaying else call_id
                if replaying:
                    continue
                try:
                    args = json.loads(str(get_value(function, "arguments") or "{}"))
                except (ValueError, TypeError):
                    args = {}
                if not isinstance(args, dict):
                    args = {}
                # A migrated call has no Google-issued signature. This documented
                # migration sentinel keeps its structured call/result pair usable.
                parts.append({"functionCall": {"id": call_id, "name": name, "args": args},
                              "thoughtSignature": "skip_thought_signature_validator"})
            if parts:
                contents.append({"role": "model", "parts": parts})
            continue
        if role == "tool":
            call_id = str(message.get("tool_call_id") or "")
            name, provider_id = call_bindings.get(call_id, ("", ""))
            if not name:
                continue
            raw = str(message.get("content") or "")
            try:
                result = json.loads(raw)
            except (TypeError, ValueError):
                result = {"text": raw}
            response = {"name": name, "response": {"result": result}}
            if provider_id:
                response["id"] = provider_id
            response_part = {"functionResponse": response}
            if contents and contents[-1]["role"] == "user":
                contents[-1]["parts"].append(response_part)
            else:
                contents.append({"role": "user", "parts": [response_part]})
            continue
        if role == "user":
            content = message.get("content")
            user_parts = []
            if isinstance(content, list):
                for part in content:
                    if not isinstance(part, Mapping):
                        continue
                    media = _native_inline_media(part)
                    if media:
                        mime_type, data = media
                        user_parts.append({"inline_data": {"mime_type": mime_type, "data": base64.b64decode(data)}})
                    elif part.get("type") in {"text", "input_text"} and part.get("text"):
                        user_parts.append({"text": part["text"]})
            elif content:
                user_parts.append({"text": str(content)})
            if not user_parts:
                continue
            if contents and contents[-1]["role"] == "user":
                contents[-1]["parts"].extend(user_parts)
            else:
                contents.append({"role": "user", "parts": user_parts})
    return contents, "\n\n".join(system_parts)


def _native_tools_to_gemini(tools: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    def google_schema(value: Any) -> dict[str, Any]:
        if not isinstance(value, Mapping):
            return {"type": "OBJECT", "properties": {}}
        allowed = {"type", "description", "properties", "required", "items", "enum", "nullable", "format"}
        result = {key: item for key, item in value.items() if key in allowed}
        if "type" in result:
            result["type"] = str(result["type"]).upper()
        if isinstance(result.get("properties"), Mapping):
            result["properties"] = {str(name): google_schema(child) for name, child in result["properties"].items()}
        if isinstance(result.get("items"), Mapping):
            result["items"] = google_schema(result["items"])
        return result

    declarations: list[dict[str, Any]] = []
    for tool in tools:
        function = tool.get("function") if isinstance(tool.get("function"), Mapping) else tool
        if not isinstance(function, Mapping) or not function.get("name"):
            continue
        declarations.append({"name": str(function["name"]),
                             "description": str(function.get("description") or ""),
                             "parameters": google_schema(function.get("parameters"))})
    return [{"function_declarations": declarations}] if declarations else []


def _native_gemini_response(settings: Settings, response: Any, *, source: str = "gemini") -> LlmPlanResponse:
    candidates = as_list(get_value(response, "candidates"))
    candidate = candidates[0] if candidates else {}
    content = get_value(candidate, "content") or {}
    parts = as_list(get_value(content, "parts"))
    calls: list[dict[str, Any]] = []
    replay_parts: list[dict[str, Any]] = []
    discarded_calls: list[dict[str, Any]] = []
    visible_text: list[str] = []
    for part in parts:
        function_call = get_value(part, "function_call") or get_value(part, "functionCall")
        if function_call is not None:
            name = str(get_value(function_call, "name") or "")
            args = get_value(function_call, "args") or {}
            partial = (
                get_value(function_call, "will_continue") or get_value(function_call, "willContinue")
                or get_value(function_call, "partial_args") or get_value(function_call, "partialArgs")
            )
            if name and isinstance(args, Mapping) and not partial:
                calls.append({"id": uuid.uuid4().hex, "type": "function", "function": {
                    "name": name, "arguments": json.dumps(dict(args), ensure_ascii=False, separators=(",", ":")),
                }})
                replay_parts.append(dict(part) if isinstance(part, Mapping) else part.model_dump(mode="json", exclude_none=True))
            else:
                discarded_calls.append({"id": str(get_value(function_call, "id") or ""),
                                        "name": name, "arguments": str(args),
                                        "reason": "tool_call_truncated",
                                        "suggestion": "Split the operation into smaller tool calls and send them again."})
            continue
        text = str(get_value(part, "text") or "")
        if text and get_value(part, "thought") is not True:
            visible_text.append(text)
            replay_parts.append(dict(part) if isinstance(part, Mapping) else part.model_dump(mode="json", exclude_none=True))
        elif get_value(part, "thought_signature") or get_value(part, "thoughtSignature"):
            replay_parts.append(dict(part) if isinstance(part, Mapping) else part.model_dump(mode="json", exclude_none=True))
    finish_raw = get_value(candidate, "finish_reason") or get_value(candidate, "finishReason")
    finish = _provider_finish_reason(finish_raw)
    if calls and finish not in {"stop", "length"}:
        if not finish:
            raise ConnectionError("GenerateContent tool response is missing finishReason.")
        raise reported_error("GenerateContent", {"code": str(getattr(finish_raw, "value", finish_raw))})
    receipt: dict[str, Any] = {"role": "assistant", "content": "".join(visible_text) or None,
                               "tool_calls": calls}
    if calls or replay_parts:
        receipt["gemini_parts"] = replay_parts
    is_truncated = finish == "max_tokens" or finish == "length"
    return LlmPlanResponse(
        text="".join(visible_text),
        reasoning=extract_llm_reasoning_trace(response, settings, source=source),
        usage=extract_llm_token_usage(response, settings, source=source),
        assistant_message=receipt,
        finish_reason="length" if is_truncated else ("tool_calls" if calls else finish),
        model=actual_response_model(response),
        truncation=({**_truncation_metadata(settings), "discardedToolCalls": discarded_calls}
                    if discarded_calls else _truncation_metadata(settings) if is_truncated else {}),
    )


def actual_response_model(value: Any) -> str:
    """Read only a model identifier reported by the provider response."""
    for key in ("model", "model_version", "modelVersion"):
        candidate = str(get_value(value, key) or "").strip()
        if candidate:
            return candidate
    return ""


class UnityMcpError(RuntimeError):
    """A bounded, user-facing Unity Core failure with stable retry semantics."""

    def __init__(
        self,
        message: str,
        *,
        cause_code: str = "unity_request_invalid",
        retryable: bool = False,
        core_tool: str = "",
        raw_result: dict[str, Any] | None = None,
        failure_layer: str = "unity_mcp_client",
        failure_phase: str = "",
        operation_kind: str = "unknown",
        tool_routing_started: bool | None = None,
        mutation_started: bool | None = None,
        committed: bool | None = None,
        commit_state: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.cause_code = cause_code
        self.retryable = retryable
        self.core_tool = core_tool
        self.raw_result = dict(raw_result) if isinstance(raw_result, dict) else None
        self.failure_layer = failure_layer
        self.failure_phase = failure_phase
        self.external_error = build_external_tool_error(
            error=message,
            error_code=cause_code,
            failure_layer=failure_layer,
            failure_phase=failure_phase,
            operation_kind=operation_kind,
            tool=core_tool,
            tool_routing_started=tool_routing_started,
            mutation_started=mutation_started,
            committed=committed,
            commit_state=commit_state,
            retryable=retryable,
            checkpoint_recovery_required=(False if mutation_started is False else None),
            temporary_cleanup_required=(False if mutation_started is False else None),
            raw_result=raw_result,
            details=details,
        )


class _UnityMcpToolRejectedError(UnityMcpError):
    """A terminal Core response that must not enter the transport retry loop."""


def _unity_mcp_pre_route_error(
    message: str,
    *,
    cause_code: str,
    core_tool: str,
    failure_phase: str,
    retryable: bool = False,
    details: dict[str, Any] | None = None,
) -> UnityMcpError:
    """Build the one lossless no-mutation error shape for every pre-route refusal."""

    return UnityMcpError(
        message,
        cause_code=cause_code,
        retryable=retryable,
        core_tool=core_tool,
        failure_layer="unity_core_pre_route",
        failure_phase=failure_phase,
        operation_kind="read" if core_tool in READ_ONLY_TOOL_NAMES else "write",
        tool_routing_started=False,
        mutation_started=False,
        committed=False,
        commit_state="not_started",
        details=details,
    )


def main() -> int:
    import vrcforge_runtime_paths as runtime_paths

    parser = argparse.ArgumentParser(
        description="Use an LLM provider and Unity MCP to tune VRChat avatar blendshapes from natural language."
    )
    parser.add_argument(
        "instruction",
        nargs="?",
        help='Natural language expression tweak, e.g. "Open the eyes wider and raise the mouth corners".',
    )
    parser.add_argument("--settings", type=Path, default=runtime_paths.DEFAULT_SETTINGS_PATH, help="Path to settings.json")
    parser.add_argument(
        "--model",
        help="Optional provider model override, e.g. gemini-2.5-flash, deepseek-chat, or claude-opus-4-6.",
    )
    parser.add_argument(
        "--mvp",
        action="store_true",
        help="Run the MVP flow using a local export JSON and mock Unity execution.",
    )
    parser.add_argument(
        "--export-json",
        type=Path,
        help="Read blendshape export data from a local JSON file instead of calling Unity export.",
    )
    parser.add_argument(
        "--skip-export",
        action="store_true",
        help="Skip Unity export and read the configured export JSON path from disk.",
    )
    parser.add_argument(
        "--mock-execute",
        action="store_true",
        help="Skip Unity execution and return a mock success result after generating the Unity apply payload.",
    )
    parser.add_argument(
        "--plan-json",
        type=Path,
        help="Optional local plan JSON file. If provided, live LLM generation is skipped and the plan is validated locally.",
    )
    parser.add_argument(
        "--avatar",
        help="Exact or partial avatar path/name from the export. Required when multiple avatars are present.",
    )
    parser.add_argument(
        "--list-avatars",
        action="store_true",
        help="Export the current scene and print the available avatar paths without running the LLM planner.",
    )
    parser.add_argument(
        "--unity-status",
        action="store_true",
        help="Print the current unity-mcp connection status and exit.",
    )
    parser.add_argument(
        "--list-unity-instances",
        action="store_true",
        help="List Unity instances visible to unity-mcp and exit.",
    )
    parser.add_argument(
        "--min-confidence",
        type=float,
        default=None,
        help="Reject low-confidence planner adjustments unless --allow-low-confidence is used.",
    )
    parser.add_argument(
        "--allow-low-confidence",
        action="store_true",
        help="Allow execution even when some adjustments fall below the confidence threshold.",
    )
    parser.add_argument(
        "--save-plan",
        type=Path,
        help="Optional path to save the validated adjustment plan JSON after local checks pass.",
    )
    parser.add_argument(
        "--save-apply-payload",
        type=Path,
        help="Optional path to save the generated Unity apply payload JSON.",
    )
    parser.add_argument(
        "--save-result",
        type=Path,
        help="Optional path to save the execution result JSON, including mock execution output in MVP mode.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Generate the plan and Unity apply payload without sending it to Unity.")
    parser.add_argument("--print-plan", action="store_true", help="Print the full validated JSON plan.")
    args = parser.parse_args()

    if not args.instruction and not args.list_avatars and not args.plan_json and not args.unity_status and not args.list_unity_instances:
        parser.error("instruction is required unless --list-avatars or --plan-json is used")

    try:
        settings = load_settings(args.settings, gemini_model_override=args.model)
        if args.unity_status:
            print(json.dumps(read_unity_mcp_core_status(settings), ensure_ascii=False, indent=2))
            return 0

        if args.list_unity_instances:
            print(json.dumps(read_unity_mcp_core_status(settings)["instances"], ensure_ascii=False, indent=2))
            return 0

        export_payload, export_source, using_mock_execute = load_export_payload(
            settings=settings,
            export_json_path=args.export_json,
            skip_export=args.skip_export,
            mvp_mode=args.mvp,
            mock_execute=args.mock_execute,
        )

        if args.list_avatars:
            print(render_avatar_list(export_payload))
            return 0

        selected_avatar = resolve_avatar_selection(export_payload, args.avatar)
        planning_payload = build_planning_payload(export_payload, selected_avatar)
        plan = read_plan_json(args.plan_json) if args.plan_json else create_blendshape_plan(settings, planning_payload, args.instruction)
        plan = validate_plan(
            plan=plan,
            export_payload=planning_payload,
            selected_avatar=selected_avatar,
            min_confidence=args.min_confidence if args.min_confidence is not None else settings.min_confidence,
            allow_low_confidence=args.allow_low_confidence,
        )

        if args.save_plan:
            save_plan(args.save_plan, plan)

        if args.print_plan:
            print(json.dumps(plan.model_dump(), indent=2, ensure_ascii=False))

        print(render_preview(selected_avatar, plan, export_source, using_mock_execute))

        apply_payload = render_apply_payload_json(selected_avatar, plan)
        if args.save_apply_payload:
            save_text(args.save_apply_payload, apply_payload)

        if args.dry_run:
            print(apply_payload)
            return 0

        if using_mock_execute:
            result = mock_execute_payload(apply_payload, selected_avatar, export_source)
        else:
            result = apply_blendshape_plan_direct(settings, selected_avatar, plan)

        if args.save_result:
            save_result(args.save_result, result)

        print(render_summary(selected_avatar, plan, result, using_mock_execute))
        return 0
    except RuntimeError as exc:
        print(f"Error: {exc}")
        return 1


def load_settings(
    settings_path: Path,
    gemini_model_override: str | None = None,
    llm_override: dict[str, Any] | None = None,
) -> Settings:
    if not settings_path.exists():
        raise SystemExit(
            f"Missing settings file: {settings_path}\n"
            "Create it from the provided template, configure your provider API key, and try again."
        )

    raw_settings = json.loads(settings_path.read_text(encoding="utf-8-sig"))
    mcp_settings = raw_settings.get("unity_mcp", {})
    path_settings = raw_settings.get("paths", {})
    planning_settings = raw_settings.get("planning", {})

    export_path = Path(path_settings.get("blendshape_export", "Assets/VRCForge/blendshapes_export.json"))
    llm_settings = build_llm_settings(raw_settings, gemini_model_override, llm_override)

    return Settings(
        llm_provider=llm_settings["provider"],
        llm_api_key=llm_settings["api_key"],
        gateway=llm_settings.get("gateway", Gateway()),
        llm_base_url=llm_settings["base_url"],
        llm_model=llm_settings["model"],
        llm_api_key_env=llm_settings["api_key_env"],
        gemini_thinking_level=llm_settings["thinking_level"],
        unity_mcp_command=[],
        unity_mcp_host="127.0.0.1",
        unity_mcp_port=0,
        unity_mcp_instance="project-scoped",
        unity_mcp_retries=int(mcp_settings.get("retries", 3)),
        unity_mcp_retry_backoff_seconds=float(mcp_settings.get("retry_backoff_seconds", 2.0)),
        unity_mcp_timeout_seconds=int(mcp_settings.get("timeout_seconds", 30)),
        export_tool_name=mcp_settings.get("export_tool_name", "vrc_export_blendshapes"),
        execute_tool_name=mcp_settings.get("execute_tool_name", "vrc_apply_blendshapes"),
        export_path=export_path,
        min_confidence=float(planning_settings.get("min_confidence", DEFAULT_MIN_CONFIDENCE)),
        llm_api_type=llm_settings.get("api_type"),
        unity_project_path=str(mcp_settings.get("project_path", "")).strip(),
        chatgpt_fast_mode=llm_settings.get("chatgpt_fast_mode") is True,
    )


def build_llm_settings(
    raw_settings: dict[str, Any],
    model_override: str | None,
    llm_override: dict[str, Any] | None,
) -> dict[str, str | bool | None]:
    llm_settings = dict(raw_settings.get("llm") or {})
    legacy_gemini_settings = dict(raw_settings.get("gemini") or {})
    override = llm_override or {}

    provider = normalize_provider_name(
        override.get("provider")
        or llm_settings.get("provider")
        or legacy_gemini_settings.get("provider")
        or DEFAULT_LLM_PROVIDER
    )
    defaults = get_provider_defaults(provider)
    if provider == "vertexai":
        api_key_env = api_key = ""
    elif provider == "custom":
        api_key_env = ""
        source = override if "provider" in override else llm_settings
        gateway = Gateway.parse(source.get("gateway"))
        api_key = "" if gateway.mode == "none" else str(source.get("api_key") or "").strip()
    elif provider == "chatgpt":
        api_key_env = ""
        api_key = str(override.get("api_key") or llm_settings.get("api_key") or "").strip()
    else:
        api_key_env = str(
            override.get("api_key_env")
            or llm_settings.get("api_key_env")
            or legacy_gemini_settings.get("api_key_env")
            or default_api_key_env_for_provider(provider)
        ).strip()
        api_key = str(
            override.get("api_key")
            or llm_settings.get("api_key")
            or os.environ.get(api_key_env, "")
        ).strip()
    base_url_value = (
        override.get("base_url")
        if "base_url" in override
        else llm_settings.get("base_url", legacy_gemini_settings.get("base_url"))
    )
    model_value = (
        model_override
        or override.get("model")
        or llm_settings.get("model")
        or legacy_gemini_settings.get("model")
        or defaults["model"]
    )
    thinking_level_value = (
        override.get("thinking_level")
        if "thinking_level" in override
        else llm_settings.get("thinking_level", legacy_gemini_settings.get("thinking_level", ""))
    )
    api_type_value = override.get("api_type") if "api_type" in override else llm_settings.get("api_type")
    model = str(model_value).strip() or defaults["model"]

    return {
        "provider": provider,
        "api_key_env": api_key_env,
        **({"gateway": gateway} if provider == "custom" else {}),
        "api_key": api_key,
        "base_url": normalize_base_url(base_url_value, provider, defaults["base_url"]),
        "model": model,
        "thinking_level": str(thinking_level_value or "").strip(),
        "api_type": None if api_type_value is None else str(api_type_value).strip(),
        **({"chatgpt_fast_mode": True} if provider == "chatgpt" and model == override.get("model")
           and override.get("chatgpt_fast_mode") is True else {}),
    }


def get_provider_defaults(provider: str) -> dict[str, str]:
    normalized = normalize_provider_name(provider)
    defaults = {
        "gemini": {"model": DEFAULT_GEMINI_MODEL, "base_url": DEFAULT_GEMINI_BASE_URL},
        "deepseek": {"model": DEFAULT_DEEPSEEK_MODEL, "base_url": DEFAULT_DEEPSEEK_BASE_URL},
        "openai": {"model": DEFAULT_OPENAI_MODEL, "base_url": DEFAULT_OPENAI_BASE_URL},
        "chatgpt": {"model": DEFAULT_CHATGPT_MODEL, "base_url": DEFAULT_CHATGPT_BASE_URL},
        "openrouter": {"model": DEFAULT_OPENROUTER_MODEL, "base_url": DEFAULT_OPENROUTER_BASE_URL},
        "anthropic": {"model": DEFAULT_ANTHROPIC_MODEL, "base_url": ""},
        "ollama": {"model": DEFAULT_OLLAMA_MODEL, "base_url": DEFAULT_OLLAMA_BASE_URL},
        "vertexai": {"model": DEFAULT_VERTEX_AI_MODEL, "base_url": DEFAULT_VERTEX_AI_BASE_URL},
        "custom": {"model": "", "base_url": DEFAULT_CUSTOM_BASE_URL},
    }
    return defaults[normalized]


def default_api_key_env_for_provider(provider: str) -> str:
    return {
        "gemini": "GEMINI_API_KEY",
        "deepseek": "DEEPSEEK_API_KEY",
        "openai": "OPENAI_API_KEY",
        "chatgpt": "",
        "openrouter": "OPENROUTER_API_KEY",
        "anthropic": "ANTHROPIC_API_KEY",
        "ollama": "OLLAMA_API_KEY",
        "vertexai": "GOOGLE_APPLICATION_CREDENTIALS",
        "custom": "LLM_API_KEY",
    }[normalize_provider_name(provider)]


def normalize_provider_name(provider: str | None) -> str:
    normalized = str(provider or DEFAULT_LLM_PROVIDER).strip().lower().replace(" ", "_")
    normalized = PROVIDER_ALIASES.get(normalized, normalized)
    if normalized not in SUPPORTED_LLM_PROVIDERS:
        raise RuntimeError(
            f"Unsupported LLM provider '{provider}'. Supported values: {', '.join(SUPPORTED_LLM_PROVIDERS)}."
        )
    return normalized


def normalize_base_url(base_url: Any, provider: str, default_base_url: str) -> str:
    normalized = normalize_provider_name(provider)
    if normalized in {"anthropic", "gemini"}:
        return ""
    if normalized == "chatgpt":
        return DEFAULT_CHATGPT_BASE_URL

    resolved = str(base_url if base_url is not None else default_base_url).strip()
    if normalized == "vertexai":
        return resolved.rstrip("/")
    return normalize_provider_endpoint(resolved, allow_empty=False)


def provider_requires_api_key(provider: str) -> bool:
    return normalize_provider_name(provider) not in {"ollama", "vertexai"}


def export_blendshapes(settings: Settings, *, renderer_paths: list[str] | None = None) -> dict[str, Any]:
    core_project = str(settings.unity_project_path or "").strip()
    core_descriptor = Path(core_project) / "Library" / "VRCForge" / "mcp-core.json" if core_project else None
    if core_descriptor is not None and core_descriptor.is_file():
        result = invoke_unity_mcp(
            settings,
            settings.export_tool_name,
            {"outputPath": "", "refreshAssets": False, "returnPayloadOnly": True,
             **({"rendererPaths": renderer_paths} if renderer_paths is not None else {})},
        )
        if isinstance(result.payload, dict) and result.payload.get("isError") is True:
            structured = result.payload.get("structuredContent")
            detail = structured.get("error") if isinstance(structured, dict) else None
            message = str(detail or "Unity MCP Core rejected the read-only blendshape inventory.").strip()
            raise UnityMcpError(
                f"Unity MCP Core rejected the read-only blendshape inventory: {message}",
                cause_code=str(structured.get("code") or "unity_core_tool_rejected")
                if isinstance(structured, dict) else "unity_core_tool_rejected",
                core_tool=settings.export_tool_name,
                raw_result=result.payload,
                failure_layer="unity_core_tool",
                failure_phase="blendshape_export",
                operation_kind="read",
                tool_routing_started=True,
                mutation_started=False,
                committed=False,
                commit_state="not_started",
            )
        candidate: Any = result.payload
        for key in ("structuredContent", "data"):
            if isinstance(candidate, dict) and isinstance(candidate.get(key), dict):
                candidate = candidate[key]
        if isinstance(candidate, dict) and isinstance(candidate.get("avatars"), list):
            return candidate
        raise UnityMcpError("Unity MCP Core returned an invalid read-only blendshape inventory.")

    export_params = {"outputPath": settings.export_path.as_posix(), "refreshAssets": True}
    result = invoke_unity_mcp(settings, settings.export_tool_name, export_params)

    export_path = resolve_export_result_path(settings, result)
    if export_path is None:
        raise UnityMcpError(
            "Unity export tool reported success but the export file was not created. "
            f"Checked: {settings.export_path}"
        )

    return json.loads(export_path.read_text(encoding="utf-8"))


def resolve_export_result_path(settings: Settings, result: McpResult) -> Path | None:
    candidates: list[Path] = []
    payload_path = extract_export_path_from_payload(result.payload)
    stdout_path = extract_unity_mcp_output_field(result.stdout, "absoluteOutputPath")

    if payload_path:
        candidates.append(Path(payload_path))
    if stdout_path:
        candidates.append(Path(stdout_path))
    candidates.append(settings.export_path)

    for candidate in candidates:
        if candidate.exists():
            return candidate

    return None


def extract_export_path_from_payload(payload: Any | None) -> str | None:
    if not isinstance(payload, dict):
        return None

    candidate: Any = payload
    visited = set()
    while isinstance(candidate, dict):
        marker = id(candidate)
        if marker in visited:
            break
        visited.add(marker)

        for key in ("absoluteOutputPath", "absolute_output_path", "outputPath", "output_path"):
            value = candidate.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()

        next_candidate = None
        for key in ("data", "result", "payload", "value"):
            if isinstance(candidate.get(key), dict):
                next_candidate = candidate[key]
                break
        if next_candidate is None:
            break
        candidate = next_candidate

    return None


def extract_unity_mcp_output_field(stdout: str, field_name: str) -> str | None:
    prefix = f"{field_name}:"
    for line in stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith(prefix):
            value = stripped[len(prefix):].strip()
            return value or None
    return None


def load_export_payload(
    settings: Settings,
    export_json_path: Path | None,
    skip_export: bool,
    mvp_mode: bool,
    mock_execute: bool,
    renderer_paths: list[str] | None = None,
) -> tuple[dict[str, Any], str, bool]:
    resolved_export_json_path = export_json_path
    using_mock_execute = mock_execute or mvp_mode

    if mvp_mode and resolved_export_json_path is None:
        resolved_export_json_path = DEFAULT_MVP_EXPORT_PATH

    if resolved_export_json_path is not None:
        return read_export_json(resolved_export_json_path), str(resolved_export_json_path), using_mock_execute

    if skip_export:
        return read_export_json(settings.export_path), str(settings.export_path), using_mock_execute

    return export_blendshapes(settings, renderer_paths=renderer_paths), "unity-mcp export", using_mock_execute


def read_export_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise RuntimeError(f"Export JSON file does not exist: {path}")

    return json.loads(path.read_text(encoding="utf-8"))


def render_avatar_list(export_payload: dict[str, Any]) -> str:
    avatars = export_payload.get("avatars") or []
    if not avatars:
        return "No avatars were found in the exported scene."

    lines = ["Available avatars:"]
    for avatar in avatars:
        renderer_count = len(avatar.get("renderers") or [])
        blendshape_count = sum(len(renderer.get("blendshapes") or []) for renderer in avatar.get("renderers") or [])
        lines.append(
            f"- {avatar.get('avatarPath', '<unknown path>')} "
            f"(name={avatar.get('avatarName', '<unknown>')}, scene={avatar.get('sceneName', '<unknown>')}, "
            f"renderers={renderer_count}, blendshapes={blendshape_count})"
        )
    return "\n".join(lines)


def resolve_avatar_selection(export_payload: dict[str, Any], requested_avatar: str | None) -> SelectedAvatar:
    avatars = export_payload.get("avatars") or []
    if not avatars:
        raise RuntimeError("The export JSON did not contain any avatars with blendshapes.")

    if requested_avatar:
        matches = find_avatar_matches(avatars, requested_avatar)
        if len(matches) == 1:
            return to_selected_avatar(matches[0])
        if len(matches) > 1:
            options = "\n".join(f"- {avatar.get('avatarPath', '<unknown path>')}" for avatar in matches)
            raise RuntimeError(
                f"Avatar selector '{requested_avatar}' matched multiple avatars. Be more specific:\n{options}"
            )

        available = "\n".join(f"- {avatar.get('avatarPath', '<unknown path>')}" for avatar in avatars)
        raise RuntimeError(
            f"Avatar selector '{requested_avatar}' did not match any exported avatars.\nAvailable avatars:\n{available}"
        )

    if len(avatars) == 1:
        return to_selected_avatar(avatars[0])

    raise RuntimeError(
        "Multiple avatars were exported from the scene. Re-run with --avatar or --list-avatars to choose one safely."
    )


def find_avatar_matches(avatars: list[dict[str, Any]], requested_avatar: str) -> list[dict[str, Any]]:
    requested = normalize_token(requested_avatar)
    exact_matches = [
        avatar
        for avatar in avatars
        if normalize_token(avatar.get("avatarPath", "")) == requested
        or normalize_token(avatar.get("avatarName", "")) == requested
    ]
    if exact_matches:
        return exact_matches

    return [
        avatar
        for avatar in avatars
        if requested in normalize_token(avatar.get("avatarPath", ""))
        or requested in normalize_token(avatar.get("avatarName", ""))
    ]


def to_selected_avatar(avatar: dict[str, Any]) -> SelectedAvatar:
    renderers = avatar.get("renderers") or []
    blendshape_count = sum(len(renderer.get("blendshapes") or []) for renderer in renderers)
    return SelectedAvatar(
        avatar_name=avatar.get("avatarName", "<unknown>"),
        avatar_path=avatar.get("avatarPath", "<unknown path>"),
        scene_name=avatar.get("sceneName", "<unknown scene>"),
        renderer_count=len(renderers),
        blendshape_count=blendshape_count,
    )


def build_planning_payload(export_payload: dict[str, Any], selected_avatar: SelectedAvatar) -> dict[str, Any]:
    selected_avatar_payload = next(
        avatar
        for avatar in export_payload.get("avatars") or []
        if avatar.get("avatarPath") == selected_avatar.avatar_path
    )
    renderers = selected_avatar_payload.get("renderers") or []
    blendshape_count = sum(len(renderer.get("blendshapes") or []) for renderer in renderers)

    return {
        "generatedAtUtc": export_payload.get("generatedAtUtc"),
        "unityProject": export_payload.get("unityProject"),
        "scenes": [selected_avatar.scene_name],
        "summary": {
            "avatarCount": 1,
            "rendererCount": len(renderers),
            "blendshapeCount": blendshape_count,
        },
        "avatars": [selected_avatar_payload],
    }


FACE_BLENDSHAPE_TERMS = (
    "eye",
    "eyelid",
    "blink",
    "pupil",
    "iris",
    "hitomi",
    "brow",
    "eyebrow",
    "mouth",
    "lip",
    "smile",
    "jaw",
    "chin",
    "cheek",
    "face",
    "morph",
    "nose",
    "tongue",
    "tooth",
    "teeth",
    "fang",
    "giza",
    "ear",
    "まばたき",
    "瞳",
    "目",
    "眉",
    "口",
    "唇",
    "顎",
    "頬",
    "顔",
    "鼻",
    "舌",
    "歯",
    "耳",
)

NON_FACE_BLENDSHAPE_TERMS = (
    "breast",
    "bust",
    "chest",
    "waist",
    "hip",
    "hips",
    "butt",
    "leg",
    "arm",
    "hand",
    "foot",
    "feet",
    "body size",
    "shoulder",
    "elbow",
    "knee",
    "thigh",
    "belly",
    "navel",
    "nipple",
    "panty",
    "pants",
    "orifice",
    "genital",
    "shrink",
    "back-",
    "adjust",
    "ribbon",
    "earring",
    "necklace",
    "accessory",
    "hair",
    "ahoge",
    "bang",
    "cloth",
    "clothing",
    "outfit",
    "dress",
    "skirt",
    "sleeve",
    "shoe",
    "sock",
    "tail",
    "wing",
    "胸",
    "腰",
    "尻",
    "肩",
    "膝",
    "腹",
    "臍",
    "脚",
    "腕",
    "手",
    "足",
    "髪",
    "髮",
    "毛",
    "服",
    "衣",
    "裙",
    "靴",
    "尾",
    "調整",
)

FACE_RENDERER_CONTEXT_TERMS = (
    "body",
    "face",
    "head",
    "atama",
    "avatar",
    "facial",
    "顔",
    "頭",
)

NON_FACE_RENDERER_CONTEXT_TERMS = (
    "costume",
    "cloth",
    "clothing",
    "outfit",
    "shirt",
    "shorts",
    "skirt",
    "shoe",
    "socks",
    "hair",
    "ahoge",
    "accessory",
    "bracelet",
    "ribbon",
    "earring",
    "tail",
    "wing",
    "服",
    "衣",
    "裙",
    "靴",
    "髪",
    "髮",
    "毛",
)

VISEME_BLENDSHAPE_NAMES = (
    "aa",
    "ih",
    "ou",
    "ee",
    "oh",
    "ch",
    "dd",
    "e",
    "ff",
    "kk",
    "nn",
    "pp",
    "rr",
    "sil",
    "ss",
    "th",
)

FACIAL_TRACKING_BLENDSHAPE_TERMS = (
    "vrc.",
    "vrc_",
    "viseme",
    "lipsync",
    "lip_sync",
    "face_tracking",
    "facetracking",
    "tracking",
    "arkit",
    "blink",
    "looking_",
    "look_up",
    "look_down",
    "look_left",
    "look_right",
)

ARKIT_TRACKING_COMPACT_NAMES = (
    "eyeblinkleft",
    "eyeblinkright",
    "eyelookdownleft",
    "eyelookdownright",
    "eyelookinleft",
    "eyelookinright",
    "eyelookoutleft",
    "eyelookoutright",
    "eyelookupleft",
    "eyelookupright",
    "jawforward",
    "jawleft",
    "jawright",
    "jawopen",
    "mouthclose",
    "mouthfunnel",
    "mouthpucker",
    "mouthleft",
    "mouthright",
    "mouthsmileleft",
    "mouthsmileright",
    "mouthfrownleft",
    "mouthfrownright",
    "mouthdimpleleft",
    "mouthdimpleright",
    "mouthstretchleft",
    "mouthstretchright",
    "mouthrolllower",
    "mouthrollupper",
    "mouthshruglower",
    "mouthshrugupper",
    "mouthpressleft",
    "mouthpressright",
    "mouthlowerdownleft",
    "mouthlowerdownright",
    "mouthupperupleft",
    "mouthupperupright",
    "browdownleft",
    "browdownright",
    "browinnerup",
    "browouterupleft",
    "browouterupright",
    "cheekpuff",
    "cheeksquintleft",
    "cheeksquintright",
    "nosesneerleft",
    "nosesneerright",
    "tongueout",
)

_BLENDSHAPE_SECTION_MARKER = re.compile(r"^[-=_]{2,}\s*(.*?)\s*[-=_]{2,}$")
_STATIC_SHAPE_TERMS = (
    "option", "morph", "shape", "contour", "size", "wide", "narrow", "big", "small",
    "long", "short", "thick", "thin", "horizontal", "vertical", "position", "angle",
)
_FACIAL_EXPRESSION_TERMS = (
    "close", "open", "joy", "happy", "anger", "angry", "sad", "surpris", "smile", "frown",
    "wink", "grimace", "pleasure", "tear", "sweat", "dead", "nervous", "unwilling", "sexy",
    "expression", "bikkuri", "doya", "guruguru",
)


def parse_blendshape_section_marker(name: str) -> str | None:
    """Return an authored section heading embedded between separator characters."""
    match = _BLENDSHAPE_SECTION_MARKER.fullmatch(str(name or "").strip())
    return match.group(1).strip() if match and match.group(1).strip() else None


def classify_face_blendshape_usage(
    renderer: dict[str, Any],
    blendshape: dict[str, Any],
    author_section: str | None = None,
    avatar_path: str | None = None,
) -> dict[str, str]:
    """Classify sculpt candidates conservatively; preserve ambiguous rows for explicit review."""
    name = str(blendshape.get("name") or "")
    normalized_name = name.casefold().replace("-", "_").replace(".", "_")
    section = str(author_section or "").casefold().replace("_", " ").strip()

    if parse_blendshape_section_marker(name):
        return {
            "usageCategory": "section_marker",
            "classificationSource": "blendshape_name_separator",
            "classificationConfidence": "high",
            "classificationReason": "This is an authored section label, not an editable face sculpt candidate.",
        }
    if is_facial_tracking_blendshape_name(normalized_name):
        return {
            "usageCategory": "tracking",
            "classificationSource": "blendshape_name_tracking_rule",
            "classificationConfidence": "high",
            "classificationReason": "The name matches a known VRC/viseme/face-tracking naming pattern.",
        }
    if not is_face_related_blendshape(renderer, blendshape, avatar_path=avatar_path):
        return {
            "usageCategory": "non_face",
            "classificationSource": "existing_face_relevance_filter",
            "classificationConfidence": "high",
            "classificationReason": "The existing face relevance filter does not identify this as a face blendshape.",
        }

    if any(term in section for term in ("expression", "mmd", "viseme", "tracking")):
        return {
            "usageCategory": "expression",
            "classificationSource": "author_section",
            "classificationConfidence": "high",
            "classificationReason": f"The authored section '{author_section}' identifies expression or tracking controls.",
        }
    if any(term in normalized_name for term in _FACIAL_EXPRESSION_TERMS):
        return {
            "usageCategory": "expression",
            "classificationSource": "blendshape_name_expression_rule",
            "classificationConfidence": "medium",
            "classificationReason": "The name indicates a posed facial expression; review the exact mesh if this seems wrong.",
        }

    has_shape_language = any(term in normalized_name for term in _STATIC_SHAPE_TERMS)
    has_shape_section = any(term in section for term in ("option", "morph", "shape", "oral cavity"))
    if has_shape_language and has_shape_section:
        return {
            "usageCategory": "static_shape",
            "classificationSource": "author_section_and_blendshape_name",
            "classificationConfidence": "medium",
            "classificationReason": f"The authored section '{author_section}' and the name both suggest an anatomical or shape adjustment.",
        }

    return {
        "usageCategory": "unknown",
        "classificationSource": "insufficient_name_or_section_evidence",
        "classificationConfidence": "low",
        "classificationReason": "The available name and authored section do not establish whether this is sculpting or expression control.",
    }


def filter_planning_payload_to_face_blendshapes(
    export_payload: dict[str, Any], *, scope: str = "face",
) -> dict[str, Any]:
    filtered_avatars: list[dict[str, Any]] = []
    renderer_count = 0
    blendshape_count = 0

    for avatar in export_payload.get("avatars") or []:
        filtered_renderers: list[dict[str, Any]] = []
        avatar_path = avatar.get("avatarPath") or ""
        for renderer in avatar.get("renderers") or []:
            filtered_blendshapes = []
            author_section = None
            for blendshape in renderer.get("blendshapes") or []:
                if scope in {"face_static", "face_unknown"}:
                    marker = parse_blendshape_section_marker(blendshape.get("name", ""))
                    if marker:
                        author_section = marker
                        continue
                    category = classify_face_blendshape_usage(
                        renderer, blendshape, author_section,
                        avatar_path=avatar_path,
                    )["usageCategory"]
                    wanted = "static_shape" if scope == "face_static" else "unknown"
                    if category != wanted:
                        continue
                elif not is_face_related_blendshape(renderer, blendshape, avatar_path=avatar_path):
                    continue
                filtered_blendshapes.append(blendshape)
            if not filtered_blendshapes:
                continue

            renderer_copy = dict(renderer)
            renderer_copy["blendshapes"] = filtered_blendshapes
            renderer_copy["blendshapeCount"] = len(filtered_blendshapes)
            filtered_renderers.append(renderer_copy)
            blendshape_count += len(filtered_blendshapes)

        if filtered_renderers:
            avatar_copy = dict(avatar)
            avatar_copy["renderers"] = filtered_renderers
            filtered_avatars.append(avatar_copy)
            renderer_count += len(filtered_renderers)

    payload = dict(export_payload)
    payload["avatars"] = filtered_avatars
    summary = dict(payload.get("summary") or {})
    summary["avatarCount"] = len(filtered_avatars)
    summary["rendererCount"] = renderer_count
    summary["blendshapeCount"] = blendshape_count
    payload["summary"] = summary
    payload["planningFilter"] = {
        "scope": scope if scope in {"face_static", "face_unknown"} else "face",
        "note": (
            "Only classified static sculpt candidates are exposed; ambiguous shapes require explicit face_unknown review."
            if scope == "face_static" else
            "Only ambiguous face candidates explicitly requested for review are exposed."
            if scope == "face_unknown" else
            "Only face-related blendshapes are exposed to the natural-language face editor."
        ),
    }
    return payload


def is_face_related_blendshape(
    renderer: dict[str, Any], blendshape: dict[str, Any], *, avatar_path: str | None = None,
) -> bool:
    name_text = str(blendshape.get("name") or "").lower()
    renderer_path = str(renderer.get("relativeRendererPath") or renderer.get("rendererPath") or "")
    if not renderer.get("relativeRendererPath") and avatar_path:
        normalized_avatar_path = avatar_path.replace("\\", "/").rstrip("/")
        normalized_renderer_path = renderer_path.replace("\\", "/")
        if normalized_renderer_path.startswith(normalized_avatar_path + "/"):
            renderer_path = normalized_renderer_path[len(normalized_avatar_path) + 1:]
    context_text = " ".join(
        str(value or "")
        for value in (
            renderer.get("rendererName"),
            renderer_path,
            renderer.get("meshName"),
        )
    ).lower()
    renderer_name = str(renderer.get("rendererName") or "").lower()
    renderer_leaf = context_text.replace("\\", "/").split("/")[-1].strip()

    if is_facial_tracking_blendshape_name(name_text):
        return False

    if any(term in name_text for term in NON_FACE_BLENDSHAPE_TERMS):
        return False

    renderer_is_face_candidate = (
        not any(term in context_text for term in NON_FACE_RENDERER_CONTEXT_TERMS)
        and (
            renderer_name in {"body", "face", "head", "headmesh", "facemesh", "atama"}
            or renderer_leaf in {"body", "face", "head", "headmesh", "facemesh", "atama"}
            or any(term in context_text for term in ("face", "headmesh", "facemesh", "facial", "顔"))
        )
    )

    if renderer_is_face_candidate and any(term in name_text for term in FACE_BLENDSHAPE_TERMS):
        return True

    if any(term in context_text for term in FACE_RENDERER_CONTEXT_TERMS):
        return renderer_is_face_candidate and not any(term in context_text for term in NON_FACE_BLENDSHAPE_TERMS)

    return False


def is_facial_tracking_blendshape_name(name_text: str) -> bool:
    normalized = name_text.replace("\\", "/").replace("-", "_").replace(".", "_")
    compact = "".join(ch for ch in normalized if ch.isalnum())
    tokens = [token for token in normalized.split("_") if token]
    if any(term in normalized for term in FACIAL_TRACKING_BLENDSHAPE_TERMS):
        return True
    if "vrc" in tokens and "v" in tokens:
        return True
    if normalized.startswith("vrc_v_"):
        return True
    return (
        normalized in VISEME_BLENDSHAPE_NAMES
        or normalized.startswith("vrc.v_")
        or compact in ARKIT_TRACKING_COMPACT_NAMES
    )


def create_blendshape_plan(
    settings: Settings,
    export_payload: dict[str, Any],
    instruction: str,
    reference_image_path: str | Path | None = None,
    reference_image_paths: Sequence[str | Path] | None = None,
    reference_image_labels: Sequence[str] | None = None,
) -> BlendshapePlan:
    if provider_requires_api_key(settings.llm_provider) and not settings.llm_api_key and not (
        settings.llm_provider == "custom" and settings.gateway.mode == "none"
    ):
        provider_name = provider_display_name(settings.llm_provider)
        raise RuntimeError(
            f"{provider_name} API key is empty. Set {settings.llm_api_key_env} or use --plan-json for a local MVP run."
        )

    image_paths = normalize_reference_image_paths(reference_image_path, reference_image_paths)
    prompt = build_planner_prompt(
        export_payload,
        instruction,
        has_reference_image=bool(image_paths),
        reference_image_count=len(image_paths),
        reference_image_labels=reference_image_labels,
    )

    raw_response_text = request_llm_plan(settings, prompt, reference_image_paths=image_paths)
    raw_json = extract_json_block(raw_response_text)
    if not raw_json:
        raise RuntimeError(
            f"{provider_display_name(settings.llm_provider)} returned an empty response while generating the blendshape plan."
        )

    try:
        return filter_plan_by_instruction_relevance(
            BlendshapePlan.model_validate(json.loads(raw_json)),
            instruction,
        )
    except (json.JSONDecodeError, ValidationError) as exc:
        raise RuntimeError(
            f"{provider_display_name(settings.llm_provider)} returned invalid blendshape JSON:\n{raw_response_text}"
        ) from exc


def create_material_tuning_plan(
    settings: Settings,
    material_inventory: dict[str, Any],
    instruction: str,
    reference_image_path: str | Path | None = None,
    reference_image_paths: Sequence[str | Path] | None = None,
    reference_image_labels: Sequence[str] | None = None,
) -> dict[str, Any]:
    if provider_requires_api_key(settings.llm_provider) and not settings.llm_api_key and not (
        settings.llm_provider == "custom" and settings.gateway.mode == "none"
    ):
        provider_name = provider_display_name(settings.llm_provider)
        raise RuntimeError(
            f"{provider_name} API key is empty. Save a provider config before generating a shader tuning plan."
        )

    image_paths = normalize_reference_image_paths(reference_image_path, reference_image_paths)
    prompt = build_material_tuning_prompt(
        material_inventory=material_inventory,
        instruction=instruction,
        has_reference_image=bool(image_paths),
        reference_image_count=len(image_paths),
        reference_image_labels=reference_image_labels,
    )
    raw_response_text = request_llm_plan(settings, prompt, reference_image_paths=image_paths)
    raw_json = extract_json_block(raw_response_text)
    if not raw_json:
        raise RuntimeError(
            f"{provider_display_name(settings.llm_provider)} returned an empty response while generating the material tuning plan."
        )

    try:
        payload = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"{provider_display_name(settings.llm_provider)} returned invalid material tuning JSON:\n{raw_response_text}"
        ) from exc

    if not isinstance(payload, dict):
        raise RuntimeError("Material tuning response must be a JSON object.")

    payload.setdefault("type", "vision_assisted_material_tuning_plan" if image_paths else "material_tuning_plan")
    payload.setdefault("version", "0.2")
    payload.setdefault("summary", "")
    payload.setdefault("warnings", [])
    payload.setdefault("changes", [])
    return payload


def build_material_tuning_prompt(
    material_inventory: dict[str, Any],
    instruction: str,
    has_reference_image: bool = False,
    reference_image_count: int = 0,
    reference_image_labels: Sequence[str] | None = None,
) -> str:
    schema = {
        "type": "material_tuning_plan",
        "version": "0.2",
        "summary": "Make skin softer and eyes glossier.",
        "visual_analysis": {
            "summary": "Only include in Vision-assisted mode.",
            "detected_issues": ["skin shadow is too harsh"],
        },
        "changes": [
            {
                "material_id": "mat_001",
                "material_name": "Face_Skin",
                "shader_family": "lilToon",
                "category": "skin",
                "semantic_property": "shade_color",
                "before": "#D18A7AFF",
                "after": "#E2A295FF",
                "reason": "Soften skin shadow.",
                "confidence": 0.9,
            }
        ],
        "warnings": ["Only whitelisted semantic material properties will be applied."],
    }

    image_note = ""
    if has_reference_image:
        labels = [str(label) for label in (reference_image_labels or []) if str(label).strip()]
        label_text = "\n".join(f"- Image {index + 1}: {label}" for index, label in enumerate(labels))
        if not label_text:
            label_text = f"- {reference_image_count or 1} reference image(s) attached."
        image_note = (
            f"{reference_image_count or 1} image(s) are attached in this same request.\n"
            f"{label_text}\n"
            "Use source/current images as the current look and target/reference images as the desired style. "
            "Only translate visible material style cues into editable semantic material parameters.\n\n"
        )

    return (
        "You are a VRChat avatar material tuning assistant.\n"
        "Task: use the safe material inventory snapshot and the user's instruction to return a JSON-only material tuning plan.\n"
        "Rules:\n"
        "1. Output JSON only. Do not output Markdown.\n"
        "2. Only target material_id values that exist in the inventory.\n"
        "3. Only target shader_family values lilToon or Poiyomi. Unsupported shaders must not be edited.\n"
        "4. Only use semantic_property values listed inside each material's supported_properties object.\n"
        "5. Do not invent real shader property names such as _Color or _Smoothness. Use semantic properties only.\n"
        "6. Do not propose texture edits, shader replacement, render queue changes, stencil changes, culling changes, blend mode changes, or mesh edits.\n"
        "7. Prefer small conservative changes. Usually 2 to 10 edits is enough.\n"
        "8. For color values, use #RRGGBB or #RRGGBBAA strings. For numeric values, use floats in the supported semantic range.\n"
        "9. If no safe edit is available, return an empty changes array and explain why in warnings.\n\n"
        f"{image_note}"
        f"Output JSON shape example: {json.dumps(schema, ensure_ascii=False)}\n\n"
        f"User instruction, authoritative: {instruction}\n\n"
        f"Safe material inventory snapshot:\n{json.dumps(material_inventory, ensure_ascii=False, indent=2)}"
    )


def create_shader_visual_review(
    settings: Settings,
    goal: str,
    before_image_paths: Sequence[str | Path],
    after_image_paths: Sequence[str | Path],
) -> dict[str, Any]:
    image_paths = [*normalize_reference_image_paths(reference_image_paths=before_image_paths), *normalize_reference_image_paths(reference_image_paths=after_image_paths)]
    if not image_paths:
        raise RuntimeError("Shader visual review requires at least one before or after screenshot.")

    labels = [
        *[f"Before screenshot {index + 1}" for index, _ in enumerate(before_image_paths or [])],
        *[f"After screenshot {index + 1}" for index, _ in enumerate(after_image_paths or [])],
    ]
    prompt = build_shader_visual_review_prompt(goal, len(before_image_paths or []), len(after_image_paths or []), labels)
    raw_response_text = request_llm_plan(settings, prompt, reference_image_paths=image_paths)
    raw_json = extract_json_block(raw_response_text)
    if not raw_json:
        raise RuntimeError(
            f"{provider_display_name(settings.llm_provider)} returned an empty response while reviewing shader tuning."
        )

    try:
        payload = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"{provider_display_name(settings.llm_provider)} returned invalid shader review JSON:\n{raw_response_text}"
        ) from exc

    if not isinstance(payload, dict):
        raise RuntimeError("Shader visual review response must be a JSON object.")

    payload.setdefault("type", "shader_visual_review")
    payload.setdefault("version", "0.2")
    payload.setdefault("goal", goal)
    payload.setdefault("improved", False)
    payload.setdefault("remaining_issues", [])
    payload.setdefault("suggested_next_steps", [])
    return payload


def build_shader_visual_review_prompt(goal: str, before_count: int, after_count: int, labels: Sequence[str]) -> str:
    schema = {
        "type": "shader_visual_review",
        "version": "0.2",
        "goal": goal,
        "result_summary": "The skin appears softer and the eyes are slightly brighter.",
        "improved": True,
        "remaining_issues": ["eye highlight could still be stronger"],
        "suggested_next_steps": ["increase eye highlight slightly if desired"],
    }
    label_text = "\n".join(f"- Image {index + 1}: {label}" for index, label in enumerate(labels))
    return (
        "You are reviewing a user-controlled VRChat avatar shader/material tuning result.\n"
        "Compare the before screenshot(s) and after screenshot(s) against the user's goal.\n"
        "Return advisory JSON only. Do not suggest automatic execution and do not output Markdown.\n"
        "Focus on visible material appearance such as skin softness, shadows, shine, eye gloss, hair highlights, and outfit material feel.\n"
        f"Before image count: {before_count}. After image count: {after_count}.\n"
        f"{label_text}\n\n"
        f"Output JSON shape example: {json.dumps(schema, ensure_ascii=False)}\n\n"
        f"User goal: {goal}"
    )


def filter_plan_by_instruction_relevance(plan: BlendshapePlan, instruction: str) -> BlendshapePlan:
    allowed_categories = infer_instruction_categories(instruction)
    if not allowed_categories:
        return plan

    kept: list[BlendshapeAdjustment] = []
    dropped: list[BlendshapeAdjustment] = []
    for adjustment in plan.adjustments:
        adjustment_categories = infer_adjustment_categories(adjustment)
        if adjustment_categories and adjustment_categories.isdisjoint(allowed_categories):
            dropped.append(adjustment)
        else:
            kept.append(adjustment)

    if not dropped:
        return plan

    warnings = list(plan.warnings)
    dropped_names = ", ".join(f"{item.renderer_path}::{item.blendshape_name}" for item in dropped[:8])
    warnings.append(
        "Dropped unrelated planner adjustments before Unity execution because they did not match the user instruction: "
        + dropped_names
    )
    if not kept:
        warnings.append("No instruction-relevant blendshape adjustments remained after safety filtering.")

    return BlendshapePlan(summary=plan.summary, warnings=warnings, adjustments=kept)


def infer_instruction_categories(instruction: str) -> set[str]:
    text = str(instruction or "").lower()
    categories: set[str] = set()

    def has_any(terms: tuple[str, ...]) -> bool:
        return any(term in text for term in terms)

    if has_any(("eye", "眼", "眯", "睁", "瞳", "目", "blink")):
        categories.add("eye")
    if has_any(("brow", "眉")):
        categories.add("brow")
    if has_any(("mouth", "lip", "smile", "嘴", "口", "唇", "笑")):
        categories.add("mouth")
    if has_any(("face", "jaw", "chin", "cheek", "脸", "下巴", "下颚", "脸颊", "圆", "瘦", "捏脸")):
        categories.add("face")
    if has_any(("tooth", "teeth", "fang", "giza", "牙", "齿")):
        categories.add("teeth")
    if has_any(("hair", "ahoge", "头发", "呆毛", "刘海", "发型", "髪", "髮")):
        categories.add("hair")
    if has_any(("breast", "bust", "chest", "body", "胸", "身材", "身体", "体型")):
        categories.add("body")
    if has_any(("cloth", "clothing", "outfit", "衣", "裙", "鞋", "帽", "配饰")):
        categories.add("clothing")
    if has_any(("expression", "表情", "温柔", "可爱", "柔和", "自然")):
        categories.update({"eye", "brow", "mouth", "face"})

    return categories


def infer_adjustment_categories(adjustment: BlendshapeAdjustment) -> set[str]:
    text = " ".join(
        (
            adjustment.renderer_path,
            adjustment.blendshape_name,
            adjustment.reason,
        )
    ).lower()
    categories: set[str] = set()

    def has_any(terms: tuple[str, ...]) -> bool:
        return any(term in text for term in terms)

    if has_any(("eye", "pupil", "iris", "blink", "tare", "tsuri", "まばたき", "瞳", "目")):
        categories.add("eye")
    if has_any(("brow", "eyebrow", "眉")):
        categories.add("brow")
    if has_any(("mouth", "lip", "smile", "口", "唇")):
        categories.add("mouth")
    if has_any(("jaw", "chin", "cheek", "face", "morph", "round", "narrow", "顎")):
        categories.add("face")
    if has_any(("tooth", "teeth", "fang", "giza", "牙", "齿")):
        categories.add("teeth")
        categories.discard("mouth")
    if has_any(("hair", "ahoge", "髪", "髮", "head")):
        categories.add("hair")
    if has_any(("breast", "bust", "chest", "body size", "胸")):
        categories.add("body")
    if has_any(("cloth", "clothing", "outfit", "dress", "skirt", "衣", "服", "裙", "靴", "shoe")):
        categories.add("clothing")

    return categories


def request_llm_plan(
    settings: Settings,
    prompt: str,
    reference_image_path: str | Path | None = None,
    reference_image_paths: Sequence[str | Path] | None = None,
) -> str:
    return request_llm_plan_with_metadata(
        settings,
        prompt,
        reference_image_path=reference_image_path,
        reference_image_paths=reference_image_paths,
    ).text


def request_llm_plan_with_metadata(
    settings: Settings,
    prompt: str,
    reference_image_path: str | Path | None = None,
    reference_image_paths: Sequence[str | Path] | None = None,
    stream_callback: Callable[[str], None] | None = None,
    cancel_event: Any | None = None,
    stream_activity_callback: Callable[[dict[str, Any]], None] | None = None,
    native_messages: Sequence[Mapping[str, Any]] | None = None,
    native_tools: Sequence[Mapping[str, Any]] | None = None,
    session_id: str = "",
    native_turn_state: dict[str, str] | None = None,
) -> LlmPlanResponse:
    provider = normalize_provider_name(settings.llm_provider)
    if provider != "chatgpt" and (native_messages is not None or native_tools is not None):
        explicit_protocol = str(getattr(settings, "llm_api_type", "") or "").strip().lower()
        native_route = explicit_protocol == "chat_completions" or explicit_protocol == "responses"
        native_route = native_route or (provider in {"anthropic", "deepseek", "custom"} and explicit_protocol == "messages")
        native_route = native_route or (provider in {"gemini", "vertexai", "custom"} and explicit_protocol == "generate_content")
        if not native_route and explicit_protocol != "auto":
            raise ValueError("Native messages/tools require an explicit chat_completions, messages, generate_content, or supported Responses protocol.")
    requested_api_type, resolved_api_type = normalize_provider_api_type(
        provider, settings.llm_model, getattr(settings, "llm_api_type", None)
    )
    if native_messages is not None or native_tools is not None:
        native_chat_route = requested_api_type == "chat_completions"
        native_responses_route = resolved_api_type == "responses" and requested_api_type == "responses"
        native_messages_route = requested_api_type == "messages" and provider in {"anthropic", "deepseek", "custom"}
        native_gemini_route = requested_api_type == "generate_content" and provider in {"gemini", "vertexai", "custom"}
        if requested_api_type != "auto" and not (native_chat_route or native_responses_route or native_messages_route or native_gemini_route):
            raise ValueError("Native messages/tools require an explicit chat_completions, messages, generate_content, or Responses protocol.")
        if requested_api_type != "auto" and not native_responses_route and any(
            isinstance(message, Mapping) and "responses_output" in message
            for message in (native_messages or ())
        ):
            raise ValueError("ChatGPT Responses history cannot be sent through a legacy chat route.")
    native_auto = requested_api_type == "auto" and (native_messages is not None or native_tools is not None)
    negotiated_api_type = requested_api_type
    if native_auto:
        # Once a native receipt exists its protocol owns replay, including after
        # session recovery. The transient state also covers empty length receipts.
        selected = (native_turn_state or {}).get("protocol") or next((
            message["provider_protocol"] for message in reversed(native_messages or ())
            if message.get("role") == "assistant" and message.get("provider_protocol")
        ), "")
        if selected:
            negotiated_api_type = selected
    image_paths = normalize_reference_image_paths(reference_image_path, reference_image_paths)
    def dispatch(
        candidate: ProviderProtocolCandidate,
        candidate_stream_callback: Callable[[str], None] | None,
    ) -> LlmPlanResponse:
        candidate_settings = replace(
            settings,
            llm_provider=candidate.provider,
            llm_model=candidate.model,
            llm_api_type=candidate.api_type,
            llm_base_url=endpoint_for_protocol(settings.llm_base_url, candidate.api_type, provider="custom")
            if candidate.provider == "custom" and candidate.api_type in {"responses", "chat_completions"}
            else settings.llm_base_url,
        )
        if candidate.api_type != "responses" and any("responses_output" in message for message in (native_messages or ())):
            raise ValueError("ChatGPT Responses history cannot be sent through a legacy chat route.")
        try:
            response = _request_llm_protocol_with_metadata(
                candidate_settings,
                candidate.api_type,
                prompt,
                image_paths,
                candidate_stream_callback,
                cancel_event,
                stream_activity_callback,
                native_messages,
                native_tools,
                session_id,
                native_turn_state,
            )

        except ProviderNativeToolRejection as exc:
            if native_auto:
                exc.rejected_native_receipt["provider_protocol"] = candidate.api_type
                if native_turn_state is not None:
                    native_turn_state["protocol"] = candidate.api_type
            raise
        if native_auto:
            if response.assistant_message:
                response.assistant_message["provider_protocol"] = candidate.api_type
            if native_turn_state is not None:
                native_turn_state["protocol"] = candidate.api_type
        return response

    try:
        return execute_provider_protocol_negotiation(
            provider=provider,
            model=settings.llm_model,
            requested_api_type=negotiated_api_type,
            dispatch=dispatch,
            stream_callback=stream_callback,
        )
    except (ChatGPTResponseError, ProviderResponseError) as exc:
        exc.provider_usage = extract_llm_token_usage({"usage": exc.usage}, settings, source=f"{provider}-responses")
        raise


def _request_llm_protocol_with_metadata(
    settings: Settings,
    api_type: str,
    prompt: str,
    image_paths: Sequence[str | Path],
    stream_callback: Callable[[str], None] | None,
    cancel_event: Any | None = None,
    stream_activity_callback: Callable[[dict[str, Any]], None] | None = None,
    native_messages: Sequence[Mapping[str, Any]] | None = None,
    native_tools: Sequence[Mapping[str, Any]] | None = None,
    session_id: str = "",
    native_turn_state: dict[str, str] | None = None,
) -> LlmPlanResponse:
    if api_type == "responses":
        return request_responses_plan_with_metadata(
            settings,
            prompt,
            reference_image_paths=image_paths,
            stream_callback=stream_callback,
            cancel_event=cancel_event,
            stream_activity_callback=stream_activity_callback,
            native_messages=native_messages,
            native_tools=native_tools,
            session_id=session_id,
            native_turn_state=native_turn_state,
        )
    if api_type == "generate_content":
        if normalize_provider_name(settings.llm_provider) == "vertexai":
            return request_vertex_ai_plan_with_metadata(
                settings, prompt, reference_image_paths=image_paths, stream_callback=stream_callback,
                cancel_event=cancel_event, stream_activity_callback=stream_activity_callback,
                native_messages=native_messages, native_tools=native_tools,
            )
        return request_gemini_plan_with_metadata(
            settings, prompt, reference_image_paths=image_paths, stream_callback=stream_callback,
            cancel_event=cancel_event, stream_activity_callback=stream_activity_callback,
            native_messages=native_messages, native_tools=native_tools,
        )
    if api_type == "messages":
        return request_anthropic_plan_with_metadata(
            settings, prompt, reference_image_paths=image_paths, stream_callback=stream_callback,
            cancel_event=cancel_event, stream_activity_callback=stream_activity_callback,
            native_messages=native_messages, native_tools=native_tools,
        )
    return request_openai_compatible_plan_with_metadata(
        settings, prompt, reference_image_paths=image_paths, stream_callback=stream_callback,
        cancel_event=cancel_event,
        stream_activity_callback=stream_activity_callback,
        native_messages=native_messages,
        native_tools=native_tools,
    )


def request_responses_plan_with_metadata(
    settings: Settings,
    prompt: str,
    reference_image_paths: Sequence[str | Path] | None = None,
    stream_callback: Callable[[str], None] | None = None,
    client_factory: Callable[..., Any] | None = None,
    cancel_event: Any | None = None,
    stream_activity_callback: Callable[[dict[str, Any]], None] | None = None,
    native_messages: Sequence[Mapping[str, Any]] | None = None,
    native_tools: Sequence[Mapping[str, Any]] | None = None,
    session_id: str = "",
    native_turn_state: dict[str, str] | None = None,
) -> LlmPlanResponse:
    """Use one configured Responses endpoint without executing returned calls."""

    image_paths = normalize_reference_image_paths(reference_image_paths=reference_image_paths)
    provider = normalize_provider_name(settings.llm_provider)
    native_requested = native_messages is not None or native_tools is not None
    if provider == "chatgpt" or native_requested:
        adapter_type = (
            ChatGPTResponsesAdapter if provider == "chatgpt"
            else DeepSeekResponsesAdapter if provider == "deepseek"
            else OpenAIResponsesAdapter
        )
        adapter = adapter_type(
            api_key=settings.llm_api_key,
            base_url=settings.llm_base_url,
            client_factory=client_factory,
            **({"gateway": settings.gateway} if provider == "custom" else {}),
            **(
                {"session_id": session_id, "native_turn_state": native_turn_state,
                 **({"fast_mode": True} if settings.chatgpt_fast_mode else {})}
                if provider == "chatgpt" else _llm_sdk_retry_kwargs(settings)
            ),
        )
        source = f"{provider}-responses"
        if native_requested:
            if image_paths:
                raise RuntimeError("Native Responses requests do not accept local reference image paths.")
            native_response = adapter.send_native_request(
                model=settings.llm_model,
                messages=native_messages or (),
                tools=native_tools or (),
                stream_callback=stream_callback,
                cancel_event=cancel_event,
                stream_activity_callback=stream_activity_callback,
                reasoning_effort=_responses_reasoning_effort(settings),
                **{"max_output_tokens": llm_max_output_tokens(settings)},
            )
            parsed = _native_chat_response(
                settings,
                {
                    "choices": [{
                        "message": native_response.assistant_message,
                        "finish_reason": native_response.finish_reason,
                    }],
                    "usage": native_response.usage,
                },
                source=source,
                response_model=native_response.model,
            )
            parsed.reasoning = extract_llm_reasoning_trace(
                {"output": [{"type": "reasoning", "summary": summary} for summary in native_response.reasoning_summary]},
                settings,
                source=source,
            )
            parsed.finish_reason = native_response.finish_reason
            parsed.truncation = dict(native_response.truncation or {})
            return parsed
        response = adapter.send_request(
            ProviderRuntimeRequest(
                model=settings.llm_model,
                prompt=prompt,
                instructions=llm_system_instruction(settings),
                reasoning_effort=_responses_reasoning_effort(settings),
                reference_image_paths=tuple(str(path) for path in image_paths),
                stream_callback=stream_callback,
                mode="planner",
                cancel_event=cancel_event,
                stream_activity_callback=stream_activity_callback,
            )
        )
        reasoning = extract_llm_reasoning_trace(
            {"output": [{"type": "reasoning", "summary": summary} for summary in response.reasoning_summary]},
            settings,
            source=source,
        )
        usage = extract_llm_token_usage({"usage": response.usage}, settings, source=source)
        return LlmPlanResponse(
            text=response.text, reasoning=reasoning, usage=usage,
            model=str(getattr(response, "model", "") or "").strip(),
            finish_reason=str(getattr(response, "finish_reason", "") or ""),
            truncation=dict(getattr(response, "truncation", {}) or {}),
        )
    if native_messages is not None or native_tools is not None:
        raise ValueError("Native Responses history requires a supported native Responses adapter.")
    adapter_type = DeepSeekResponsesAdapter if provider == "deepseek" else OpenAIResponsesAdapter
    adapter = adapter_type(
        api_key=settings.llm_api_key,
        base_url=settings.llm_base_url,
        client_factory=client_factory,
        **({"gateway": settings.gateway} if provider == "custom" else {}),
        **(_llm_sdk_retry_kwargs(settings) | _openrouter_transport_kwargs(settings)),
    )
    response = adapter.send_request(
        ProviderRuntimeRequest(
            model=settings.llm_model,
            prompt=prompt,
            instructions=llm_system_instruction(settings),
            reasoning_effort=_responses_reasoning_effort(settings),
            max_output_tokens=llm_max_output_tokens(settings),
            reference_image_paths=tuple(str(path) for path in image_paths),
            stream_callback=stream_callback,
            cancel_event=cancel_event,
            stream_activity_callback=stream_activity_callback,
        )
    )
    source = f"{normalize_provider_name(settings.llm_provider)}-responses"
    reasoning = extract_llm_reasoning_trace(
        {"output": [{"type": "reasoning", "summary": summary} for summary in response.reasoning_summary]},
        settings,
        source=source,
    )
    usage = extract_llm_token_usage({"usage": response.usage}, settings, source=source)
    return LlmPlanResponse(
        text=response.text, reasoning=reasoning, usage=usage,
        model=str(getattr(response, "model", "") or "").strip(),
        finish_reason=str(getattr(response, "finish_reason", "") or ""),
        truncation=dict(getattr(response, "truncation", {}) or {}),
    )


def request_deepseek_responses_plan_with_metadata(
    settings: Settings,
    prompt: str,
    reference_image_paths: Sequence[str | Path] | None = None,
    stream_callback: Callable[[str], None] | None = None,
    client_factory: Callable[..., Any] | None = None,
) -> LlmPlanResponse:
    return request_responses_plan_with_metadata(
        settings,
        prompt,
        reference_image_paths=reference_image_paths,
        stream_callback=stream_callback,
        client_factory=client_factory,
    )


def _responses_reasoning_effort(settings: Settings) -> str:
    provider = normalize_provider_name(settings.llm_provider)
    level = normalize_reasoning_effort(settings.gemini_thinking_level)
    if provider == "chatgpt":
        return level
    if provider != "deepseek":
        return level if level in reasoning_effort_variants(provider, settings.llm_model, "responses") else ""
    # The configuration boundary validates catalog support. Model-name tables
    # here would silently discard newly advertised, explicitly chosen efforts.
    return effective_reasoning_effort(provider, settings.llm_model, level)


def llm_system_instruction(settings: Settings) -> str:
    return str(settings.llm_system_instruction or DEFAULT_LLM_SYSTEM_INSTRUCTION).strip()


def llm_max_output_tokens(settings: Settings) -> int | None:
    value = settings.llm_max_output_tokens
    if value is None or isinstance(value, bool):
        return None
    try:
        normalized = int(value)
    except (TypeError, ValueError):
        return None
    return max(1, min(normalized, MAX_LLM_OUTPUT_TOKENS))


def request_gemini_plan(
    settings: Settings,
    prompt: str,
    reference_image_path: str | Path | None = None,
    reference_image_paths: Sequence[str | Path] | None = None,
) -> str:
    return request_gemini_plan_with_metadata(
        settings,
        prompt,
        reference_image_path=reference_image_path,
        reference_image_paths=reference_image_paths,
    ).text


def _google_native_config(
    settings: Settings,
    genai_types: Any,
    generate_config: Any,
    native_system: str,
    native_tools: Sequence[Mapping[str, Any]],
) -> Any:
    config_fields: dict[str, Any] = {}
    if generate_config is not None:
        config_fields = dict(getattr(generate_config, "model_dump", lambda: {})() or {})
    system_instruction = "\n\n".join(part for part in (str(settings.llm_system_instruction or "").strip(), native_system) if part)
    if system_instruction:
        config_fields["system_instruction"] = system_instruction
    if llm_max_output_tokens(settings) is not None:
        config_fields["max_output_tokens"] = llm_max_output_tokens(settings)
    declarations = _native_tools_to_gemini(native_tools)
    if declarations:
        config_fields["tools"] = declarations
    return genai_types.GenerateContentConfig(**config_fields)


def _request_google_native_plan(
    settings: Settings,
    client: Any,
    contents: Any,
    generate_config: Any,
    stream_callback: Callable[[str], None] | None,
    cancel_event: Any | None,
    *,
    source: str,
) -> LlmPlanResponse:
    if stream_callback is None:
        response = client.models.generate_content(
            model=settings.llm_model, contents=contents, config=generate_config,
        )
    else:
        final_parts: list[Any] = []
        finish_reason: Any = None
        last_chunk: Any = None
        for chunk in client.models.generate_content_stream(
            model=settings.llm_model, contents=contents, config=generate_config,
        ):
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("Gemini stream cancelled.")
            last_chunk = chunk
            candidates = as_list(get_value(chunk, "candidates"))
            candidate = candidates[0] if candidates else {}
            parts = as_list(get_value(get_value(candidate, "content") or {}, "parts"))
            # Each chunk contains more parts, starting at its own local index zero.
            final_parts.extend(parts)
            finish_reason = (get_value(candidate, "finish_reason") or get_value(candidate, "finishReason")
                             or finish_reason)
            for part in parts:
                text_delta = str(get_value(part, "text") or "")
                if text_delta and get_value(part, "thought") is not True:
                    stream_callback(text_delta)
        if last_chunk is None:
            raise ConnectionError("Gemini stream ended without a response chunk.")
        response = SimpleNamespace(
            candidates=[SimpleNamespace(
                finish_reason=finish_reason,
                content=SimpleNamespace(role="model", parts=final_parts),
            )],
            usage_metadata=get_value(last_chunk, "usage_metadata") or get_value(last_chunk, "usageMetadata") or {},
            model_version=actual_response_model(last_chunk),
        )
    return _native_gemini_response(settings, response, source=source)


def request_gemini_plan_with_metadata(
    settings: Settings,
    prompt: str,
    reference_image_path: str | Path | None = None,
    reference_image_paths: Sequence[str | Path] | None = None,
    stream_callback: Callable[[str], None] | None = None,
    cancel_event: Any | None = None,
    stream_activity_callback: Callable[[dict[str, Any]], None] | None = None,
    native_messages: Sequence[Mapping[str, Any]] | None = None,
    native_tools: Sequence[Mapping[str, Any]] | None = None,
) -> LlmPlanResponse:
    validate_provider_api_key(settings.llm_api_key)
    try:
        from google import genai
    except ImportError as exc:
        raise RuntimeError(
            "The 'google-genai' package is not installed. Run pip install -r requirements.txt and try again."
        ) from exc

    image_paths = normalize_reference_image_paths(reference_image_path, reference_image_paths)
    genai_types: Any = None
    if (
        image_paths
        or normalize_reasoning_effort(settings.gemini_thinking_level)
        or llm_max_output_tokens(settings) is not None
        or bool(str(settings.llm_system_instruction or "").strip())
        or native_messages is not None
        or native_tools is not None
        or normalize_provider_name(settings.llm_provider) == "custom"
    ):
        try:
            from google.genai import types as genai_types
        except ImportError as exc:
            raise RuntimeError("The installed google-genai package does not expose the required content/config types.") from exc
    native_mode = native_messages is not None or native_tools is not None
    native_system = ""
    contents: Any = prompt
    if native_mode:
        contents, native_system = _native_messages_to_gemini(native_messages or ())
        if not contents:
            contents = [{"role": "user", "parts": [{"text": prompt}]}]
    if image_paths:
        image_parts = [build_google_genai_image_part(genai_types, path) for path in image_paths]
        contents = [prompt, *image_parts]

    generate_config = build_gemini_generate_config(settings, genai_types) if genai_types is not None else None
    if native_mode:
        generate_config = _google_native_config(settings, genai_types, generate_config, native_system, native_tools or ())
    custom = normalize_provider_name(settings.llm_provider) == "custom"
    options = genai_types.HttpOptions(**custom_gemini_http_options(settings.llm_base_url)) if custom else None
    client = google_gateway_client(settings.llm_api_key, options, settings.gateway if custom else None,
                                   streaming=native_mode and stream_callback is not None)
    watcher_stop, watcher = _start_provider_cancel_watcher(client, cancel_event, name="vrcforge-gemini-cancel")
    try:
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("Gemini request cancelled.")
        if native_mode:
            return _request_google_native_plan(
                settings, client, contents, generate_config, stream_callback, cancel_event, source="gemini",
            )
        if stream_callback is not None and not image_paths:
            chunks: list[str] = []
            final_chunk: Any = None
            for chunk in client.models.generate_content_stream(
                model=settings.llm_model,
                contents=contents,
                config=generate_config,
            ):
                if cancel_event is not None and cancel_event.is_set():
                    raise RuntimeError("Gemini stream cancelled.")
                final_chunk = chunk
                text = str(getattr(chunk, "text", "") or "")
                if not text:
                    if extract_llm_reasoning_trace(chunk, settings, source="gemini")["itemCount"] or _provider_thought_marker(chunk):
                        _provider_activity(stream_activity_callback)
                    continue
                chunks.append(text)
                stream_callback(text)
            return LlmPlanResponse(
                text="".join(chunks),
                reasoning=extract_llm_reasoning_trace(final_chunk, settings, source="gemini") if final_chunk is not None else {"itemCount": 0, "items": [], "provider": settings.llm_provider, "model": settings.llm_model, "source": "gemini"},
                usage=extract_llm_token_usage(final_chunk, settings, source="gemini") if final_chunk is not None else provider_stream_usage_missing(settings, "gemini"),
                finish_reason=("length" if final_chunk is not None and _gemini_finish_reason(final_chunk) == "length" else ""),
                model=actual_response_model(final_chunk),
                truncation=_truncation_metadata(settings) if final_chunk is not None and _gemini_finish_reason(final_chunk) == "length" else {},
            )
        response = client.models.generate_content(
            model=settings.llm_model,
            contents=contents,
            config=generate_config,
        )
        return LlmPlanResponse(
            text=getattr(response, "text", "") or "",
            reasoning=extract_llm_reasoning_trace(response, settings, source="gemini"),
            usage=extract_llm_token_usage(response, settings, source="gemini"),
            finish_reason=("length" if _gemini_finish_reason(response) == "length" else ""),
            model=actual_response_model(response),
            truncation=_truncation_metadata(settings) if _gemini_finish_reason(response) == "length" else {},
        )
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(format_multimodal_error(exc, settings, bool(image_paths), "Gemini")) from exc
    finally:
        watcher_stop.set()
        if watcher is not None:
            watcher.join(0.2)
        _close_provider_client_quietly(client)


def request_vertex_ai_plan(
    settings: Settings,
    prompt: str,
    reference_image_path: str | Path | None = None,
    reference_image_paths: Sequence[str | Path] | None = None,
) -> str:
    return request_vertex_ai_plan_with_metadata(
        settings,
        prompt,
        reference_image_path=reference_image_path,
        reference_image_paths=reference_image_paths,
    ).text


def request_vertex_ai_plan_with_metadata(
    settings: Settings,
    prompt: str,
    reference_image_path: str | Path | None = None,
    reference_image_paths: Sequence[str | Path] | None = None,
    stream_callback: Callable[[str], None] | None = None,
    cancel_event: Any | None = None,
    stream_activity_callback: Callable[[dict[str, Any]], None] | None = None,
    native_messages: Sequence[Mapping[str, Any]] | None = None,
    native_tools: Sequence[Mapping[str, Any]] | None = None,
) -> LlmPlanResponse:
    try:
        from google import genai
    except ImportError as exc:
        raise RuntimeError(
            "The 'google-genai' package is not installed. Run pip install -r requirements.txt and try again."
        ) from exc

    project, location = resolve_vertex_ai_project_location(settings.llm_base_url)
    image_paths = normalize_reference_image_paths(reference_image_path, reference_image_paths)
    native_mode = native_messages is not None or native_tools is not None
    genai_types: Any = None
    if (
        image_paths
        or native_mode
        or normalize_reasoning_effort(settings.gemini_thinking_level)
        or llm_max_output_tokens(settings) is not None
        or bool(str(settings.llm_system_instruction or "").strip())
    ):
        try:
            from google.genai import types as genai_types
        except ImportError as exc:
            raise RuntimeError("The installed google-genai package does not expose the required content/config types.") from exc
    contents: Any = prompt
    native_system = ""
    if native_mode:
        contents, native_system = _native_messages_to_gemini(native_messages or ())
        if not contents:
            contents = [{"role": "user", "parts": [{"text": prompt}]}]
    if image_paths:
        image_parts = [build_google_genai_image_part(genai_types, path) for path in image_paths]
        contents = [prompt, *image_parts]

    generate_config = build_gemini_generate_config(settings, genai_types) if genai_types is not None else None
    if native_mode:
        generate_config = _google_native_config(settings, genai_types, generate_config, native_system, native_tools or ())
    try:
        from backend.providers.vertex_account import vertex_client
        options = google_stream_options() if native_mode and stream_callback is not None else None
        client = vertex_client(project, location, http_options=options)
        watcher_stop, watcher = _start_provider_cancel_watcher(client, cancel_event, name="vrcforge-vertex-cancel")
        try:
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("Vertex AI request cancelled.")
            if native_mode:
                return _request_google_native_plan(
                    settings, client, contents, generate_config, stream_callback, cancel_event, source="vertexai",
                )
            if stream_callback is not None and not image_paths:
                chunks: list[str] = []
                final_chunk: Any = None
                for chunk in client.models.generate_content_stream(
                    model=settings.llm_model,
                    contents=contents,
                    config=generate_config,
                ):
                    if cancel_event is not None and cancel_event.is_set():
                        raise RuntimeError("Vertex AI stream cancelled.")
                    final_chunk = chunk
                    text = str(getattr(chunk, "text", "") or "")
                    if not text:
                        if extract_llm_reasoning_trace(chunk, settings, source="vertexai")["itemCount"] or _provider_thought_marker(chunk):
                            _provider_activity(stream_activity_callback)
                        continue
                    chunks.append(text)
                    stream_callback(text)
                return LlmPlanResponse(
                    text="".join(chunks),
                    reasoning=extract_llm_reasoning_trace(final_chunk, settings, source="vertexai") if final_chunk is not None else {"itemCount": 0, "items": [], "provider": settings.llm_provider, "model": settings.llm_model, "source": "vertexai"},
                    usage=extract_llm_token_usage(final_chunk, settings, source="vertexai") if final_chunk is not None else provider_stream_usage_missing(settings, "vertexai"),
                    model=actual_response_model(final_chunk),
                )
            response = client.models.generate_content(
                model=settings.llm_model,
                contents=contents,
                config=generate_config,
            )
            return LlmPlanResponse(
                text=getattr(response, "text", "") or "",
                reasoning=extract_llm_reasoning_trace(response, settings, source="vertexai"),
                usage=extract_llm_token_usage(response, settings, source="vertexai"),
                model=actual_response_model(response),
            )
        finally:
            watcher_stop.set()
            if watcher is not None:
                watcher.join(0.2)
            _close_provider_client_quietly(client)
    except Exception as exc:  # noqa: BLE001
        detail = (
            f"Google Vertex AI request failed for model {settings.llm_model} "
            f"in project '{project}' / location '{location}': {exc}"
        )
        if image_paths:
            detail = (
                f"Google Vertex AI model '{settings.llm_model}' does not appear to support image input, "
                f"or the selected Vertex endpoint rejected multimodal content.\nOriginal error: {exc}"
            )
        raise RuntimeError(detail) from exc


def request_openai_compatible_plan(
    settings: Settings,
    prompt: str,
    reference_image_path: str | Path | None = None,
    reference_image_paths: Sequence[str | Path] | None = None,
) -> str:
    return request_openai_compatible_plan_with_metadata(
        settings,
        prompt,
        reference_image_path=reference_image_path,
        reference_image_paths=reference_image_paths,
    ).text


def provider_stream_usage_missing(settings: Settings, source: str) -> dict[str, Any]:
    return {
        "exact": False,
        "unavailableReason": "provider_stream_usage_missing",
        "provider": settings.llm_provider,
        "model": settings.llm_model,
        "source": source,
    }


def stream_options_are_unsupported(exc: Exception) -> bool:
    """Recognize endpoints that stream but do not implement usage options."""

    message = str(exc).casefold()
    if any(marker in message for marker in ("auth", "unauthorized", "forbidden", "quota", "rate limit", "billing")):
        return False
    names_stream_options = "stream_options" in message or "stream options" in message
    return names_stream_options and any(
        marker in message
        for marker in (
            "unsupported",
            "not supported",
            "not implemented",
            "unknown parameter",
            "invalid parameter",
            "unrecognized",
            "extra inputs",
        )
    )


def should_retry_without_streaming(exc: Exception, settings: Settings) -> bool:
    provider = normalize_provider_name(settings.llm_provider)
    if provider not in {"ollama", "custom"}:
        return False
    message = str(exc).lower()
    if any(marker in message for marker in ("auth", "unauthorized", "forbidden", "quota", "rate limit", "billing")):
        return False
    return "stream" in message and any(
        marker in message
        for marker in (
            "unsupported",
            "not supported",
            "not implemented",
            "unknown parameter",
            "invalid parameter",
            "unrecognized",
        )
    )


# --- 1.3.3 Provider reasoning-effort controls -------------------------------
# One model-aware Settings variant is mapped through the provider's native
# transport. The value is carried by the existing
# `Settings.gemini_thinking_level` field (legacy name, now shared by every
# provider lane). Empty means provider default; unknown/custom lanes send
# nothing.

REASONING_EFFORT_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
REASONING_THINKING_BUDGET_TOKENS = {
    "minimal": 1024,
    "low": 2048,
    "medium": 8192,
    "high": 16384,
    "xhigh": 24576,
    "max": 31999,
}
GEMINI_25_THINKING_BUDGET_TOKENS = {
    "none": 0,
    "minimal": 512,
    "low": 1024,
    "medium": 8192,
    "high": 16384,
    "xhigh": 24576,
    "max": 24576,
}
ANTHROPIC_RESPONSE_BASE_MAX_TOKENS = 1400
# OpenAI-compatible endpoints that accept the `reasoning_effort` parameter.
# Ollama and custom endpoints stay parameter-free (spec: unknown/custom send
# no reasoning parameter; unrecognized params can hard-fail those servers).
# Model families that reject a fixed sampling temperature (o-series and GPT-5
# reasoning models). Matched on the bare model id after any vendor prefix.
_TEMPERATURE_REJECTING_MODEL_PATTERN = re.compile(r"^(o[0-9]|gpt-5)")
_ANTHROPIC_ADAPTIVE_THINKING_MODEL_PATTERN = re.compile(
    r"^claude-(?:"
    r"opus-(?:4-(?:6|7|8)|[5-9])"
    r"|sonnet-(?:4-6|[5-9])"
    r"|fable-[5-9]"
    r"|mythos(?:-[0-9]+|-preview)"
    r")"
)
_ANTHROPIC_MANUAL_THINKING_MODEL_PATTERN = re.compile(
    r"^claude-(?:(?:opus|sonnet|haiku)-4(?:-[0-5])?|3-7-sonnet)(?:[-.]|$)"
)
_ANTHROPIC_OUTPUT_EFFORT_MODEL_PATTERN = re.compile(
    r"^claude-(?:"
    r"opus-(?:4-(?:5|6|7|8)|[5-9])"
    r"|sonnet-(?:4-6|[5-9])"
    r"|fable-[5-9]"
    r"|mythos(?:-[0-9]+|-preview)"
    r")"
)


def normalize_reasoning_effort(value: Any) -> str:
    """Normalize a recognized provider reasoning variant; empty means provider default."""

    level = str(value or "").strip().lower()
    return level if level in REASONING_EFFORT_LEVELS else ""


def reasoning_thinking_budget(level: str) -> int | None:
    """Token budget for a normalized level; None means "send nothing"."""

    return REASONING_THINKING_BUDGET_TOKENS.get(normalize_reasoning_effort(level))


def _no_reasoning_variants(_model_id: str) -> list[str]:
    return []


def _openai_reasoning_variants(model_id: str) -> list[str]:
    if re.match(r"^o[0-9](?:[.-]|$)", model_id):
        return ["low", "medium", "high"]
    if not model_id.startswith("gpt-5"):
        return []
    version_match = re.match(r"^gpt-5[.-](\d+)(?:[.-]|$)", model_id)
    version = int(version_match.group(1)) if version_match else None
    if "-chat" in model_id or "pro" in model_id:
        # VRCForge currently uses Chat Completions; GPT-5 Chat/Pro aliases do
        # not expose the configurable reasoning transport used by this lane.
        return []
    if "codex" in model_id:
        if version is not None and version >= 3:
            return ["none", "low", "medium", "high", "xhigh"]
        if version is not None and version >= 2:
            return ["low", "medium", "high", "xhigh"]
        return ["low", "medium", "high"]
    if version is not None and version >= 6:
        return ["none", "low", "medium", "high", "xhigh", "max"]
    if version is not None and version >= 2:
        return ["none", "low", "medium", "high", "xhigh"]
    if version == 1:
        return ["none", "low", "medium", "high"]
    return ["minimal", "low", "medium", "high"]


def _deepseek_reasoning_variants(model_id: str) -> list[str]:
    if re.match(r"^deepseek-(?:chat|reasoner)(?:[-.]|$)", model_id):
        return ["none", "high"]
    if model_id in DEEPSEEK_FLASH_MODELS or model_id == DEEPSEEK_PRO_MODEL:
        return ["none", "low", "high", "max"]
    return []


def _openrouter_reasoning_variants(model_id: str) -> list[str]:
    if model_id in {"auto", "free"}:
        return []
    return ["none", "minimal", "low", "medium", "high", "xhigh"]


def _anthropic_reasoning_variants(model_id: str) -> list[str]:
    if anthropic_model_supports_adaptive_thinking(model_id):
        if re.search(r"(?:opus-4[-.]?[7-9]|opus-[5-9]|sonnet-[5-9]|fable-[5-9]|mythos-[5-9])", model_id):
            return ["low", "medium", "high", "xhigh", "max"]
        return ["low", "medium", "high", "max"]
    if anthropic_model_supports_output_effort(model_id):
        return ["low", "medium", "high"]
    if anthropic_model_supports_manual_thinking(model_id):
        return ["minimal", "low", "medium", "high", "xhigh", "max"]
    return []


def _gemini_reasoning_variants(model_id: str) -> list[str]:
    mode = gemini_model_thinking_mode(model_id)
    if mode == "level":
        return ["minimal", "low", "medium", "high"] if "flash" in model_id else ["low", "medium", "high"]
    if mode == "budget":
        return (["none"] if "flash" in model_id else []) + ["low", "medium", "high", "max"]
    return []


# One extension point for configured provider lanes. Each new lane requires a
# resolver plus a request adapter; unknown/custom providers remain fail-closed.
REASONING_PROVIDER_VARIANT_RESOLVERS: dict[str, Callable[[str], list[str]]] = {
    "openai": _openai_reasoning_variants,
    "deepseek": _deepseek_reasoning_variants,
    "openrouter": _openrouter_reasoning_variants,
    "anthropic": _anthropic_reasoning_variants,
    "gemini": _gemini_reasoning_variants,
    "vertexai": _gemini_reasoning_variants,
    "ollama": _no_reasoning_variants,
    "custom": _no_reasoning_variants,
}


def reasoning_effort_variants(provider: str, model: str, api_type: object = None) -> list[str]:
    """Return VRCForge's model-aware, weakest-to-strongest reasoning variants."""

    model_id = bare_provider_model_id(model)
    if not model_id:
        return []
    provider_id = normalize_provider_name(provider)
    resolver = REASONING_PROVIDER_VARIANT_RESOLVERS.get(provider_id, _no_reasoning_variants)
    return resolver(model_id)


def reasoning_variants_descriptor(provider: str, model: str, api_type: object = None) -> dict[str, Any]:
    levels = reasoning_effort_variants(provider, model, api_type)
    provider_id = normalize_provider_name(provider)
    model_id = bare_provider_model_id(model)
    _requested_api_type, resolved_api_type = normalize_provider_api_type(provider_id, model, api_type)
    transport = {
        "openai": "openai_chat_completions",
        "deepseek": "deepseek_chat_completions",
        "openrouter": "openrouter_chat_completions",
        "anthropic": "anthropic_messages",
        "gemini": "google_generate_content",
        "vertexai": "vertex_generate_content",
        "ollama": "ollama_chat_completions",
        "custom": "custom_chat_completions",
    }.get(provider_id, "unknown")
    if provider_id == "deepseek" and resolved_api_type == "responses":
        transport = "deepseek_responses"
    elif provider_id == "deepseek" and resolved_api_type == "messages":
        transport = "deepseek_messages"
    request_mode = {
        "openai": "reasoning_effort",
        "deepseek": "thinking_toggle",
        "openrouter": "reasoning.effort",
        "gemini": f"thinking_{gemini_model_thinking_mode(model_id)}",
        "vertexai": f"thinking_{gemini_model_thinking_mode(model_id)}",
    }.get(provider_id, "")
    if provider_id == "deepseek" and resolved_api_type == "responses":
        request_mode = "reasoning.effort"
    elif provider_id == "deepseek" and resolved_api_type == "messages":
        request_mode = "output_config.effort"
    if provider_id == "anthropic":
        if anthropic_model_supports_adaptive_thinking(model_id):
            request_mode = "adaptive_thinking_effort"
        elif anthropic_model_supports_output_effort(model_id):
            request_mode = "manual_thinking_effort"
        elif anthropic_model_supports_manual_thinking(model_id):
            request_mode = "manual_thinking_budget"
    return {
        "schema": "vrcforge.reasoning_variants.v1",
        "provider": provider_id,
        "model": str(model or "").strip(),
        "apiType": _requested_api_type,
        "resolvedApiType": resolved_api_type,
        "transport": transport,
        "defaultKey": "default",
        "variants": [
            {
                "key": level,
                "level": level,
                "displayKey": f"provider.reasoning_{level}",
                "requestMode": request_mode,
            }
            for level in levels
        ],
    }


def model_rejects_fixed_temperature(model: str) -> bool:
    """True for model families that reject a fixed temperature (o-series, GPT-5)."""

    normalized = str(model or "").strip().lower()
    if "/" in normalized:
        normalized = normalized.rsplit("/", 1)[-1]
    return bool(_TEMPERATURE_REJECTING_MODEL_PATTERN.match(normalized))


def bare_provider_model_id(model: str) -> str:
    """Return a normalized model id without an optional provider/path prefix."""

    return str(model or "").strip().lower().rsplit("/", 1)[-1]


def anthropic_model_supports_adaptive_thinking(model: str) -> bool:
    """Whether the Anthropic model should use adaptive thinking + output effort."""

    return bool(_ANTHROPIC_ADAPTIVE_THINKING_MODEL_PATTERN.match(bare_provider_model_id(model)))


def anthropic_model_supports_manual_thinking(model: str) -> bool:
    return bool(_ANTHROPIC_MANUAL_THINKING_MODEL_PATTERN.match(bare_provider_model_id(model)))


def anthropic_model_supports_output_effort(model: str) -> bool:
    return bool(_ANTHROPIC_OUTPUT_EFFORT_MODEL_PATTERN.match(bare_provider_model_id(model)))


def gemini_model_thinking_mode(model: str) -> str:
    """Return the supported GenerateContent thinking control for a Gemini model."""

    normalized = bare_provider_model_id(model)
    if normalized.startswith("gemini-3"):
        return "level"
    if normalized.startswith("gemini-2.5"):
        return "budget"
    return ""


def build_openai_compatible_request_payload(
    settings: Settings,
    user_content: Any,
    *,
    native_messages: Sequence[Mapping[str, Any]] | None = None,
    native_tools: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Planner chat-completions payload with bounded JSON output."""

    payload: dict[str, Any] = {
        "model": settings.llm_model,
    }
    if native_messages is not None or native_tools is not None:
        if native_tools:
            payload["tools"] = [dict(tool) for tool in native_tools]
    else:
        payload["response_format"] = {"type": "json_object"}
    level = normalize_reasoning_effort(settings.gemini_thinking_level)
    supported = reasoning_effort_variants(settings.llm_provider, settings.llm_model)
    provider = normalize_provider_name(settings.llm_provider)
    active_level = level if provider in {"deepseek", "openrouter"} or level in supported else ""
    if not model_rejects_fixed_temperature(settings.llm_model) and not (
        normalize_provider_name(settings.llm_provider) == "deepseek" and active_level
    ):
        payload["temperature"] = 0.1
    if native_messages:
        serialized_messages: list[dict[str, Any]] = []
        for message in native_messages:
            serialized = dict(message)
            for internal_key in ("hidden", "provider_protocol", "gemini_parts", "anthropic_content", "truncation",
                                 "runtimeObservation", "runtimeTurnTrigger", "runtimeTurnMedia", "runtimeToolMedia"):
                serialized.pop(internal_key, None)
            # Chat Completions treats an empty assistant tool_calls array as an
            # invalid tool-call turn. Preserve real calls and provider-specific
            # reasoning fields, but omit the empty optional field.
            if serialized.get("role") == "assistant" and serialized.get("tool_calls") == []:
                del serialized["tool_calls"]
            serialized_messages.append(serialized)
            if message.get("runtimeTurnTrigger") is True or message.get("runtimeTurnMedia"):
                serialized_messages.append(_native_turn_carrier(message, chat_completions=True))
        payload["messages"] = serialized_messages
    else:
        payload["messages"] = [
            {"role": "system", "content": llm_system_instruction(settings)},
            {"role": "user", "content": user_content},
        ]
    provider = normalize_provider_name(settings.llm_provider)
    output_limit = llm_max_output_tokens(settings)
    if output_limit is not None:
        token_field = "max_completion_tokens" if model_rejects_fixed_temperature(settings.llm_model) else "max_tokens"
        payload[token_field] = output_limit
    if active_level and provider == "openai":
        payload["reasoning_effort"] = active_level
    elif active_level and provider == "deepseek":
        payload["extra_body"] = {"thinking": {"type": "disabled" if active_level == "none" else "enabled"}}
        # Legacy chat/reasoner expose an on/off switch without an effort field.
        if not re.match(r"^deepseek-(?:chat|reasoner)(?:[-.]|$)", bare_provider_model_id(settings.llm_model)) and active_level != "none":
            payload["reasoning_effort"] = effective_reasoning_effort(provider, settings.llm_model, active_level)
    elif active_level and provider == "openrouter":
        payload["extra_body"] = {"reasoning": {"effort": active_level}}
    return payload


def build_anthropic_request_payload(settings: Settings, user_content: Any) -> dict[str, Any]:
    """Messages payload with model-aware adaptive/manual thinking controls."""

    payload: dict[str, Any] = {
        "model": settings.llm_model or DEFAULT_ANTHROPIC_MODEL,
        "max_tokens": llm_max_output_tokens(settings) or ANTHROPIC_RESPONSE_BASE_MAX_TOKENS,
        "system": llm_system_instruction(settings),
        "messages": [{"role": "user", "content": user_content}],
    }
    if normalize_provider_name(settings.llm_provider) == "deepseek":
        level = normalize_reasoning_effort(settings.gemini_thinking_level)
        if level == "none":
            payload["thinking"] = {"type": "disabled"}
        elif level:
            payload["thinking"] = {"type": "enabled"}
            payload["output_config"] = {"effort": effective_reasoning_effort("deepseek", settings.llm_model, level)}
        return payload
    level = normalize_reasoning_effort(settings.gemini_thinking_level)
    if level and level not in reasoning_effort_variants("anthropic", payload["model"]):
        # A catalog-validated effort can precede recognition of a new model family.
        if settings.llm_provider == "anthropic" and level != "none":
            payload["output_config"] = {"effort": level}
        return payload
    budget = reasoning_thinking_budget(level)
    if budget is not None:
        explicit_limit = llm_max_output_tokens(settings)
        if explicit_limit is None:
            payload["max_tokens"] = ANTHROPIC_RESPONSE_BASE_MAX_TOKENS + budget
        if anthropic_model_supports_adaptive_thinking(payload["model"]):
            if level in {"xhigh", "max"}:
                payload["max_tokens"] = max(payload["max_tokens"], 65536)
            payload["thinking"] = {"type": "adaptive"}
            payload["output_config"] = {"effort": level}
        else:
            payload["thinking"] = {"type": "enabled", "budget_tokens": min(budget, max(1, payload["max_tokens"] - 1))}
            if anthropic_model_supports_output_effort(payload["model"]):
                payload["output_config"] = {"effort": level}
    return payload


def build_gemini_generate_config(settings: Settings, types_module: Any) -> Any | None:
    """GenerateContentConfig carrying the model-supported thinking control.

    `types_module` is `google.genai.types`, injected so tests can pass a fake
    module without the SDK installed.
    """

    level = normalize_reasoning_effort(settings.gemini_thinking_level)
    if level not in reasoning_effort_variants(settings.llm_provider, settings.llm_model):
        level = ""
    mode = gemini_model_thinking_mode(settings.llm_model)
    thinking_config: Any | None = None
    if mode == "level":
        if level:
            thinking_config = types_module.ThinkingConfig(thinking_level=level)
    elif mode == "budget":
        if level:
            budget = GEMINI_25_THINKING_BUDGET_TOKENS[level]
            if level == "max" and "pro" in bare_provider_model_id(settings.llm_model):
                budget = 32768
            thinking_config = types_module.ThinkingConfig(
                thinking_budget=budget
            )
    output_limit = llm_max_output_tokens(settings)
    system_instruction = str(settings.llm_system_instruction or "").strip()
    if thinking_config is None and output_limit is None and not system_instruction:
        return None
    config: dict[str, Any] = {}
    if thinking_config is not None:
        config["thinking_config"] = thinking_config
    if output_limit is not None:
        config["max_output_tokens"] = output_limit
    if system_instruction:
        config["system_instruction"] = system_instruction
    return types_module.GenerateContentConfig(**config)


def _llm_sdk_retry_kwargs(settings: Settings) -> dict[str, int]:
    """The planner owns retries unless the caller explicitly opts into SDK retries."""

    value = getattr(settings, "llm_sdk_max_retries", None)
    if value is None:
        return {"max_retries": 0}
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("LLM SDK max retries must be a non-negative integer.")
    return {"max_retries": value}


# Keep interactive provider calls bounded.  In particular, OpenRouter can leave
# an SSE connection open while emitting only reasoning deltas; the SDK defaults
# (600s read timeout and two retries) make that look like a permanently stuck
# turn.  These are transport limits, not model-generation limits.
_INTERACTIVE_HTTP_TIMEOUT = (10.0, 120.0, 10.0, 10.0)  # connect, read, write, pool


def _httpx_timeout(httpx: Any) -> Any:
    connect, read, write, pool = _INTERACTIVE_HTTP_TIMEOUT
    return httpx.Timeout(connect=connect, read=read, write=write, pool=pool)


def _openrouter_transport_kwargs(settings: Settings) -> dict[str, Any]:
    if normalize_provider_name(settings.llm_provider) != "openrouter":
        return {}
    # Explicitly disable implicit SDK retries for interactive requests. A
    # caller may opt into one bounded retry via Settings, but never the SDK's
    # unbounded/default retry behaviour.
    configured = getattr(settings, "llm_sdk_max_retries", None)
    retries = 0 if configured is None else min(max(int(configured), 0), 1)
    return {"max_retries": retries}


def request_openai_compatible_plan_with_metadata(
    settings: Settings,
    prompt: str,
    reference_image_path: str | Path | None = None,
    reference_image_paths: Sequence[str | Path] | None = None,
    stream_callback: Callable[[str], None] | None = None,
    stream_activity_callback: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: Any | None = None,
    native_messages: Sequence[Mapping[str, Any]] | None = None,
    native_tools: Sequence[Mapping[str, Any]] | None = None,
) -> LlmPlanResponse:
    native_mode = native_messages is not None or native_tools is not None
    if native_mode:
        if str(getattr(settings, "llm_api_type", "") or "").strip().lower() != "chat_completions":
            raise ValueError("Native messages/tools require an explicit chat_completions protocol.")
        if normalize_provider_name(settings.llm_provider) != "chatgpt" and any(
            isinstance(message, Mapping) and "responses_output" in message
            for message in (native_messages or ())
        ):
            raise ValueError("ChatGPT Responses history cannot be sent through a legacy chat route.")
    validate_provider_api_key(settings.llm_api_key)
    if not settings.llm_base_url:
        provider_name = provider_display_name(settings.llm_provider)
        raise RuntimeError(f"{provider_name} requires a Base URL for OpenAI-compatible requests.")

    try:
        from openai import OpenAI
        import httpx
        from backend.providers.stream_http import StreamLabelError
    except ImportError as exc:
        raise RuntimeError(
            "The 'openai' package is not installed. Run pip install -r requirements.txt and try again."
        ) from exc

    image_paths = normalize_reference_image_paths(reference_image_path, reference_image_paths)
    user_content: Any = prompt
    if image_paths:
        user_content = [
            {"type": "text", "text": prompt},
            *[
                {"type": "image_url", "image_url": {"url": image_path_to_data_url(path)}}
                for path in image_paths
            ],
        ]

    http_client = httpx.Client(verify=httpx.create_ssl_context(), follow_redirects=False, timeout=_httpx_timeout(httpx))
    gateway = settings.gateway if settings.llm_provider == "custom" else None
    client = openai_client(
        OpenAI, gateway, settings.llm_api_key if gateway else settings.llm_api_key or "ollama",
        streaming=stream_callback is not None and not image_paths,
        base_url=settings.llm_base_url,
        http_client=http_client,
        **(_llm_sdk_retry_kwargs(settings) | _openrouter_transport_kwargs(settings)),
    )
    watcher_stop = threading.Event()
    if cancel_event is not None:
        def close_on_cancel() -> None:
            while not watcher_stop.is_set():
                if cancel_event.wait(0.05):
                    _close_provider_client(client)
                    return
        watcher = threading.Thread(target=close_on_cancel, name="vrcforge-provider-cancel", daemon=True)
        watcher.start()
    else:
        watcher = None

    def checked_choices(response: Any) -> list[Any]:
        choices = get_value(response, "choices") or []
        choice = choices[0] if choices else None
        # Inspect only protocol fields, never assistant content or tool arguments.
        parts = (response, choice, get_value(choice, "delta"), get_value(choice, "message"))
        raise_for_reported_error(provider_display_name(settings.llm_provider), *parts)
        finish = str(get_value(choice, "finish_reason") or "").lower()
        if get_value(response, "type") == "error" or finish in {"error", "failed"}:
            detail = {}
            for part in parts:
                code, message = get_value(part, "code"), get_value(part, "message")
                if type(code) in (str, int) and code != "":
                    detail.setdefault("code", code)
                if isinstance(message, str) and message.strip():
                    detail.setdefault("message", message)
            if detail:
                raise reported_error(provider_display_name(settings.llm_provider), detail)
            raise RuntimeError(f"Chat completion reported {('finish_reason=' + finish) if finish else 'an error'}.")
        return choices

    try:
        request_payload = build_openai_compatible_request_payload(
            settings, user_content, native_messages=native_messages, native_tools=native_tools
        )
        if stream_callback is not None and not image_paths:
            chunks: list[str] = []
            reasoning_chunks: list[Any] = []
            native_reasoning_content: list[str] = []
            native_tool_calls: dict[int, dict[str, Any]] = {}
            native_finish_reason = ""
            usage_event: Any = None
            response_model = ""
            received_chunk = False

            def consume_stream(stream: Any) -> None:
                nonlocal usage_event, native_finish_reason, response_model, received_chunk
                terminal_seen = False
                for event in stream:
                    if cancel_event is not None and cancel_event.is_set():
                        raise RuntimeError("Native Chat stream cancelled.")
                    received_chunk = True
                    choices = checked_choices(event)
                    if get_value(event, "usage") is not None:
                        usage_event = event
                    response_model = actual_response_model(event) or response_model
                    if not choices:
                        continue
                    finish_reason = get_value(choices[0], "finish_reason")
                    if finish_reason is not None:
                        terminal_seen = True
                        native_finish_reason = str(finish_reason)
                    delta = get_value(choices[0], "delta")
                    if native_mode:
                        call_deltas = get_value(delta, "tool_calls") or []
                        if call_deltas and stream_activity_callback is not None:
                            stream_activity_callback({"kind": "tool_call_activity"})
                        for call in call_deltas:
                            index = get_value(call, "index")
                            if type(index) is not int or index < 0:
                                raise RuntimeError("Native Chat tool call index is invalid.")
                            assembled = native_tool_calls.setdefault(index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                            call_id = get_value(call, "id")
                            function = get_value(call, "function")
                            if call_id:
                                if assembled["id"] and assembled["id"] != call_id:
                                    raise RuntimeError("Native Chat tool call identity changed within one stream.")
                                assembled["id"] = str(call_id)
                            if get_value(function, "name"):
                                assembled["function"]["name"] += str(get_value(function, "name"))
                            if get_value(function, "arguments"):
                                assembled["function"]["arguments"] += str(get_value(function, "arguments"))
                    for field in ("reasoning_content", "reasoning", "thinking", "reasoning_details"):
                        value = get_value(delta, field)
                        if value:
                            if native_mode:
                                if field == "reasoning_content":
                                    native_reasoning_content.append(str(value))
                            else:
                                reasoning_chunks.append({field: value})
                            if stream_activity_callback is not None:
                                stream_activity_callback({"kind": "reasoning_activity"})
                    text = str(get_value(delta, "content") or "")
                    if not text:
                        continue
                    chunks.append(text)
                    stream_callback(text)
                if normalize_provider_name(settings.llm_provider) == "openrouter" and not terminal_seen:
                    raise ConnectionError("OpenRouter stream ended before a terminal finish_reason.")

            def completed_stream_response() -> LlmPlanResponse:
                if native_mode:
                    if cancel_event is not None and cancel_event.is_set():
                        raise RuntimeError("Native Chat stream cancelled.")
                    finish = _provider_finish_reason(native_finish_reason)
                    if finish == "length":
                        partial_calls = [native_tool_calls[index] for index in sorted(native_tool_calls)]
                        result = _native_chat_response(
                            settings,
                            {"choices": [{"message": {"role": "assistant", "content": "".join(chunks), "tool_calls": [], "reasoning_content": "".join(native_reasoning_content)}, "finish_reason": "length"}], "usage": get_value(usage_event, "usage") if usage_event is not None else {}},
                            source="openai-compatible",
                            response_model=response_model,
                        )
                        result.truncation = _truncation_metadata(settings, partial_calls)
                        return result
                    if not native_finish_reason:
                        raise ConnectionError("Native Chat stream ended before a terminal finish_reason.")
                    if finish not in {"stop", "tool_calls"} or (finish == "tool_calls" and not native_tool_calls):
                        raise RuntimeError("Native Chat stream ended without a complete assistant receipt.")
                    return _native_chat_response(
                        settings,
                            {"choices": [{"message": {"role": "assistant", "content": "".join(chunks), "tool_calls": [native_tool_calls[index] for index in sorted(native_tool_calls)], "reasoning_content": "".join(native_reasoning_content)}, "finish_reason": finish}], "usage": get_value(usage_event, "usage") if usage_event is not None else {}},
                        source="openai-compatible",
                        response_model=response_model,
                    )
                return LlmPlanResponse(
                    text="".join(chunks),
                    reasoning=extract_llm_reasoning_trace(
                        {"choices": [{"message": {"reasoning_details": reasoning_chunks}}]},
                        settings,
                        source="openai-compatible",
                    ),
                    usage=(
                        extract_llm_token_usage(usage_event, settings, source="openai-compatible")
                        if usage_event is not None
                        else provider_stream_usage_missing(settings, "openai-compatible")
                    ),
                    model=response_model,
                )

            try:
                stream = client.chat.completions.create(
                    **request_payload,
                    stream=True,
                    stream_options={"include_usage": True},
                )
                consume_stream(stream)
                return completed_stream_response()
            except Exception as exc:  # noqa: BLE001
                if received_chunk:
                    raise
                if stream_options_are_unsupported(exc):
                    usage_event = None
                    try:
                        stream = client.chat.completions.create(**request_payload, stream=True)
                        consume_stream(stream)
                        return completed_stream_response()
                    except Exception as compatible_stream_exc:  # noqa: BLE001
                        if native_mode or received_chunk or not should_retry_without_streaming(compatible_stream_exc, settings):
                            raise
                        exc = compatible_stream_exc
                if native_mode or not should_retry_without_streaming(exc, settings):
                    raise
        response = client.chat.completions.create(**request_payload)
        response_choices = checked_choices(response)
        if native_mode:
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("Native Chat request cancelled.")
            choice = response_choices[0] if response_choices else {}
            finish_reason = str(get_value(choice, "finish_reason") or "")
            finish = _provider_finish_reason(finish_reason)
            if finish == "length":
                raw_message = get_value(choice, "message") or {}
                partial_calls = as_list(get_value(raw_message, "tool_calls"))
                result = _native_chat_response(
                    settings,
                    {"choices": [{"message": {"role": "assistant", "content": get_value(raw_message, "content") or "", "tool_calls": [], "reasoning_content": get_value(raw_message, "reasoning_content") or ""}, "finish_reason": "length"}], "usage": get_value(response, "usage") or {}},
                    source="openai-compatible",
                )
                result.truncation = _truncation_metadata(settings, partial_calls)
                return result
            if finish not in {"stop", "tool_calls"}:
                raise RuntimeError("Native Chat response did not terminate with stop or tool_calls.")
            return _native_chat_response(settings, response, source="openai-compatible")
        return LlmPlanResponse(
            text=extract_openai_message_text(response),
            reasoning=extract_llm_reasoning_trace(response, settings, source="openai-compatible"),
            usage=extract_llm_token_usage(response, settings, source="openai-compatible"),
            model=actual_response_model(response),
            finish_reason=_provider_finish_reason(get_value(response_choices[0], "finish_reason")) if response_choices else "",
            truncation=_truncation_metadata(settings) if response_choices and _provider_finish_reason(
                get_value(response_choices[0], "finish_reason")
            ) == "length" else {},
        )
    except StreamLabelError as exc:
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("Native Chat stream cancelled.") from None
        exc.stream_started = received_chunk
        raise
    except ProviderTokenLimitError:
        raise
    except Exception as exc:  # noqa: BLE001
        if image_paths:
            raise RuntimeError(format_multimodal_error(exc, settings, True, provider_display_name(settings.llm_provider))) from exc
        raise RuntimeError(format_openai_compatible_error(exc, settings)) from exc
    finally:
        watcher_stop.set()
        if watcher is not None:
            watcher.join(0.2)
        _close_provider_client_quietly(client)
        http_client.close()


def request_anthropic_plan(
    settings: Settings,
    prompt: str,
    reference_image_path: str | Path | None = None,
    reference_image_paths: Sequence[str | Path] | None = None,
) -> str:
    return request_anthropic_plan_with_metadata(
        settings,
        prompt,
        reference_image_path=reference_image_path,
        reference_image_paths=reference_image_paths,
    ).text


def request_anthropic_plan_with_metadata(
    settings: Settings,
    prompt: str,
    reference_image_path: str | Path | None = None,
    reference_image_paths: Sequence[str | Path] | None = None,
    stream_callback: Callable[[str], None] | None = None,
    cancel_event: Any | None = None,
    stream_activity_callback: Callable[[dict[str, Any]], None] | None = None,
    native_messages: Sequence[Mapping[str, Any]] | None = None,
    native_tools: Sequence[Mapping[str, Any]] | None = None,
) -> LlmPlanResponse:
    validate_provider_api_key(settings.llm_api_key)
    try:
        import anthropic
        import httpx
    except ImportError as exc:
        raise RuntimeError(
            "The 'anthropic' package is not installed. Run pip install -r requirements.txt and try again."
        ) from exc

    image_paths = normalize_reference_image_paths(reference_image_path, reference_image_paths)
    user_content: Any = prompt
    if image_paths:
        image_blocks = []
        for image_path_value in image_paths:
            image_path = resolve_existing_image_path(image_path_value)
            mime_type = mimetypes.guess_type(str(image_path))[0] or "image/png"
            image_blocks.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": mime_type,
                        "data": base64.b64encode(image_path.read_bytes()).decode("ascii"),
                    },
                }
            )
        user_content = [
            {"type": "text", "text": prompt},
            *image_blocks,
        ]

    http_client = httpx.Client(verify=httpx.create_ssl_context(), follow_redirects=False)
    client_kwargs: dict[str, Any] = {
        **anthropic_auth(settings.gateway if settings.llm_provider == "custom" else None, http_client, settings.llm_api_key,
                         streaming=stream_callback is not None and not image_paths),
        "http_client": http_client,
        **_llm_sdk_retry_kwargs(settings),
    }
    provider_id = normalize_provider_name(settings.llm_provider)
    if provider_id in {"custom", "deepseek"}:
        client_kwargs["base_url"] = endpoint_for_protocol(
            settings.llm_base_url, "messages", provider=provider_id
        )
    client = anthropic.Anthropic(**client_kwargs)
    watcher_stop, watcher = _start_provider_cancel_watcher(client, cancel_event, name="vrcforge-messages-cancel")
    response_source = "deepseek-messages" if provider_id == "deepseek" else "anthropic"
    try:
        request_payload = build_anthropic_request_payload(settings, user_content)
        native_mode = native_messages is not None or native_tools is not None
        if native_mode:
            system_messages = [str(message.get("content") or "") for message in native_messages or ()
                               if message.get("role") == "system" and message.get("content")]
            if system_messages:
                request_payload["system"] = "\n\n".join(
                    part for part in [str(request_payload.get("system") or ""), *system_messages] if part
                )
            request_payload["messages"] = _native_messages_to_anthropic(native_messages or ())
            declarations = _native_tools_to_anthropic(native_tools or ())
            if declarations:
                request_payload["tools"] = declarations
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("Messages request cancelled.")
        if stream_callback is not None and not image_paths:
            chunks: list[str] = []
            message_stopped = False
            active_blocks: dict[int, dict[str, Any]] = {}
            completed_blocks: set[int] = set()
            with client.messages.stream(**request_payload) as stream:
                for event in stream:
                    if cancel_event is not None and cancel_event.is_set():
                        raise RuntimeError("Messages stream cancelled.")
                    event_type = str(get_value(event, "type") or "")
                    if event_type == "message_stop":
                        message_stopped = True
                    index_value = get_value(event, "index")
                    index = int(index_value) if isinstance(index_value, int) else -1
                    delta = get_value(event, "delta")
                    if native_mode and event_type == "content_block_start":
                        block = get_value(event, "content_block") or {}
                        if str(get_value(block, "type") or "") == "tool_use":
                            active_blocks[index] = {
                                "id": str(get_value(block, "id") or ""),
                                "name": str(get_value(block, "name") or ""),
                                "arguments": "",
                            }
                        elif index >= 0:
                            active_blocks[index] = {"block": dict(block) if isinstance(block, Mapping) else block.model_dump()}
                    if native_mode and event_type == "content_block_delta" and index in active_blocks:
                        delta_type = str(get_value(delta, "type") or "")
                        if delta_type == "input_json_delta":
                            active_blocks[index]["arguments"] += str(get_value(delta, "partial_json") or "")
                    if native_mode and event_type == "content_block_stop" and index >= 0:
                        completed_blocks.add(index)
                    if event_type in {"content_block_start", "content_block_delta", "message_start", "message_delta"}:
                        _provider_activity(stream_activity_callback)
                    text = str(get_value(delta, "text") or "")
                    if not text:
                        continue
                    chunks.append(text)
                    stream_callback(text)
                final_message = stream.get_final_message()
            if native_mode:
                if not message_stopped and any(block.get("name") for block in active_blocks.values()):
                    raise ConnectionError("Messages tool stream ended before message_stop.")
                partial_calls: list[dict[str, Any]] = []
                completed_content: list[dict[str, Any]] = []
                raw_tool_arguments: dict[str, str] = {}
                all_blocks = as_list(get_value(final_message, "content"))
                for index, block in enumerate(all_blocks):
                    if index not in completed_blocks:
                        active = active_blocks.get(index)
                        if isinstance(active, dict) and active.get("name"):
                            partial_calls.append({"id": active.get("id", ""), "function": {
                                "name": active.get("name", ""), "arguments": active.get("arguments", ""),
                            }})
                        continue
                    raw = dict(block) if isinstance(block, Mapping) else block.model_dump()
                    if raw.get("type") == "tool_use":
                        active = active_blocks.get(index)
                        if active is not None and active.get("arguments"):
                            raw_tool_arguments[str(active.get("id") or "")] = str(active["arguments"])
                    completed_content.append(raw)
                native_response = {
                    "content": completed_content,
                    "stop_reason": get_value(final_message, "stop_reason"),
                    "usage": get_value(final_message, "usage"),
                    "model": get_value(final_message, "model"),
                }
                return _native_anthropic_response(
                    settings, native_response, source=response_source,
                    completed_indices=set(range(len(completed_content))),
                    partial_calls=partial_calls, raw_tool_arguments=raw_tool_arguments,
                    streamed_text="".join(chunks),
                )
            finish_reason = _provider_finish_reason(get_value(final_message, "stop_reason"))
            is_truncated = finish_reason == "max_tokens"
            return LlmPlanResponse(
                text="".join(chunks) or extract_anthropic_message_text(final_message),
                reasoning=extract_llm_reasoning_trace(final_message, settings, source=response_source),
                usage=extract_llm_token_usage(final_message, settings, source=response_source),
                finish_reason="length" if is_truncated else finish_reason,
                model=actual_response_model(final_message),
                truncation=_truncation_metadata(settings) if is_truncated else {},
            )
        response = client.messages.create(
            **request_payload,
        )
        if native_mode:
            return _native_anthropic_response(settings, response, source=response_source)
        finish_reason = _provider_finish_reason(get_value(response, "stop_reason"))
        is_truncated = finish_reason == "max_tokens"
        return LlmPlanResponse(
            text=extract_anthropic_message_text(response),
            reasoning=extract_llm_reasoning_trace(response, settings, source=response_source),
            usage=extract_llm_token_usage(response, settings, source=response_source),
            finish_reason="length" if is_truncated else finish_reason,
            model=actual_response_model(response),
            truncation=_truncation_metadata(settings) if is_truncated else {},
        )
    except Exception as exc:  # noqa: BLE001
        if image_paths:
            raise RuntimeError(format_multimodal_error(exc, settings, True, provider_display_name(settings.llm_provider))) from exc
        if provider_id == "deepseek":
            raise RuntimeError(
                format_deepseek_messages_error(
                    exc,
                    settings,
                    str(client_kwargs.get("base_url") or settings.llm_base_url),
                )
            ) from exc
        raise RuntimeError(format_anthropic_error(exc, settings.llm_model or DEFAULT_ANTHROPIC_MODEL)) from exc
    finally:
        watcher_stop.set()
        if watcher is not None:
            watcher.join(0.2)
        _close_provider_client_quietly(client)
        http_client.close()


def normalize_reference_image_paths(
    reference_image_path: str | Path | None = None,
    reference_image_paths: Sequence[str | Path] | str | Path | None = None,
) -> list[str | Path]:
    candidates: list[str | Path] = []
    if reference_image_path:
        candidates.append(reference_image_path)
    if isinstance(reference_image_paths, (str, Path)):
        candidates.append(reference_image_paths)
    elif reference_image_paths:
        candidates.extend(path for path in reference_image_paths if path)

    image_paths: list[str | Path] = []
    seen: set[str] = set()
    for path in candidates:
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        image_paths.append(path)
    return image_paths


def _close_provider_client(client: Any) -> None:
    close = getattr(client, "close", None)
    if callable(close):
        close()


def _close_provider_client_quietly(client: Any) -> None:
    try:
        _close_provider_client(client)
    except Exception:  # noqa: BLE001 - cleanup must not mask provider outcome.
        return


def _provider_thought_marker(response: Any) -> bool:
    for candidate in as_list(get_value(response, "candidates")):
        content = get_value(candidate, "content")
        for part in as_list(get_value(content, "parts")):
            if get_value(part, "thought") is True:
                return True
    return False


def _provider_activity(callback: Callable[[dict[str, Any]], None] | None) -> None:
    if callback is not None:
        callback({"kind": "provider_activity"})


def _start_provider_cancel_watcher(
    client: Any, cancel_event: Any | None, *, name: str,
) -> tuple[threading.Event, threading.Thread | None]:
    stopped = threading.Event()
    if cancel_event is None:
        return stopped, None

    def watch() -> None:
        while not stopped.is_set():
            if cancel_event.wait(0.05):
                _close_provider_client(client)
                return

    thread = threading.Thread(target=watch, name=name, daemon=True)
    thread.start()
    return stopped, thread


def resolve_existing_image_path(image_path: str | Path) -> Path:
    resolved = Path(image_path).expanduser()
    if not resolved.is_absolute():
        resolved = Path.cwd() / resolved
    resolved = resolved.resolve()
    if not resolved.exists() or not resolved.is_file():
        raise RuntimeError(f"Reference image file does not exist: {resolved}")
    return resolved


def image_path_to_data_url(image_path: str | Path) -> str:
    resolved = resolve_existing_image_path(image_path)
    mime_type = mimetypes.guess_type(str(resolved))[0] or "image/png"
    encoded = base64.b64encode(resolved.read_bytes()).decode("ascii")
    return f"data:{mime_type};base64,{encoded}"


def build_google_genai_image_part(types_module: Any, image_path: str | Path) -> Any:
    resolved = resolve_existing_image_path(image_path)
    mime_type = mimetypes.guess_type(str(resolved))[0] or "image/png"
    return types_module.Part.from_bytes(data=resolved.read_bytes(), mime_type=mime_type)


def resolve_vertex_ai_project_location(base_url: str) -> tuple[str, str]:
    """Resolve Vertex AI project/location from env or a compact dashboard field.

    The dashboard Base URL field is reused for Vertex metadata because Vertex
    does not use an OpenAI-style endpoint. Supported values include
    ``project=my-project;location=us-central1`` and ``my-project/us-central1``.
    """
    project = os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("GOOGLE_GENAI_PROJECT") or ""
    location = os.environ.get("GOOGLE_CLOUD_LOCATION") or os.environ.get("GOOGLE_GENAI_LOCATION") or "us-central1"
    value = (base_url or "").strip()

    if value:
        parsed: dict[str, str] = {}
        for part in value.replace(",", ";").split(";"):
            if "=" not in part:
                continue
            key, raw_value = part.split("=", 1)
            parsed[key.strip().lower()] = raw_value.strip()
        if parsed:
            project = parsed.get("project") or parsed.get("project_id") or project
            location = parsed.get("location") or parsed.get("region") or location
        elif "/" in value:
            left, right = value.split("/", 1)
            project = left.strip() or project
            location = right.strip() or location
        else:
            project = value

    if not project:
        raise RuntimeError(
            "Google Vertex AI requires a project id. Set GOOGLE_CLOUD_PROJECT or enter "
            "project=<id>;location=<region> in the dashboard Vertex config field."
        )
    return project, location or "us-central1"


def _native_chat_response(settings: Settings, response: Any, *, source: str, response_model: str = "") -> LlmPlanResponse:
    choices = as_list(get_value(response, "choices"))
    choice = choices[0] if choices else {}
    message = get_value(choice, "message") or {}
    finish_reason = str(get_value(choice, "finish_reason") or "")
    tool_calls: list[dict[str, Any]] = []
    for call in as_list(get_value(message, "tool_calls")):
        function = get_value(call, "function") or {}
        call_id = str(get_value(call, "id") or "")
        if not call_id or any(item["id"] == call_id for item in tool_calls):
            raise RuntimeError("Native Chat returned an empty or duplicate tool call ID.")
        tool_calls.append(
            {
                "id": call_id,
                "type": str(get_value(call, "type") or "function"),
                "function": {
                    "name": str(get_value(function, "name") or ""),
                    "arguments": str(get_value(function, "arguments") or ""),
                },
            }
        )
    receipt: dict[str, Any] = {
        "role": str(get_value(message, "role") or "assistant"),
        "content": get_value(message, "content"),
        "tool_calls": tool_calls,
    }
    reasoning_content = get_value(message, "reasoning_content")
    if reasoning_content is not None:
        receipt["reasoning_content"] = reasoning_content
    responses_output = get_value(message, "responses_output")
    if source.endswith("-responses") and responses_output is not None:
        receipt["responses_output"] = responses_output
    return LlmPlanResponse(
        text=extract_openai_message_text(response),
        reasoning=extract_llm_reasoning_trace({"choices": [{"message": {}}]}, settings, source=source),
        usage=extract_llm_token_usage(response, settings, source=source),
        assistant_message=receipt,
        finish_reason=finish_reason,
        model=response_model or actual_response_model(response),
    )


def extract_openai_message_text(response: Any) -> str:
    choices = get_value(response, "choices") or []
    if not choices:
        return ""

    message = get_value(choices[0], "message")
    content = get_value(message, "content") if message is not None else ""
    if isinstance(content, str):
        return content

    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            text = get_value(block, "text")
            if text:
                parts.append(text)
            elif isinstance(block, dict) and block.get("text"):
                parts.append(str(block["text"]))
        return "\n".join(parts)

    return str(content or "")


def extract_anthropic_message_text(response: Any) -> str:
    content = getattr(response, "content", None) or []
    if not content:
        return ""

    parts: list[str] = []
    for block in content:
        text = getattr(block, "text", None)
        if text:
            parts.append(text)
        elif isinstance(block, dict) and block.get("text"):
            parts.append(str(block["text"]))
    return "\n".join(parts)


def extract_llm_reasoning_trace(response: Any, settings: Settings, source: str = "") -> dict[str, Any]:
    """Extract provider-returned visible reasoning/thinking fields.

    This intentionally does not invent chain-of-thought. It only surfaces fields
    the provider response explicitly returned, such as DeepSeek
    ``reasoning_content``, Anthropic ``thinking`` blocks, Gemini thought
    summaries, OpenRouter ``reasoning_details``, or opaque OpenAI reasoning
    items.
    """
    items: list[dict[str, Any]] = []
    redacted = False

    def add_item(title: str, value: Any, kind: str = "reasoning", opaque: bool = False) -> None:
        nonlocal redacted
        if value is None:
            return
        text = stringify_reasoning_value(value)
        if not text and not opaque:
            return
        if len(items) >= 8:
            return
        entry: dict[str, Any] = {
            "title": title,
            "kind": kind,
            "text": text,
        }
        if opaque:
            entry["opaque"] = True
            redacted = True
        items.append(entry)

    choices = as_list(get_value(response, "choices"))
    if choices:
        message = get_value(choices[0], "message")
        if message is not None:
            add_item("reasoning_content", get_value(message, "reasoning_content"), "reasoning")
            add_item("reasoning", get_value(message, "reasoning"), "reasoning")
            add_item("thinking", get_value(message, "thinking"), "thinking")
            add_item("reasoning_details", get_value(message, "reasoning_details"), "reasoning_details")

    for block in as_list(get_value(response, "content")):
        block_type = str(get_value(block, "type") or "").strip().lower()
        if block_type == "thinking":
            add_item("thinking", get_value(block, "thinking") or get_value(block, "text"), "thinking")
        elif block_type == "redacted_thinking":
            add_item("redacted thinking", "Provider returned an opaque thinking block.", "thinking", opaque=True)

    for item in as_list(get_value(response, "output")):
        item_type = str(get_value(item, "type") or "").strip().lower()
        if item_type != "reasoning":
            continue
        summary = get_value(item, "summary")
        if summary:
            add_item("reasoning summary", summary, "summary")
        encrypted = get_value(item, "encrypted_content")
        if encrypted:
            add_item("encrypted reasoning item", "Provider returned encrypted reasoning for continuity.", "encrypted", opaque=True)

    for candidate in as_list(get_value(response, "candidates")):
        content = get_value(candidate, "content")
        for part in as_list(get_value(content, "parts")):
            if bool(get_value(part, "thought")):
                add_item("thought summary", get_value(part, "text"), "summary")

    return {
        "schema": "vrcforge.llm_reasoning.v1",
        "provider": normalize_provider_name(settings.llm_provider),
        "providerLabel": provider_display_name(settings.llm_provider),
        "model": settings.llm_model,
        "source": source,
        "collapsedDefault": True,
        "redacted": redacted,
        "itemCount": len(items),
        "items": items,
    }


def extract_llm_token_usage(response: Any, settings: Settings, source: str = "") -> dict[str, Any]:
    """Extract provider-reported token usage without estimating missing values."""
    usage = (
        get_value(response, "usage")
        or get_value(response, "usage_metadata")
        or get_value(response, "usageMetadata")
        or {}
    )
    input_tokens = first_usage_int(
        usage,
        (
            "prompt_tokens",
            "promptTokens",
            "prompt_token_count",
            "promptTokenCount",
            "input_tokens",
            "inputTokens",
            "input_token_count",
            "inputTokenCount",
        ),
    )
    output_tokens = first_usage_int(
        usage,
        (
            "completion_tokens",
            "completionTokens",
            "candidates_token_count",
            "candidatesTokenCount",
            "output_tokens",
            "outputTokens",
            "output_token_count",
            "outputTokenCount",
        ),
    )
    total_tokens = first_usage_int(
        usage,
        (
            "total_tokens",
            "totalTokens",
            "total_token_count",
            "totalTokenCount",
        ),
    )
    cache_read_tokens = first_usage_int(
        usage,
        (
            "cached_tokens",
            "cachedTokens",
            "cache_read_input_tokens",
            "cacheReadInputTokens",
            "cacheReadTokens",
        ),
    )
    if cache_read_tokens is None:
        for details_key in ("prompt_tokens_details", "input_tokens_details"):
            cache_read_tokens = first_usage_int(get_value(usage, details_key), ("cached_tokens",))
            if cache_read_tokens is not None:
                break
    cache_write_tokens = first_nonnegative_usage_int(
        usage,
        (
            "cache_write_tokens",
            "cacheWriteTokens",
            "cache_creation_input_tokens",
            "cacheCreationInputTokens",
        ),
    )
    if cache_write_tokens is None:
        for details_key in ("prompt_tokens_details", "input_tokens_details"):
            cache_write_tokens = first_nonnegative_usage_int(
                get_value(usage, details_key),
                (
                    "cache_write_tokens",
                    "cacheWriteTokens",
                    "cache_creation_input_tokens",
                    "cacheCreationInputTokens",
                ),
            )
            if cache_write_tokens is not None:
                break
    if total_tokens is None and input_tokens is not None and output_tokens is not None:
        total_tokens = input_tokens + output_tokens

    exact = input_tokens is not None or output_tokens is not None or total_tokens is not None
    payload: dict[str, Any] = {
        "schema": "vrcforge.provider_usage.v1",
        "provider": normalize_provider_name(settings.llm_provider),
        "providerLabel": provider_display_name(settings.llm_provider),
        "model": settings.llm_model,
        "source": source,
        "exact": exact,
    }
    if input_tokens is not None:
        payload["inputTokens"] = input_tokens
    if output_tokens is not None:
        payload["outputTokens"] = output_tokens
    if total_tokens is not None:
        payload["totalTokens"] = total_tokens
    if cache_read_tokens is not None:
        payload["cacheReadTokens"] = cache_read_tokens
    if cache_write_tokens is not None:
        payload["cacheWriteTokens"] = cache_write_tokens
    if not exact:
        payload["unavailableReason"] = "provider_usage_missing"
    return payload


def first_usage_int(container: Any, keys: Sequence[str]) -> int | None:
    for key in keys:
        value = get_value(container, key)
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            return max(0, value)
        if isinstance(value, float) and value.is_integer():
            return max(0, int(value))
        if isinstance(value, str) and value.strip().isdigit():
            return max(0, int(value.strip()))
    return None


def first_nonnegative_usage_int(container: Any, keys: Sequence[str]) -> int | None:
    """Read a provider count only when it is a genuine non-negative integer."""
    for key in keys:
        value = get_value(container, key)
        if isinstance(value, bool):
            continue
        if isinstance(value, int) and value >= 0:
            return value
    return None


def get_value(value: Any, key: str) -> Any:
    if isinstance(value, dict):
        return value.get(key)
    if value is None:
        return None
    return getattr(value, key, None)


def as_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    if value is None:
        return []
    return [value]


def stringify_reasoning_value(value: Any, limit: int = 4000) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        text = value.strip()
    elif isinstance(value, list):
        parts = [stringify_reasoning_value(item, limit=limit) for item in value]
        text = "\n".join(part for part in parts if part)
    elif isinstance(value, dict):
        text = json.dumps(value, ensure_ascii=False, indent=2, default=str)
    else:
        model_dump = getattr(value, "model_dump", None)
        to_dict = getattr(value, "to_dict", None)
        if callable(model_dump):
            text = json.dumps(model_dump(), ensure_ascii=False, indent=2, default=str)
        elif callable(to_dict):
            text = json.dumps(to_dict(), ensure_ascii=False, indent=2, default=str)
        else:
            text = str(value).strip()
    if len(text) > limit:
        return text[: limit - 14].rstrip() + "\n[truncated]"
    return text


def format_openai_compatible_error(exc: Exception, settings: Settings) -> str:
    status_code = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None) or "unknown"
    message = str(exc).strip()
    provider_name = provider_display_name(settings.llm_provider)

    if status_code == 429:
        return (
            f"{provider_name} quota was exhausted for model '{settings.llm_model}'.\n"
            "Try a lighter model, check provider billing/quota, or retry after the quota window resets.\n"
            f"Original error: {message}"
        )

    if status_code in {401, 403}:
        return (
            f"{provider_name} rejected the API key while calling model '{settings.llm_model}'.\n"
            f"Check {settings.llm_api_key_env} or the saved dashboard API config.\n"
            f"Original error: {message}"
        )

    return (
        f"{provider_name} request failed for model '{settings.llm_model}' via OpenAI-compatible endpoint "
        f"'{settings.llm_base_url}' with HTTP {status_code}.\nOriginal error: {message}"
    )


def format_deepseek_messages_error(
    exc: Exception,
    settings: Settings,
    endpoint: str,
) -> str:
    status_code = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None) or "unknown"
    message = str(exc).strip()
    model = settings.llm_model
    endpoint_line = f"DeepSeek Messages endpoint: '{endpoint}'.\n"

    if status_code == 429:
        return (
            f"DeepSeek quota was exhausted for model '{model}'.\n"
            "Check DeepSeek billing/quota or retry after the quota window resets.\n"
            f"{endpoint_line}Original error: {message}"
        )

    if status_code in {401, 403}:
        key_origin = str(settings.llm_api_key_env or "").strip()
        key_guidance = (
            f"Check {key_origin} or the saved dashboard API config."
            if key_origin
            else "Check the saved dashboard API config."
        )
        return (
            f"DeepSeek rejected the API key while calling model '{model}'.\n"
            f"{key_guidance}\n{endpoint_line}Original error: {message}"
        )

    return (
        f"DeepSeek Messages request failed for model '{model}' via endpoint "
        f"'{endpoint}' with HTTP {status_code}.\nOriginal error: {message}"
    )


def format_anthropic_error(exc: Exception, model: str) -> str:
    status_code = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None) or "unknown"
    message = str(exc).strip()

    if status_code == 429:
        return (
            f"Anthropic quota was exhausted for model '{model}'.\n"
            "Check Anthropic billing/quota or retry after the quota window resets.\n"
            f"Original error: {message}"
        )

    if status_code in {401, 403}:
        return (
            f"Anthropic rejected the x-api-key while calling model '{model}'.\n"
            "Check ANTHROPIC_API_KEY or the saved dashboard API config.\n"
            f"Original error: {message}"
        )

    return f"Anthropic request failed for model '{model}' with HTTP {status_code}.\nOriginal error: {message}"


def format_multimodal_error(exc: Exception, settings: Settings, has_image: bool, provider_name: str) -> str:
    if not has_image:
        status_code = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None) or "unknown"
        return (
            f"{provider_name} request failed for model '{settings.llm_model}' with HTTP {status_code}.\n"
            f"Original error: {str(exc).strip()}"
        )

    status_code = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None) or "unknown"
    message = str(exc).strip()
    return (
        f"{provider_name} model '{settings.llm_model}' does not support image input, "
        "or this provider endpoint rejected the text+image request.\n"
        "Use a vision-capable model for reference-image face editing, or remove the reference image.\n"
        f"HTTP {status_code}. Original error: {message}"
    )


def provider_display_name(provider: str) -> str:
    return {
        "gemini": "Google AI Studio",
        "deepseek": "DeepSeek",
        "openai": "OpenAI",
        "chatgpt": "ChatGPT",
        "openrouter": "OpenRouter",
        "anthropic": "Anthropic",
        "ollama": "Ollama",
        "vertexai": "Google Vertex AI",
        "custom": "Custom",
    }[normalize_provider_name(provider)]


def read_plan_json(path: Path) -> BlendshapePlan:
    if not path.exists():
        raise RuntimeError(f"Plan JSON file does not exist: {path}")

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Plan JSON is not valid JSON: {path}") from exc

    try:
        return BlendshapePlan.model_validate(payload)
    except ValidationError as exc:
        raise RuntimeError(f"Plan JSON does not match the expected schema: {path}") from exc


def build_planner_prompt(
    export_payload: dict[str, Any],
    instruction: str,
    has_reference_image: bool = False,
    reference_image_count: int = 0,
    reference_image_labels: Sequence[str] | None = None,
) -> str:
    schema = {
        "summary": "string",
        "warnings": ["string"],
        "adjustments": [
            {
                "avatar_path": "string",
                "renderer_path": "string",
                "blendshape_name": "string",
                "target_weight": "0-100 float",
                "reason": "string",
                "confidence": "0-1 float",
            }
        ],
    }

    image_note = ""
    if has_reference_image:
        labels = [str(label) for label in (reference_image_labels or []) if str(label).strip()]
        label_text = "\n".join(f"- Image {index + 1}: {label}" for index, label in enumerate(labels))
        if not label_text:
            label_text = f"- {reference_image_count or 1} reference image(s) attached."
        image_note = (
            f"{reference_image_count or 1} image(s) are attached in this same request.\n"
            f"{label_text}\n"
            "Use original/current-face images only as the before/current baseline. Use target/reference images as the desired face or expression. "
            "If only target/reference images are provided, use them as the desired result. If only original/current images are provided, use them as visual context for the text instruction. "
            "Only translate visible facial style/expression cues into available face blendshapes; do not identify people or infer private traits.\n\n"
        )

    return (
        "You are a VRChat avatar blendshape planning assistant.\n"
        "Task: read the exported blendshape list, semantically match the user's intent, and return a JSON-only plan.\n"
        "Rules:\n"
        "1. Only use avatar_path, renderer_path, and blendshape_name values that already exist in the export JSON.\n"
        "2. target_weight must be a float between 0 and 100.\n"
        "3. Do not output Markdown. Output JSON only.\n"
        "4. If naming is inconsistent, do your best semantic match and explain ambiguities in warnings.\n"
        "5. Prefer a small, high-quality set of edits. Usually 3 to 12 adjustments is enough.\n"
        "6. If there is no safe match, return an empty adjustments array and explain why in warnings.\n\n"
        "7. Every adjustment must be directly supported by the user's instruction. Do not alter chest, body size, hair, teeth, "
        "clothing, or accessories unless the instruction explicitly asks for those areas.\n"
        "8. For face-expression requests, prefer eye, brow, cheek, jaw/face, mouth, and lip blendshapes. Do not use teeth/giza "
        "blendshapes unless teeth are explicitly requested.\n\n"
        f"{image_note}"
        f"Output JSON shape example: {json.dumps(schema, ensure_ascii=False)}\n\n"
        f"User instruction, authoritative: {instruction}\n\n"
        f"Exported Unity / VRChat blendshape data:\n{json.dumps(export_payload, ensure_ascii=False, indent=2)}\n\n"
        f"Before returning JSON, re-check that every adjustment directly answers this exact instruction: {instruction}"
    )


def validate_plan(
    plan: BlendshapePlan,
    export_payload: dict[str, Any],
    selected_avatar: SelectedAvatar,
    min_confidence: float,
    allow_low_confidence: bool,
) -> BlendshapePlan:
    allowed_targets = build_allowed_target_set(export_payload)
    warnings = list(plan.warnings)
    invalid_targets: list[str] = []
    low_confidence_adjustments: list[str] = []
    dedupe_index: dict[tuple[str, str, str], int] = {}
    deduped_adjustments: list[BlendshapeAdjustment] = []

    for adjustment in plan.adjustments:
        key = (adjustment.avatar_path, adjustment.renderer_path, adjustment.blendshape_name)

        if key not in allowed_targets:
            invalid_targets.append(
                f"- avatar={adjustment.avatar_path}, renderer={adjustment.renderer_path}, "
                f"blendshape={adjustment.blendshape_name}"
            )
            continue

        if adjustment.confidence < min_confidence:
            low_confidence_adjustments.append(
                f"- {adjustment.blendshape_name} on {adjustment.renderer_path}: "
                f"{adjustment.confidence:.2f} < {min_confidence:.2f}"
            )

        if key in dedupe_index:
            warnings.append(
                f"The planner returned duplicate edits for {adjustment.blendshape_name} on {adjustment.renderer_path}; "
                "the later target weight was kept."
            )
            deduped_adjustments[dedupe_index[key]] = adjustment
            continue

        dedupe_index[key] = len(deduped_adjustments)
        deduped_adjustments.append(adjustment)

    if invalid_targets:
        detail = "\n".join(invalid_targets)
        raise RuntimeError(
            "The planner returned blendshape targets that do not exist in the selected avatar export.\n"
            f"Selected avatar: {selected_avatar.avatar_path}\n{detail}"
        )

    if not deduped_adjustments:
        warning_text = "; ".join(warnings) if warnings else "The planner did not find a safe match."
        raise RuntimeError(f"No blendshape adjustments were generated. {warning_text}")

    if low_confidence_adjustments and not allow_low_confidence:
        detail = "\n".join(low_confidence_adjustments)
        raise RuntimeError(
            "The planner returned low-confidence adjustments. Re-run with a more specific prompt, lower "
            "--min-confidence, or use --allow-low-confidence if you want to accept the risk.\n"
            f"{detail}"
        )

    if low_confidence_adjustments:
        warnings.append("Low-confidence adjustments were allowed by CLI override.")

    return BlendshapePlan(summary=plan.summary, warnings=warnings, adjustments=deduped_adjustments)


def build_allowed_target_set(export_payload: dict[str, Any]) -> set[tuple[str, str, str]]:
    allowed: set[tuple[str, str, str]] = set()
    for avatar in export_payload.get("avatars") or []:
        avatar_path = avatar.get("avatarPath", "")
        for renderer in avatar.get("renderers") or []:
            renderer_path = renderer.get("rendererPath", "")
            for blendshape in renderer.get("blendshapes") or []:
                allowed.add((avatar_path, renderer_path, blendshape.get("name", "")))
    return allowed


def save_plan(output_path: Path, plan: BlendshapePlan) -> None:
    save_json(output_path, plan.model_dump())


def save_result(output_path: Path, result: McpResult) -> None:
    save_json(
        output_path,
        {
            "exit_code": result.exit_code,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "payload": result.payload,
        },
    )


def save_json(output_path: Path, payload: Any) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def save_text(output_path: Path, text: str) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(text, encoding="utf-8")


def render_preview(
    selected_avatar: SelectedAvatar,
    plan: BlendshapePlan,
    export_source: str,
    using_mock_execute: bool,
) -> str:
    lines = [
        f"Export source: {export_source}",
        f"Execution mode: {'mock' if using_mock_execute else 'live-unity'}",
        f"Target avatar: {selected_avatar.avatar_path}",
        f"Scene: {selected_avatar.scene_name}",
        f"Available renderers: {selected_avatar.renderer_count}",
        f"Available blendshapes: {selected_avatar.blendshape_count}",
        f"Plan summary: {plan.summary}",
        f"Planned adjustments: {len(plan.adjustments)}",
    ]

    for adjustment in plan.adjustments:
        lines.append(
            f"- {adjustment.renderer_path} :: {adjustment.blendshape_name} -> {adjustment.target_weight:.2f} "
            f"(confidence={adjustment.confidence:.2f})"
        )

    if plan.warnings:
        lines.append("Warnings:")
        lines.extend(f"- {warning}" for warning in plan.warnings)

    return "\n".join(lines)


def render_apply_payload_json(selected_avatar: SelectedAvatar, plan: BlendshapePlan) -> str:
    payload = {
        "tool": "vrc_apply_blendshapes",
        "params": {
            "avatarPath": selected_avatar.avatar_path,
            "adjustments": [
                {
                    "rendererPath": adjustment.renderer_path,
                    "blendshapeName": adjustment.blendshape_name,
                    "targetWeight": adjustment.target_weight,
                    "reason": adjustment.reason,
                    "confidence": adjustment.confidence,
                }
                for adjustment in plan.adjustments
            ],
            "saveAssets": False,
        },
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def apply_blendshape_plan_direct(settings: Settings, selected_avatar: SelectedAvatar, plan: BlendshapePlan) -> McpResult:
    adjustments = [
        {
            "rendererPath": adjustment.renderer_path,
            "blendshapeName": adjustment.blendshape_name,
            "targetWeight": adjustment.target_weight,
        }
        for adjustment in plan.adjustments
    ]
    if not adjustments:
        payload = {"ok": True, "appliedCount": 0, "applied": []}
        return McpResult(exit_code=0, stdout=json.dumps(payload, ensure_ascii=False), stderr="", payload=payload)

    return invoke_unity_mcp(
        settings,
        "vrc_apply_blendshapes",
        {
            "avatarPath": selected_avatar.avatar_path,
            "adjustments": adjustments,
            "saveAssets": False,
        },
    )


def mock_execute_payload(apply_payload: str, selected_avatar: SelectedAvatar, export_source: str) -> McpResult:
    payload = {
        "mode": "mock",
        "message": "Skipped Unity execution and returned a mock success result.",
        "avatarPath": selected_avatar.avatar_path,
        "exportSource": export_source,
        "generatedPayloadLineCount": len(apply_payload.splitlines()),
        "generatedPayloadPreview": apply_payload.splitlines()[:12],
    }
    return McpResult(
        exit_code=0,
        stdout=json.dumps(payload, ensure_ascii=False, indent=2),
        stderr="",
        payload=payload,
    )


def invoke_unity_mcp(
    settings: Settings,
    tool_name: str,
    params: dict[str, Any],
    *,
    execution_context: dict[str, Any] | None = None,
    preserve_tool_error: bool = True,
) -> McpResult:
    """Invoke Core with lossless tool-error results unless an internal caller opts out."""

    if isinstance(execution_context, dict) and execution_context.get("lane") == "approved_write":
        raise _unity_mcp_pre_route_error(
            "Approved Unity writes require the gateway-bound execution capability; explicit contexts are rejected.",
            cause_code="approved_execution_context_rejected",
            core_tool=tool_name,
            failure_phase="gateway_policy",
        )
    active_plan = current_approved_unity_execution()
    job_poll = is_readonly_job_poll(tool_name, params, execution_context)
    direct_read = job_poll or is_direct_read_call(tool_name, params)
    transport_context = execution_context
    core_project = str(
        params.get("projectPath")
        or params.get("project_path")
        or settings.unity_project_path
        or ""
    ).strip()
    core_descriptor = Path(core_project) / "Library" / "VRCForge" / "mcp-core.json" if core_project else None
    core_marker_paths = (
        "Assets/VRCForge/Core/MCP/VRCForgeCommandAttribute.cs",
        "Assets/VRCForge/Core/MCP/VRCForgeInputAttribute.cs",
        "Assets/VRCForge/Core/MCP/VRCForgeToolRegistry.cs",
        "Assets/VRCForge/Core/MCP/VRCForgeToolResult.cs",
        "Assets/VRCForge/Editor/MCP/VRCForgeMcpCoreServer.cs",
    )
    missing_core_markers = [
        relative_path
        for relative_path in core_marker_paths
        if not core_project or not (Path(core_project) / relative_path).is_file()
    ]
    core_installed = bool(core_project and not missing_core_markers)

    if not core_project:
        raise _unity_mcp_pre_route_error(
            "No Unity project is selected for VRCForge MCP Core. "
            "Select the project that is currently open in Unity and retry.",
            cause_code="unity_project_not_selected",
            core_tool=tool_name,
            failure_phase="project_selection",
        )

    # A status-only peer call reads an already submitted job, including while
    # Unity is busy or modal. Native UI probing is not its availability source.
    editor_blocker = {} if job_poll else probe_unity_reload_dialog(core_project)
    # Partial control text leaves Reload unknown even though window enumeration succeeded.
    if editor_blocker.get("available") is not True and isinstance(editor_blocker.get("probeError"), dict):
        probe_error = editor_blocker["probeError"]
        cause = str(probe_error.get("message") or "").strip()
        process_id = editor_blocker.get("unityProcessId")
        pid_filter = f", params.processId={process_id}" if process_id else ""
        raise _unity_mcp_pre_route_error(
            "The window inspection did not establish whether Reload is open. "
            f"{tool_name} was not sent to Core." + (f" Window inspection error: {cause}" if cause else ""),
            cause_code=str(probe_error.get("code") or "unity_editor_window_probe_failed"),
            core_tool=tool_name,
            failure_phase="editor_window_probe",
            details={
                "editorBlocker": editor_blocker,
                "nextAction": (
                    "The current project's Unity windows can be inspected with agent_desktop_action "
                    f"(action=computer_use, params.operation=list_windows{pid_filter}), then window_state on a returned "
                    "windowHandle to view the dialog or the editor."
                ),
            },
        )
    if editor_blocker.get("blocked") is True:
        raise _unity_mcp_pre_route_error(
            "Unity is waiting for the Reload dialog to be resolved before editor tools can run. "
            "Choose Reload in the target Unity window, then retry the same operation.",
            cause_code="unity_editor_reload_dialog",
            core_tool=tool_name,
            failure_phase="domain_reload_confirmation",
            retryable=True,
            details={"editorBlocker": editor_blocker},
        )
    if core_descriptor is not None and not core_descriptor.is_file() and not core_installed:
        missing_names = ", ".join(Path(path).name for path in missing_core_markers)
        raise _unity_mcp_pre_route_error(
            f"The selected Unity project '{core_project}' does not contain a complete "
            f"VRCForge MCP2 package. Missing required files: {missing_names}. "
            "Select the project that is currently open in Unity or reimport VRCForge.unitypackage.",
            cause_code="unity_core_package_incomplete",
            core_tool=tool_name,
            failure_phase="core_discovery",
            details={"missingCoreFiles": [str(path) for path in missing_core_markers]},
        )

    if (
        isinstance(active_plan, ApprovedUnityExecutionPlan)
        and execution_context is None
        # A prepared workflow may deliberately freeze a read before its write
        # (for example shader scope validation). Consume that exact entry;
        # incidental strict reads must not consume the next, different write.
        and (
            not direct_read
            or active_plan.diagnostic_context().get("unityToolName") == tool_name
        )
    ):
        try:
            if core_descriptor is None or not core_descriptor.is_file():
                if core_installed:
                    # Domain reload can remove the descriptor after an approved
                    # import completed but before the next exact plan entry is
                    # claimed. Waiting here is safe: no one-use execution id or
                    # Core transport attempt exists yet, so no write is replayed.
                    attempts = max(1, int(settings.unity_mcp_retries or 1))
                    backoff = max(0.0, float(settings.unity_mcp_retry_backoff_seconds or 0))
                    for attempt in range(1, attempts):
                        time.sleep(backoff * attempt)
                        if core_descriptor.is_file():
                            break
                if core_descriptor is None or not core_descriptor.is_file():
                    if core_installed:
                        raise _unity_mcp_pre_route_error(
                            f"VRCForge MCP Core is installed but not ready in the selected "
                            f"Unity project '{core_project}'; its runtime descriptor is missing.",
                            cause_code="unity_core_starting",
                            retryable=True,
                            core_tool=tool_name,
                            failure_phase="domain_reload",
                            details={"descriptorPresent": False, "coreSourcePresent": True},
                        )
                    raise _unity_mcp_pre_route_error(
                        f"The selected Unity project '{core_project}' does not contain a complete "
                        "VRCForge MCP2 package.",
                        cause_code="unity_core_package_incomplete",
                        core_tool=tool_name,
                        failure_phase="core_discovery",
                        details={"missingCoreFiles": [str(path) for path in missing_core_markers]},
                    )
            claim = active_plan.claim(tool_name, params, core_project)
        except ApprovedUnityExecutionError as exc:
            raise _unity_mcp_pre_route_error(
                str(exc),
                cause_code="approved_execution_claim_rejected",
                core_tool=tool_name,
                failure_phase="approved_execution_claim",
            ) from exc

        claim_context = dict(claim.execution_context)
        try:
            # Approved writes routinely outlast the interactive read window
            # (large package imports, full-project checkpoints). Losing the
            # receipt after the Core has already mutated the project is worse
            # than waiting: the agent cannot tell success from failure and the
            # durable recovery record would contradict reality. Long-window
            # floor applies only inside an approved execution claim.
            write_window_floor = 300 if claim_context.get("lane") in {
                "external_mcp_write", "approved_write"
            } else 1
            core_client = UnityMcpCoreClient(
                core_project,
                timeout_seconds=max(write_window_floor, min(int(settings.unity_mcp_timeout_seconds or 30), 600)),
            )
        except UnityMcpCoreError as exc:
            claim.uncertain()
            raise UnityMcpError(
                str(exc),
                cause_code=exc.cause_code,
                retryable=exc.retryable,
                core_tool=tool_name,
                failure_layer="unity_core_pre_route",
                failure_phase="core_handshake",
                operation_kind="write",
                tool_routing_started=False,
                mutation_started=False,
                committed=False,
                commit_state="not_started",
            ) from exc
        except Exception as exc:  # noqa: BLE001 - the managed write tool was not routed.
            claim.uncertain()
            raise UnityMcpError(
                "The managed Unity write could not prepare its Core connection.",
                cause_code="unity_request_failed",
                core_tool=tool_name,
                failure_layer="unity_core_pre_route",
                failure_phase="core_handshake",
                operation_kind="write",
                tool_routing_started=False,
                mutation_started=False,
                committed=False,
                commit_state="not_started",
            ) from exc

        try:
            core_result = core_client.call_tool(
                tool_name,
                params,
                execution_context=claim_context,
            )
            # A response, including a rejected tool result, makes the one-use
            # identifier terminal.  Only an exception leaves transport outcome
            # uncertain and closes the remaining plan.
            claim.complete()
        except UnityMcpRuntimeStopped as exc:
            claim.uncertain()
            raise _unity_mcp_pre_route_error(
                str(exc),
                cause_code=exc.cause_code,
                retryable=False,
                core_tool=tool_name,
                failure_phase="runtime_dispatch",
            ) from exc
        except UnityMcpCoreError as exc:
            claim.uncertain()
            if getattr(exc, "request_sent", None) is False:
                raise _unity_mcp_pre_route_error(
                    str(exc),
                    cause_code=exc.cause_code,
                    retryable=exc.retryable,
                    core_tool=tool_name,
                    failure_phase="tool_dispatch",
                    details=getattr(exc, "details", None),
                ) from exc
            raise UnityMcpError(
                "The managed Unity write could not complete its single transport attempt.",
                cause_code=exc.cause_code,
                retryable=exc.retryable,
                core_tool=tool_name,
                failure_layer="unity_core_transport",
                failure_phase="tool_dispatch_or_response",
                operation_kind="write",
                tool_routing_started=getattr(exc, "tool_routing_started", None),
                mutation_started=getattr(exc, "mutation_started", None),
                committed=getattr(exc, "committed", None),
                commit_state=getattr(exc, "commit_state", ""),
                details=getattr(exc, "details", None),
            ) from exc
        except Exception as exc:  # noqa: BLE001 - unknown transport outcome fails closed.
            claim.uncertain()
            raise UnityMcpError(
                "The managed Unity write could not complete its single transport attempt.",
                cause_code="unity_request_failed",
                core_tool=tool_name,
                failure_layer="unity_core_transport",
                failure_phase="tool_dispatch_or_response",
                operation_kind="write",
                tool_routing_started=None,
                mutation_started=None,
                committed=None,
            ) from exc
        serialized = json.dumps(core_result, ensure_ascii=False, separators=(",", ":"))
        if core_result.get("isError") is True:
            if preserve_tool_error:
                return McpResult(
                    exit_code=1,
                    stdout=serialized,
                    stderr="",
                    payload=core_result,
                )
            detail = summarize_unity_mcp_core_rejection(core_result)
            suffix = f" Reason code: {detail}." if detail else ""
            raise UnityMcpError(
                f"Unity MCP Core rejected the managed tool execution.{suffix}",
                cause_code="unity_core_tool_rejected",
                core_tool=tool_name,
                raw_result=core_result,
            )
        return McpResult(exit_code=0, stdout=serialized, stderr="", payload=core_result)

    last_error: Exception | None = None

    for attempt in range(1, settings.unity_mcp_retries + 1):
        try:
            if core_descriptor is not None and core_descriptor.is_file():
                try:
                    core_client = UnityMcpCoreClient(
                        core_project,
                        timeout_seconds=max(1, min(int(settings.unity_mcp_timeout_seconds or 30), 600)),
                    )
                except UnityMcpCoreError as exc:
                    raise UnityMcpError(
                        str(exc),
                        cause_code=exc.cause_code,
                        retryable=exc.retryable,
                        core_tool=tool_name,
                        failure_layer="unity_core_pre_route",
                        failure_phase="core_handshake",
                        operation_kind=(
                            "read" if direct_read else "write"
                        ),
                        tool_routing_started=False,
                        mutation_started=False,
                        committed=False,
                        commit_state="not_started",
                    ) from exc
                core_result = (
                    core_client.call_tool(tool_name, params)
                    if transport_context is None
                    else core_client.call_tool(
                        tool_name,
                        params,
                        execution_context=transport_context,
                    )
                )
                serialized = json.dumps(core_result, ensure_ascii=False, separators=(",", ":"))
                if core_result.get("isError") is True:
                    if preserve_tool_error:
                        return McpResult(
                            exit_code=1,
                            stdout=serialized,
                            stderr="",
                            payload=core_result,
                        )
                    detail = summarize_unity_mcp_core_rejection(core_result)
                    suffix = f" Reason code: {detail}." if detail else ""
                    raise _UnityMcpToolRejectedError(
                        f"Unity MCP Core rejected the tool execution.{suffix}",
                        cause_code="unity_core_tool_rejected",
                        core_tool=tool_name,
                        raw_result=core_result,
                    )
                return McpResult(exit_code=0, stdout=serialized, stderr="", payload=core_result)
            if core_installed:
                raise UnityMcpError(
                    f"VRCForge MCP Core is installed but not ready in the selected "
                    f"Unity project '{core_project}'; its runtime descriptor is missing.",
                    cause_code="unity_core_starting",
                    retryable=True,
                    core_tool=tool_name,
                )
            raise UnityMcpError(
                f"The selected Unity project '{core_project}' does not contain a complete "
                "VRCForge MCP2 package."
            )
        except _UnityMcpToolRejectedError:
            raise
        except UnityMcpError as exc:
            if not exc.retryable:
                raise
            last_error = exc
            if attempt >= settings.unity_mcp_retries:
                break
            time.sleep(settings.unity_mcp_retry_backoff_seconds * attempt)
        except UnityMcpCoreError as exc:
            if not exc.retryable:
                details = getattr(exc, "details", None)
                raise UnityMcpError(
                    str(exc),
                    cause_code=exc.cause_code,
                    core_tool=tool_name,
                    failure_layer="unity_core_transport",
                    failure_phase="tool_dispatch_or_response",
                    operation_kind=(
                        "read" if direct_read else "write"
                    ),
                    tool_routing_started=details.get("requestSent") if isinstance(details, dict) else None,
                    mutation_started=(False if direct_read else None),
                    committed=(False if direct_read else None),
                    details=details,
                ) from exc
            last_error = exc
            if attempt >= settings.unity_mcp_retries:
                break
            time.sleep(settings.unity_mcp_retry_backoff_seconds * attempt)
        except Exception as exc:  # noqa: BLE001 - Unclassified failures are terminal, never transient.
            raise UnityMcpError(
                "VRCForge could not prepare the Unity request.",
                cause_code="unity_request_failed",
                core_tool=tool_name,
            ) from exc

    detail = f": {last_error}" if last_error else "."
    raise UnityMcpError(
        f"VRCForge could not reach the selected Unity project's MCP Core after retries{detail}",
        cause_code=str(getattr(last_error, "cause_code", "unity_core_unavailable")),
        retryable=bool(getattr(last_error, "retryable", True)),
        core_tool=tool_name,
    ) from last_error


def read_unity_mcp_core_status(settings: Settings) -> dict[str, Any]:
    """Read the selected project's VRCForge Core descriptor only."""
    project_value = str(settings.unity_project_path or "").strip()
    if not project_value:
        raise UnityMcpError("No Unity project is configured for VRCForge MCP Core.")
    project_root = Path(project_value)
    try:
        tools = UnityMcpCoreClient(
            project_root,
            timeout_seconds=max(1, min(int(settings.unity_mcp_timeout_seconds or 30), 600)),
        ).list_tools(exposure_layer="execution")
    except Exception as exc:  # noqa: BLE001 - present one actionable readiness message.
        raise UnityMcpError(
            "VRCForge MCP Core is not ready for the configured Unity project. "
            "Import the VRCForge unitypackage and open that project in Unity."
        ) from exc
    return {
        "protocolVersion": "2026-07-28",
        "transport": "vrcforge-mcp-core",
        "projectPath": str(project_root),
        "connected": True,
        "tools": tools,
        "instances": [{"projectPath": str(project_root), "instance": "project-scoped"}],
    }


def extract_mcp_error(payload: Any | None) -> str | None:
    if not isinstance(payload, dict):
        return None

    if payload.get("_mcp_status") == "error":
        return str(payload.get("error") or payload.get("message") or json.dumps(payload, ensure_ascii=False))

    if payload.get("isError") is True or payload.get("success") is False or payload.get("ok") is False:
        return str(payload.get("error") or payload.get("message") or json.dumps(payload, ensure_ascii=False))

    return None


def summarize_unity_mcp_core_rejection(payload: Any | None) -> str:
    if not isinstance(payload, dict):
        return ""
    structured = payload.get("structuredContent")
    code = str(structured.get("code") or "").strip() if isinstance(structured, dict) else ""
    return code if re.fullmatch(r"[a-z][a-z0-9_]{0,79}", code) else ""


def render_summary(
    selected_avatar: SelectedAvatar,
    plan: BlendshapePlan,
    result: McpResult,
    using_mock_execute: bool,
) -> str:
    lines = [
        f"Applied plan to avatar: {selected_avatar.avatar_path}",
        f"Execution mode: {'mock' if using_mock_execute else 'live-unity'}",
        f"Plan summary: {plan.summary}",
        f"Adjusted blendshapes: {len(plan.adjustments)}",
    ]

    if plan.warnings:
        lines.append("Warnings: " + " | ".join(plan.warnings))

    if result.stdout:
        lines.append("Unity MCP output:")
        lines.append(result.stdout)

    return "\n".join(lines)


def normalize_token(value: str) -> str:
    return value.strip().casefold()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
