"""Authenticate and record incoming dashboard and MCP requests."""
from __future__ import annotations

import json
import time

from fastapi import HTTPException, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from backend.transport.auth import app_route_requires_auth, artifact_route_requires_auth, is_cors_preflight_request
from backend.transport.errors import http_error_detail
from backend.transport.http.system import APP_INTERNAL_SHUTDOWN_PATH


def _capture_chat_save_rejection(request: Request, response, *, validation_error: bool = False):
    if response.status_code != 422 or request.method != "POST" or request.url.path not in {
        "/api/app/chats", "/api/app/chats/single",
    }:
        return response
    payload = json.loads(response.body)
    if validation_error:
        # Pydantic can echo a complete submitted message or attachment in "input".
        for error in payload["detail"]:
            error.pop("input", None)
    request.state.chat_save_rejection = payload
    return response


def install_request_middleware(
    app, *, auth, record_interaction, authenticate_agent_request, startup_pending, startup_error,
) -> None:
    @app.exception_handler(RequestValidationError)
    async def capture_request_validation(request, exc):
        response = await request_validation_exception_handler(request, exc)
        return _capture_chat_save_rejection(request, response, validation_error=True)

    @app.exception_handler(StarletteHTTPException)
    async def capture_http_exception(request, exc):
        response = await http_exception_handler(request, exc)
        return _capture_chat_save_rejection(request, response)

    @app.middleware("http")
    async def authorize_local_requests(request: Request, call_next):
        started_at = time.perf_counter()
        status_code = 500
        error_message = ""
        is_preflight = is_cors_preflight_request(request)
        transport_component = auth.request_transport_component(request)
        if not is_preflight and artifact_route_requires_auth(request):
            try:
                auth.authenticate_artifact_request(request)
            except HTTPException as exc:
                status_code = exc.status_code
                record_interaction(
                    {
                        "kind": "http",
                        "direction": "inbound",
                        "method": request.method,
                        "path": request.url.path,
                        "status": status_code,
                        "durationMs": round((time.perf_counter() - started_at) * 1000, 2),
                        "error": str(exc.detail),
                        "client": request.client.host if request.client else "",
                    },
                    component=transport_component,
                )
                return JSONResponse({"ok": False, "error": http_error_detail(exc)}, status_code=exc.status_code)
        if not is_preflight and app_route_requires_auth(request):
            try:
                auth.authenticate_app_request(request)
            except HTTPException as exc:
                status_code = exc.status_code
                record_interaction(
                    {
                        "kind": "http",
                        "direction": "inbound",
                        "method": request.method,
                        "path": request.url.path,
                        "status": status_code,
                        "durationMs": round((time.perf_counter() - started_at) * 1000, 2),
                        "error": str(exc.detail),
                        "client": request.client.host if request.client else "",
                    },
                    component=transport_component,
                )
                return JSONResponse({"ok": False, "error": http_error_detail(exc)}, status_code=exc.status_code)
        path = request.url.path
        if startup_pending() and not is_preflight:
            handshake = request.method == "GET" and (
                path == "/api/app/session-challenge"
                or (path == "/api/health" and not auth.health_request_has_app_auth(request))
            )
            shutdown = request.method == "POST" and path == APP_INTERNAL_SHUTDOWN_PATH
            if not (handshake or shutdown):
                error = await startup_error()
                if error is not None:
                    return JSONResponse({"ok": False, "error": error}, status_code=503)
        # MCP authentication reads the Gateway config under the recovery lock.
        is_mcp = path == "/mcp" or path.startswith("/mcp/")
        if not is_preflight and is_mcp:
            try:
                authenticate_agent_request(request, allow_disabled=False)
            except HTTPException as exc:
                status_code = exc.status_code
                record_interaction(
                    {
                        "kind": "http",
                        "direction": "inbound",
                        "method": request.method,
                        "path": "/mcp",
                        "status": status_code,
                        "durationMs": round((time.perf_counter() - started_at) * 1000, 2),
                        "error": "MCP authentication failed",
                        "client": request.client.host if request.client else "",
                    },
                    component=transport_component,
                )
                return JSONResponse({"ok": False, "error": http_error_detail(exc)}, status_code=exc.status_code)
        try:
            response = await call_next(request)
            status_code = response.status_code
            if is_mcp:
                error_message = getattr(request.state, "mcp_error", "")
                if status_code >= 400 and not error_message:
                    error_message = f"MCP HTTP {status_code}"
            return response
        except Exception as exc:  # noqa: BLE001
            error_message = f"MCP transport {type(exc).__name__}" if is_mcp else str(exc)
            raise
        finally:
            if path.startswith("/api/") or is_mcp:
                record_interaction(
                    {
                        "kind": "http",
                        "direction": "inbound",
                        "method": request.method,
                        "path": "/mcp" if is_mcp else path,
                        "query": {} if is_mcp else dict(request.query_params),
                        "status": status_code,
                        "durationMs": round((time.perf_counter() - started_at) * 1000, 2),
                        "error": error_message,
                        "client": request.client.host if request.client else "",
                        **(
                            {"responseBody": request.state.chat_save_rejection}
                            if hasattr(request.state, "chat_save_rejection") else {}
                        ),
                    },
                    component=transport_component,
                )
