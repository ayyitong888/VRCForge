from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import CancelledError
from typing import Any

from credential_redaction import redact_credential_text


def transport_error(exc: Exception) -> Exception:
    return exc.__cause__ if type(exc) is RuntimeError and isinstance(exc.__cause__, Exception) else exc


def response_body(exc: Exception) -> object:
    """Read an already received SDK error, never the request or a live stream."""
    source = transport_error(exc)
    body = getattr(source, "body", None) or getattr(source, "response_json", None)
    if body is not None:
        return body
    response = getattr(source, "response", None)
    body = getattr(response, "body", None)
    if body is None and getattr(response, "is_stream_consumed", False):
        try:
            if response.status_code >= 400:
                body = response.json()
        except ValueError:
            body = response.text
        except RuntimeError:
            # A consumed streaming response may no longer have a buffered body.
            return None
    return body


def error_fields(body: object) -> Mapping[str, Any]:
    # Some clients unwrap the top-level error envelope and others retain it.
    if isinstance(body, Mapping):
        error = body.get("error")
        if isinstance(error, Mapping):
            return error
        if isinstance(error, str) and not body.get("message"):
            return {**body, "message": error}
        return body
    return {"message": body} if isinstance(body, str) else {}


def reported_error(provider: str, error: Any) -> RuntimeError:
    """An application error in a successful HTTP response is still a failed request."""
    if hasattr(error, "model_dump"):
        error = error.model_dump(exclude_none=True)
    fields = error_fields(error)
    summary = fields.get("message") or fields.get("code") or fields.get("type") or "provider error"
    failure = RuntimeError(f"{provider} returned an error: {redact_credential_text(str(summary))[:500]}")
    failure.body = error
    return failure


def upstream_detail(error: Mapping[str, Any]) -> dict[str, Any]:
    """Project only provider-authored facts. SDK exception strings can contain requests and credentials."""
    fields = error_fields(error.get("body"))
    code = error.get("streamErrorCode") or fields.get("code") or fields.get("status") or fields.get("type") or error.get("code")
    if type(code) is int:
        code = fields.get("status") or str(code)
    message = error.get("streamErrorMessage") or fields.get("message")
    detail = {}
    for key, value in (("statusCode", error.get("statusCode")), ("streamStatusCode", error.get("streamErrorStatusCode"))):
        if type(value) is int and 100 <= value <= 599:
            detail[key] = value
    for key, value, limit in (("providerCode", code, 100), ("providerMessage", message, 500),
                              ("retryAfter", error.get("retryAfter"), 80)):
        if isinstance(value, str) and value.strip():
            text = redact_credential_text(value.strip())
            detail[key] = text if len(text) <= limit else text[:limit - 1] + "…"
    return detail


class PlannerProviderNotConfiguredError(RuntimeError):
    """The selected planner lane has no usable credential/configuration."""


class RuntimePlannerProviderCancelledError(CancelledError, RuntimeError):
    """The owning runtime turn cancelled an in-flight Provider planning call."""


class RuntimePlannerProviderTimeoutError(RuntimeError):
    """A bounded Provider turn exceeded its first-byte/idle/overall deadline."""

    def __init__(self, phase: str, timeout_seconds: float) -> None:
        self.code = "provider_timeout"
        self.phase = phase
        self.timeout_seconds = timeout_seconds
        super().__init__(f"Provider planning timed out ({phase}) after {timeout_seconds:.1f}s.")
