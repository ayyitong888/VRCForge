from __future__ import annotations

import hashlib
import hmac
import re
import time
from dataclasses import dataclass
from http.cookies import SimpleCookie
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from fastapi import HTTPException, Request, WebSocket
from fastapi.responses import FileResponse

import vrcforge_runtime_paths as runtime_paths
from backend.external.auth import authenticate
from backend.external.config import AgentGatewayConfig, ExternalConfigStore
from backend.tools.contracts import AgentGatewayError
from backend.transport.errors import runtime_http_error
from dashboard_foundation import app_auth_disabled_for_test_process, resolve_app_session_token


APP_DASHBOARD_SESSION_COOKIE = "vrcforge_dashboard_session"
APP_ALLOWED_ORIGINS = {
    "tauri://localhost",
    "http://tauri.localhost",
    "https://tauri.localhost",
    "http://127.0.0.1:8757",
    "http://localhost:8757",
    "http://[::1]:8757",
    "http://127.0.0.1:1420",
    "http://localhost:1420",
}
ARTIFACT_URL_TTL_SECONDS = 24 * 60 * 60
ARTIFACT_URL_MAX_FUTURE_SECONDS = 7 * 24 * 60 * 60
ARTIFACT_URL_CACHE_BUCKET_SECONDS = 60 * 60
APP_AUTH_PREFIXES = ("/api",)
APP_AUTH_EXEMPT_PATHS = {"/api/health", "/api/app/session", "/api/app/session-challenge"}
APP_AUTH_EXEMPT_PREFIXES = ("/api/agent",)
APP_LOOPBACK_CLIENT_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}


def authenticate_agent_request(
    request: Request, config: ExternalConfigStore, allow_disabled: bool = False,
) -> AgentGatewayConfig:
    try:
        return authenticate(
            config,
            headers=dict(request.headers),
            query_params=dict(request.query_params),
            client_host=request.client.host if request.client else "",
            allow_disabled=allow_disabled,
        )
    except AgentGatewayError as exc:
        raise runtime_http_error("authentication_failed", exc.status_code, exc) from exc


def raw_request_path_and_query(request: Request | WebSocket) -> str:
    raw_path = request.scope.get("raw_path")
    if isinstance(raw_path, bytes):
        try:
            path = raw_path.decode("ascii")
        except UnicodeDecodeError:
            return ""
    else:
        path = request.url.path
    query = request.scope.get("query_string", b"")
    if isinstance(query, bytes):
        try:
            query_text = query.decode("ascii")
        except UnicodeDecodeError:
            return ""
    else:
        query_text = str(query or "")
    return f"{path}?{query_text}" if query_text else path


def normalize_artifact_relative_path(value: str) -> str:
    text = str(value or "").replace("\\", "/").strip().lstrip("/")
    path = PurePosixPath(text)
    parts = path.parts
    if not parts or path.is_absolute() or any(part in {"", ".", ".."} for part in parts):
        raise ValueError("Artifact path is not a safe relative path.")
    return path.as_posix()


def artifact_url_expiry(now: float | None = None) -> int:
    current = int(time.time() if now is None else now)
    bucket = max(1, ARTIFACT_URL_CACHE_BUCKET_SECONDS)
    return (current // bucket) * bucket + ARTIFACT_URL_TTL_SECONDS


def normalize_app_session_challenge_nonce(value: str) -> str:
    text = str(value or "").strip()
    if not 8 <= len(text) <= 128:
        raise HTTPException(status_code=400, detail="Session challenge nonce is invalid.")
    if not re.fullmatch(r"[A-Za-z0-9._:-]+", text):
        raise HTTPException(status_code=400, detail="Session challenge nonce is invalid.")
    return text


def app_route_requires_auth(request: Request) -> bool:
    path = request.url.path
    if not any(path == prefix or path.startswith(prefix + "/") for prefix in APP_AUTH_PREFIXES):
        return False
    if path in APP_AUTH_EXEMPT_PATHS:
        return False
    if any(path == prefix or path.startswith(prefix + "/") for prefix in APP_AUTH_EXEMPT_PREFIXES):
        return False
    return True


def artifact_route_requires_auth(request: Request) -> bool:
    path = request.url.path
    return path == "/artifacts" or path.startswith("/artifacts/") or path == "/runtime-artifacts" or path.startswith("/runtime-artifacts/")


def is_cors_preflight_request(request: Request) -> bool:
    return (
        request.method.upper() == "OPTIONS"
        and bool(request.headers.get("origin"))
        and bool(request.headers.get("access-control-request-method"))
    )


def extract_bearer_token(request: Request) -> str:
    return extract_bearer_token_from_headers(request.headers)


def extract_bearer_token_from_headers(headers: Any) -> str:
    auth = headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def extract_websocket_auth_token(headers: Any) -> str:
    bearer = extract_bearer_token_from_headers(headers)
    if bearer:
        return bearer
    raw_cookie = str(headers.get("cookie") or "")
    if not raw_cookie:
        return ""
    try:
        cookie = SimpleCookie()
        cookie.load(raw_cookie)
    except Exception:  # noqa: BLE001
        return ""
    morsel = cookie.get(APP_DASHBOARD_SESSION_COOKIE)
    return morsel.value if morsel is not None else ""


@dataclass(repr=False)
class DashboardAuth:
    session_token: str
    required: bool

    @classmethod
    def from_environment(cls) -> DashboardAuth:
        token = resolve_app_session_token()
        return cls(token, bool(token) and not app_auth_disabled_for_test_process())

    def health_request_has_app_auth(self, request: Request) -> bool:
        if not self.required:
            return True
        try:
            self.authenticate_app_request(request)
        except HTTPException:
            return False
        return True

    def request_transport_component(self, request: Request | WebSocket) -> Literal["ipc", "http"]:
        # Cooperative diagnostic attribution only. The persistent local session
        # token makes this replayable by another same-user process; request
        # authentication remains a separate boundary.
        marker = str(request.headers.get("x-vrcforge-transport") or "").strip()
        proof = str(request.headers.get("x-vrcforge-transport-proof") or "").strip()
        if marker != "tauri-ipc-bridge" or not self.session_token or re.fullmatch(r"[0-9a-fA-F]{64}", proof) is None:
            return "http"
        raw_target = raw_request_path_and_query(request)
        if not raw_target:
            return "http"
        method = "GET" if isinstance(request, WebSocket) else request.method.upper()
        message = f"vrcforge.tauri-ipc-bridge.v1\n{method}\n{raw_target}".encode("utf-8")
        expected = hmac.new(self.session_token.encode("utf-8"), message, hashlib.sha256).hexdigest()
        return "ipc" if hmac.compare_digest(proof.lower(), expected) else "http"

    def require_checkpoint_owner(self, request: Request) -> None:
        """Checkpoint edits belong to the signed-in desktop, never a tool approval."""
        if (not self.session_token or not hmac.compare_digest(extract_bearer_token(request), self.session_token)
                or self.request_transport_component(request) != "ipc"):
            raise HTTPException(
                status_code=403,
                detail="blocked by policy: Only the user can edit or delete existing checkpoints in the desktop GUI.",
            )

    def artifact_signature(self, relative_path: str, expires: int) -> str:
        message = f"{normalize_artifact_relative_path(relative_path)}\n{int(expires)}".encode("utf-8")
        return hmac.new(self.session_token.encode("utf-8"), message, hashlib.sha256).hexdigest()

    def runtime_artifact_signature(self, relative_path: str, expires: int) -> str:
        relative = normalize_artifact_relative_path(relative_path)
        message = f"runtime-artifacts/{relative}\n{int(expires)}".encode("utf-8")
        return hmac.new(self.session_token.encode("utf-8"), message, hashlib.sha256).hexdigest()

    def app_session_challenge_signature(self, nonce: str) -> str:
        if not self.session_token:
            raise HTTPException(status_code=503, detail="App session token is unavailable.")
        message = f"vrcforge.app-session.v1\n{nonce}".encode("utf-8")
        return hmac.new(self.session_token.encode("utf-8"), message, hashlib.sha256).hexdigest()

    def signed_artifact_url(self, relative_path: str, cache_version: str = "") -> str:
        relative = normalize_artifact_relative_path(relative_path)
        expires = artifact_url_expiry()
        signature = self.artifact_signature(relative, expires)
        version = f"&artifact_v={cache_version}" if cache_version else ""
        return f"/artifacts/{relative}?artifact_expires={expires}&artifact_sig={signature}{version}"

    def signed_runtime_artifact_url(self, relative_path: str, cache_version: str = "") -> str:
        relative = normalize_artifact_relative_path(relative_path)
        expires = artifact_url_expiry()
        signature = self.runtime_artifact_signature(relative, expires)
        version = f"&artifact_v={cache_version}" if cache_version else ""
        return f"/runtime-artifacts/{relative}?artifact_expires={expires}&artifact_sig={signature}{version}"

    def to_artifact_url(self, path_value: str, directory: Path) -> str:
        try:
            path = Path(path_value)
            if not path.is_absolute():
                path = (runtime_paths.ROOT_DIR / path).resolve()
            relative = path.relative_to(directory).as_posix()
            try:
                cache_version = str(path.stat().st_mtime_ns)
            except OSError:
                cache_version = ""
            return self.signed_artifact_url(relative, cache_version=cache_version)
        except Exception:
            return ""

    def to_runtime_artifact_url(self, path_value: str, directory: Path) -> str:
        try:
            path = Path(path_value)
            if not path.is_absolute():
                path = (runtime_paths.ROOT_DIR / path).resolve()
            relative = path.relative_to(directory).as_posix()
            try:
                cache_version = str(path.stat().st_mtime_ns)
            except OSError:
                cache_version = ""
            return self.signed_runtime_artifact_url(relative, cache_version=cache_version)
        except Exception:
            return ""

    def authenticate_app_request(self, request: Request) -> None:
        client_host = request.client.host if request.client else ""
        origin = request.headers.get("origin", "").strip()
        supplied = extract_bearer_token(request)
        self.validate_app_request_auth(client_host=client_host, origin=origin, supplied_token=supplied)

    def attach_dashboard_session_cookie(self, response: FileResponse) -> None:
        if not self.session_token:
            return
        response.set_cookie(
            APP_DASHBOARD_SESSION_COOKIE,
            self.session_token,
            httponly=True,
            samesite="strict",
            max_age=3600,
            path="/",
        )

    def validate_app_session_handshake_request(self, request: Request, *, dev_only: bool) -> None:
        if dev_only and runtime_paths.PORTABLE_MODE:
            raise HTTPException(status_code=404, detail="Development session handshake is unavailable in packaged mode.")
        client_host = request.client.host if request.client else ""
        origin = request.headers.get("origin", "").strip()
        if client_host not in APP_LOOPBACK_CLIENT_HOSTS:
            raise HTTPException(status_code=403, detail="App session handshake only accepts loopback clients.")
        if origin not in APP_ALLOWED_ORIGINS:
            raise HTTPException(status_code=403, detail="App session handshake origin is not allowed.")
        if not self.session_token:
            raise HTTPException(status_code=503, detail="App session token is unavailable.")

    def authenticate_artifact_request(self, request: Request) -> None:
        client_host = request.client.host if request.client else ""
        origin = request.headers.get("origin", "").strip()
        if client_host not in APP_LOOPBACK_CLIENT_HOSTS:
            raise HTTPException(status_code=403, detail="Artifact access only accepts loopback clients.")
        if origin and origin not in APP_ALLOWED_ORIGINS:
            raise HTTPException(status_code=403, detail="Artifact origin is not allowed.")
        if not self.required:
            return
        runtime_artifact = request.url.path.startswith("/runtime-artifacts/")
        if runtime_artifact:
            relative = request.url.path[len("/runtime-artifacts/") :]
        else:
            relative = request.url.path[len("/artifacts/") :] if request.url.path.startswith("/artifacts/") else ""
        try:
            relative = normalize_artifact_relative_path(relative)
            expires = int(str(request.query_params.get("artifact_expires") or "0"))
            supplied = str(request.query_params.get("artifact_sig") or "")
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=401, detail="Artifact URL is missing or invalid.") from exc
        now = int(time.time())
        if expires < now or expires > now + ARTIFACT_URL_MAX_FUTURE_SECONDS:
            raise HTTPException(status_code=401, detail="Artifact URL has expired.")
        expected = self.runtime_artifact_signature(relative, expires) if runtime_artifact else self.artifact_signature(relative, expires)
        if not supplied or not hmac.compare_digest(supplied, expected):
            raise HTTPException(status_code=401, detail="Artifact URL signature is invalid.")

    def validate_app_request_auth(self, client_host: str, origin: str, supplied_token: str) -> None:
        if client_host not in APP_LOOPBACK_CLIENT_HOSTS:
            raise HTTPException(status_code=403, detail="App API only accepts loopback clients.")
        if origin and origin not in APP_ALLOWED_ORIGINS:
            raise HTTPException(status_code=403, detail="App API origin is not allowed.")
        if not self.required:
            return
        if not supplied_token or not hmac.compare_digest(supplied_token, self.session_token):
            raise HTTPException(status_code=401, detail="App session token is missing or invalid.")
