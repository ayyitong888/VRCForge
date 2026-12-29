"""Custom gateway credentials and wire policy shared by the provider SDKs."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import re
from typing import Any

_AUTH = {"authorization", "x-api-key", "x-goog-api-key"}
_RESERVED = _AUTH | {
    "host", "connection", "content-length", "content-type", "content-encoding", "transfer-encoding",
    "te", "trailer", "upgrade", "expect", "cookie", "set-cookie", "forwarded", "via", "keep-alive",
    "accept", "accept-encoding", "anthropic-version", "http2-settings",
}


@dataclass(frozen=True, slots=True)
class Gateway:
    mode: str = "default"
    headers: tuple[tuple[str, str], ...] = field(default=(), repr=False)

    @classmethod
    def parse(cls, raw: dict | None, saved: Gateway | None = None) -> Gateway:
        if raw is None:
            return saved or cls()
        if not isinstance(raw, dict) or raw.get("mode") not in ("default", "none", "bearer", "api_key"):
            raise ValueError("Invalid gateway authentication mode.")
        rows = raw.get("headers", [])
        if not isinstance(rows, list):
            raise ValueError("Expected a gateway header list.")
        previous = dict(saved.headers) if saved else {}
        result = {}
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("name"), str):
                raise ValueError("Invalid gateway header.")
            name = row["name"].lower()
            if (not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name) or name in _RESERVED
                    or name.startswith(("proxy-", "x-forwarded-", "sec-")) or name in result):
                raise ValueError("Invalid, repeated or reserved gateway header name.")
            value = row.get("value")
            if value == "":
                value = previous.get(name)
            if not isinstance(value, str) or not re.fullmatch(r"[!-~](?:[ -~]*[!-~])?", value):
                raise ValueError("Enter a valid gateway header value for this endpoint.")
            result[name] = value
        return cls(raw["mode"], tuple(result.items()))

    def document(self, public: bool = False) -> dict:
        return {"mode": self.mode, "headers": [
            {"name": name, "value": "" if public else value} for name, value in self.headers
        ]}

    def fingerprint(self, api_key: str) -> str:
        material = json.dumps([self.mode, self.headers, api_key]) if self.headers or self.mode != "default" else api_key
        return hashlib.sha256(material.encode()).hexdigest()

    def redact(self, text: str, key: str) -> str:
        for secret in (key, *(value for _, value in self.headers)):
            if secret:
                text = text.replace(secret, "[redacted]")
        return text

    def hooks(self, protocol: str, key: str, *, asynchronous: bool = False) -> dict:
        """For one non-redirecting SDK client, never a shared HTTP pool."""
        if self.mode != "none" and not key:
            raise ValueError("Enter a gateway API key or explicitly select no authentication.")
        headers = dict(self.headers)
        if self.mode != "none":
            if self.mode == "api_key" or (self.mode == "default" and protocol == "messages"):
                headers["x-api-key"] = key
            elif self.mode == "default" and protocol == "generate_content":
                headers["x-goog-api-key"] = key
            else:
                headers["authorization"] = f"Bearer {key}"

        def prepare(request):
            for name in _AUTH:
                request.headers.pop(name, None)
            request.headers.update(headers)

        def sanitize(response):
            # Never expose a gateway's echoed credentials in SDK exceptions or logs.
            if not response.is_success:
                content = response.content
                for secret in (key, *dict(self.headers).values()):
                    if secret:
                        content = content.replace(secret.encode(), b"[redacted]")
                response._content = content

        async def prepare_async(request):
            prepare(request)

        async def sanitize_async(response):
            if not response.is_success:
                await response.aread()
                sanitize(response)

        def sanitize_sync(response):
            if not response.is_success:
                response.read()
                sanitize(response)

        return {"request": [prepare_async if asynchronous else prepare],
                "response": [sanitize_async if asynchronous else sanitize_sync]}

    def bind(self, transport: Any, protocol: str, key: str) -> None:
        import httpx
        transport.event_hooks = self.hooks(protocol, key, asynchronous=isinstance(transport, httpx.AsyncClient))


def gateway_args(config: Any) -> dict:
    return {"gateway": config.gateway} if config.provider == "custom" else {}


def _observe_sends(hooks: dict) -> None:
    from backend.diagnostics.request_details import RequestDetails, observe
    # Resolve the current worker at send time. A pooled client must never retain a turn.
    hooks.setdefault("request", []).append(lambda _request: observe(RequestDetails.http_send))
    hooks.setdefault("response", []).append(lambda response: observe(RequestDetails.http_status, response.status_code))


def _bind_transport(gateway: Gateway | None, transport: Any, protocol: str, key: str, streaming: bool) -> None:
    if gateway is not None:
        gateway.bind(transport, protocol, key)
    hooks = getattr(transport, "event_hooks", None)
    if isinstance(hooks, dict):
        import httpx
        if not isinstance(transport, httpx.AsyncClient):
            _observe_sends(hooks)
    callbacks = hooks.get("response") if streaming and isinstance(hooks, dict) else None
    if isinstance(callbacks, list):
        from backend.providers.stream_http import stream_error_hook
        callbacks.append(stream_error_hook(key, gateway.headers if gateway else ()))


def openai_auth(gateway: Gateway | None, transport: Any, key: str, *, streaming: bool = False) -> dict:
    _bind_transport(gateway, transport, "openai", key, streaming)
    if gateway is None:
        return {"api_key": key}
    return {"api_key": "", "admin_api_key": "", "_enforce_credentials": False,
            "organization": "", "project": "", "default_headers": {"Authorization": ""}}


def openai_client(factory, gateway: Gateway | None, key: str, *, streaming: bool, **kwargs) -> Any:
    kwargs.update(openai_auth(gateway, kwargs["http_client"], key, streaming=streaming))
    if streaming:
        import openai
        # Custom factories and SDKs without labelled frames keep their own protocol.
        options = getattr(openai, "RequestOptions", None)
        if (factory is getattr(openai, "Client", None)
                and "synthesize_event_and_data" in getattr(options, "__annotations__", {})):
            from backend.providers.openai_stream import LabeledOpenAI
            client = LabeledOpenAI(**kwargs)
            client.secret_values = (key, *(value for _, value in gateway.headers)) if gateway else (key,)
            return client
    return factory(**kwargs)


def anthropic_auth(gateway: Gateway | None, transport: Any, key: str, *, streaming: bool = False) -> dict:
    _bind_transport(gateway, transport, "messages", key, streaming)
    if gateway is None:
        return {"api_key": key}
    return {"api_key": "", "auth_token": ""}


def google_stream_options(key: str = "") -> Any:
    from google.genai import types
    from backend.providers.stream_http import stream_error_hook
    return types.HttpOptions(client_args={"event_hooks": {"response": [stream_error_hook(key)]}})


def google_sync_options(options=None):
    """Add observation to the SDK-owned sync client without replacing trust or gateway hooks."""
    if options is None:
        hooks = {}
        _observe_sends(hooks)
        return {"client_args": {"event_hooks": hooks}}
    if options.httpx_async_client is None:
        if options.client_args is None:
            options.client_args = {}
        _observe_sends(options.client_args.setdefault("event_hooks", {}))
    return options


def google_ssl_context(*, vertex=False):
    """Match the SDK trust selection when supplying its HTTPX transport."""
    import certifi
    import os
    import ssl

    if vertex:
        from google.auth.transport import mtls
        get_context = getattr(mtls, "get_default_ssl_context", None)
        if get_context is not None:
            context = get_context()
            if context is not None:
                return context
    return ssl.create_default_context(cafile=os.environ.get("SSL_CERT_FILE", certifi.where()),
                                      capath=os.getenv("SSL_CERT_DIR"))


def google_gateway_client(key: str, options: Any, gateway: Gateway | None, *, streaming: bool = False) -> Any:
    from google import genai

    if gateway is None and not streaming:
        return genai.Client(api_key=key, http_options=google_sync_options(options))
    if gateway is None:
        options = google_stream_options(key)
    if options.httpx_async_client is None:
        # Gen AI initializes HTTPX, aiohttp and WebSocket trust even for sync
        # requests. They use different option names for the same CA selection.
        context = google_ssl_context()
        options.client_args["verify"] = context
        options.async_client_args = {"verify": context, "ssl": context}
    if gateway is None:
        return genai.Client(api_key=key, http_options=google_sync_options(options))
    if options.httpx_async_client is not None:
        gateway.bind(options.httpx_async_client, "generate_content", key)
    else:
        # Let Client.close() own and close its synchronous HTTP pool.
        hooks = gateway.hooks("generate_content", key)
        if streaming:
            from backend.providers.stream_http import stream_error_hook
            hooks["response"].append(stream_error_hook(key, gateway.headers))
        options.client_args["event_hooks"] = hooks
        google_sync_options(options)
    if key:
        return genai.Client(vertexai=False, api_key=key, http_options=options)

    # google-genai supports anonymous custom URLs only through its Cloud
    # constructor. Select the Gemini Developer API serializer for /models
    # (Cloud would instead prepend publishers/google and use a different body).
    from google.auth.credentials import AnonymousCredentials
    options.base_url = f"{options.base_url.rstrip('/')}/{options.api_version}"
    options.base_url_resource_scope = genai.types.ResourceScope.COLLECTION
    client = genai.Client(vertexai=True, credentials=AnonymousCredentials(), http_options=options)
    client._api_client.vertexai = False
    return client
