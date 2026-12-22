"""Loopback-only MCP resource, separate OAuth issuer, and a simulated browser."""

import asyncio
import base64
import hashlib
import socket
import webbrowser
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import uvicorn
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from sse_starlette.sse import AppStatus
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from tests.fixtures.mcp_client_server import make_server


@asynccontextmanager
async def _serve(app):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, interface="asgi3", lifespan="off", ws="none", access_log=False, log_config=None))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("OAuth fixture failed to start.")
                    await asyncio.sleep(0.01)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            server.should_exit = True
            await task


class OAuthServer:
    opens = registrations = exchanges = refreshes = 0
    expires = 3600
    mode = "success"
    token_target = None
    callback = None
    token = None

    def __init__(self, directory):
        self.sessions = StreamableHTTPSessionManager(make_server(directory))

    @property
    def config(self):
        return {"type": "http", "url": self.url, "headers": {}}

    async def resource(self, scope, receive, send):
        req = Request(scope, receive)
        if req.url.path == "/.well-known/oauth-protected-resource/mcp":
            response = JSONResponse({"resource": self.url, "authorization_servers": [self.issuer]})
        elif not self.token or req.headers.get("authorization") != "Bearer " + self.token:
            response = Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
        elif req.method == "GET" and "text/event-stream" not in req.headers.get("accept", ""):
            response = JSONResponse({"authorized": True})
        else:
            return await self.sessions.handle_request(scope, receive, send)
        await response(scope, receive, send)

    async def authorize(self, scope, receive, send):
        req = Request(scope, receive)
        assert "authorization" not in req.headers
        if req.url.path == "/.well-known/oauth-authorization-server":
            response = JSONResponse({
                "issuer": self.issuer, "authorization_endpoint": self.issuer + "/authorize",
                "token_endpoint": self.token_target or self.issuer + "/oauth/token",
                "registration_endpoint": self.issuer + "/register",
                "code_challenge_methods_supported": ["S256"],
            })
        elif req.url.path == "/register":
            self.registrations += 1
            registration = await req.json()
            assert registration["token_endpoint_auth_method"] == "none"
            self.redirect = registration["redirect_uris"][0]
            response = JSONResponse({**registration, "client_id": "fixture-client"}, status_code=201)
        elif req.url.path == "/authorize":
            params = req.query_params
            assert params["redirect_uri"] == self.redirect and params["client_id"] == "fixture-client"
            assert params["resource"] == self.url and params["code_challenge_method"] == "S256"
            self.challenge = params["code_challenge"]
            result = {"error": "access_denied"} if self.mode == "deny" else {"code": "fixture-code"}
            response = RedirectResponse(self.redirect + "?" + urlencode(dict(result, state=params["state"])))
        elif req.url.path == "/oauth/token":
            form = parse_qs((await req.body()).decode())
            assert form["client_id"] == ["fixture-client"] and form["resource"] == [self.url]
            if form["grant_type"] == ["authorization_code"]:
                assert form["code"] == ["fixture-code"] and form["redirect_uri"] == [self.redirect]
                digest = hashlib.sha256(form["code_verifier"][0].encode()).digest()
                assert base64.urlsafe_b64encode(digest).decode().rstrip("=") == self.challenge
                self.exchanges += 1
                self.token = "fixture-access"
                response = JSONResponse({"access_token": self.token, "refresh_token": "fixture-refresh",
                                         "expires_in": self.expires})
                if self.mode == "error":
                    response = Response("fixture-error-secret", status_code=400)
            else:
                assert form["grant_type"] == ["refresh_token"] and form["refresh_token"] == ["fixture-refresh"]
                self.refreshes += 1
                self.token = f"fixture-renewed-{self.refreshes}"
                response = JSONResponse({"access_token": self.token, "expires_in": 3600})
        else:
            response = Response(status_code=404)
        await response(scope, receive, send)

    def browser(self, url):
        self.opens += 1
        assert url.startswith(self.issuer + "/authorize?")
        self.callback = parse_qs(urlsplit(url).query)["redirect_uri"][0]
        if self.mode == "pause":
            return True
        with httpx.Client(trust_env=False) as client:
            response = client.get(url)
            if self.mode == "wrong_state":
                bad = client.get(self.callback, params={"state": "forged", "code": "forged"})
                assert bad.status_code == 400
            return client.get(response.headers["location"]).is_success


@asynccontextmanager
async def oauth_server(tmp_path, monkeypatch):
    server = OAuthServer(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(AppStatus, "should_exit", False)
        patch.setattr(webbrowser, "open", server.browser)
        async with server.sessions.run(), _serve(server.authorize) as issuer, _serve(server.resource) as base:
            server.issuer = issuer
            server.url = base + "/mcp"
            yield server
