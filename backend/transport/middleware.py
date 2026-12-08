"""Authenticate and record incoming dashboard and MCP requests."""
from __future__ import annotations

import time

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from backend.transport.auth import app_route_requires_auth, artifact_route_requires_auth, is_cors_preflight_request
from backend.transport.errors import http_error_detail
from backend.transport.http.system import APP_INTERNAL_SHUTDOWN_PATH


def install_request_middleware(
    app, *, auth, record_interaction, authenticate_agent_request, startup_pending, startup_error,
) -> None:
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
        if not is_preflight and (path == "/mcp" or path.startswith("/mcp/")):
            try:
                authenticate_agent_request(request, allow_disabled=False)
            except HTTPException as exc:
                status_code = exc.status_code
                record_interaction(
                    {
                        "kind": "http",
                        "direction": "inbound",
                        "method": request.method,
                        "path": path,
                        "status": status_code,
                        "durationMs": round((time.perf_counter() - started_at) * 1000, 2),
                        "error": str(exc.detail),
                        "client": request.client.host if request.client else "",
                    },
                    component=transport_component,
                )
                return JSONResponse({"ok": False, "error": http_error_detail(exc)}, status_code=exc.status_code)
        try:
            response = await call_next(request)
            status_code = response.status_code
            return response
        except Exception as exc:  # noqa: BLE001
            error_message = str(exc)
            raise
        finally:
            if request.url.path.startswith("/api/") or request.url.path == "/mcp" or request.url.path.startswith("/mcp/"):
                record_interaction(
                    {
                        "kind": "http",
                        "direction": "inbound",
                        "method": request.method,
                        "path": request.url.path,
                        "query": dict(request.query_params),
                        "status": status_code,
                        "durationMs": round((time.perf_counter() - started_at) * 1000, 2),
                        "error": error_message,
                        "client": request.client.host if request.client else "",
                    },
                    component=transport_component,
                )
