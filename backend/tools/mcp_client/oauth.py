"""Browser OAuth for an explicitly selected desktop MCP server."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import secrets
import webbrowser
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

_LOGIN_SECONDS = 180
_in_provider = ContextVar("mcp_oauth", default=False)


class OAuthStore:
    def __init__(self, path: Path, name: str, url: str, write_guard):
        self.path = path.with_suffix(".oauth.dpapi")
        self.url = url
        self._key = json.dumps([name, url])
        self._write_guard = write_guard

    def _read(self) -> dict:
        from chatgpt_integration.storage import _dpapi_unprotect

        try:
            data = self.path.read_bytes()
        except FileNotFoundError:
            return {}
        try:
            records = json.loads(_dpapi_unprotect(data))
            if isinstance(records, dict):
                return records
        except Exception:
            pass
        raise ValueError("Cannot read MCP OAuth credentials.")

    def _save(self, record: dict | None):
        from backend.common.atomic_io import atomic_write_bytes
        from chatgpt_integration.storage import _dpapi_protect

        with self._write_guard():
            records = self._read()
            if record is not None:
                records[self._key] = record
            elif records.pop(self._key, None) is None:
                return
            if records:
                atomic_write_bytes(self.path, _dpapi_protect(json.dumps(records).encode()))
            else:
                self.path.unlink(missing_ok=True)

    def has_tokens(self) -> bool:
        return self._key in self._read()

    def clear(self):
        self._save(None)


class _Credentials:
    """Commit a registration only together with its successful token exchange."""

    def __init__(self, store, interactive):
        self.store = store
        self.record = {} if interactive else store._read().get(store._key, {})

    def restore(self, context):
        from mcp.shared.auth import OAuthMetadata, ProtectedResourceMetadata

        self.context = context
        if self.record:
            context.token_expiry_time = self.record["expires"]
            if metadata := self.record["metadata"]:
                context.oauth_metadata = OAuthMetadata.model_validate(metadata)
            if resource := self.record["resource"]:
                context.protected_resource_metadata = ProtectedResourceMetadata.model_validate(resource)
                context.auth_server_url = str(context.protected_resource_metadata.authorization_servers[0])

    async def get_tokens(self):
        from mcp.shared.auth import OAuthToken

        if self.record:
            return OAuthToken.model_validate(self.record["tokens"])

    async def get_client_info(self):
        from mcp.shared.auth import OAuthClientInformationFull

        if self.record:
            return OAuthClientInformationFull.model_validate(self.record["client"])

    async def set_client_info(self, client_info):
        # The SDK holds the registration until set_tokens commits it with its grant.
        return None

    async def set_tokens(self, tokens):
        ctx = self.context
        if self.record and not tokens.refresh_token:
            # A refresh response may omit the unchanged refresh token.
            tokens.refresh_token = self.record["tokens"].get("refresh_token")
        self.record = {
            "tokens": tokens.model_dump(mode="json"),
            "expires": ctx.token_expiry_time,
            "client": ctx.client_info.model_dump(mode="json"),
            "metadata": ctx.oauth_metadata.model_dump(mode="json") if ctx.oauth_metadata else None,
            "resource": ctx.protected_resource_metadata.model_dump(mode="json") if ctx.protected_resource_metadata else None,
        }
        self.store._save(self.record)


def _origin(url):
    parts = urlsplit(str(url))
    host = parts.hostname
    if not host or parts.username is not None or parts.fragment or "\\" in parts.netloc:
        raise ValueError("Invalid OAuth endpoint.")
    if parts.scheme == "http":
        if host != "localhost" and not ipaddress.ip_address(host).is_loopback:
            raise ValueError("OAuth requires HTTPS or loopback HTTP.")
    elif parts.scheme != "https":
        raise ValueError("OAuth requires HTTPS or loopback HTTP.")
    return parts.scheme, host, parts.port or (443 if parts.scheme == "https" else 80)


class _Login:
    def __init__(self):
        self.result = asyncio.get_running_loop().create_future()
        self.state = None
        self.clients = set()

    @asynccontextmanager
    async def listen(self):
        server = await asyncio.start_server(self._receive, "127.0.0.1", 0, limit=16384)
        self.address = f"127.0.0.1:{server.sockets[0].getsockname()[1]}"
        try:
            yield f"http://{self.address}/callback"
        finally:
            server.close()
            for writer in self.clients:
                writer.close()
            await server.wait_closed()

    async def _receive(self, reader, writer):
        self.clients.add(writer)
        try:
            async with asyncio.timeout(5):
                raw = await reader.readuntil(b"\r\n\r\n")
                lines = raw.decode("ascii").split("\r\n")
                method, target, _ = lines[0].split()
                parts = urlsplit(target)
                query = parse_qs(parts.query)
                states = query.get("state", [])
                if (method != "GET" or parts.path != "/callback" or parts.netloc
                        or f"host: {self.address}" not in [line.lower() for line in lines[1:]]
                        or not self.state or len(states) != 1 or not secrets.compare_digest(self.state, states[0])
                        or self.result.done()):
                    writer.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
                else:
                    codes = query.get("code", [])
                    code = codes[0] if len(codes) == 1 and "error" not in query else ""
                    self.result.set_result((code, states[0]))
                    writer.write(b"HTTP/1.1 200 OK\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n"
                                 b"Return to VRCForge. You can close this tab.")
                await writer.drain()
        except (OSError, ValueError, TypeError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        finally:
            writer.close()
            self.clients.discard(writer)

    async def open(self, url):
        if self.state is not None:
            raise ValueError("Login already started.")
        self.state = parse_qs(urlsplit(url).query)["state"][0]
        if not await asyncio.to_thread(webbrowser.open, url):
            raise ValueError("Could not open the browser.")

    async def callback(self):
        return await self.result


@asynccontextmanager
async def authorization(store: OAuthStore, *, interactive: bool):
    import httpx
    from mcp.client.auth import OAuthClientProvider
    from mcp.shared.auth import OAuthClientMetadata

    try:
        resource = _origin(store.url)
        endpoint = httpx.URL(store.url)
    except ValueError:
        raise ValueError("OAuth requires HTTPS or loopback HTTP.") from None

    class Provider(OAuthClientProvider):
        login_allowed = interactive

        def check_target(self, url):
            ctx = self.context
            issuer = ctx.auth_server_url or str(endpoint.copy_with(path="/", query=None))
            if ctx.oauth_metadata and str(ctx.oauth_metadata.issuer).rstrip("/") != issuer.rstrip("/"):
                raise ValueError("Unexpected OAuth issuer.")
            if _origin(url) != _origin(issuer) or (resource[0] == "https" and _origin(url)[0] != "https"):
                raise ValueError("Unexpected OAuth endpoint.")

        async def async_auth_flow(self, request):
            if request.url != endpoint:
                raise ValueError("Unexpected MCP resource.")
            login, self.login_allowed = self.login_allowed, False
            async with AsyncExitStack() as stack:
                if login:
                    await stack.enter_async_context(asyncio.timeout(_LOGIN_SECONDS))
                    browser = _Login()
                    uri = await stack.enter_async_context(browser.listen())
                    self.context.client_metadata = OAuthClientMetadata(
                        client_name="VRCForge", redirect_uris=[uri], token_endpoint_auth_method="none",
                    )

                    async def redirect(url):
                        self.check_target(url)
                        await browser.open(url)

                    self.context.redirect_handler = redirect
                    self.context.callback_handler = browser.callback
                flow = await stack.enter_async_context(aclosing(super().async_auth_flow(request)))
                response = None
                while True:
                    token = _in_provider.set(True)
                    try:
                        outgoing = await flow.asend(response)
                        if outgoing is not request:
                            # Discovery may designate a separate authorization server.
                            # Never forward a grant or refresh token to another origin.
                            self.check_target(outgoing.url)
                        elif not login and not self.context.is_token_valid():
                            raise ValueError("Login required.")
                    except StopAsyncIteration:
                        return
                    except Exception:
                        raise ValueError("MCP OAuth authorization failed.") from None
                    finally:
                        _in_provider.reset(token)
                    response = yield outgoing
                    if outgoing is request and (not login or response.status_code != 401):
                        return

    credentials = _Credentials(store, interactive)
    provider = Provider(
        server_url=store.url, client_metadata=OAuthClientMetadata(redirect_uris=None), storage=credentials,
    )
    try:
        credentials.restore(provider.context)
    except Exception:
        raise ValueError("Cannot load MCP OAuth credentials.") from None

    # The SDK logs raw token endpoint errors with tracebacks. Limit suppression
    # to this provider's own tasks while it processes credentials.
    logger = logging.getLogger("mcp.client.auth.oauth2")

    def outside_provider(record):
        return not _in_provider.get()

    logger.addFilter(outside_provider)
    try:
        yield provider
    finally:
        logger.removeFilter(outside_provider)
