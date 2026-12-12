"""Exercise model discovery through the actual SDK transports, without network I/O."""

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.host import composition
from tests.provider_http_app import provider_http_app
from tests.test_agent_configured_provider_loop import _configured_service


@pytest.mark.parametrize(("proxy", "protocol"), [
    ("ALL_PROXY", "chat_completions"),
    ("HTTPS_PROXY", "messages"),
])
def test_model_list_with_socks_proxy(tmp_path, monkeypatch, proxy, protocol):
    def reply(_transport, _request):
        return httpx.Response(200, json={"data": [{"id": "fixture-model"}], "has_more": False})

    for variable in ("HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(variable, raising=False)
        monkeypatch.delenv(variable.lower(), raising=False)
    monkeypatch.setenv(proxy, "socks5://127.0.0.1:10009")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", reply)
    owner = _configured_service(tmp_path / "config.json", "https://catalog.invalid/v1", protocol)
    with TestClient(provider_http_app(owner, composition.PROVIDER_MODEL_CATALOG)) as client:
        response = client.post("/api/models", json={"provider": "custom", "api_type": protocol})

    assert response.status_code == 200, response.text
    assert [item["id"] for item in response.json()["models"]] == ["fixture-model"]
