"""Exclusive SDK clients owned by one dashboard and its prediction event loop."""
from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass
import os
from pathlib import Path
import threading
from typing import Any, Callable
from urllib.request import getproxies

from backend.providers.gateway import Gateway


def _file_version(path: str | None) -> tuple:
    if path:
        try:
            status = os.stat(path)
            return path, status.st_mtime_ns, status.st_size
        except OSError:
            pass
    return (path,)


def certificate_environment():
    return _file_version(os.getenv("SSL_CERT_FILE")), _file_version(os.getenv("SSL_CERT_DIR")), os.getenv("SSLKEYLOGFILE")


def _identity(provider, endpoint, key, gateway, policy):
    # The SDK retains credentials, hooks, defaults and proxy mounts on the client.
    # Never put request content, session state or model history into this identity.
    credentials = (gateway or Gateway()).fingerprint(key)
    environment = (
        getproxies(), certificate_environment(), os.getenv("OPENAI_ORG_ID"), os.getenv("OPENAI_PROJECT_ID"),
        os.getenv("OPENAI_BASE_URL"), os.getenv("ANTHROPIC_BASE_URL"),
    )
    if provider in {"gemini", "vertexai"}:
        environment += tuple(os.getenv(name) for name in (
            "GOOGLE_GEMINI_BASE_URL", "GOOGLE_VERTEX_BASE_URL", "GOOGLE_GENAI_USE_VERTEXAI",
            "GOOGLE_API_USE_CLIENT_CERTIFICATE", "GOOGLE_API_USE_MTLS_ENDPOINT",
            "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION",
        ))
    if provider == "vertexai":
        from backend.providers.vertex_account import vertex_fingerprint
        cloud = Path(os.getenv("CLOUDSDK_CONFIG") or Path(os.getenv("APPDATA") or Path.home() / ".config") / "gcloud")
        environment += (vertex_fingerprint(), _file_version(os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
                                                            or str(cloud / "application_default_credentials.json")))
    return provider, endpoint, credentials, gateway is not None, policy, environment


def _close(client):
    # Cleanup must not mask the provider's result, error or cancellation.
    with suppress(Exception):
        close = getattr(client, "close", None)
        if close is not None:
            close()


@dataclass(repr=False)
class _Slot:
    identity: tuple
    idle: Any = None


class ProviderClients:
    """One idle SDK per lane/protocol. A busy slot never blocks another caller."""

    def __init__(self):
        self._lock = threading.Lock()
        self._slots: dict[tuple[str, str], _Slot] = {}
        self._loop = None
        self._closing = set()

    def start(self):
        self._loop = asyncio.get_running_loop()

    def take(self, lane, protocol, provider, endpoint, key, gateway, policy):
        identity = _identity(provider, endpoint, key, gateway, policy)
        index = lane, protocol
        previous = None
        with self._lock:
            if self._loop is None or (lane == "prediction" and self._loop is not asyncio.get_running_loop()):
                return None, None, None
            slot = self._slots.get(index)
            if slot is None or slot.identity != identity:
                previous = slot.idle if slot else None
                slot = self._slots[index] = _Slot(identity)
            client, slot.idle = slot.idle, None

        def put(value):
            with self._lock:
                if self._slots.get(index) is slot and slot.idle is None:
                    slot.idle = value
                    return True
            return False

        return client, put, previous

    def invalidate(self, *, shutdown=False):
        """Discard idle clients and prevent old in-flight leases from returning."""
        with self._lock:
            slots, self._slots = self._slots, {}
            for (lane, _), slot in slots.items():
                if lane == "prediction" and slot.idle is not None:
                    future = asyncio.run_coroutine_threadsafe(slot.idle.aclose(), self._loop)
                    self._closing.add(future)
            if shutdown:
                self._loop = None
            self._closing = {future for future in self._closing if not future.done()}
        for (lane, _), slot in slots.items():
            if lane != "prediction" and slot.idle is not None:
                _close(slot.idle)

    async def aclose(self):
        self.invalidate(shutdown=True)
        with self._lock:
            pending, self._closing = self._closing, set()
        if pending:
            await asyncio.gather(*(asyncio.wrap_future(f) for f in pending), return_exceptions=True)


def take_client(owner: ProviderClients | None, factory: Callable, **route):
    """Native Responses already has a cancellation watcher and release callback."""
    client, put, previous = owner.take(**route) if owner is not None else (None, None, None)
    if previous is not None:
        _close(previous)

    def release(value):
        if put is None or not put(value):
            _close(value)

    return client if client is not None else factory(), release


def configured_client(owner, factory, lane, config, protocol, *, cancel_event=None, policy=()):
    return client_lease(
        owner, factory, lane=lane, protocol=protocol, provider=config.provider,
        endpoint=config.base_url, key=config.api_key, gateway=config.gateway if config.provider == "custom" else None,
        policy=policy, cancel_event=cancel_event,
    )


@dataclass
class Lease:
    client: Any
    reusable: bool = True


@contextmanager
def client_lease(owner, factory, *, cancel_event=None, **route):
    client, release = take_client(owner, factory, **route)
    lease = Lease(client)
    stopped = threading.Event()
    watcher = None
    succeeded = False

    def watch():
        while not stopped.wait(0.05):
            if cancel_event.is_set():
                _close(client)
                return

    try:
        if cancel_event is not None:
            if cancel_event.is_set():
                raise RuntimeError("Provider request cancelled.")
            watcher = threading.Thread(target=watch, name="vrcforge-provider-cancel", daemon=True)
            watcher.start()
        yield lease
        succeeded = True
    finally:
        stopped.set()
        if watcher is not None:
            watcher.join(0.2)
        if (succeeded and lease.reusable and (watcher is None or not watcher.is_alive())
                and (cancel_event is None or not cancel_event.is_set())):
            release(client)
        else:
            _close(client)


@dataclass
class _Prediction:
    client: Any
    stack: AsyncExitStack

    async def aclose(self):
        await self.stack.aclose()


@asynccontextmanager
async def prediction_lease(owner, factory, **route):
    client, put, previous = (owner.take(lane="prediction", **route) if owner is not None
                             else (None, None, None))
    if previous is not None:
        await previous.aclose()
    if client is None:
        stack = AsyncExitStack()
        client = _Prediction(await stack.enter_async_context(factory()), stack)
    lease = Lease(client.client)
    succeeded = False
    try:
        yield lease
        succeeded = True
    finally:
        if not (succeeded and lease.reusable and put is not None and put(client)):
            await client.aclose()
