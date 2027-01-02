"""Private, request-local provider diagnostics. Never part of a model message or run event."""
from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Mapping

from credential_redaction import redact_persistence_text
from provider_request_ledger import usage_row
from provider_request_metrics import RequestMetrics

_chat = ContextVar("diagnostic_chat", default=None)
_timeline = ContextVar("chat_reasoning_timeline", default=None)
_active = ContextVar("diagnostic_request", default=None)


@contextmanager
def chat_scope(params):
    timeline = _timeline.set(None)
    token = _chat.set((
        str(params.get("chat_id") or params.get("chatId") or "").strip(),
        str(params.get("projectRoot") or params.get("project_root") or params.get("projectPath") or "").strip(),
        params.get("agentMode"),
    ))
    try:
        yield
    finally:
        _chat.reset(token)
        _timeline.reset(timeline)


def bind_visible_timeline(append):
    if _chat.get():
        _timeline.set(append)


def _get(value, key, default=None):
    return value.get(key, default) if isinstance(value, Mapping) else getattr(value, key, default)


def tool_call(item, metadata=None):
    """Project only the operation and call ID, including the inner dispatcher target."""
    function = _get(item, "function") or item
    name = _get(function, "name")
    action = ""
    arguments = _get(function, "arguments")
    if isinstance(arguments, str):
        try:
            decoded = json.loads(arguments)
        except (TypeError, ValueError):
            decoded = None
        if isinstance(decoded, Mapping):
            action = str(decoded.get("action") or "").strip()[:80]
            name = decoded.get("write_tool") or decoded.get("skill_tool") or decoded.get("tool") or name
            params = decoded.get("arguments", decoded)
            entry = (metadata or {}).get(name) if isinstance(name, str) else None
            if (isinstance(entry, Mapping) and entry.get("previewTarget")
                    and isinstance(params, Mapping) and params.get("mode") == "preview"):
                return {"id": _get(item, "call_id") or _get(item, "id"), "name": entry["previewTarget"],
                        "action": action, "effect": "read", "permission": "ReadOnly"}
    return {"id": _get(item, "call_id") or _get(item, "id"), "name": name, "action": action}


class RequestDetails:
    """The turn owner saves completed attempts, including partial data at Stop."""

    def __init__(self, context, ledger, *, api_type="", thinking_level=""):
        chat = _chat.get()
        self.chat = (chat if chat and chat[0] and context.get("sessionId") and ledger
                     and context.get("runtimePhase") in ("planner", "native") else None)
        self.timeline = _timeline.get() if self.chat else None
        self.visible = None
        self.context = context
        self.ledger = ledger
        self.api_type = api_type or "auto"
        self.thinking_level = thinking_level
        self.rows = []
        self.parts = {}
        self.metrics = None
        self.row = None
        self.usage = {}
        self.callback = None

    @contextmanager
    def bind(self, callback):
        self.callback = callback
        token = _active.set(self if self.ledger is not None else None)
        try:
            yield
        except BaseException as exc:
            observe(RequestDetails.finish, None, exc)
            raise
        finally:
            if self.metrics:
                observe(RequestDetails.finish, None, "provider_error")
            _active.reset(token)

    def start(self, protocol, payload=None, callback=None, *, measured_payload=None):
        if self.metrics:
            self.finish(None, "retry")
        self.sent = False
        self.metrics = RequestMetrics(callback or self.callback, payload, protocol=protocol,
                                      measured_payload=measured_payload)

    def take_metrics(self):
        """The SDK may have replaced the attempt since the stream started."""
        metrics, self.metrics = self.metrics, None
        return metrics

    def http_send(self):
        if self.metrics:
            if self.sent:
                self.start(self.metrics.context["protocol"], callback=self.metrics.callback,
                           measured_payload=self.metrics.measured_payload)
            self.sent = True
            self.metrics.mark_sent()

    def http_status(self, code):
        if self.metrics and not 200 <= code < 300:
            # End here, before the SDK's backoff. Only an actual resend starts a new attempt.
            self.metrics.finish(self.usage, success=False, error="HTTPStatusError", status_code=code)

    def metric(self, event):
        if event.get("requestPhase") == "start":
            self.service_tier = None
            self.parts = {}
            self.usage = {}
            self.row = {key: event[key] for key in (
                "sessionId", "turnId", "clientTurnId", "localDispatchId", "requestOrdinal",
                "provider", "model", "permission", "runtimePhase", "createdAt", "preRequestMs", "protocol",
                "retryOfLocalDispatchId",
            ) if key in event}
            self.row.update(status="started", tools=[])
            if self.chat:
                self.rows.append((self.row, self.parts))
        elif self.row and event.get("localDispatchId") == self.row["localDispatchId"]:
            self.row.update(status=event.get("status"), tools=event.get("toolCalls") or self.row["tools"])
            self.row.update({key: event.get(key) for key in ("latencyMs", "sendOffsetMs", "ttftMs", "failureClass", "serviceTier")
                             if key in event and (key in ("sendOffsetMs", "ttftMs")
                                                  or event.get(key) not in (None, ""))})
            self.row["tokenUsage"] = usage_row(event.get("tokenUsage") or event.get("usage"))
            output = event.get("output") or {}
            self.row["output"] = {
                "messageCount": output.get("messageCount", 0),
                "functionCallCount": output.get("functionCallCount", len(self.row["tools"])),
            }
            if event.get("providerRequestId"):
                self.row["providerRequestId"] = event["providerRequestId"]
            if event.get("failureClass"):
                self.row.setdefault("reasonCode", event["failureClass"])

    def part(self, index, position, kind, value, *, delta=False):
        if not self.chat or not isinstance(value, str) or not value:
            return
        key = index, position, kind
        if self.visible and self.row:
            self.visible.part(self.row["localDispatchId"], key, value, delta)
        if delta:
            self.parts.setdefault(key, []).append(value)
        else:
            self.parts[key] = [value]

    def opaque(self):
        if not self.chat:
            return
        if self.visible and not self.row.get("opaque"):
            self.visible.opaque(self.row["localDispatchId"])
        self.row["opaque"] = True

    def item(self, index, item):
        if _get(item, "type") == "reasoning":
            if _get(item, "encrypted_content"):
                self.opaque()
            for field, expected, kind in (("content", "reasoning_text", "text"), ("summary", "summary_text", "summary")):
                for pos, part in enumerate(_get(item, field) or []):
                    if _get(part, "type") == expected:
                        self.part(index, pos, kind, _get(part, "text"))
        elif _get(item, "type") == "message":
            if any(_get(p, "type") == "refusal" for p in _get(item, "content") or []):
                self.row["reasonCode"] = "refusal"

    def response(self, value):
        if _get(value, "id"):
            self.row["providerRequestId"] = _get(value, "id")
        if _get(value, "model"):
            self.row["model"] = _get(value, "model")
        if self.metrics:
            self.capture_usage(value)
        if _get(value, "service_tier"):
            self.service_tier = _get(value, "service_tier")
        reason = _get(_get(value, "incomplete_details"), "reason")
        if reason:
            self.row["reasonCode"] = reason
        for index, item in enumerate(_get(value, "output") or []):
            self.item(index, item)

    def event(self, event):
        name = _get(event, "type", "")
        index = _get(event, "output_index", 0)
        if name == "response.output_text.delta" and _get(event, "delta"):
            self.stream_output()
        elif name in ("response.function_call_arguments.delta", "response.mcp_call_arguments.delta",
                      "response.custom_tool_call_input.delta", "response.code_interpreter_call_code.delta") and _get(event, "delta"):
            self.stream_output()
        if name in ("response.reasoning_text.delta", "response.reasoning_text.done",
                    "response.reasoning_summary_text.delta", "response.reasoning_summary_text.done"):
            summary = "summary" in name
            delta = name.endswith(".delta")
            self.part(index, _get(event, "summary_index" if summary else "content_index", 0),
                      "summary" if summary else "text", _get(event, "delta" if delta else "text"), delta=delta)
        elif name == "response.output_item.done":
            self.item(index, _get(event, "item"))
        elif name in ("response.completed", "response.incomplete", "response.failed", "response.created"):
            self.response(_get(event, "response"))
        elif name in ("response.refusal.delta", "response.refusal.done"):
            self.row["reasonCode"] = "refusal"

    def capture_usage(self, value):
        usage = _get(value, "usage") or _get(value, "usage_metadata") or _get(value, "usageMetadata")
        if not usage:
            return
        inputs = _get(usage, "input_tokens_details") or _get(usage, "prompt_tokens_details")
        outputs = _get(usage, "output_tokens_details") or _get(usage, "completion_tokens_details")

        def first(source, *keys):
            return next((n for k in keys if type(n := _get(source, k)) is int), None)

        for target, number in (
            ("input_tokens", first(usage, "input_tokens", "prompt_tokens", "prompt_token_count", "promptTokenCount")),
            ("output_tokens", first(usage, "output_tokens", "completion_tokens", "candidates_token_count", "candidatesTokenCount")),
            ("total_tokens", first(usage, "total_tokens", "total_token_count", "totalTokenCount")),
            ("reasoning_tokens", first(usage, "reasoning_tokens", "thoughts_token_count", "thoughtsTokenCount")),
            ("reasoning_tokens", first(outputs, "reasoning_tokens")),
        ):
            if number is not None:
                self.usage[target] = number
        for key, fields in (
            ("cached_tokens", ("cache_read_input_tokens", "cached_content_token_count", "cachedContentTokenCount", "prompt_cache_hit_tokens")),
            ("cache_write_tokens", ("cache_creation_input_tokens", "cacheCreationInputTokens")),
        ):
            number = first(inputs, key, *fields)
            if number is None:
                number = first(usage, key, *fields)
            if number is not None:
                self.usage.setdefault("input_tokens_details", {})[key] = number

    def stream_output(self):
        if self.metrics:
            self.metrics.mark_first_output()

    def thinking_block(self, index, block):
        if _get(block, "type") == "thinking":
            self.part(index, 0, "summary", _get(block, "thinking"))
        if _get(block, "type") == "redacted_thinking" or _get(block, "signature"):
            self.opaque()

    def thinking_delta(self, index, delta):
        delta_type = _get(delta, "type")
        if delta_type == "text_delta" and _get(delta, "text"):
            self.stream_output()
        elif delta_type == "input_json_delta" and _get(delta, "partial_json"):
            self.stream_output()
        elif delta_type == "thinking_delta":
            self.part(index, 0, "summary", _get(delta, "thinking"), delta=True)
        elif delta_type == "signature_delta":
            self.opaque()

    def messages(self, value):
        self.response(value)
        if tier := _get(_get(value, "usage"), "service_tier"):
            self.service_tier = tier
        if _get(value, "stop_reason") == "refusal":
            self.row["reasonCode"] = "refusal"
        for index, block in enumerate(_get(value, "content") or []):
            self.thinking_block(index, block)

    def google(self, value, streamed=False):
        self.capture_usage(value)
        for field, source in (("providerRequestId", "response_id"), ("model", "model_version")):
            if _get(value, source):
                self.row[field] = _get(value, source)
        if tier := _get(value, "service_tier"):
            self.service_tier = tier
        candidates = _get(value, "candidates") or []
        feedback = _get(value, "prompt_feedback") or _get(value, "promptFeedback")
        if not candidates and (_get(feedback, "block_reason") or _get(feedback, "blockReason")):
            self.row["reasonCode"] = "refusal"
        for candidate in candidates[:1]:
            finish = _get(candidate, "finish_reason") or _get(candidate, "finishReason")
            if _get(finish, "value", finish) in ("SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT", "RECITATION"):
                self.row["reasonCode"] = "refusal"
            for part in _get(_get(candidate, "content"), "parts") or []:
                if _get(part, "thought") is True:
                    self.part(0, 0, "summary", _get(part, "text"), delta=True)
                elif streamed and _get(part, "text"):
                    self.stream_output()
                function_call = _get(part, "function_call") or _get(part, "functionCall")
                arguments = _get(function_call, "args") or _get(function_call, "arguments")
                if streamed and arguments not in (None, "", {}, []):
                    self.stream_output()
                if _get(part, "thought_signature") or _get(part, "thoughtSignature"):
                    self.opaque()

    def chat_response(self, value):
        self.response(value)
        self.chat_parts(value)

    def chat_parts(self, value):
        for choice in _get(value, "choices") or []:
            message = _get(choice, "message") or _get(choice, "delta")
            if _get(choice, "index", 0) != 0:
                continue
            delta = not _get(choice, "message")
            if delta:
                content = _get(message, "content")
                if isinstance(content, str) and content:
                    self.stream_output()
                tool_calls = _get(message, "tool_calls") or []
                legacy_call = _get(message, "function_call")
                arguments = _get(legacy_call, "arguments")
                if isinstance(arguments, str) and arguments:
                    self.stream_output()
                if any(isinstance(_get(_get(call, "function"), "arguments"), str)
                       and _get(_get(call, "function"), "arguments") for call in tool_calls):
                    self.stream_output()
            if not self.chat:
                continue
            blocks = _get(message, "reasoning_details") or []
            aliases = {_get(b, "text") or _get(b, "summary") for b in blocks
                       if _get(b, "type") in ("reasoning.text", "reasoning.summary")}
            for field in ("reasoning_content", "reasoning", "thinking"):
                text = _get(message, field)
                if isinstance(text, str) and text:
                    if text not in aliases:
                        self.part(0, 0, "text", text, delta=delta)
                    break
            for pos, block in enumerate(blocks):
                kind = _get(block, "type")
                if kind == "reasoning.encrypted" or _get(block, "signature"):
                    self.opaque()
                if kind in ("reasoning.text", "reasoning.summary"):
                    summary = kind == "reasoning.summary"
                    index = _get(block, "index")
                    self.part(1, index if isinstance(index, int) else pos, "summary" if summary else "text",
                              _get(block, "summary" if summary else "text"), delta=delta)
            if _get(message, "refusal"):
                self.row["reasonCode"] = "refusal"
            if _get(choice, "finish_reason"):
                self.row["finishReason"] = _get(choice, "finish_reason")

    def finish(self, result, error=""):
        if not self.row:
            return
        reason = getattr(result, "finish_reason", "")
        if reason:
            self.row["finishReason"] = reason
        if self.metrics:
            calls = []
            for call in (getattr(result, "assistant_message", None) or {}).get("tool_calls") or []:
                calls.append(tool_call(call, self.context.get("toolMetadata")))
            messages = int(bool((getattr(result, "text", "") or "").strip()))
            self.metrics.finish(self.usage, service_tier=self.service_tier,
                                output={"messageCount": messages, "functionCallCount": len(calls)}, success=not error, error=error,
                                provider_request_id=self.row.get("providerRequestId"), tool_calls=calls)
            self.metrics = None

    def save(self, cancelled):
        if not self.rows:
            return
        from backend.sessions.request_details import append_request_details
        chat_id, project, mode = self.chat
        rows = []
        for raw, parts in self.rows.copy():
            row = dict(raw)
            row.update(chatId=chat_id, agentMode=mode, configuredProtocol=self.api_type,
                       thinkingLevel=self.thinking_level)
            if row.get("model") != self.context.get("model"):
                row["configuredModel"] = self.context.get("model")
            if cancelled and raw is self.row:
                row.update(status="cancelled", reasonCode="cancelled")
            elif row.get("finishReason") == "length" or row.get("reasonCode") == "max_output_tokens":
                row.update(status="truncated")
            elif row.get("reasonCode") == "refusal" or row.get("finishReason") == "content_filter":
                row.update(status="refused")
            entries = [{"kind": kind, "text": redact_persistence_text(text)}
                       for (_, _, kind), values in sorted(parts.copy().items()) if (text := "".join(values)).strip()]
            row["reasoningAvailability"] = ("raw" if any(p["kind"] == "text" for p in entries)
                                            else "summary" if entries else "opaque" if row.get("opaque")
                                            else "not_recorded" if row["status"] in ("failed", "cancelled", "started")
                                            else "none")
            if output := row.get("output"):
                messages, calls = output["messageCount"], output["functionCallCount"]
                row["output"] = dict(output, kind=(
                    "refusal" if row["status"] == "refused" else "text_and_tool_calls" if messages and calls
                    else "text" if messages else "tool_calls" if calls else "empty"))
            rows.append({**row, "items": entries})
        append_request_details(self.ledger.path.parent / "native-history", self.context["sessionId"], project, rows)


def start_response_metrics(payload, observer):
    details = _active.get()
    if details is None:
        if observer is None:
            return None
        details = RequestDetails({}, None)
    details.start("responses", payload, observer)
    return details


def observe(method: Callable, *args: Any) -> None:
    """An optional projection must not fail the provider call."""
    if (active := _active.get()) is not None:
        try:
            method(active, *args)
        except Exception:
            pass
