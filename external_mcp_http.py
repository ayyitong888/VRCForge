"""Stateless Streamable HTTP and the independent desktop bridge presence channel."""
from __future__ import annotations

import asyncio
import base64
import hmac
import logging
import re
import secrets
import time
from contextlib import AbstractContextManager, nullcontext
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Mapping
from urllib.parse import urlsplit

from agent_mcp_2026 import (
    DEFAULT_MAX_BODY_BYTES,
    HEADER_MISMATCH,
    PROTOCOL_VERSION_META_KEY,
    Mcp2026Error,
    Mcp2026Router,
    _error,
    _resolve,
    _strict_json_loads,
)

if TYPE_CHECKING:
    from starlette.applications import Starlette
    from starlette.requests import Request

MCP_NAME_FIELDS = {"tools/call": "name", "resources/read": "uri", "prompts/get": "name"}
MCP_PRESENCE_POLICY_CLOSE_CODE = 1008
CLIENT_CONTEXT_META_KEY = "io.vrcforge/clientContext"
_CLIENT_CONTEXT_PATTERN = re.compile(r"[A-Za-z0-9_-]{22,128}")
_BASE64_HEADER_PREFIX = "=?base64?"
_BASE64_HEADER_SUFFIX = "?="
BearerValidator = Callable[[str], bool | Awaitable[bool]]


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


def _origin_is_loopback(value: str) -> bool:
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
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


def _bearer_token(request: Any) -> str:
    values = _request_header_values(request, "Authorization")
    if len(values) != 1:
        return ""
    parts = values[0].split(" ")
    if len(parts) != 2 or parts[0].lower() != "bearer" or any(char.isspace() for char in parts[1]):
        return ""
    return parts[1]


def _application_context(token: str, meta: Any) -> str:
    if not token:
        return secrets.token_urlsafe(24)
    scope = meta.get(CLIENT_CONTEXT_META_KEY) if isinstance(meta, Mapping) else None
    if not isinstance(scope, str) or not _CLIENT_CONTEXT_PATTERN.fullmatch(scope):
        scope = ""
    # An application scope may persist without registering a transport session.
    # Key it to the authenticated bearer without exposing that credential.
    return hmac.digest(token.encode("utf-8"), f"vrcforge-mcp:{scope}".encode("ascii"), "sha256").hex()


async def _abandoned_response(_scope, _receive, _send) -> None:
    """The caller has disconnected and cannot receive a JSON-RPC result."""


async def _wait_for_disconnect(request: Request) -> None:
    while (await request.receive())["type"] != "http.disconnect":
        pass


async def _dispatch_request(
    router: Mcp2026Router, message: Mapping[str, Any], request: Request,
) -> tuple[dict[str, Any], int] | None:
    disconnected = asyncio.create_task(_wait_for_disconnect(request))
    work = asyncio.create_task(router.handle_async(message))
    try:
        done, _ = await asyncio.wait((work, disconnected), return_when=asyncio.FIRST_COMPLETED)
        if disconnected in done:
            disconnected.result()
            return None
        return work.result()
    finally:
        for task in (disconnected, work):
            if not task.done():
                task.cancel()
        await asyncio.gather(disconnected, work, return_exceptions=True)


def create_asgi_app(
    router: Mcp2026Router,
    *,
    bearer_validator: BearerValidator | None = None,
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    route_path: str = "/",
    request_context: Callable[[str], AbstractContextManager[Any]] | None = None,
    on_connection_changed: Callable[[], None] | None = None,
    on_knowledge_delivery: Callable | None = None,
) -> Starlette:
    """Bind the 2026 JSON-RPC router to independent, authenticated HTTP POSTs."""
    from starlette.applications import Starlette
    from starlette.background import BackgroundTask
    from starlette.requests import ClientDisconnect, Request
    from starlette.responses import JSONResponse
    from starlette.routing import Route, WebSocketRoute

    if max_body_bytes <= 0:
        raise ValueError("max_body_bytes must be positive")
    if not route_path.startswith("/") or (len(route_path) > 1 and route_path.endswith("/")):
        raise ValueError("route_path must be an absolute path without a trailing slash")

    bridge_connections: dict[Any, int] = {}
    active_request_count = 0
    first_active_request_at: int | None = None

    def mcp_connection_status() -> dict[str, Any]:
        timestamps = list(bridge_connections.values())
        if first_active_request_at is not None:
            timestamps.append(first_active_request_at)
        return {
            "connected": bool(active_request_count or bridge_connections),
            "bridgeConnectionCount": len(bridge_connections),
            "sessionCount": 0,
            "activeRequestCount": active_request_count,
            "lastConnectedAt": max(timestamps, default=None),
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
        except Mcp2026Error:
            # A pre-upgrade policy close is an HTTP 403 on the wire.
            await websocket.close(code=MCP_PRESENCE_POLICY_CLOSE_CODE)
            return
        token = _bearer_token(websocket)
        if (not _host_is_loopback(str(host)) or (origin and not _origin_is_loopback(origin))
                or bearer_validator is None or not token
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
        nonlocal active_request_count, first_active_request_at

        def reject(message: str, request_id: Any = None, *, code=HEADER_MISMATCH, status=400, headers=None):
            # Only locally authored validation messages. Never log the supplied header, id or body.
            request.state.mcp_error = f"MCP {code} {message}"
            return JSONResponse(
                _error(request_id if type(request_id) in {str, int} else None, code, message),
                status_code=status, headers=headers,
            )

        try:
            host = _single_header(request, "Host")
            origin = _single_header(request, "Origin", required=False)
            protocol_version = _single_header(request, "MCP-Protocol-Version")
            content_type = _single_header(request, "Content-Type")
            method_header = _single_header(request, "Mcp-Method")
        except Mcp2026Error as exc:
            return reject(exc.message)
        if not _host_is_loopback(str(host)):
            return reject("MCP endpoint host must be loopback", code=-32600, status=403)
        if origin and not _origin_is_loopback(origin):
            return reject("Origin must be a loopback origin", code=-32600, status=403)
        token = ""
        if bearer_validator is not None:
            token = _bearer_token(request)
            if not token or not await _resolve(bearer_validator(token)):
                return reject(
                    "Bearer authentication failed", code=-32000, status=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
        accept = ",".join(_request_header_values(request, "Accept"))
        if not (_header_has_media_type(accept, "application/json") and _header_has_media_type(accept, "text/event-stream")):
            return reject("Accept must include application/json and text/event-stream")
        if str(content_type).split(";", 1)[0].strip().lower() != "application/json":
            return reject("Content-Type must be application/json")

        body = bytearray()
        try:
            async for chunk in request.stream():
                if len(body) + len(chunk) > max_body_bytes:
                    return reject("MCP request body exceeds the configured limit")
                body.extend(chunk)
        except ClientDisconnect:
            return _abandoned_response
        try:
            message = _strict_json_loads(body.decode("utf-8"))
        except (ValueError, RecursionError):
            return reject("Invalid JSON", code=-32700)
        if isinstance(message, list):
            return reject("JSON-RPC batch requests are not supported", code=-32600)
        if not isinstance(message, Mapping):
            return reject("JSON-RPC request must be an object", code=-32600)

        request_id = message.get("id")
        method = message.get("method")
        params = message.get("params")
        meta = params.get("_meta") if isinstance(params, Mapping) else None
        if isinstance(meta, Mapping) and PROTOCOL_VERSION_META_KEY in meta and protocol_version != meta[PROTOCOL_VERSION_META_KEY]:
            return reject("MCP-Protocol-Version must match params._meta protocolVersion", request_id)
        if method_header != method:
            return reject("Mcp-Method must match JSON-RPC method", request_id)
        name_field = MCP_NAME_FIELDS.get(method_header)
        if name_field is not None:
            name_values = _request_header_values(request, "Mcp-Name")
            body_name = params.get(name_field) if isinstance(params, Mapping) else None
            try:
                decoded_name = _decode_mcp_name(name_values[0]) if len(name_values) == 1 else None
            except ValueError:
                decoded_name = None
            if not decoded_name or decoded_name != body_name:
                return reject(f"Mcp-Name must appear exactly once and match {method} params.{name_field}", request_id)

        if active_request_count == 0:
            first_active_request_at = int(time.time() * 1000)
        active_request_count += 1
        try:
            owner = _application_context(token, meta) if request_context else ""
            context = request_context(owner) if request_context else nullcontext()
            with context:
                response = await _dispatch_request(router, message, request)
        finally:
            active_request_count -= 1
            if active_request_count == 0:
                first_active_request_at = None
        if response is None:
            return _abandoned_response
        payload, status = response
        # Capture machine fields before serialization. Router messages and exception text can echo inputs.
        if "error" in payload:
            error = payload["error"]
            data = error["data"]
            code = error["code"]
            label = f"MCP JSON-RPC {code}" if type(code) is int else "MCP JSON-RPC error"
        elif payload.get("result", {}).get("isError") is True:
            data = payload["result"]["structuredContent"]["outcome"]
            label = "MCP tool error"
        else:
            data = None
        if data is not None:
            fields = [data.get("failurePhase"), data.get("errorCode")]
            request.state.mcp_error = " ".join([
                label, *(s for s in fields if isinstance(s, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", s)),
            ])
        delivery = None
        if on_knowledge_delivery and method in {"tools/call", "prompts/get"}:
            from backend.context.resources import delivered_ranges
            related, pages = delivered_ranges(method, payload.get("result", {}))
            if pages or related.get("historicalClues") or related.get("withdrawn"):
                delivery = BackgroundTask(on_knowledge_delivery, owner, related, pages)
        return JSONResponse(payload, status_code=status, background=delivery)

    app = Starlette(routes=[
        Route(route_path, endpoint, methods=["POST"]),
        WebSocketRoute(route_path.rstrip("/") + "/connection", connection_endpoint),
    ])
    app.state.mcp_connection_status = mcp_connection_status
    return app


def create_agent_mcp_2026_asgi_app(
    router: Mcp2026Router,
    *,
    bearer_validator: BearerValidator,
    **kwargs: Any,
) -> Starlette:
    if bearer_validator is None:
        raise ValueError("The production MCP HTTP endpoint requires bearer authentication")
    return create_asgi_app(router, bearer_validator=bearer_validator, **kwargs)
