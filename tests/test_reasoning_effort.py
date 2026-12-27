"""1.3.3 Provider reasoning-effort controls.

Check protocol-specific effort fields, explicit off, provider defaults,
sampling controls and dashboard configuration.
"""

import json
from dataclasses import replace
from pathlib import Path
from threading import RLock
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend.common.values import extract_json_block
import dashboard_server
from dashboard_api_models import ApiConfigRequest, ProviderTestRequest
from model_provider_adapters import (
    normalize_provider_api_type,
    provider_model_descriptor,
    validate_provider_api_key,
)
from backend.providers.configuration_service import (
    ProviderApiConfig,
    ProviderConfigurationPersistencePorts,
    ProviderConfigurationPolicyPorts,
    ProviderConfigurationService,
)
from provider_runtime_adapters import ProviderRuntimeRequest
from provider_test_integration_service import (
    ProviderProbePolicyPorts,
    ProviderProbeSdkPorts,
    ProviderTestIntegrationService,
    ProviderTestServicePorts,
    ProviderTextProbeRunner,
)
from vrchat_blendshape_agent import (
    ANTHROPIC_RESPONSE_BASE_MAX_TOKENS,
    Settings,
    build_anthropic_request_payload,
    build_gemini_generate_config,
    build_llm_settings,
    build_openai_compatible_request_payload,
    get_provider_defaults,
    normalize_base_url,
    normalize_provider_name,
    provider_display_name,
    provider_requires_api_key,
    model_rejects_fixed_temperature,
    normalize_reasoning_effort,
    reasoning_effort_variants,
    reasoning_variants_descriptor,
    _responses_reasoning_effort,
    request_responses_plan_with_metadata,
)


def make_settings(provider: str, model: str = "test-model", thinking_level: str = "") -> Settings:
    return Settings(
        llm_provider=provider,
        llm_api_key="test-key",
        llm_base_url="https://provider.example/v1",
        llm_model=model,
        llm_api_key_env="TEST_API_KEY",
        gemini_thinking_level=thinking_level,
        unity_mcp_command=["unity-mcp"],
        unity_mcp_host="127.0.0.1",
        unity_mcp_port=8080,
        unity_mcp_instance="",
        unity_mcp_retries=3,
        unity_mcp_retry_backoff_seconds=2.0,
        unity_mcp_timeout_seconds=30,
        export_tool_name="vrc_export_blendshapes",
        execute_tool_name="vrc_apply_blendshapes",
        export_path=Path("Assets/VRCForge/blendshapes_export.json"),
        min_confidence=0.65,
    )


def make_configuration_owner(
    tmp_path: Path,
    *,
    document: dict | None = None,
    runtime_settings: Settings | None = None,
) -> ProviderConfigurationService:
    config_path = tmp_path / "provider-config.json"
    if document is not None:
        config_path.write_text(json.dumps(document), encoding="utf-8")
    settings = runtime_settings or make_settings("openai", model="gpt-4o")

    def write(path: Path, payload: dict) -> None:
        path.write_text(json.dumps(payload), encoding="utf-8")

    return ProviderConfigurationService(
        ProviderConfigurationPersistencePorts(
            config_path=config_path,
            load_runtime_settings=lambda: settings,
            atomic_write_json=write,
            path_is_reparse_or_link=lambda _path: False,
        ),
        ProviderConfigurationPolicyPorts(
            default_provider="openai",
            normalize_provider_name=normalize_provider_name,
            get_provider_defaults=get_provider_defaults,
            normalize_base_url=normalize_base_url,
            normalize_provider_api_type=normalize_provider_api_type,
            normalize_reasoning_effort=normalize_reasoning_effort,
            reasoning_effort_variants=reasoning_effort_variants,
            validate_provider_api_key=validate_provider_api_key,
            provider_display_name=provider_display_name,
            provider_auth_label=lambda _provider: "Authorization: Bearer",
            provider_requires_api_key=provider_requires_api_key,
            provider_config_descriptor=lambda config: provider_model_descriptor(
                config.provider,
                config.model,
                config.api_type,
            ),
        ),
        RLock(),
    )


class FakeProbe:
    def __init__(self, response: str = "VRCForge provider test OK") -> None:
        self.response = response
        self.calls: list[tuple[ProviderApiConfig, str, bool]] = []

    def probe(
        self,
        config: ProviderApiConfig,
        prompt: str,
        *,
        structured: bool = False,
    ) -> str:
        self.calls.append((config, prompt, structured))
        return self.response


def make_provider_test_service(
    owner: ProviderConfigurationService,
    probe: object,
) -> ProviderTestIntegrationService:
    return ProviderTestIntegrationService(
        ProviderTestServicePorts(
            resolve_api_request=owner.resolve_api_request,
            normalize_provider_name=normalize_provider_name,
            provider_display_name=provider_display_name,
            provider_config_descriptor=lambda config: provider_model_descriptor(
                config.provider,
                config.model,
                config.api_type,
            ),
            provider_requires_api_key=provider_requires_api_key,
            extract_json_block=extract_json_block,
        ),
        probe,
    )


# --- level normalization -----------------------------------------------------


def test_normalize_reasoning_effort_matrix():
    assert normalize_reasoning_effort("none") == "none"
    assert normalize_reasoning_effort("minimal") == "minimal"
    assert normalize_reasoning_effort("low") == "low"
    assert normalize_reasoning_effort(" Medium ") == "medium"
    assert normalize_reasoning_effort("HIGH") == "high"
    assert normalize_reasoning_effort("xhigh") == "xhigh"
    assert normalize_reasoning_effort("max") == "max"
    assert normalize_reasoning_effort("ultra") == "ultra"
    assert normalize_reasoning_effort("") == ""
    assert normalize_reasoning_effort("off") == ""
    assert normalize_reasoning_effort(" deepPlus ") == "deepPlus"
    assert normalize_reasoning_effort(None) == ""


@pytest.mark.parametrize(("provider", "protocol"), [
    ("openai", "responses"), ("openai", "chat_completions"),
    ("custom", "auto"), ("custom", "chat_completions"), ("custom", "messages"), ("custom", "generate_content"),
    ("ollama", "chat_completions"), ("deepseek", "chat_completions"), ("openrouter", "chat_completions"),
    ("anthropic", "messages"), ("gemini", "generate_content"), ("vertexai", "generate_content"),
])
def test_undeclared_effort_choices_depend_on_protocol_and_not_model_names(provider, protocol):
    expected = reasoning_effort_variants(provider, "gateway/opaque", protocol)
    assert "high" in expected and "default" not in expected
    for model in ("gpt-4o", "gpt-5.4-pro", "o3", "gemini-future-alias", "claude-opus-4-5", "deepseek-chat"):
        assert reasoning_effort_variants(provider, model, protocol) == expected
    assert reasoning_effort_variants(provider, "", protocol) == []


@pytest.mark.parametrize("level", ["none", "low", "high", "max"])
def test_current_flash_chat_honors_explicit_thinking_without_renaming(level):
    payload = build_openai_compatible_request_payload(
        make_settings("deepseek", model="deepseek-flash", thinking_level=level), "hello")
    assert payload["model"] == "deepseek-flash"
    assert payload["extra_body"]["thinking"]["type"] == ("disabled" if level == "none" else "enabled")
    if level == "none":
        assert "reasoning_effort" not in payload
    else:
        assert payload["reasoning_effort"] == level


@pytest.mark.parametrize("protocol, transport, effort_field, off_field", [
    (None, "deepseek_responses", "reasoning.effort", "reasoning.effort"),
    ("chat_completions", "deepseek_chat_completions", "reasoning_effort", "thinking.type"),
])
def test_reasoning_descriptor_has_default_separate_from_explicit_none(protocol, transport, effort_field, off_field):
    descriptor = reasoning_variants_descriptor("deepseek", "deepseek-reasoner", protocol)
    assert descriptor["defaultKey"] == "default"
    assert descriptor["transport"] == transport
    assert [variant["key"] for variant in descriptor["variants"]] == ["none", "minimal", "low", "medium", "high", "xhigh", "max"]
    assert {variant["requestMode"] for variant in descriptor["variants"] if variant["key"] != "none"} == {effort_field}
    assert descriptor["variants"][0]["requestMode"] == off_field
    assert "default" not in [variant["key"] for variant in descriptor["variants"]]


def test_flash_responses_reasoning_descriptor_is_transport_specific():
    descriptor = reasoning_variants_descriptor("deepseek", "deepseek-v4-flash", "responses")
    assert descriptor["transport"] == "deepseek_responses"
    assert descriptor["resolvedApiType"] == "responses"
    assert [variant["key"] for variant in descriptor["variants"]] == [
        "none", "minimal", "low", "medium", "high", "xhigh", "max"
    ]


# --- OpenAI-compatible lane --------------------------------------------------


def test_openai_payload_sends_reasoning_effort():
    payload = build_openai_compatible_request_payload(make_settings("openai", model="o3", thinking_level="high"), "hello")
    assert payload["reasoning_effort"] == "high"


def test_deepseek_payload_uses_thinking_switch_and_supported_effort():
    high = build_openai_compatible_request_payload(
        make_settings("deepseek", model="deepseek-reasoner", thinking_level="high"), "hello"
    )
    assert high["extra_body"] == {"thinking": {"type": "enabled"}}
    assert high["reasoning_effort"] == "high"
    assert "temperature" not in high
    none = build_openai_compatible_request_payload(
        make_settings("deepseek", model="deepseek-reasoner", thinking_level="none"), "hello"
    )
    assert none["extra_body"] == {"thinking": {"type": "disabled"}}
    disabled = build_anthropic_request_payload(make_settings("deepseek", "deepseek-flash", "none"), "hello")
    assert disabled["thinking"] == {"type": "disabled"} and "output_config" not in disabled
    assert "reasoning_effort" not in none


def test_openrouter_payload_uses_unified_reasoning_object():
    payload = build_openai_compatible_request_payload(
        make_settings("openrouter", model="openai/o3", thinking_level="xhigh"), "hello"
    )
    assert payload["extra_body"] == {"reasoning": {"effort": "xhigh"}}
    assert "reasoning_effort" not in payload


def test_catalog_validated_efforts_reach_request_builders_without_static_refilter():
    router = build_openai_compatible_request_payload(make_settings("openrouter", "router/new-model", "max"), "hello")
    assert router["extra_body"] == {"reasoning": {"effort": "max"}}
    anthropic = make_settings("anthropic", "claude-fixture", "xhigh")
    assert build_anthropic_request_payload(anthropic, "hello")["output_config"] == {"effort": "xhigh"}
    configured = make_settings("deepseek", "deepseek-new-catalog-model", "max")
    assert build_openai_compatible_request_payload(configured, "hello")["reasoning_effort"] == "max"
    assert _responses_reasoning_effort(configured) == "max"
    assert build_anthropic_request_payload(configured, "hello")["output_config"] == {"effort": "max"}
    configured.gemini_thinking_level = ""
    assert "reasoning_effort" not in build_openai_compatible_request_payload(configured, "hello")
    assert _responses_reasoning_effort(configured) == ""
    assert "output_config" not in build_anthropic_request_payload(configured, "hello")


def test_openai_model_name_does_not_override_an_explicit_effort():
    payload = build_openai_compatible_request_payload(
        replace(make_settings("openai", "gpt-4o", "high"), llm_base_url=get_provider_defaults("openai")["base_url"]), "hello"
    )
    assert payload["reasoning_effort"] == "high"


def test_chatgpt_oauth_responses_effort_uses_the_selected_metadata_validated_level():
    assert _responses_reasoning_effort(make_settings("chatgpt", "gpt-5.6-sol", "high")) == "high"
    assert _responses_reasoning_effort(make_settings("chatgpt", "gpt-6.1-sol", "low")) == "low"
    assert _responses_reasoning_effort(make_settings("chatgpt", "gpt-6.1-sol", "ultra")) == "ultra"


def test_chatgpt_planner_request_receives_selected_effort_without_external_call(monkeypatch):
    captured = []

    class OfflineAdapter:
        def __init__(self, **_kwargs):
            pass

        def send_request(self, request):
            captured.append(request)
            return SimpleNamespace(text="ok", usage={}, reasoning_summary=[], model="gpt-5.6-sol")

    monkeypatch.setattr("vrchat_blendshape_agent.ChatGPTResponsesAdapter", OfflineAdapter)
    result = request_responses_plan_with_metadata(
        make_settings("chatgpt", "gpt-6.1-sol", "low"), "offline fixture",
    )
    assert result.text == "ok"
    assert captured[0].reasoning_effort == "low"


def test_openai_compatible_payload_off_sends_nothing():
    payload = build_openai_compatible_request_payload(make_settings("openai"), "hello")
    assert "reasoning_effort" not in payload


def test_ollama_accepts_explicit_effort_and_leaves_default_alone():
    settings = make_settings("ollama", thinking_level="high")
    assert build_openai_compatible_request_payload(settings, "hello")["reasoning_effort"] == "high"
    settings.gemini_thinking_level = ""
    assert "reasoning_effort" not in build_openai_compatible_request_payload(settings, "hello")


@pytest.mark.parametrize("provider", ["openai", "custom"])
@pytest.mark.parametrize("api_type", ["auto", "responses", "chat_completions"])
def test_gateway_alias_effort_survives_settings_save_reload_and_request(tmp_path, provider, api_type):
    from backend.application.subagents import resolve_model_route

    owner = make_configuration_owner(tmp_path)
    model, url = "relay/renamed-model", "https://relay.example/v1"
    body = dict(provider=provider, model=model, base_url=url, api_type=api_type)
    descriptor = TestClient(dashboard_server.app).post(
        "/api/app/provider/reasoning-variants", json={"provider": provider, "model": model, "api_type": api_type},
    ).json()
    mode = "reasoning_effort" if api_type == "chat_completions" else "reasoning.effort"
    assert {v["requestMode"] for v in descriptor["variants"] if v["key"] == "high"} == {mode}
    owner.save_api_config(owner.resolve_api_request(ApiConfigRequest(**body, api_key="fixture", thinking_level="high")))
    reloaded = make_configuration_owner(tmp_path)
    snapshot = reloaded.serialize_api_config(include_secret=False)
    assert snapshot["thinking_level"] == "high" and "high" in snapshot["reasoningEfforts"]
    assert resolve_model_route(reloaded, provider, model, "high") == (provider, model, "high")
    settings = replace(make_settings(provider, model, "high"), llm_base_url=url, llm_api_type=api_type)
    assert _responses_reasoning_effort(settings) == "high"
    payload = build_openai_compatible_request_payload(settings, "hello", native_messages=[{"role": "user", "content": "hello"}])
    assert payload["reasoning_effort"] == "high" and payload["model"] == model
    settings.gemini_thinking_level = ""
    assert _responses_reasoning_effort(settings) == ""
    assert "reasoning_effort" not in build_openai_compatible_request_payload(settings, "hello")


@pytest.mark.parametrize("provider", ["openai", "custom"])
def test_catalog_effort_keeps_its_wire_spelling_across_save_and_dispatch(tmp_path, provider):
    from backend.application.subagents import resolve_model_route
    from tests.test_provider_model_catalog_service import _service

    config = ProviderApiConfig(provider, "fixture", "https://gateway.example/v1", "alias", "auto")
    catalog = _service(response={"data": [{"id": "alias", "reasoning": {"supported_efforts": ["deepPlus", "low"]}}]})
    catalog.fetch_provider_models(config)
    owner = make_configuration_owner(tmp_path)
    owner._policy = replace(owner._policy, catalog_reasoning_efforts=catalog.supported_reasoning_efforts,
                            cached_reasoning_efforts=catalog.cached_reasoning_efforts)
    owner.save_api_config(owner.resolve_api_request(replace(config, thinking_level="deepPlus")))
    assert owner.serialize_api_config(False)["reasoningEfforts"] == ["deepPlus", "low"]
    assert resolve_model_route(owner, provider, "alias", "deepPlus")[2] == "deepPlus"
    saved = make_configuration_owner(tmp_path).current_api_config()
    assert saved.thinking_level == "deepPlus"
    settings = make_settings(provider, saved.model, saved.thinking_level)
    assert _responses_reasoning_effort(settings) == "deepPlus"
    assert build_openai_compatible_request_payload(settings, "hello")["reasoning_effort"] == "deepPlus"
    with pytest.raises(ValueError, match="not supported"):
        owner.resolve_api_request(replace(config, thinking_level="bogus"))


def test_openai_compatible_payload_message_shape_preserved():
    payload = build_openai_compatible_request_payload(
        make_settings("openai", model="gpt-4o", thinking_level="low"), "user text"
    )
    assert payload["model"] == "gpt-4o"
    assert [message["role"] for message in payload["messages"]] == ["system", "user"]
    assert payload["messages"][1]["content"] == "user text"


# --- temperature exemption matrix -------------------------------------------


def test_temperature_exemption_matrix():
    rejecting = ("o1", "o3-mini", "o4-mini-high", "gpt-5", "gpt-5-turbo", "openai/o3", "OpenAI/GPT-5")
    accepting = ("gpt-4o", "deepseek-chat", "olive-7b", "phi-4", "")
    for model in rejecting:
        assert model_rejects_fixed_temperature(model), model
    for model in accepting:
        assert not model_rejects_fixed_temperature(model), model


def test_temperature_omitted_for_reasoning_models_regardless_of_level():
    for level in ("", "high"):
        payload = build_openai_compatible_request_payload(
            make_settings("openai", model="o3-mini", thinking_level=level), "hello"
        )
        assert "temperature" not in payload, level
    payload = build_openai_compatible_request_payload(
        make_settings("openai", model="gpt-4o", thinking_level="high"), "hello"
    )
    assert payload["temperature"] == 0.1


# --- Anthropic lane ----------------------------------------------------------


def test_anthropic_payload_default_sends_no_thinking_or_effort():
    payload = build_anthropic_request_payload(make_settings("anthropic", model="claude-opus-4-6"), "hello")
    assert payload["max_tokens"] == ANTHROPIC_RESPONSE_BASE_MAX_TOKENS
    assert "thinking" not in payload and "output_config" not in payload


def test_deepseek_anthropic_payload_uses_official_thinking_effort_shape():
    configured = make_settings(
        "deepseek", model="deepseek-v4-pro", thinking_level="high"
    )
    configured.llm_api_type = "messages"
    payload = build_anthropic_request_payload(configured, "hello")
    assert payload["model"] == "deepseek-v4-pro"
    assert payload["thinking"] == {"type": "enabled"}
    assert payload["output_config"] == {"effort": "high"}


@pytest.mark.parametrize(("provider", "model", "level"), [
    ("anthropic", "claude-sonnet-4-5", "medium"),
    ("anthropic", "claude-opus-4-6", "max"),
    ("custom", "relay/renamed", "xhigh"),
])
def test_messages_effort_is_independent_of_model_name(provider, model, level):
    settings = replace(make_settings(provider, model, level), llm_api_type="messages", llm_max_output_tokens=321)
    payload = build_anthropic_request_payload(settings, "hello")
    assert payload["model"] == model and payload["max_tokens"] == 321
    assert payload["output_config"] == {"effort": level}
    assert payload["thinking"] == {"type": "adaptive", "display": "summarized"}


@pytest.mark.parametrize("provider", ["anthropic", "custom"])
def test_messages_explicit_none_disables_thinking(provider):
    payload = build_anthropic_request_payload(make_settings(provider, "relay/renamed", "none"), "hello")
    assert payload["thinking"] == {"type": "disabled"} and "output_config" not in payload


# --- Gemini / Vertex lane ----------------------------------------------------


class _FakeThinkingConfig:
    def __init__(self, thinking_budget: int | None = None, thinking_level: str | None = None, include_thoughts=False) -> None:
        self.include_thoughts = include_thoughts
        self.thinking_budget = thinking_budget
        self.thinking_level = thinking_level


class _FakeGenerateContentConfig:
    def __init__(self, thinking_config: _FakeThinkingConfig) -> None:
        self.thinking_config = thinking_config


_FAKE_GENAI_TYPES = SimpleNamespace(
    GenerateContentConfig=_FakeGenerateContentConfig,
    ThinkingConfig=_FakeThinkingConfig,
)


def test_gemini_generate_config_off_returns_none():
    assert build_gemini_generate_config(make_settings("gemini"), _FAKE_GENAI_TYPES) is None


@pytest.mark.parametrize(("provider", "model", "level"), [
    ("gemini", "gemini-2.5-flash", "high"),
    ("gemini", "relay/renamed", "minimal"),
    ("vertexai", "publishers/google/models/gemini-3.5-flash", "medium"),
    ("vertexai", "partner-model", "high"),
    ("custom", "gateway/alias", "low"),
])
def test_generate_content_effort_is_independent_of_model_name(provider, model, level):
    settings = replace(make_settings(provider, model, level), llm_api_type="generate_content")
    config = build_gemini_generate_config(settings, _FAKE_GENAI_TYPES)
    assert config.thinking_config.include_thoughts is True
    assert config.thinking_config.thinking_level == level
    assert config.thinking_config.thinking_budget is None


def test_generate_content_explicit_none_only_sets_zero_budget():
    config = build_gemini_generate_config(make_settings("gemini", "relay/renamed", "none"), _FAKE_GENAI_TYPES)
    assert config.thinking_config.thinking_budget == 0
    assert config.thinking_config.thinking_level is None


# --- settings plumbing -------------------------------------------------------


def test_build_llm_settings_reads_thinking_level_from_llm_section():
    raw = {"llm": {"provider": "openai", "api_key": "k", "model": "gpt-4o", "thinking_level": "high"}}
    assert build_llm_settings(raw, None, None)["thinking_level"] == "high"


def test_build_llm_settings_override_key_wins_even_when_empty():
    raw = {"llm": {"provider": "openai", "api_key": "k", "model": "gpt-4o", "thinking_level": "high"}}
    assert build_llm_settings(raw, None, {"thinking_level": ""})["thinking_level"] == ""


# --- dashboard config plumbing -----------------------------------------------


def test_normalize_api_config_request_normalizes_thinking_level(tmp_path: Path):
    owner = make_configuration_owner(tmp_path)
    request = ApiConfigRequest(provider="openai", api_key="k", model="o3", thinking_level="High")
    assert owner.normalize_api_request(request).thinking_level == "high"
    request = ApiConfigRequest(provider="openai", api_key="k", model="o3", thinking_level="OFF")
    assert owner.normalize_api_request(request).thinking_level == ""


def test_normalize_api_config_rejects_unsupported_variant_instead_of_clamping(tmp_path: Path):
    owner = make_configuration_owner(tmp_path)
    request = ApiConfigRequest(provider="openai", api_key="k", model="gpt-4o", thinking_level="ultra")
    with pytest.raises(ValueError, match="not supported"):
        owner.normalize_api_request(request)


def test_resolve_anthropic_reasoning_uses_server_catalog_capabilities(tmp_path: Path):
    owner = make_configuration_owner(tmp_path)
    catalog_calls = []
    owner._policy = replace(
        owner._policy,
        catalog_reasoning_efforts=lambda config: (
            catalog_calls.append((config.provider, config.api_key, config.base_url, config.model)) or ["low", "xhigh"]
        ),
    )
    request = ApiConfigRequest(
        provider="anthropic", api_key="server-key", model="claude-fixture",
        thinking_level="xhigh",
    )
    config = owner.resolve_api_request(request)
    assert config.thinking_level == "xhigh"
    assert catalog_calls == [("anthropic", "server-key", "", "claude-fixture")]

    request.thinking_level = "medium"
    with pytest.raises(ValueError, match="supported: low, xhigh"):
        owner.resolve_api_request(request)

    owner._policy = replace(
        owner._policy,
        catalog_reasoning_efforts=lambda *_args: None,
    )
    assert owner.resolve_api_request(request).thinking_level == "medium"


def test_chatgpt_oauth_config_reuses_direct_responses_validation(tmp_path: Path):
    owner = make_configuration_owner(tmp_path)
    accepted = ApiConfigRequest(
        provider="chatgpt", api_key="account", model="gpt-5.6-sol",
        api_type="responses", thinking_level="high",
    )
    assert owner.normalize_api_request(accepted).thinking_level == "high"
    unsupported = ApiConfigRequest(
        provider="chatgpt", api_key="account", model="gpt-4o",
        api_type="responses", thinking_level="ultra",
    )
    with pytest.raises(ValueError, match="not supported"):
        owner.normalize_api_request(unsupported)


def test_reasoning_variants_api_is_backend_owned_and_secret_free():
    response = TestClient(dashboard_server.app).post(
        "/api/app/provider/reasoning-variants",
        json={"provider": "openai", "model": "o3"},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["defaultKey"] == "default"
    assert [item["key"] for item in payload["variants"]] == ["none", "minimal", "low", "medium", "high", "xhigh", "max"]
    assert "api_key" not in payload


def test_provider_connection_test_reuses_production_reasoning_resolver(tmp_path: Path):
    owner = make_configuration_owner(tmp_path)
    probe = FakeProbe()
    service = make_provider_test_service(owner, probe)
    request = ProviderTestRequest(
        provider="openai",
        api_key="k",
        model="o3",
        thinking_level="high",
        capability="text",
    )
    result = service.run(request)
    assert result["ok"] is True
    config = probe.calls[0][0]
    assert config.thinking_level == "high"


@pytest.mark.parametrize(("capability", "expected_text", "structured"), [
    ("text", "VRCForge provider test OK", False),
    ("structured", '{"ok":true,"name":"vrcforge"}', True),
])
def test_provider_test_service_flash_responses_probe_without_chat(
    tmp_path: Path,
    capability,
    expected_text,
    structured,
):
    requests = []

    class FakeResponsesAdapter:
        def send_request(self, request):
            requests.append(request)
            return SimpleNamespace(text=expected_text, usage={}, reasoning_summary=[])

    runner = ProviderTextProbeRunner(
        ProviderProbePolicyPorts(
            validate_provider_api_key=validate_provider_api_key,
            normalize_provider_api_type=normalize_provider_api_type,
            resolve_vertex_project_location=lambda _value: pytest.fail("unexpected Vertex probe"),
            build_gemini_generate_config=build_gemini_generate_config,
            build_anthropic_request_payload=build_anthropic_request_payload,
            build_openai_compatible_request_payload=build_openai_compatible_request_payload,
            model_rejects_fixed_temperature=model_rejects_fixed_temperature,
            settings_factory=Settings,
            runtime_request_factory=ProviderRuntimeRequest,
        ),
        ProviderProbeSdkPorts(
            responses_adapter=lambda _key, _url: FakeResponsesAdapter(),
            google_client=lambda _config, _location: pytest.fail("unexpected Google SDK"),
            google_types=lambda: pytest.fail("unexpected Google types"),
            anthropic_client=lambda _key, _url: pytest.fail("unexpected Anthropic SDK"),
            openai_client=lambda _key, _url, _timeout: pytest.fail("unexpected OpenAI SDK"),
        ),
    )
    owner = make_configuration_owner(tmp_path)
    payload = make_provider_test_service(owner, runner).run(
        ProviderTestRequest(
            provider="deepseek",
            api_key="safe-key",
            base_url="https://api.deepseek.example",
            model="deepseek-v4-flash",
            api_type="responses",
            capability=capability,
        )
    )
    assert payload["ok"] is True and payload["apiType"] == "responses" and payload["resolvedApiType"] == "responses"
    assert len(requests) == 1 and requests[0].mode == "probe" and requests[0].structured_output is structured
    assert requests[0].max_output_tokens == (512 if structured else 64)


def test_provider_connection_test_reports_unsupported_variant_without_sending(tmp_path: Path):
    owner = make_configuration_owner(tmp_path)
    owner._policy = replace(owner._policy, catalog_reasoning_efforts=lambda _config: [])
    probe = FakeProbe()
    service = make_provider_test_service(owner, probe)
    request = ProviderTestRequest(
        provider="openai",
        api_key="k",
        model="gpt-4o",
        thinking_level="high",
        capability="text",
    )
    result = service.run(request)
    assert result["ok"] is False
    assert "not supported" in result["message"]
    assert probe.calls == []


def test_serialize_api_config_always_emits_thinking_level(tmp_path: Path):
    owner = make_configuration_owner(tmp_path)
    config = ProviderApiConfig(
        provider="openai",
        api_key="secret",
        base_url="https://api.openai.com/v1",
        model="gpt-4o",
        thinking_level="medium",
    )
    owner.save_api_config(config)
    serialized = owner.serialize_api_config(include_secret=False)
    assert serialized["thinking_level"] == "medium"
    assert "thinking_level" in serialized


def test_load_initial_dashboard_api_config_preserves_explicit_off(tmp_path: Path):
    legacy = make_settings("openai", model="o3", thinking_level="high")
    owner = make_configuration_owner(
        tmp_path,
        document={"api": {"provider": "openai", "model": "o3", "thinking_level": ""}},
        runtime_settings=legacy,
    )
    loaded = owner.current_api_config()
    assert loaded.thinking_level == ""


@pytest.mark.parametrize("level", ["minimal", "low", "medium", "high", "xhigh", "max"])
def test_deepseek_forwards_effort_unchanged_across_request_protocols(tmp_path, level):
    config = ProviderApiConfig("deepseek", "fixture", "https://gateway.example/v1", "alias", "auto", thinking_level=level)
    owner = make_configuration_owner(tmp_path)
    owner.save_api_config(owner.resolve_api_request(config))
    saved = make_configuration_owner(tmp_path).current_api_config()
    assert saved.thinking_level == level
    settings = make_settings("deepseek", saved.model, saved.thinking_level)
    assert build_openai_compatible_request_payload(settings, "hello")["reasoning_effort"] == level
    assert _responses_reasoning_effort(settings) == level
    messages = build_anthropic_request_payload(settings, "hello")
    assert messages["thinking"] == {"type": "enabled"}
    assert messages["output_config"] == {"effort": level}
