import json
from types import SimpleNamespace

import pytest

from backend.providers.gateway import Gateway
from backend.providers.configuration_service import ProviderApiConfig
from tests.test_agent_configured_provider_loop import _configured_service


def _request(base_url, gateway=None, api_key="fixture-key"):
    return SimpleNamespace(
        provider="custom", api_key=api_key, base_url=base_url, model="loop-model",
        api_type="chat_completions", thinking_level="", context_window=0, gateway=gateway,
    )


def test_custom_gateway_headers_persist_redacted_and_empty_editor_value_preserves_secret(tmp_path):
    path = tmp_path / "settings.json"
    base = "http://127.0.0.1:9999/team/v1"
    owner = _configured_service(path, base)
    configured = owner.resolve_api_request(_request(base, {
        "mode": "bearer", "headers": [{"name": "x-tenant-token", "value": "fixture-header-secret"}],
    }))
    owner.save_api_config(configured)

    public = owner.serialize_app_api_config()
    assert public["gateway"] == {"mode": "bearer", "headers": [{"name": "x-tenant-token", "value": ""}]}
    assert "fixture-header-secret" not in json.dumps(public)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["api"]["gateway"]["headers"][0]["value"] == "fixture-header-secret"

    owner.reload_from_disk()
    edited = owner.resolve_api_request(_request(base, {
        "mode": "bearer", "headers": [{"name": "X-Tenant-Token", "value": ""}],
    }, api_key=""))
    assert edited.gateway.headers == (("x-tenant-token", "fixture-header-secret"),)
    assert edited.api_key == "fixture-key"


def test_custom_gateway_blank_secret_cannot_move_to_another_endpoint(tmp_path):
    base = "http://127.0.0.1:9999/team/v1"
    owner = _configured_service(tmp_path / "settings.json", base)
    owner.save_api_config(owner.resolve_api_request(_request(base, {
        "mode": "api_key", "headers": [{"name": "x-tenant-token", "value": "fixture-header-secret"}],
    })))

    with pytest.raises(ValueError, match="header value"):
        owner.resolve_api_request(_request("http://127.0.0.1:9999/other/v1", {
            "mode": "api_key", "headers": [{"name": "x-tenant-token", "value": ""}],
        }, api_key="fixture-new-endpoint-key"))


def test_custom_no_auth_clears_saved_key_and_reloads_without_runtime_fallback(tmp_path):
    path = tmp_path / "settings.json"
    base = "http://127.0.0.1:9999/team/v1"
    owner = _configured_service(path, base)
    no_auth = owner.resolve_api_request(_request(base, {"mode": "none", "headers": []}, api_key=""))
    assert no_auth.api_key == ""
    owner.save_api_config(no_auth)

    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["api"]["api_key"] == ""
    assert "custom" not in saved["provider_keys"]["api"]
    owner.reload_from_disk()
    current = owner.current_api_config()
    assert current.gateway == Gateway("none")
    assert current.api_key == ""
    public = owner.serialize_app_api_config()
    assert public["configured"] is True and public["apiKeyRequired"] is False
    assert owner.resolve_api_request(_request(base, None, api_key="")).api_key == ""


def test_custom_gateway_changes_runtime_binding_and_locks_credentials_during_turn(tmp_path):
    custom = ProviderApiConfig(
        provider="custom", api_key="fixture-key", base_url="http://127.0.0.1/v1",
        model="loop-model", api_type="chat_completions",
    )
    with_header = ProviderApiConfig(
        provider="custom", api_key="fixture-key", base_url=custom.base_url, model=custom.model,
        api_type=custom.api_type,
        gateway=Gateway.parse({"mode": "bearer", "headers": [{"name": "x-tenant", "value": "fixture-secret"}]}),
    )
    assert custom.native_binding() != with_header.native_binding()
    from backend.providers.configuration_service import ProviderConfigurationBusyError
    owner = _configured_service(tmp_path / "settings.json", custom.base_url)
    owner.save_api_config(custom)
    with owner.bind_runtime_config():
        with pytest.raises(ProviderConfigurationBusyError):
            owner.save_api_config(with_header)
    assert owner.reload_from_disk()[0].gateway == Gateway()


def test_custom_vision_header_is_independent_of_main_and_can_be_removed(tmp_path):
    from dashboard_api_models import VisionConfigRequest
    from backend.providers.vision import main_config, profile_config
    from backend.providers.configuration import configuration_payload
    base = "http://127.0.0.1:9999/v1"
    owner = _configured_service(tmp_path / "settings.json", base)
    owner.save_api_config(owner.resolve_api_request(_request(base, {
        "mode": "bearer", "headers": [{"name": "X-Team", "value": "fixture-main"}],
    })))
    request = VisionConfigRequest(provider="custom", model="local", base_url=base, api_type="messages",
                                  gateway={"mode": "none", "headers": [{"name": "X-Team", "value": "fixture-vision"}]})
    owner.save_vision_config(owner.resolve_vision_request(request))
    owner.reload_from_disk()
    assert profile_config(owner).gateway.headers == (("x-team", "fixture-vision"),)
    assert not profile_config(owner).api_key
    public = configuration_payload(owner)
    assert "fixture-" not in json.dumps(public)
    request.gateway = {"mode": "none", "headers": []}
    owner.save_vision_config(owner.resolve_vision_request(request))
    owner.reload_from_disk()
    assert not profile_config(owner).gateway.headers
    assert main_config(owner).gateway.headers == (("x-team", "fixture-main"),)
