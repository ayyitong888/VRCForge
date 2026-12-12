"""Recognize an error document sent in place of a provider event stream."""
from __future__ import annotations

import itertools
import json
import re
from collections.abc import Iterable

import httpx

from credential_redaction import redact_credential_text


class StreamHTTPError(RuntimeError):
    """A received document, never a connection failure or a provider request."""

    def __init__(self, status: int, body: dict, message: str, *, response_format: str = "json"):
        super().__init__(message)
        self.status_code = status
        self.body = body
        self.response_format = response_format


def _inspect(chunks: Iterable[bytes], status: int, secrets: tuple[str, ...]) -> None:
    data = bytearray()
    remaining = 64 * 1024
    for chunk in chunks:
        size = len(chunk)
        chunk = chunk[:remaining]
        remaining -= size
        if not data:
            chunk = chunk.lstrip()
            if chunk and not chunk.startswith((b"{", b"<")):
                return  # Normal SSE, including streams mislabeled as JSON.
        data.extend(chunk)
        if data.startswith(b"<") and re.match(br"<(?:!doctype\s+html|html)\b", data, re.I):
            raise StreamHTTPError(
                status, {}, "Provider returned an HTML page instead of an event stream.", response_format="html",
            )
        if remaining < 0:
            return
    if not data.startswith(b"{"):
        return
    try:
        document = json.loads(data)
    except (ValueError, RecursionError):
        return
    error = document.get("error") or (document if document.get("type") == "error" else None)
    if not isinstance(error, (dict, str)) or not error:
        return
    fields = error if isinstance(error, dict) else {**document, "message": error}
    body = {}
    for name, limit in (("code", 100), ("status", 100), ("type", 100), ("message", 500)):
        value = fields.get(name)
        if isinstance(value, str) and value.strip():
            for secret in secrets:
                if secret:
                    value = value.replace(secret, "[redacted]")
            text = redact_credential_text(value)
            body[name] = text if len(text) <= limit else text[:limit - 1] + "…"
        elif name == "code" and type(value) is int:
            body[name] = value
    if fields.get("retryable") is False:
        body["retryable"] = False
    # Provider text belongs in the receipt, never in the exception string
    # consulted by SDK compatibility checks for a second request.
    raise StreamHTTPError(status, body, "Provider returned an error document instead of an event stream.")


class _CheckedStream(httpx.SyncByteStream):
    def __init__(self, response: httpx.Response, secrets: tuple[str, ...]):
        self.stream = response.stream
        self.status = response.status_code
        self.encoding = response.headers.get("content-encoding")
        self.secrets = secrets

    def __iter__(self):
        # Keep the original bytes for the SDK, including content encoding.
        # Drop the inspection cursor before yielding so the rest is never buffered.
        probe, rest = itertools.tee(self.stream)
        if self.encoding:
            view = httpx.Response(self.status, headers={"content-encoding": self.encoding}, content=probe)
            try:
                _inspect(view.iter_bytes(), self.status, self.secrets)
            finally:
                view.close()
            del view
        else:
            _inspect(probe, self.status, self.secrets)
        del probe
        yield from rest

    def close(self):
        self.stream.close()


def stream_error_hook(key: str, headers: tuple[tuple[str, str], ...] = ()):
    secrets = (key, *(value for _, value in headers))

    def inspect_response(response: httpx.Response) -> None:
        if not response.is_success:
            return
        if response.is_stream_consumed:
            _inspect((response.content,), response.status_code, secrets)
        else:
            response.stream = _CheckedStream(response, secrets)

    return inspect_response
