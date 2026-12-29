"""Bounded runtime adapters for provider-specific model protocols.

Each adapter exclusively borrows one SDK client. It may contact only the
configured provider base URL, authenticates with the caller-validated bearer
credential, and never executes a returned tool call.
"""

from __future__ import annotations

from backend.diagnostics.request_details import RequestDetails, observe

from backend.providers.errors import reported_error
from backend.providers.clients import ProviderClients, client_lease, take_client
from backend.providers.gateway import Gateway, openai_client

import json
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from model_provider_adapters import validate_provider_api_key
from provider_protocol_negotiation import DEEPSEEK_FLASH_MODELS, DEEPSEEK_PRO_MODEL, require_explicit_provider_model


_OPENAI_RESOURCES_LOCK = threading.Lock()
_OPENAI_RESOURCES_ATTEMPTED = False


def ensure_openai_resources_loaded() -> bool:
    """Import ``openai.resources`` once on first OpenAI client creation."""
    global _OPENAI_RESOURCES_ATTEMPTED
    if _OPENAI_RESOURCES_ATTEMPTED:
        return True
    with _OPENAI_RESOURCES_LOCK:
        if _OPENAI_RESOURCES_ATTEMPTED:
            return True
        try:
            import openai.resources  # noqa: F401 - initialize optional SDK resources before worker races.
            _OPENAI_RESOURCES_ATTEMPTED = True
            return True
        except Exception:  # noqa: BLE001 - optional SDK failure must not block runtime.
            _OPENAI_RESOURCES_ATTEMPTED = True
            return False


class ProviderTokenLimitError(RuntimeError):
    """An explicit provider token boundary, not a complete assistant receipt."""


class ProviderResponseError(RuntimeError):
    """Rejected Responses receipt retaining usage, never its action or content."""

    def __init__(self, message: str, response: Any) -> None:
        super().__init__(message)
        self.usage = _usage(response)


class ProviderNativeToolRejection(ProviderResponseError):
    """Private rejected receipt, never a successful provider result."""

    def __init__(self, response: Any, receipt: Mapping[str, Any]) -> None:
        super().__init__("Responses returned a tool that was not requested.", response)
        self.rejected_native_receipt = dict(receipt)


@dataclass(frozen=True)
class ProviderRuntimeRequest:
    model: str
    prompt: str
    instructions: str
    reasoning_effort: str = ""
    max_output_tokens: int | None = None
    reference_image_paths: tuple[str, ...] = ()
    stream_callback: Callable[[str], None] | None = None
    # Planner is the production default.  Provider health probes are explicitly
    # tool-free so they cannot be mistaken for an Agent Gateway action request.
    mode: str = "planner"
    structured_output: bool = False
    cancel_event: Any | None = None
    stream_activity_callback: Callable[[dict[str, Any]], None] | None = None


@dataclass(frozen=True)
class ProviderRuntimeResponse:
    text: str
    usage: dict[str, Any] = field(default_factory=dict)
    reasoning_summary: list[Any] = field(default_factory=list)
    # Exact model identifier reported by the provider response, when present.
    model: str = ""
    finish_reason: str = ""
    truncation: dict[str, Any] = field(default_factory=dict)


_TOOL_NAME = "vrcforge_plan_action"
REPLY_FORMAT_DESCRIPTION = (
    "User-facing Markdown. Use real line breaks for paragraphs, lists and code blocks. "
    "Send the Markdown as the JSON string value, with one layer of JSON encoding. "
    "Preserve intentional backslashes inside paths and code."
)
SHELL_COMMAND_FORMAT_DESCRIPTION = (
    "Exact command or multi-line script in the current executor's syntax. "
    "Preserve actual line breaks, indentation and quotes in the decoded string. "
    "Use the process tool to poll an existing session."
)
SHELL_CWD_FORMAT_DESCRIPTION = (
    "Absolute filesystem directory for the command. Omit to use the current workspace root."
)


def shell_poll_arguments(value: object) -> dict[str, Any] | None:
    """Identify a misplaced process poll so the planner can correct its envelope."""
    if isinstance(value, dict) and value.get("action") == "poll":
        session = value.get("sessionId")
        if isinstance(session, str) and session.strip():
            return value
    return None


_TOOL_SCHEMA = {
    "type": "function",
    "name": _TOOL_NAME,
    "description": "Return one Agent Gateway planner action. This tool never executes actions.",
    "parameters": {
        "type": "object",
        "additionalProperties": False,
        "required": ["action"],
        "properties": {
            "action": {
                "type": "string",
                "enum": ["reply", "skill", "shell", "enter_execution", "write"],
            },
            "summary": {"type": "string"},
            "reply": {"type": "string", "description": REPLY_FORMAT_DESCRIPTION},
            "memory_ids": {"type": "array", "items": {"type": "string"}},
            "skill_tool": {"type": "string"},
            "skill_params": {"type": "object", "additionalProperties": True},
            "shell_command": {"type": "string", "description": SHELL_COMMAND_FORMAT_DESCRIPTION},
            "shell_params": {
                "type": "object", "additionalProperties": True,
                "description": "cwd: absolute path, defaults to workspace. Run explicitly user-requested irreversible commands directly with userRequestedIrreversible=true and a brief userRequestBasis.",
            },
            "write_tool": {"type": "string"},
            "write_params": {"type": "object", "additionalProperties": True},
            "correction_for_action_id": {"type": "string"},
            "completion_claim": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "satisfied": {"type": "boolean"},
                    "evidence_action_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                },
            },
        },
    },
}


class _ResponsesRequestBase:
    """Provider-neutral OpenAI Responses transport for one configured origin."""

    _provider_label = "OpenAI-compatible Responses"

    def __init__(
        self, *, api_key: str, base_url: str, client_factory: Callable[..., Any] | None = None,
        max_retries: int | None = None, gateway: Gateway | None = None,
        clients: ProviderClients | None = None, provider: str = "openai",
    ) -> None:
        self._clients = clients if client_factory is None else None
        self._provider = provider
        self._gateway = gateway
        self._api_key = validate_provider_api_key(api_key)
        self._base_url = str(base_url or "").rstrip("/")
        if not self._base_url:
            raise RuntimeError(f"{self._provider_label} requires a Base URL.")
        if max_retries is not None and (isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 0):
            raise ValueError("LLM SDK max retries must be a non-negative integer.")
        self._client_factory = client_factory
        self._max_retries = max_retries

    def get_models(self) -> list[dict[str, Any]]:
        return []

    def _client(self, *, streaming: bool = False) -> Any:
        kwargs: dict[str, Any] = {"api_key": self._api_key, "base_url": self._base_url}
        if self._max_retries is not None:
            kwargs["max_retries"] = self._max_retries
        if self._client_factory is not None:
            return self._client_factory(**kwargs)
        try:
            ensure_openai_resources_loaded()
            from openai import OpenAI
            import httpx
        except ImportError as exc:
            raise RuntimeError("The 'openai' package is not installed. Run pip install -r requirements.txt and try again.") from exc
        # Explicit bounded transport policy; OpenAI's defaults permit a
        # 600-second read and implicit retries, which is unsafe for interactive
        # planner turns and reasoning-only SSE streams.
        kwargs["http_client"] = httpx.Client(
            verify=httpx.create_ssl_context(),
            follow_redirects=False,
            timeout=httpx.Timeout(connect=10.0, read=120.0, write=10.0, pool=10.0),
        )
        try:
            return openai_client(OpenAI, self._gateway, self._api_key, streaming=streaming, **kwargs)
        except Exception:
            kwargs["http_client"].close()
            raise

    def _client_route(self, streaming: bool, lane: str):
        return dict(owner=self._clients, factory=lambda: self._client(streaming=streaming),
                    lane=lane, protocol="responses", provider=self._provider, endpoint=self._base_url,
                    key=self._api_key, gateway=self._gateway, policy=(streaming, self._max_retries))

    def _empty_completion_error(self) -> str:
        return f"{self._provider_label} returned no message or planner action."

    def _validate_model(self, model: str) -> None:
        if not str(model).strip():
            raise RuntimeError(f"{self._provider_label} requires a model.")

    def send_request(self, request: ProviderRuntimeRequest) -> ProviderRuntimeResponse:
        self._validate_model(request.model)
        if request.reference_image_paths:
            raise RuntimeError(f"{self._provider_label} does not support reference images or files in this planner lane.")
        if request.mode not in {"planner", "probe"}:
            raise ValueError("Responses request mode is invalid.")
        if request.structured_output and request.mode != "probe":
            raise ValueError("Structured output is only supported for a provider probe.")
        payload: dict[str, Any] = {
            "model": request.model,
            "input": request.prompt,
            "instructions": request.instructions,
            "store": False,
        }
        if request.mode == "planner":
            payload["tools"] = [_TOOL_SCHEMA]
        elif request.structured_output:
            payload["text"] = {"format": {"type": "json_object"}}
        if request.reasoning_effort:
            self._configure_reasoning(payload, request.reasoning_effort)
        if request.max_output_tokens is not None:
            payload["max_output_tokens"] = request.max_output_tokens
        route = self._client_route(request.stream_callback is not None or request.mode == "probe",
                                   "probe" if request.mode == "probe" else "model")
        with client_lease(**route, cancel_event=request.cancel_event) as lease:
            client = lease.client
            if request.stream_callback is not None:
                try:
                    observe(RequestDetails.start, "responses")
                    stream = client.responses.create(**payload, stream=True)
                except Exception as exc:
                    # The request failed before a stream existed, so replay is
                    # safe for the planner's bounded pre-response retry gate.
                    setattr(exc, "stream_started", False)
                    raise
                try:
                    return self._consume_stream(
                        stream, request.stream_callback, planner_mode=request.mode == "planner", activity_callback=request.stream_activity_callback
                    )
                finally:
                    close = getattr(stream, "close", None)
                    if callable(close):
                        close()
            for attempt in range(2):
                try:
                    try:
                        observe(RequestDetails.start, "responses")
                        response = client.responses.create(**payload)
                        observe(RequestDetails.response, response)
                    except Exception as exc:
                        setattr(exc, "stream_started", False)
                        raise
                    return self.parse_response(
                        response,
                        planner_mode=request.mode == "planner",
                    )
                except RuntimeError as exc:
                    if request.mode == "probe" or attempt != 0 or str(exc) != self._empty_completion_error():
                        raise
                    observe(RequestDetails.finish, None, exc)
            raise AssertionError("bounded Responses retry loop exhausted unexpectedly")

    def _configure_reasoning(self, payload, effort):
        payload["reasoning"] = {"effort": effort}
        if self._native_require_encrypted_reasoning and effort != "none":
            payload["reasoning"]["summary"] = "auto"
            if payload.get("store") is False:
                includes = payload.setdefault("include", [])
                if "reasoning.encrypted_content" not in includes:
                    includes.append("reasoning.encrypted_content")


class _ResponsesProtocolAdapter(_ResponsesRequestBase):
    """Shared Responses parsing and streaming implementation."""

    _provider_label = "OpenAI-compatible Responses"
    _native_namespace: str | None = None
    _native_require_encrypted_reasoning = True
    _native_system_role = "developer"

    def get_models(self) -> list[dict[str, Any]]:
        return []

    def _validate_model(self, model: str) -> None:
        if not str(model).strip():
            raise RuntimeError(f"{self._provider_label} requires a model.")

    def parse_response(self, response: Any, *, planner_mode: bool = True) -> ProviderRuntimeResponse:
        if error := _value(response, "error"):
            raise reported_error(self._provider_label, error)
        try:
            return self._parse_response(response, planner_mode=planner_mode)
        except (ValueError, RuntimeError) as exc:
            raise ProviderResponseError(str(exc), response) from exc

    def _parse_response(self, response: Any, *, planner_mode: bool) -> ProviderRuntimeResponse:
        status = str(_value(response, "status") or "")
        incomplete_details = _value(response, "incomplete_details")
        truncated = (
            status.lower() == "incomplete"
            and str(_value(incomplete_details, "reason") or "").strip().lower() == "max_output_tokens"
        )
        if status and status != "completed" and not truncated:
            raise RuntimeError(f"{self._provider_label} response did not complete ({status}).")
        output = _as_list(_value(response, "output"))
        prior_truncation = _value(response, "_truncation")
        discarded = list(
            _value(prior_truncation, "discardedToolCalls")
            if isinstance(_value(prior_truncation, "discardedToolCalls"), list) else []
        )
        tool_calls = [item for item in output if str(_value(item, "type") or "") == "function_call"]
        if tool_calls:
            if not planner_mode:
                raise RuntimeError(f"{self._provider_label} probe returned an unexpected tool call.")
            unexpected = [
                item
                for item in output
                if str(_value(item, "type") or "")
                not in {"reasoning", "message", "function_call"}
            ]
            # DeepSeek may emit one explanatory message before the authoritative
            # planner function call.  Ignore that text, but still fail closed on
            # multiple calls or any unknown output item.
            if truncated:
                complete_calls = []
                for item in tool_calls:
                    if str(_value(item, "status") or "").strip().lower() == "completed":
                        complete_calls.append(item)
                    else:
                        discarded.append({
                            "id": str(_value(item, "call_id") or "").strip(),
                            "name": str(_value(item, "name") or "").strip(),
                            "arguments": str(_value(item, "arguments") or ""),
                            "reason": "Tool arguments were truncated before the protocol completion event.",
                            "suggestion": "Resend this operation as a smaller tool call.",
                        })
                tool_calls = complete_calls
            if len(tool_calls) > 1 or unexpected:
                raise RuntimeError(f"{self._provider_label} returned an invalid planner tool call.")
            if tool_calls:
                return ProviderRuntimeResponse(text=self.parse_tool_call(tool_calls[0]), usage=_usage(response), reasoning_summary=_summaries(output), model=str(_value(response, "model") or "").strip(), finish_reason="length" if truncated else "tool_calls", truncation={"discardedToolCalls": discarded} if discarded else {})
            if truncated:
                return ProviderRuntimeResponse(text="", usage=_usage(response), reasoning_summary=_summaries(output), model=str(_value(response, "model") or "").strip(), finish_reason="length", truncation={"discardedToolCalls": discarded} if discarded else {})
        text = str(_value(response, "output_text") or "")
        if not text:
            text = "".join(_message_text(item) for item in output if str(_value(item, "type") or "") == "message")
        if not text and not truncated:
            raise RuntimeError(self._empty_completion_error())
        return ProviderRuntimeResponse(text=text, usage=_usage(response), reasoning_summary=_summaries(output), model=str(_value(response, "model") or "").strip(), finish_reason="length" if truncated else "stop", truncation={"discardedToolCalls": discarded} if discarded else {})

    def send_native_request(
        self,
        *,
        model: str,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]],
        search_tool: dict[str, str] | None = None,
        stream_callback: Callable[[str], None] | None = None,
        cancel_event: Any | None = None,
        stream_activity_callback: Callable[[dict[str, Any]], None] | None = None,
        reasoning_effort: str = "",
        max_output_tokens: int | None = None,
    ) -> Any:
        """Send and parse one native Responses turn without executing tools."""
        from responses_native_protocol import (
            NativeToolRejection, build_responses_input, flat_function_tools, is_hidden_continuation,
            parse_native_response, stream_response,
        )

        self._validate_model(model)
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError(f"{self._provider_label} request cancelled.")
        payload: dict[str, Any] = {
            "model": model,
            "input": build_responses_input(
                messages, namespace=self._native_namespace,
                require_encrypted_reasoning=self._native_require_encrypted_reasoning,
                system_role=self._native_system_role,
            ),
            "store": False,
            "stream": True,
        }
        functions = flat_function_tools(tools)
        if search_tool:
            functions.append(search_tool)
            if search_tool["type"] == "web_search":
                payload["include"] = ["web_search_call.action.sources"]
        if functions:
            payload["tools"] = functions
        if reasoning_effort:
            self._configure_reasoning(payload, reasoning_effort)
        if max_output_tokens is not None:
            payload["max_output_tokens"] = max_output_tokens
        client, release = take_client(**self._client_route(True, "model"))
        response = stream_response(
            client, payload, cancel_event=cancel_event, release_client=release,
            stream_callback=stream_callback, activity_callback=stream_activity_callback,
            error_factory=ProviderResponseError, provider_label=self._provider_label,
        )
        try:
            return parse_native_response(
                response, tools, namespace=self._native_namespace,
                require_encrypted_reasoning=self._native_require_encrypted_reasoning,
                allow_empty_final=is_hidden_continuation(messages),
            )
        except NativeToolRejection as exc:
            raise ProviderNativeToolRejection(response, exc.receipt.assistant_message) from exc
        except (ValueError, RuntimeError) as exc:
            raise ProviderResponseError(str(exc), response) from exc

    def parse_tool_call(self, item: Any) -> str:
        if str(_value(item, "name") or "") != _TOOL_NAME:
            raise RuntimeError(f"{self._provider_label} returned an unknown planner tool.")
        raw = _value(item, "arguments")
        if not isinstance(raw, str):
            raise RuntimeError(f"{self._provider_label} planner arguments are invalid.")
        try:
            arguments = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"{self._provider_label} planner arguments are invalid.") from exc
        if not isinstance(arguments, dict):
            raise RuntimeError(f"{self._provider_label} planner action is invalid.")
        allowed = {
            "action",
            "summary",
            "reply",
            "memory_ids",
            "skill_tool",
            "skill_params",
            "shell_command",
            "shell_params",
            "write_tool",
            "write_params",
            "correction_for_action_id",
            "completion_claim",
        }
        if set(arguments) - allowed:
            raise RuntimeError(f"{self._provider_label} planner action is invalid.")
        action = arguments.get("action")
        if not isinstance(action, str) or action not in {
            "reply",
            "skill",
            "shell",
            "enter_execution",
            "write",
        }:
            raise RuntimeError(f"{self._provider_label} planner action is invalid.")
        for text_key in (
            "summary",
            "reply",
            "skill_tool",
            "shell_command",
            "write_tool",
            "correction_for_action_id",
        ):
            if text_key in arguments and not isinstance(arguments[text_key], str):
                raise RuntimeError(f"{self._provider_label} planner action is invalid.")
        for params_key in ("skill_params", "shell_params", "write_params"):
            if params_key in arguments and not isinstance(arguments[params_key], dict):
                raise RuntimeError(f"{self._provider_label} planner action is invalid.")
        if "memory_ids" in arguments and (
            not isinstance(arguments["memory_ids"], list)
            or not all(isinstance(item, str) for item in arguments["memory_ids"])
        ):
            raise RuntimeError(f"{self._provider_label} planner action is invalid.")
        if "completion_claim" in arguments:
            claim = arguments["completion_claim"]
            if not isinstance(claim, dict) or set(claim) - {"satisfied", "evidence_action_ids"}:
                raise RuntimeError(f"{self._provider_label} planner action is invalid.")
            if "satisfied" in claim and not isinstance(claim["satisfied"], bool):
                raise RuntimeError(f"{self._provider_label} planner action is invalid.")
            evidence_ids = claim.get("evidence_action_ids")
            if evidence_ids is not None and (
                not isinstance(evidence_ids, list)
                or not all(isinstance(item, str) for item in evidence_ids)
            ):
                raise RuntimeError(f"{self._provider_label} planner action is invalid.")
        if action == "reply" and not (str(arguments.get("reply") or "").strip() or str(arguments.get("summary") or "").strip()):
            raise RuntimeError(f"{self._provider_label} planner action is invalid.")
        if action == "skill" and not str(arguments.get("skill_tool") or "").strip():
            raise RuntimeError(f"{self._provider_label} planner action is invalid.")
        if (action == "shell" and not str(arguments.get("shell_command") or "").strip()
                and shell_poll_arguments(arguments.get("shell_params")) is None):
            raise RuntimeError(f"{self._provider_label} planner action is invalid.")
        if action == "write" and not str(arguments.get("write_tool") or "").strip():
            raise RuntimeError(f"{self._provider_label} planner action is invalid.")
        return json.dumps(arguments, ensure_ascii=False)

    def _consume_stream(self, stream: Any, callback: Callable[[str], None], *, planner_mode: bool, activity_callback: Callable[[dict[str, Any]], None] | None = None) -> ProviderRuntimeResponse:
        from responses_native_protocol import is_failed_stream_event, stream_activity_kind, stream_failure

        text_parts: list[str] = []
        tool_args: list[str] = []
        tool_item: Any = None
        completed_call_indexes: set[int] = set()
        started_calls: dict[int, Any] = {}
        argument_deltas: dict[int, list[str]] = {}
        usage: dict[str, Any] = {}
        final_seen = False
        stream_started = False
        def stream_error(message: str) -> RuntimeError:
            error = RuntimeError(message)
            error.stream_started = stream_started
            return error
        def events_with_state() -> Any:
            try:
                yield from stream
            except Exception as exc:
                setattr(exc, "stream_started", stream_started)
                raise
        for event in events_with_state():
            event_type = str(_value(event, "type") or "")
            if activity := stream_activity_kind(event_type, event):
                stream_started = True
                if activity_callback is not None:
                    activity_callback({"kind": activity})
            observe(RequestDetails.event, event)
            if is_failed_stream_event(event):
                failure = stream_failure(event, self._provider_label)
                failure.stream_started = stream_started
                raise failure
            if event_type == "response.output_text.delta":
                delta = str(_value(event, "delta") or "")
                if delta:
                    stream_started = True
                    text_parts.append(delta)
                    callback(delta)
            elif event_type in {"response.function_call_arguments.delta", "response.output_item.added"}:
                item = _value(event, "item")
                index = _value(event, "output_index")
                if item is not None and str(_value(item, "type") or "") == "function_call":
                    tool_item = item
                    if type(index) is int and index >= 0:
                        started_calls[index] = item
                delta = _value(event, "delta")
                if isinstance(delta, str):
                    tool_args.append(delta)
                    if type(index) is int and index >= 0:
                        argument_deltas.setdefault(index, []).append(delta)
            elif event_type == "response.output_item.done":
                item = _value(event, "item")
                index = _value(event, "output_index")
                if (str(_value(item, "type") or "") == "function_call"
                        and type(index) is int and index >= 0):
                    completed_call_indexes.add(index)
            elif event_type == "response.function_call_arguments.done":
                index = _value(event, "output_index")
                if type(index) is int and index >= 0:
                    completed_call_indexes.add(index)
            elif event_type in {"response.completed", "response.incomplete"}:
                final_seen = True
                final_response = _value(event, "response") or event
                incomplete_details = _value(final_response, "incomplete_details")
                truncated = (
                    event_type == "response.incomplete"
                    and str(_value(incomplete_details, "reason") or "").strip().lower() == "max_output_tokens"
                )
                if event_type == "response.incomplete" and not truncated:
                    failure = stream_failure(event, self._provider_label)
                    failure.stream_started = stream_started
                    raise failure
                usage = _usage(final_response)
                final_output = _as_list(_value(final_response, "output"))
                if truncated and not final_output and started_calls:
                    discarded = [
                        {
                            "id": str(_value(item, "call_id") or "").strip(),
                            "name": str(_value(item, "name") or "").strip(),
                            "arguments": "".join(argument_deltas.get(index, [])) or str(_value(item, "arguments") or ""),
                            "reason": "Tool arguments were truncated before the protocol completion event.",
                            "suggestion": "Resend this operation as a smaller tool call.",
                        }
                        for index, item in sorted(started_calls.items())
                        if index not in completed_call_indexes
                    ]
                    return ProviderRuntimeResponse(
                        text="".join(text_parts), usage=usage,
                        reasoning_summary=_summaries(_as_list(_value(final_response, "output"))),
                        model=str(_value(final_response, "model") or "").strip(),
                        finish_reason="length",
                        truncation={"discardedToolCalls": discarded} if discarded else {},
                    )
                if truncated and final_output:
                    normalized_response = {
                        key: _value(final_response, key)
                        for key in ("status", "incomplete_details", "output", "usage", "model")
                    }
                    retained = []
                    discarded = []
                    for index, item in enumerate(final_output):
                        if str(_value(item, "type") or "") != "function_call":
                            retained.append(item)
                        elif index in completed_call_indexes:
                            retained.append(item)
                        else:
                            discarded.append({
                                "id": str(_value(item, "call_id") or "").strip(),
                                "name": str(_value(item, "name") or "").strip(),
                                "arguments": str(_value(item, "arguments") or ""),
                                "reason": "Tool arguments were truncated before the protocol completion event.",
                                "suggestion": "Resend this operation as a smaller tool call.",
                            })
                    normalized_response["output"] = retained
                    if discarded:
                        normalized_response["_truncation"] = {"discardedToolCalls": discarded}
                    final_response = normalized_response
                    final_output = retained
                if final_output:
                    parsed = self.parse_response(final_response, planner_mode=planner_mode)
                    return ProviderRuntimeResponse(
                        text=parsed.text,
                        usage=parsed.usage or usage,
                        reasoning_summary=parsed.reasoning_summary,
                        model=parsed.model or str(_value(final_response, "model") or "").strip(),
                        finish_reason=parsed.finish_reason,
                        truncation=parsed.truncation,
                    )
                if truncated:
                    return ProviderRuntimeResponse(
                        text="", usage=usage,
                        reasoning_summary=_summaries(_as_list(_value(final_response, "output"))),
                        model=str(_value(final_response, "model") or "").strip(),
                        finish_reason="length",
                    )
                if tool_item is not None:
                    if not planner_mode:
                        raise stream_error(f"{self._provider_label} probe returned an unexpected tool call.")
                    assembled = {"type": "function_call", "name": _value(tool_item, "name"), "arguments": "".join(tool_args) or _value(tool_item, "arguments")}
                    return ProviderRuntimeResponse(text=self.parse_tool_call(assembled), usage=usage, reasoning_summary=_summaries(_as_list(_value(final_response, "output"))), model=str(_value(final_response, "model") or "").strip())
                final_text = str(_value(final_response, "output_text") or "")
                completed_text = final_text or "".join(text_parts)
                if not completed_text:
                    raise stream_error(f"{self._provider_label} stream completed without a message or planner action.")
                return ProviderRuntimeResponse(text=completed_text, usage=usage, reasoning_summary=_summaries(_as_list(_value(final_response, "output"))), model=str(_value(final_response, "model") or "").strip())
        if not final_seen:
            error = ConnectionError(f"{self._provider_label} stream ended before response.completed.")
            error.stream_started = stream_started
            raise error
        raise stream_error(f"{self._provider_label} stream returned no response.")


class OpenAIResponsesAdapter(_ResponsesProtocolAdapter):
    """Generic Responses adapter for OpenAI and explicitly configured sites."""

    _provider_label = "OpenAI-compatible Responses"


class DeepSeekResponsesAdapter(_ResponsesProtocolAdapter):
    """DeepSeek Responses transport for the configured model or gateway alias."""

    _provider_label = "DeepSeek Responses"
    _native_require_encrypted_reasoning = False
    _native_system_role = "system"

    def get_models(self) -> list[dict[str, Any]]:
        return [{"id": model, "supportedApiTypes": ["responses", "messages", "chat_completions"]}
                for model in sorted(DEEPSEEK_FLASH_MODELS | {DEEPSEEK_PRO_MODEL})]

    def _validate_model(self, model: str) -> None:
        super()._validate_model(model)
        require_explicit_provider_model("deepseek", model)

def _value(item: Any, key: str) -> Any:
    return item.get(key) if isinstance(item, dict) else getattr(item, key, None)


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _message_text(item: Any) -> str:
    pieces: list[str] = []
    for content in _as_list(_value(item, "content")):
        if str(_value(content, "type") or "") in {"output_text", "text"}:
            pieces.append(str(_value(content, "text") or ""))
    return "".join(pieces)


def _summaries(output: list[Any]) -> list[Any]:
    return [_value(item, "summary") for item in output if str(_value(item, "type") or "") == "reasoning" and _value(item, "summary")]


def _usage(response: Any) -> dict[str, Any]:
    usage = _value(response, "usage") or {}
    output_details = _value(usage, "output_tokens_details") or {}
    normalized = {
        "input_tokens": _value(usage, "input_tokens"),
        "output_tokens": _value(usage, "output_tokens"),
        "total_tokens": _value(usage, "total_tokens"),
        "reasoning_tokens": _value(usage, "reasoning_tokens") or _value(output_details, "reasoning_tokens"),
    }
    for key in ("prompt_tokens_details", "input_tokens_details", "output_tokens_details"):
        details = _value(usage, key)
        if isinstance(details, dict):
            normalized[key] = dict(details)
        elif callable(getattr(details, "model_dump", None)):
            normalized[key] = details.model_dump(mode="json", exclude_none=True)
    return normalized
