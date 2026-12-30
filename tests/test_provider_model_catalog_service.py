from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from backend.providers.configuration_service import ProviderApiConfig
from backend.providers.model_catalog_service import (
    ProviderModelCatalogPolicyPorts,
    ProviderModelCatalogSdkPorts,
    ProviderModelCatalogService,
)


def _descriptor(_provider: str, model: str, _api_type: str | None) -> dict[str, Any]:
    return {
        "apiType": "chat_completions",
        "resolvedApiType": "chat_completions",
        "supportedApiTypes": ["chat_completions"],
        "capabilities": [] if model == "non-text" else ["text"],
        "capabilitySource": "fake",
        "reasoningEfforts": ["low"],
    }


def _client(response: Any) -> Any:
    return SimpleNamespace(models=SimpleNamespace(list=lambda **_kwargs: response))


def _failing_client(error: Exception) -> Any:
    def fail(**_kwargs: Any) -> Any:
        raise error

    return SimpleNamespace(models=SimpleNamespace(list=fail))


def _service(
    *,
    calls: list[tuple[Any, ...]] | None = None,
    response: Any = None,
    context_cache_path: Path | None = None,
    openai_error: Exception | None = None,
) -> ProviderModelCatalogService:
    observed = calls if calls is not None else []
    fake_response = response or {"data": [{"id": "model-a"}]}
    return ProviderModelCatalogService(
        ProviderModelCatalogPolicyPorts(
            validate_provider_api_key=lambda key: observed.append(("validate", key)),
            provider_requires_api_key=lambda provider: provider not in {"ollama", "vertexai"},
            provider_display_name=lambda provider: provider.title(),
            provider_model_descriptor=_descriptor,
            resolve_vertex_project_location=lambda value: (
                observed.append(("resolve", value)) or ("project-a", "us-test1")
            ),
        ),
        ProviderModelCatalogSdkPorts(
            openai_client=lambda key, url, timeout, *, gateway=None: (
                observed.append(("openai", key, url, timeout))
                or (_failing_client(openai_error) if openai_error else _client(fake_response))
            ),
            google_ai_studio_client=lambda key: (
                observed.append(("gemini", key)) or _client(fake_response)
            ),
            google_vertex_client=lambda project, location: (
                observed.append(("vertex", project, location)) or _client(fake_response)
            ),
            anthropic_client=lambda key: (
                observed.append(("anthropic", key)) or _client(fake_response)
            ),
            custom_google_client=lambda key, options, *, gateway=None: (
                observed.append(("custom_google", key, options)) or _client(fake_response)
            ),
            custom_anthropic_client=lambda key, url, *, gateway=None: (
                observed.append(("custom_anthropic", key, url)) or _client(fake_response)
            ),
        ),
        context_cache_path=context_cache_path,
        write_json=lambda path, payload: path.write_text(json.dumps(payload), encoding="utf-8"),
    )


def _config(provider: str, *, api_key: str = "safe-key") -> ProviderApiConfig:
    return ProviderApiConfig(
        provider=provider,
        api_key=api_key,
        base_url="projects/project-a/locations/us-test1" if provider == "vertexai" else "https://provider.example/v1",
        model="selected-model",
        api_type="chat_completions",
    )


def test_catalog_owner_has_no_dashboard_host_or_implementation_facade() -> None:
    source = Path("backend/providers/model_catalog_service.py").read_text(encoding="utf-8")
    assert "_host" not in source
    assert "__getattr__" not in source
    assert "_impl_" not in source
    assert "sys.modules" not in source
    assert "dashboard_server" not in source
    assert ProviderModelCatalogPolicyPorts.__dataclass_params__.frozen is True
    assert ProviderModelCatalogSdkPorts.__dataclass_params__.frozen is True


@pytest.mark.parametrize(("models", "configured", "expected", "thinking"), [
    (["model-sol", "model-mini", "model-luna", "selected-model"], "selected-model", "selected-model", "low"),
    (["model-sol", "model-mini", "model-luna"], "selected-model", "selected-model", "low"),
    (["non-text"], "non-text", "non-text", "low"),
])
def test_review_preserves_configured_model_when_no_declared_text_route(models, configured, expected, thinking):
    calls = []
    service = _service(calls=calls, response={"data": [{"id": model} for model in models]})
    config = replace(_config("openai"), model=configured, thinking_level="high")
    reviewer = service.resolve_review_config(config)
    assert reviewer.model == expected
    assert (reviewer.provider, reviewer.api_type, reviewer.base_url, reviewer.api_key) == (
        config.provider, config.api_type, config.base_url, config.api_key,
    )
    assert reviewer.thinking_level == thinking
    assert service.resolve_review_config(config) == reviewer
    assert sum(row[0] == "openai" for row in calls) == 1


@pytest.mark.parametrize("levels,expected", [
    (["high", "none"], "none"), ([], "none"), (["minimal", "high"], "minimal"), (["high", "medium"], "medium"),
])
def test_review_uses_advertised_effort_on_the_explicit_route(levels, expected):
    service = _service(response={"data": [{"id": "selected-model", "reasoningEfforts": levels}]})
    config = replace(_config("openai"), thinking_level="high")
    assert service.resolve_review_config(config).thinking_level == expected


def test_review_route_is_independent_of_namespace_order_and_cold_cache():
    config = replace(_config("openai"), model="vendor/text", thinking_level="high")
    models = [{"id": "vendor/text"}, {"id": "luna/haiku-mini"}, {"id": "lightweight/text"}]
    for order in (models, models[::-1]):
        calls = []
        service = _service(calls=calls, response={"data": order})
        assert service.resolve_review_config(config, discover=False) == replace(config, thinking_level="low")
        assert not calls
        assert service.resolve_review_config(config) == replace(config, thinking_level="low")


def test_review_can_use_the_active_model_when_the_provider_catalog_is_unavailable():
    config = _config("openai")
    service = _service(response={"data": []})
    assert service.resolve_review_config(config) == replace(config, thinking_level="low")


@pytest.mark.parametrize(
    ("provider", "expected_call"),
    [
        ("openai", "openai"),
        ("gemini", "gemini"),
        ("vertexai", "vertex"),
        ("anthropic", "anthropic"),
    ],
)
def test_catalog_dispatches_to_injected_sdk_only(
    provider: str,
    expected_call: str,
) -> None:
    calls: list[tuple[Any, ...]] = []
    service = _service(calls=calls)

    assert service.fetch_provider_models(_config(provider)) == [
        {"id": "model-a", "label": "model-a"}
    ]
    assert any(call[0] == expected_call for call in calls)
    if provider == "vertexai":
        assert ("resolve", "projects/project-a/locations/us-test1") in calls
        assert ("vertex", "project-a", "us-test1") in calls


@pytest.mark.parametrize(
    ("api_type", "factory", "expected_url"),
    [
        ("responses", "openai", "https://provider.example/v1"),
        ("chat_completions", "openai", "https://provider.example/v1"),
        ("messages", "custom_anthropic", "https://provider.example"),
    ],
)
def test_custom_catalog_uses_selected_protocol_factory_and_endpoint(api_type, factory, expected_url):
    calls = []
    service = _service(calls=calls)
    config = replace(_config("custom"), api_type=api_type)

    assert service.fetch_provider_models(config) == [{"id": "model-a", "label": "model-a"}]
    assert any(call[1:3] == ("safe-key", expected_url) for call in calls if call[0] == factory)


def test_custom_gemini_catalog_uses_gateway_base_and_api_version_options():
    calls = []
    service = _service(calls=calls)
    config = replace(_config("custom"), api_type="generate_content")

    assert service.fetch_provider_models(config) == [{"id": "model-a", "label": "model-a"}]
    call = next(call for call in calls if call[0] == "custom_google")
    assert call[1] == "safe-key"
    assert call[2]["base_url"] == "https://provider.example"
    assert call[2]["api_version"] == "v1"


def test_custom_catalog_auto_uses_responses_candidate_without_auth_retry():
    calls = []
    service = _service(calls=calls)
    config = replace(_config("custom"), api_type="auto")

    service.fetch_provider_models(config)

    assert ("openai", "safe-key", "https://provider.example/v1", 20.0) in calls
    assert not any(call[0] in {"custom_google", "custom_anthropic"} for call in calls)


def test_custom_catalog_auto_falls_back_only_for_protocol_unsupported_status():
    calls = []
    error = RuntimeError("unsupported endpoint")
    error.status_code = 404
    service = _service(calls=calls, openai_error=error)
    config = replace(_config("custom"), api_type="auto")

    service.fetch_provider_models(config)

    assert any(call[0] == "custom_anthropic" for call in calls)
    assert not any(call[0] == "custom_google" for call in calls)


def test_custom_catalog_auto_keeps_auth_failure_on_selected_endpoint():
    calls = []
    service = _service(calls=calls, openai_error=RuntimeError("HTTP 401 unauthorized"))
    config = replace(_config("custom"), api_type="auto")

    with pytest.raises(RuntimeError, match="model list request failed"):
        service.fetch_provider_models(config)

    assert not any(call[0] in {"custom_anthropic", "custom_google"} for call in calls)


def test_catalog_rejects_missing_required_key_before_sdk() -> None:
    calls: list[tuple[Any, ...]] = []
    service = _service(calls=calls)

    with pytest.raises(RuntimeError, match="API key is empty"):
        service.fetch_provider_models(_config("openai", api_key=""))

    assert not any(call[0] in {"openai", "gemini", "vertex", "anthropic"} for call in calls)


def test_catalog_normalizes_deduplicates_sorts_and_keeps_positive_limits() -> None:
    service = _service()
    response = {
        "models": [
            {"name": "Zulu", "displayName": "Zulu label", "max_input_tokens": "100"},
            {"id": "alpha", "context_window": 4096, "max_output_tokens": 0},
            {"id": "alpha", "label": "duplicate"},
            {"id": "", "label": "ignored"},
        ]
    }

    assert service.normalize_provider_model_list(response, "Fake") == [
        {"id": "alpha", "label": "alpha", "contextWindow": 4096},
        {"id": "Zulu", "label": "Zulu label", "maxInputTokens": 100},
    ]


def test_catalog_preserves_only_advertised_effort_and_thinking_capabilities() -> None:
    service = _service()
    result = service.normalize_provider_model_list(
        {
            "data": [
                {
                    "id": "claude-fixture",
                    "capabilities": {
                        "effort": {
                            "low": {"supported": True},
                            "medium": {"supported": False},
                            "high": {"supported": True},
                            "unknown": {},
                        },
                        "thinking": {
                            "types": {
                                "adaptive": {"supported": True},
                                "enabled": {"supported": False},
                            }
                        },
                    },
                }
            ]
        },
        "Anthropic",
    )
    assert result == [{
        "id": "claude-fixture",
        "label": "claude-fixture",
        "reasoningEfforts": ["high", "low"],
        "thinkingTypes": ["adaptive"],
    }]


def test_catalog_does_not_infer_reasoning_levels_from_boolean_thinking_flag() -> None:
    service = _service()
    assert service.normalize_provider_model_list(
        {"data": [{"id": "gemini-fixture", "thinking": True}]},
        "Gemini",
    ) == [{"id": "gemini-fixture", "label": "gemini-fixture"}]


def test_deepseek_catalog_preserves_advertised_order_without_selecting_default() -> None:
    from openai.types import Model

    item = Model.model_validate({"id": "deepseek-flash", "object": "model", "owned_by": "deepseek", "created": 0,
        "effort": {"supported_levels": ["low", "high", "max"], "default_level": "high"}})
    info = _service().build_provider_model_info(item, item.id)
    assert info["reasoningEfforts"] == ["low", "high", "max"]
    assert "reasoningDisabledSupported" not in info
    assert "thinking_level" not in info and "default_level" not in info


@pytest.mark.parametrize(("reasoning", "expected"), [
    ({"supported_efforts": ["max", "high", "low", "none"], "default_effort": "high"}, ["max", "high", "low", "none"]),
    ({"supported_efforts": ["high", "none"], "mandatory": True}, ["high"]),
    ({"mandatory": False}, None),
    ({"supported_efforts": None, "mandatory": True}, ["max", "xhigh", "high", "medium", "low", "minimal"]),
])
def test_openrouter_catalog_distinguishes_enumerated_null_and_omitted(reasoning, expected) -> None:
    info = _service().build_provider_model_info({"id": "router/model", "reasoning": reasoning}, "router/model")
    assert info.get("reasoningEfforts") == expected
    assert "thinking_level" not in info


@pytest.mark.parametrize("provider", ["openai", "custom"])
@pytest.mark.parametrize(("metadata", "expected"), [
    ({"reasoning": {}}, None),
    ({"reasoning": {"supported_efforts": []}}, []),
    ({"reasoning": {"supported_efforts": ["high", "low"]}}, ["high", "low"]),
    ({"reasoning": {"supported_efforts": [{"effort": "deepPlus"}, "deepPlus", "low"]}}, ["deepPlus", "low"]),
    ({"capabilities": {"effort": {"deepPlus": {"supported": True}}}}, ["deepPlus"]),
    ({"effort": {"supported_levels": []}}, []),
    ({"reasoningEfforts": ["medium"]}, ["medium"]),
])
def test_gateway_catalog_distinguishes_undeclared_from_explicit_efforts(provider, metadata, expected):
    service = _service(response={"data": [{"id": "selected-model", **metadata}]})
    config = _config(provider)
    item, = service.fetch_provider_models(config)
    assert item.get("reasoningEfforts") == expected
    assert service.cached_reasoning_efforts(config) == expected


def test_catalog_validation_reads_non_anthropic_advertised_efforts() -> None:
    from dataclasses import replace

    service = _service(response={"data": [{"id": "selected-model", "effort": {"supported_levels": ["low", "max"]}}]})
    assert service.supported_reasoning_efforts(replace(_config("deepseek"))) == ["none", "low", "max"]


@pytest.mark.parametrize("provider", ["deepseek", "openrouter"])
def test_manual_model_does_not_require_a_catalog_but_refresh_still_reports_its_error(provider):
    service = _service(openai_error=RuntimeError("no model catalog"))
    config = _config(provider)
    assert service.supported_reasoning_efforts(config) is None
    with pytest.raises(RuntimeError, match="no model catalog"):
        service.fetch_provider_models(config)


def test_messages_generation_reuses_openai_format_directory_per_credential():
    calls = []
    service = _service(calls=calls, response={"data": [{"id": "deepseek-flash", "context_window": 1048576,
        "effort": {"supported_levels": ["low", "high", "max"]}}]})
    config = replace(_config("deepseek"), model="deepseek-flash", api_type="messages")
    assert service.supported_reasoning_efforts(config) == ["none", "low", "high", "max"]
    assert service.resolve_context_limit(config) == 1048576
    assert service.supported_reasoning_efforts(replace(config, api_type="responses"))[-1] == "max"
    service.supported_reasoning_efforts(replace(config, api_key="second"))
    assert [call[1:3] for call in calls if call[0] == "openai"] == [
        (config.api_key, config.base_url), ("second", config.base_url),
    ]


def test_catalog_reads_sdk_attribute_objects_for_reasoning_capabilities() -> None:
    item = SimpleNamespace(
        id="claude-sdk-fixture",
        capabilities=SimpleNamespace(
            effort=SimpleNamespace(low=SimpleNamespace(supported=True), high=SimpleNamespace(supported=False)),
            thinking=SimpleNamespace(types=SimpleNamespace(adaptive=SimpleNamespace(supported=True))),
        ),
    )
    assert _service().normalize_provider_model_list({"data": [item]}, "Anthropic") == [{
        "id": "claude-sdk-fixture",
        "label": "claude-sdk-fixture",
        "reasoningEfforts": ["low"],
        "thinkingTypes": ["adaptive"],
    }]


def test_catalog_enriches_with_frozen_registry_descriptor() -> None:
    service = _service()
    config = _config("openai")

    assert service.provider_config_descriptor(config)["capabilitySource"] == "fake"
    enriched = service.enrich_provider_model_item(config, {"id": "model-a", "label": "A"})

    assert enriched == {
        "id": "model-a",
        "label": "A",
        "provider": "openai",
        "apiType": "chat_completions",
        "resolvedApiType": "chat_completions",
        "supportedApiTypes": ["chat_completions"],
        "capabilities": ["text"],
        "capabilitySource": "fake",
    }


def test_catalog_projects_registry_model_limits_without_overwriting_provider_fields() -> None:
    service = ProviderModelCatalogService(
        ProviderModelCatalogPolicyPorts(
            validate_provider_api_key=lambda _key: None,
            provider_requires_api_key=lambda _provider: True,
            provider_display_name=lambda provider: provider.title(),
            provider_model_descriptor=lambda provider, model, api_type: {
                **_descriptor(provider, model, api_type),
                "modelContextWindow": 1_000_000,
                "maxOutputTokens": 384_000,
                "modelVersion": "DeepSeek-V4-Flash-0731",
            },
            resolve_vertex_project_location=lambda _value: ("project", "location"),
        )
    )

    enriched = service.enrich_provider_model_item(
        _config("deepseek"),
        {"id": "deepseek-v4-flash", "label": "Flash", "contextWindow": 128_000},
    )

    assert enriched["contextWindow"] == 128_000
    assert enriched["modelContextWindow"] == 1_000_000
    assert enriched["maxOutputTokens"] == 384_000
    assert enriched["modelVersion"] == "DeepSeek-V4-Flash-0731"


def test_catalog_wraps_sdk_failure_without_fallback() -> None:
    class FailingModels:
        @staticmethod
        def list() -> None:
            raise RuntimeError("offline fake")

    service = ProviderModelCatalogService(
        ProviderModelCatalogPolicyPorts(
            validate_provider_api_key=lambda _key: None,
            provider_requires_api_key=lambda _provider: True,
            provider_display_name=lambda _provider: "OpenAI",
            provider_model_descriptor=_descriptor,
            resolve_vertex_project_location=lambda _value: ("project", "location"),
        ),
        ProviderModelCatalogSdkPorts(
            openai_client=lambda _key, _url, _timeout: SimpleNamespace(models=FailingModels()),
            google_ai_studio_client=lambda _key: pytest.fail("unexpected SDK"),
            google_vertex_client=lambda _project, _location: pytest.fail("unexpected SDK"),
            anthropic_client=lambda _key: pytest.fail("unexpected SDK"),
        ),
    )

    with pytest.raises(RuntimeError, match="model list request failed: offline fake"):
        service.fetch_provider_models(_config("openai"))


def test_user_window_overrides_the_official_window() -> None:
    service = _service(response={"data": [{
        "id": "selected-model",
        "context_window": 500_000,
        "input_token_limit": 450_000,
    }]})

    assert service.resolve_context_limit(_config("openai")) == 450_000
    assert service.resolve_context_limit(
        replace(_config("openai"), context_window=640_000)
    ) == 640_000


def test_context_windows_keep_their_endpoint_and_account_across_restart(tmp_path: Path) -> None:
    calls: list[tuple[Any, ...]] = []
    path = tmp_path / "model-context-windows.json"
    first = _config("openai")
    second = replace(first, api_key="other-safe-key", base_url="https://second.example/v1")
    responses = {(first.api_key, first.base_url): 500_000, (second.api_key, second.base_url): 230_000}
    service = _service(calls=calls, context_cache_path=path)

    def openai_client(key, url, _timeout):
        calls.append(("openai", key, url))
        return _client({"data": [{"id": first.model, "context_window": responses[key, url]}]})

    service._sdk = replace(service._sdk, openai_client=openai_client)

    assert service.resolve_context_limit(first) == 500_000
    assert service.resolve_context_limit(first) == 500_000
    assert service.resolve_context_limit(second) == 230_000
    assert service.resolve_context_limit(second) == 230_000
    assert [call for call in calls if call[0] == "openai"] == [
        ("openai", first.api_key, first.base_url), ("openai", second.api_key, second.base_url),
    ]

    responses[second.api_key, second.base_url] = 196_000
    service.fetch_provider_models(replace(second, model=""))
    assert service.resolve_context_limit(first, discover=False) == 500_000

    calls.clear()
    reopened = _service(calls=calls, context_cache_path=path)
    assert reopened.resolve_context_limit(second) == 196_000
    assert reopened.resolve_context_limit(first, discover=False) == 500_000
    assert reopened.resolve_context_limit(replace(first, api_key=second.api_key), discover=False) is None
    assert reopened.resolve_context_limit(replace(first, base_url=second.base_url), discover=False) is None
    assert calls == []


def test_catalog_refresh_fetches_again_and_resolve_uses_refreshed_metadata() -> None:
    calls: list[tuple[Any, ...]] = []
    config = _config("openai")
    response = {"data": [{"id": config.model, "context_window": 500_000}]}
    service = _service(calls=calls, response=response)
    assert service.resolve_context_limit(config) == 500_000

    response["data"][0]["context_window"] = 300_000
    assert service.fetch_provider_models(config)[0]["contextWindow"] == 300_000
    assert service.resolve_context_limit(config, discover=False) == 300_000
    assert service.resolve_context_limit(config) == 300_000
    assert len([call for call in calls if call[0] == "openai"]) == 2


def test_static_descriptor_does_not_count_as_an_official_context_window() -> None:
    calls: list[tuple[Any, ...]] = []
    service = ProviderModelCatalogService(
        ProviderModelCatalogPolicyPorts(
            validate_provider_api_key=lambda key: calls.append(("validate", key)),
            provider_requires_api_key=lambda _provider: True,
            provider_display_name=lambda provider: provider.title(),
            provider_model_descriptor=lambda provider, model, api_type: {
                **_descriptor(provider, model, api_type),
                "modelContextWindow": 600_000,
            },
            resolve_vertex_project_location=lambda _value: ("project", "location"),
        ),
        ProviderModelCatalogSdkPorts(
            openai_client=lambda *_args: _client({"data": [{"id": "selected-model"}]}),
            google_ai_studio_client=lambda _key: pytest.fail("unexpected SDK"),
            google_vertex_client=lambda _project, _location: pytest.fail("unexpected SDK"),
            anthropic_client=lambda _key: pytest.fail("unexpected SDK"),
        ),
    )

    assert service.resolve_context_limit(_config("openai")) is None


def test_catalog_resolution_keeps_explicit_bound_when_catalog_is_unavailable() -> None:
    service = _service(response={"data": [{"id": "different-model", "context_window": 500_000}]})
    configured = replace(_config("openai"), context_window=300_000)

    assert service.resolve_context_limit(configured) == 300_000
    unknown = _config("openai")
    assert service.resolve_context_limit(unknown) is None


def test_unknown_capacity_is_retried_only_at_the_next_turn_boundary() -> None:
    calls: list[tuple[Any, ...]] = []
    response = {"data": [{"id": "selected-model"}]}
    service = _service(calls=calls, response=response)
    config = _config("openai")

    assert service.resolve_context_limit(config) is None
    response["data"][0]["context_window"] = 320_000
    assert service.resolve_context_limit(config, discover=False) is None
    assert service.resolve_context_limit(config) == 320_000
    assert service.resolve_context_limit(config) == 320_000
    assert len([call for call in calls if call[0] == "openai"]) == 2


def test_official_windows_persist_across_restart_and_unknown_is_not_written(tmp_path: Path) -> None:
    path = tmp_path / "model-context-windows.json"
    config = _config("openai")
    service = _service(response={"data": [{"id": config.model}]}, context_cache_path=path)
    assert service.resolve_context_limit(config) is None
    assert not path.exists()
    path.write_text(json.dumps({config.provider: {config.model: 160_000}}), encoding="utf-8")
    service = _service(context_cache_path=path)
    assert service.resolve_context_limit(config, discover=False) is None
    service = _service(response={"data": [{"id": config.model, "context_window": 220_000}]}, context_cache_path=path)
    assert service.resolve_context_limit(config) == 220_000

    calls: list[tuple[Any, ...]] = []
    reopened = _service(calls=calls, context_cache_path=path)
    assert reopened.resolve_context_limit(config) == 220_000
    assert reopened.cached_official_window(replace(config, provider="other-provider")) is None
    assert reopened.cached_official_window(replace(config, model="other-model")) is None
    assert calls == []


def test_switching_chatgpt_accounts_reuses_live_oauth_catalog_without_refetch(tmp_path: Path, monkeypatch) -> None:
    import chatgpt_integration.service as oauth_service_module

    fetch_calls: list[str] = []

    class FakeChatGPTAuth:
        def __init__(self) -> None:
            self._catalogs = {
                "acct-a": {"gpt-6.3-astra": {"id": "gpt-6.3-astra", "contextWindow": 272_000}},
                "acct-b": {"gpt-6.3-astra": {"id": "gpt-6.3-astra", "contextWindow": 272_000}},
            }

        def models(self, account_id: str):
            fetch_calls.append(account_id)
            return list(self._catalogs[account_id].values())

        def model_metadata(self, account_id: str, model: str, *, discover: bool = False):
            if discover and account_id not in self._catalogs:
                self.models(account_id)
            return dict(self._catalogs.get(account_id, {}).get(model, {}))

    monkeypatch.setattr(oauth_service_module, "get_chatgpt_auth_service", lambda: FakeChatGPTAuth())
    service = _service(context_cache_path=tmp_path / "model-context-windows.json")
    acct_a = ProviderApiConfig(provider="chatgpt", api_key="acct-a", base_url="https://api.openai.com/v1", model="gpt-6.3-astra")
    acct_b = ProviderApiConfig(provider="chatgpt", api_key="acct-b", base_url="https://api.openai.com/v1", model="gpt-6.3-astra")

    assert service.resolve_context_limit(acct_a, discover=True) == 272_000
    assert service.resolve_context_limit(acct_b, discover=True) == 272_000
    assert fetch_calls == []


def test_switching_to_previously_loaded_api_model_reuses_live_catalog(tmp_path: Path) -> None:
    calls: list[tuple[Any, ...]] = []
    service = _service(calls=calls, context_cache_path=tmp_path / "model-context-windows.json")
    first = _config("openai")
    second = replace(first, api_key="second-key")

    def openai_client(key, url, _timeout):
        calls.append(("openai", key, url))
        return _client({"data": [{"id": first.model, "context_window": 256_000 if key == first.api_key else 128_000}]})

    service._sdk = replace(service._sdk, openai_client=openai_client)

    assert service.resolve_context_limit(first) == 256_000
    # Simulate Settings loading models for the second account before activating it.
    service.fetch_provider_models(second)
    assert service.resolve_context_limit(second) == 128_000
    assert service.resolve_context_limit(first) == 256_000
    assert [call for call in calls if call[0] == "openai"] == [
        ("openai", first.api_key, first.base_url),
        ("openai", second.api_key, second.base_url),
    ]
