"""Exercise real streaming SDKs with private, offline HTTP responses."""
import json
import zlib

import httpx
import pytest

from backend.agent.failures import planner_provider_error_details, provider_retry_reason
from backend.providers.errors import transport_error, upstream_detail
from backend.providers.gateway import Gateway
from tests.test_deepseek_native_runtime import _settings
from vrchat_blendshape_agent import request_llm_plan_with_metadata


def request_stream(monkeypatch, protocol, response, callback=lambda _: None):
    settings = _settings(provider="custom", api_type=protocol)
    settings.gateway = Gateway("bearer", (("x-relay", "private-header-value"),))

    def deliver(_transport, _request):
        response.extensions["sends"] = response.extensions.get("sends", 0) + 1
        return response

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", deliver)
    return request_llm_plan_with_metadata(
        settings, "check", native_messages=[{"role": "user", "content": "check"}],
        native_tools=[], stream_callback=callback,
    )


@pytest.mark.parametrize("protocol", ["responses", "chat_completions", "messages", "generate_content"])
@pytest.mark.parametrize("buffered", [False, True])
def test_stream_request_rejects_explicit_json_error_and_scrubs_echoes(monkeypatch, protocol, buffered):
    payload = {"error": {"code": "worker-disabled",
                         "message": "Enable the pool. stream_options unsupported. safe-key private-header-value",
                         "request": "private-input", "headers": {"authorization": "private-auth"}}}
    raw = json.dumps(payload).encode()
    response = httpx.Response(200, headers={"Content-Type": "application/problem+json"},
                              **({"content": raw} if buffered else {"stream": httpx.ByteStream(raw)}))
    with pytest.raises(Exception) as caught:
        request_stream(monkeypatch, protocol, response)
    assert response.extensions["sends"] == 1
    details = planner_provider_error_details(caught.value)
    public = upstream_detail(details)
    assert public["statusCode"] == 200 and public["providerCode"] == "worker-disabled"
    assert public["providerMessage"].startswith("Enable the pool. stream_options unsupported.")
    assert not provider_retry_reason(caught.value)
    for sensitive in ("safe-key", "private-header-value", "private-input", "private-auth"):
        assert sensitive not in str(details)


def test_html_is_a_format_error_without_returning_the_page(monkeypatch):
    body = b"<!DOCTYPE html><html>" + b"private-page" * 10_000
    with pytest.raises(Exception) as caught:
        request_stream(monkeypatch, "responses", httpx.Response(200, stream=httpx.ByteStream(body)))
    source = transport_error(caught.value)
    assert source.response_format == "html" and source.status_code == 200
    assert "private-page" not in str(planner_provider_error_details(caught.value))
    assert not provider_retry_reason(caught.value)


@pytest.mark.parametrize("compressed", [False, True])
def test_mislabeled_sse_yields_before_the_next_chunk_and_closes(monkeypatch, compressed):
    received = []
    text = '{"error":{"message":"model output"}}'
    event = {"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}
    first = f"data: {json.dumps(event)}\n\n".encode()
    last = b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
    headers = {"Content-Type": "application/json"}
    if compressed:
        headers["Content-Encoding"] = "gzip"
        compressor = zlib.compressobj(wbits=31)
        first = compressor.compress(first) + compressor.flush(zlib.Z_SYNC_FLUSH)
        last = compressor.compress(last) + compressor.flush()

    class Stream(httpx.SyncByteStream):
        closed = False

        def __iter__(self):
            yield first
            assert received == [text]
            yield last

        def close(self):
            self.closed = True

    stream = Stream()
    response = httpx.Response(200, headers=headers, stream=stream)
    assert request_stream(monkeypatch, "chat_completions", response, received.append).text == text
    assert stream.closed
