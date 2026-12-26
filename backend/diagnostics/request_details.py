"""Private, request-local provider diagnostics. Never part of a model message or run event."""
from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Mapping

from credential_redaction import redact_persistence_text
from provider_request_metrics import RequestMetrics

_chat = ContextVar("diagnostic_chat", default=None)
_active = ContextVar("diagnostic_request", default=None)


@contextmanager
def chat_scope(params):
    token = _chat.set((
        str(params.get("chat_id") or params.get("chatId") or "").strip(),
        str(params.get("projectRoot") or params.get("project_root") or params.get("projectPath") or "").strip(),
        params.get("agentMode"),
    ))
    try:
        yield
    finally:
        _chat.reset(token)


def _get(value, key, default=None):
    return value.get(key, default) if isinstance(value, dict) else getattr(value, key, default)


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
        self.chat = _chat.get()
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
        token = _active.set(self if self.chat and self.chat[0] and self.context.get("sessionId") and self.ledger else None)
        try:
            yield
        finally:
            if self.metrics:
                observe(RequestDetails.finish, None, "provider_error")
            _active.reset(token)

    def start(self, protocol):
        if self.metrics:
            self.finish(None, "retry")
        self.metrics = RequestMetrics(self.callback, None)
        self.row["protocol"] = protocol

    def metric(self, event):
        if event.get("requestPhase") == "start":
            self.parts = {}
            self.usage = {}
            self.row = {key: event[key] for key in (
                "sessionId", "turnId", "clientTurnId", "localDispatchId", "requestOrdinal",
                "provider", "model", "permission", "runtimePhase",
            ) if key in event}
            self.row.update(protocol="responses", status="started", tools=[])
            self.rows.append((self.row, self.parts))
        elif self.row and event.get("localDispatchId") == self.row["localDispatchId"]:
            self.row.update(status=event.get("status"), tools=event.get("toolCalls") or self.row["tools"])
            if event.get("providerRequestId"):
                self.row["providerRequestId"] = event["providerRequestId"]
            if event.get("failureClass"):
                self.row.setdefault("reasonCode", event["failureClass"])

    def part(self, index, position, kind, value, *, delta=False):
        if not isinstance(value, str) or not value or (kind == "text" and self.context.get("provider") != "deepseek"):
            return
        key = index, position, kind
        if delta:
            self.parts.setdefault(key, []).append(value)
        else:
            self.parts[key] = [value]

    def item(self, index, item):
        if _get(item, "type") == "reasoning":
            if _get(item, "encrypted_content"):
                self.row["opaque"] = True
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
        if self.metrics and _get(value, "usage"):
            self.usage = {k: _get(_get(value, "usage"), k) for k in ("input_tokens", "output_tokens", "total_tokens")}
        reason = _get(_get(value, "incomplete_details"), "reason")
        if reason:
            self.row["reasonCode"] = reason
        for index, item in enumerate(_get(value, "output") or []):
            self.item(index, item)

    def event(self, event):
        name = _get(event, "type", "")
        index = _get(event, "output_index", 0)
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

    def chat_response(self, value):
        self.response(value)
        usage = _get(value, "usage")
        if usage:
            self.usage.update(input_tokens=_get(usage, "prompt_tokens"), output_tokens=_get(usage, "completion_tokens"))
        for choice in _get(value, "choices") or []:
            message = _get(choice, "message") or _get(choice, "delta")
            if _get(choice, "index", 0) != 0:
                continue
            self.part(0, 0, "text", _get(message, "reasoning_content"), delta=not _get(choice, "message"))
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
            self.metrics.finish(self.usage, success=not error, error=error,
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
            row["availability"] = ("text" if any(p["kind"] == "text" for p in entries)
                                   else "summary" if entries else "opaque" if row.get("opaque")
                                   else "not_returned" if row["status"] == "completed" else "not_recorded")
            rows.append({**row, "items": entries})
        append_request_details(self.ledger.path.parent / "native-history", self.context["sessionId"], project, rows)


def recording() -> bool:
    return _active.get() is not None


def observe(method: Callable, *args: Any) -> None:
    """An optional projection must not fail the provider call."""
    if (active := _active.get()) is not None:
        try:
            method(active, *args)
        except Exception:
            pass
