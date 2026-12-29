"""Use the production provider assemblers and SDKs. Stop at HTTPX's wire boundary."""
import asyncio
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import ssl
import threading
from contextlib import asynccontextmanager

import httpx
import pytest

from backend.host import composition as host
from backend.providers.clients import ProviderClients, configured_client, prediction_lease
from backend.providers.configuration_service import ProviderApiConfig
from backend.providers.gateway import Gateway
from chat_input_prediction import request_prediction_text
from provider_vision_service import VisionModelConfig
from vrchat_blendshape_agent import request_llm_plan_with_metadata


@pytest.fixture
def wire(monkeypatch):
    calls = []
    monkeypatch.setattr(ssl, "create_default_context", lambda **kw: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))

    def respond(transport, request):
        calls.append((transport, request))
        path = request.url.path
        if path.endswith("/responses"):
            body = {"status": "completed", "output": [{"type": "message", "role": "assistant",
                    "content": [{"type": "output_text", "text": "ok"}]}]}
        elif path.endswith("/messages"):
            body = {"type": "message", "stop_reason": "end_turn", "role": "assistant",
                    "content": [{"type": "text", "text": "ok"}]}
        elif path.endswith("/chat/completions"):
            body = {"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}
        else:
            body = {"candidates": [{"content": {"parts": [{"text": "ok"}], "role": "model"}}]}
        return httpx.Response(200, json=body, request=request)

    async def respond_async(transport, request):
        return respond(transport, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond_async)
    return calls


@pytest.mark.parametrize("protocol", ["responses", "chat_completions", "messages", "generate_content"])
def test_successive_requests_reuse_one_transport_per_lane(wire, protocol):
    config = ProviderApiConfig("custom", "fixture", "http://127.0.0.1:9999/v1", "local", protocol)
    settings = host.PROVIDER_TEXT_PROBE.probe_settings
    runner = host.vision_audit.PROVIDER_VISION._runner
    async def run():
        host.PROVIDER_CLIENTS.start()
        try:
            for _ in range(2):
                assert request_llm_plan_with_metadata(settings(config), "prompt").text == "ok"
                assert runner.run(VisionModelConfig(config.provider, config.api_key, config.base_url, config.model,
                                                   api_type=protocol), "image", [{"dataUrl": "data:image/png;base64,YQ=="}])[0] == "ok"
                assert host.PROVIDER_TEXT_PROBE.probe(config, "probe") == "ok"
                assert await request_prediction_text(config, settings(config), "predict", pytest.fail) == "ok"
        finally:
            await host.PROVIDER_CLIENTS.aclose()

    asyncio.run(run())
    assert len(wire) == 8
    assert all(wire[i][0] is wire[i + 4][0] for i in range(4))
    assert len({id(transport) for transport, _ in wire}) == 4


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
def test_terminal_event_allows_http11_keep_alive_without_waiting_for_server_close(protocol, monkeypatch):
    ports = []
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setattr(ssl, "create_default_context", lambda **kw: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            self.rfile.read(int(self.headers["content-length"]))
            ports.append(self.client_address[1])
            if protocol == "responses":
                event = {"type": "response.completed", "response": {"status": "completed", "output": [
                    {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]},
                ]}}
                data = "event: response.completed\ndata: " + json.dumps(event) + "\n\n"
            else:
                event = {"choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]}
                data = "data: " + json.dumps(event) + "\n\ndata: [DONE]\n\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data.encode())

    async def run():
        host.PROVIDER_CLIENTS.start()
        try:
            config = ProviderApiConfig("custom", "fixture", url, "local", protocol)
            for _ in range(2):
                result = request_llm_plan_with_metadata(
                    host.PROVIDER_TEXT_PROBE.probe_settings(config), "ok", native_tools=[],
                    native_messages=[{"role": "user", "content": "ok"}],
                    stream_callback=lambda _: None, cancel_event=threading.Event(),
                )
                assert result.text == "ok"
        finally:
            await host.PROVIDER_CLIENTS.aclose()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        url = f"http://127.0.0.1:{server.server_port}/v1"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            asyncio.run(run())
        finally:
            server.shutdown()
            thread.join()
    assert len(ports) == 2 and ports[0] == ports[1]


def test_replacement_and_invalidation_close_old_clients_including_late_returns(wire, monkeypatch, tmp_path):
    clients = []
    send = httpx.Client.send

    def track(client, *args, **kwargs):
        clients.append(client)
        return send(client, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "send", track)
    config = ProviderApiConfig("custom", "first", "https://example.invalid/v1", "local", "chat_completions")

    def request(profile):
        settings = host.PROVIDER_TEXT_PROBE.probe_settings(profile)
        assert request_llm_plan_with_metadata(settings, "prompt").text == "ok"
        assert not clients[-1].is_closed
        if len(clients) > 1:
            assert clients[-2].is_closed

    async def run():
        host.PROVIDER_CLIENTS.start()
        try:
            request(config)
            changed = replace(config, api_key="second")
            request(changed)
            assert wire[-1][1].headers["authorization"] == "Bearer second"
            changed = replace(changed, gateway=Gateway("api_key", (("x-team", "other"),)))
            request(changed)
            assert wire[-1][1].headers["x-team"] == "other"
            assert "authorization" not in wire[-1][1].headers
            changed = replace(changed, base_url="https://other.invalid/v1")
            request(changed)
            monkeypatch.setenv("HTTPS_PROXY", "http://localhost:12345")
            request(changed)
            ca = tmp_path / "roots.pem"
            ca.write_text("first")
            monkeypatch.setenv("SSL_CERT_FILE", str(ca))
            request(changed)
            ca.write_text("replacement")
            request(changed)
            with host.PROVIDER_CONFIGURATION.configuration_change():
                pass
            assert clients[-1].is_closed
            request(changed)
        finally:
            await host.PROVIDER_CLIENTS.aclose()

    asyncio.run(run())
    assert all(client.is_closed for client in clients)


def test_concurrent_cancel_and_failed_stream_discard_only_their_lease():
    class Client:
        def __init__(self):
            self.closed = threading.Event()

        def close(self):
            self.closed.set()

    config = ProviderApiConfig("openai", "key", "https://example.invalid", "model")
    owner = ProviderClients()

    def acquire(profile=config, cancel=None):
        return configured_client(owner, Client, "model", profile, "chat_completions", cancel_event=cancel)

    async def run():
        owner.start()
        cancel = threading.Event()
        with acquire(cancel=cancel) as a, acquire() as b:
            assert a.client is not b.client
            cancel.set()
            assert a.client.closed.wait(1)
            assert not b.client.closed.is_set()
        with pytest.raises(ConnectionError), acquire() as broken:
            assert broken.client is b.client
            raise ConnectionError("interrupted")
        assert broken.client.closed.is_set()
        with acquire() as old:
            with acquire(replace(config, api_key="new")) as new:
                assert old.client is not new.client
        assert old.client.closed.is_set() and not new.client.closed.is_set()
        with acquire(replace(config, api_key="new")) as active:
            assert active.client is new.client
            await owner.aclose()
        assert active.client.closed.is_set()

    asyncio.run(run())


def test_prediction_cancellation_and_invalidation_are_loop_owned():
    owner = ProviderClients()
    closed = []

    @asynccontextmanager
    async def create():
        client = object()
        try:
            yield client
        finally:
            closed.append((client, asyncio.get_running_loop()))

    def acquire():
        return prediction_lease(owner, create, protocol="responses", provider="openai",
                                endpoint="https://example.invalid", key="fixture", gateway=None, policy=())

    async def run():
        owner.start()
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()

        async def block():
            async with acquire() as lease:
                pending.append(lease.client)
                entered.set()
                await asyncio.Future()

        pending = []
        task = asyncio.create_task(block())
        await entered.wait()
        async with acquire() as other:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert closed == [(pending[0], loop)]
        async with acquire() as reused:
            assert reused.client is other.client
        await asyncio.to_thread(owner.invalidate)
        async with acquire() as replacement:
            assert replacement.client is not other.client
        await owner.aclose()
        assert closed == [(pending[0], loop), (other.client, loop), (replacement.client, loop)]

    asyncio.run(run())


def test_non_native_chat_without_finish_reason_cannot_return_a_client(monkeypatch):
    wire = []

    def respond(transport, request):
        wire.append(transport)
        event = {"choices": [{"index": 0, "delta": {"content": "text"},
                              "finish_reason": "stop" if len(wire) > 1 else None}]}
        return httpx.Response(200, text="data: " + json.dumps(event) + "\n\ndata: [DONE]\n\n",
                              headers={"Content-Type": "text/event-stream"}, request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    monkeypatch.setattr(ssl, "create_default_context", lambda **kw: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
    config = ProviderApiConfig("custom", "fixture", "http://127.0.0.1:9999/v1", "local", "chat_completions")

    def run_request():
        return request_llm_plan_with_metadata(host.PROVIDER_TEXT_PROBE.probe_settings(config), "ok",
                                              stream_callback=lambda _: None)

    async def run():
        host.PROVIDER_CLIENTS.start()
        try:
            run_request()
            assert run_request().text == run_request().text == "text"
        finally:
            await host.PROVIDER_CLIENTS.aclose()

    asyncio.run(run())
    assert wire[0] is not wire[1] and wire[1] is wire[2]


def test_vertex_preserves_sdk_trust_and_replaces_credentials_on_both_lanes(wire, monkeypatch):
    from google import genai
    from google.auth.credentials import AnonymousCredentials
    from google.auth.transport import mtls
    from backend.providers import vertex_account
    from backend.providers.configuration import resolve_vertex_project_location

    generation = "first"
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    monkeypatch.setattr(mtls, "get_default_ssl_context", lambda: context, raising=False)
    monkeypatch.setattr(vertex_account, "vertex_fingerprint", lambda: generation)
    sdk = genai.Client
    created = []

    def build(**kwargs):
        credentials = AnonymousCredentials()
        credentials.token = generation
        options = kwargs["http_options"]
        if isinstance(options, dict):
            assert set(options["client_args"]) == {"event_hooks"}  # Keep the SDK's Vertex trust selection.
            created.append(None)
        else:
            created.append(options.async_client_args["verify"])
        return sdk(**kwargs, credentials=credentials)

    monkeypatch.setattr(genai, "Client", build)
    config = ProviderApiConfig("vertexai", "", "project=sample-project;location=asia-east1",
                               "gemini-test", "generate_content")

    async def run():
        nonlocal generation
        host.PROVIDER_CLIENTS.start()
        try:
            for generation in ("first", "first", "second"):
                settings = host.PROVIDER_TEXT_PROBE.probe_settings(config)
                assert request_llm_plan_with_metadata(settings, "prompt").text == "ok"
                assert await request_prediction_text(config, settings, "prompt", resolve_vertex_project_location) == "ok"
        finally:
            await host.PROVIDER_CLIENTS.aclose()

    asyncio.run(run())
    assert created == [None, context, None, context]
    for i in (0, 1):
        assert wire[i][0] is wire[i + 2][0] and wire[i][0] is not wire[i + 4][0]
    assert [request.headers["authorization"] for _, request in wire] == ["Bearer first"] * 4 + ["Bearer second"] * 2
