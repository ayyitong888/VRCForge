from __future__ import annotations

import re
from collections.abc import Mapping
from concurrent.futures import CancelledError
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

from credential_redaction import redact_credential_text


def transport_error(exc: Exception) -> Exception:
    source = exc.__cause__ if type(exc) is RuntimeError and isinstance(exc.__cause__, Exception) else exc
    if isinstance(source.__cause__, RuntimeError):
        from backend.providers.stream_http import StreamHTTPError
        if isinstance(source.__cause__, StreamHTTPError):
            return source.__cause__
    return source


def response_body(exc: Exception) -> object:
    """Read an already received SDK error, never the request or a live stream."""
    source = transport_error(exc)
    body = getattr(source, "body", None) or getattr(source, "response_json", None)
    if body is not None:
        return body
    details = getattr(source, "details", None)
    if isinstance(details, Mapping) and isinstance(details.get("error"), Mapping):
        return details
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


def raise_for_reported_error(provider: str, *parts: Any) -> None:
    """Inspect only protocol envelopes supplied by the caller, never assistant content."""
    for part in parts:
        error = part.get("error") if isinstance(part, Mapping) else getattr(part, "error", None)
        if error:
            if isinstance(error, str):
                code = part.get("code") if isinstance(part, Mapping) else getattr(part, "code", None)
                error = {"error": error, "code": code}
            raise reported_error(provider, error)


def upstream_detail(error: Mapping[str, Any]) -> dict[str, Any]:
    """Project only provider-authored facts. SDK exception strings can contain requests and credentials."""
    fields = error_fields(error.get("body"))
    code = error.get("streamErrorCode") or fields.get("code") or fields.get("status") or fields.get("type") or error.get("code")
    if type(code) is int:
        code = fields.get("status") or str(code)
    message = error.get("streamErrorMessage") or fields.get("message")
    detail = {}
    if error.get("responseFormat") == "html":
        detail["responseFormat"] = "html"
    for key, value in (("statusCode", error.get("statusCode")), ("streamStatusCode", error.get("streamErrorStatusCode"))):
        if type(value) is int and 100 <= value <= 599:
            detail[key] = value
    for key, value, limit in (("providerCode", code, 100), ("providerMessage", message, 500),
                              ("retryAfter", error.get("retryAfter"), 80)):
        if isinstance(value, str) and value.strip():
            text = redact_credential_text(value.strip())
            detail[key] = text if len(text) <= limit else text[:limit - 1] + "…"
    return detail


def credit_exhausted(exc: Exception) -> bool:
    """Explicit account limits, not requests-per-minute quota or arbitrary message text."""
    fields = error_fields(response_body(exc))
    for value in (getattr(exc, "stream_error_code", None), fields.get("code"), fields.get("type")):
        if isinstance(value, str) and re.search(
            r"(?:^|[.:-])(?:insufficient_(?:quota|credits?|balance)|credit_balance_exhausted|"
            r"(?:\w+_)?(?:billing|spend)_limit_(?:reached|exceeded))$",
            value.casefold().strip().replace("-", "_"),
        ):
            return True
    return False


def select_retry_headers(headers: object) -> dict[str, str]:
    if not isinstance(headers, Mapping):
        return {}
    names = {"x-retry-metadata", "x-no-more-retry", "x-should-retry", "retry-after"}
    return {name.lower(): str(value).strip() for name, value in headers.items()
            if isinstance(name, str) and name.lower() in names}


def retry_headers(exc: Exception) -> dict[str, str]:
    source = transport_error(exc)
    body = response_body(exc)
    result = {}
    for headers in (getattr(exc.__cause__, "retry_headers", None), getattr(exc, "retry_headers", None),
                    error_fields(body).get("headers"),
                    body.get("headers") if isinstance(body, Mapping) else None,
                    getattr(source, "headers", None), getattr(getattr(source, "response", None), "headers", None)):
        result.update(select_retry_headers(headers))
    return result


def retry_after_seconds(headers: Mapping[str, str]) -> float | None:
    value = headers.get("retry-after")
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        try:
            return (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return None


def provider_no_more_retry(exc: Exception) -> bool:
    if bool(getattr(exc, "no_more_retry", False)):
        return True
    headers = retry_headers(exc)
    # A server's minimum delay must not be shortened to fit the interactive wait limit.
    if (headers.get("x-retry-metadata", "").upper() == "NO_MORE_RETRY"
            or headers.get("x-no-more-retry", "").lower() in {"1", "true", "yes"}
            or headers.get("x-should-retry", "").lower() == "false"
            or (retry_after_seconds(headers) or 0) > 5):
        return True
    fields = error_fields(response_body(exc))
    code = str(getattr(exc, "stream_error_code", None) or fields.get("code") or fields.get("status") or fields.get("type") or "").casefold()
    # Only a structured terminal state can suppress an otherwise transient
    # failure. Free text (including quoted user input) is not a retry directive.
    return (fields.get("retryable") is False or credit_exhausted(exc) or code in {"no_more_retry", "no-more-retry"}
            or bool(re.search(r"(?:^|[._:-])(?:disabled|stopped)$", code)))


def public_error_detail(exc: Exception) -> dict[str, Any]:
    """Expose only an upstream receipt, never SDK exception text or request data."""
    source = transport_error(exc)
    status = getattr(source, "status_code", None) or getattr(getattr(source, "response", None), "status_code", None)
    return upstream_detail({"body": response_body(exc), "statusCode": status,
                            "streamErrorCode": getattr(exc, "stream_error_code", None),
                            "streamErrorMessage": getattr(exc, "stream_error_message", None),
                            "responseFormat": getattr(source, "response_format", None)})


def public_error_text(exc: Exception) -> str:
    """Return only response facts, leaving local diagnostics to their producer."""
    detail = public_error_detail(exc)
    if not (detail.get("providerCode") or detail.get("providerMessage") or detail.get("responseFormat")):
        if response_body(exc) is None:
            return ""
        return f"HTTP {detail['statusCode']}" if "statusCode" in detail else "Provider error"
    parts = [f"HTTP {detail['statusCode']}" if "statusCode" in detail else "",
             detail.get("providerCode"), detail.get("providerMessage")]
    if detail.get("responseFormat") == "html":
        parts.append("HTML")
    return " · ".join(part for part in parts if part)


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
