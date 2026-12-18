"""Provider configuration views and model preferences."""
from __future__ import annotations

from dataclasses import replace
from typing import Any

import vrcforge_runtime_paths as runtime_paths
from backend.providers.configuration_service import ProviderApiConfig, ProviderConfigurationService
from backend.providers.model_catalog_service import ProviderModelCatalogService
from provider_protocol_negotiation import require_explicit_provider_model
from runtime_settings_safety import load_runtime_settings_safely
from vrchat_blendshape_agent import (
    get_provider_defaults,
    load_settings,
    normalize_provider_name,
    reasoning_variants_descriptor,
    resolve_vertex_ai_project_location,
)


def dashboard_profile(profile: dict[str, Any]) -> dict[str, Any]:
    """The legacy dashboard accepts raw provider keys, but Custom secrets stay server-side."""
    if profile.get("provider") == "custom":
        profile.pop("api_key", None)
        for header in profile.get("gateway", {}).get("headers", []):
            header["value"] = ""
    return profile


def configuration_payload(configuration: ProviderConfigurationService) -> dict[str, Any]:
    return {
        "configPath": str(configuration.config_path),
        "apiConfig": dashboard_profile(configuration.serialize_api_config(include_secret=True)),
        "visionConfig": dashboard_profile(configuration.serialize_vision_config(include_secret=True)),
        "effective": configuration.build_effective_model_summary(),
    }


def _provider_model(provider: str, model: str) -> tuple[str, str]:
    provider = normalize_provider_name(provider)
    model = model.strip()
    if not model:
        raise ValueError("Select a model first.")
    require_explicit_provider_model(provider, model)
    return provider, model


def model_context_window_status(
    configuration: ProviderConfigurationService,
    catalog: ProviderModelCatalogService,
    provider: str,
    model: str,
    default_budget: int,
    *,
    discover: bool = False,
) -> dict[str, Any]:
    provider, model = _provider_model(provider, model)
    configured = configuration.model_context_window(provider, model)
    current = configuration.current_api_config()
    official = None
    if current.provider == provider:
        official = catalog.official_context_window(
            replace(current, model=model),
            discover=discover and current.model == model and not configuration.runtime_configuration_locked(),
        )
    else:
        try:
            config = configuration.resolve_session_config(provider=provider, model=model, inherit_reasoning=False)
        except (RuntimeError, ValueError):
            config = None
        if config is not None:
            official = catalog.cached_official_window(config)
    return {
        "provider": provider,
        "model": model,
        "contextWindow": str(configured or official or default_budget),
        "contextWindowSource": "user" if configured else "official" if official else "default",
        "userContextWindow": str(configured) if configured is not None else None,
    }


def save_model_context_window(
    configuration: ProviderConfigurationService, provider: str, model: str, value: str | None,
) -> None:
    provider, model = _provider_model(provider, model)
    tokens = int(value) if value and value.isascii() and value.isdecimal() else None
    if value is not None and not tokens:
        raise ValueError("Context window must be a positive integer in tokens.")
    configuration.save_model_context_window(provider, model, tokens)


def child_catalog_efforts(catalog: ProviderModelCatalogService, config: ProviderApiConfig) -> list[str] | None:
    """Resolve model-specific capabilities using the same account and endpoint as the child."""
    try:
        if config.provider == "chatgpt":
            from chatgpt_integration.service import get_chatgpt_auth_service

            levels = get_chatgpt_auth_service().model_reasoning_efforts(config.api_key, config.model)
            return sorted(levels) if levels is not None else None
        cached = catalog.cached_reasoning_efforts(config)
        return cached if cached is not None else catalog.supported_reasoning_efforts(config)
    except Exception as exc:
        raise ValueError(f"Could not verify reasoning support for {config.provider}/{config.model} from the model catalog.") from exc


def reasoning_variants(provider: str, model: str, api_type: str | None) -> dict[str, Any]:
    if provider == "deepseek" and model == get_provider_defaults("deepseek")["model"]:
        return reasoning_variants_descriptor(provider, "", None)
    return reasoning_variants_descriptor(provider, model, api_type)


def resolve_vertex_project_location(value: str) -> tuple[str, str]:
    settings = load_runtime_settings_safely(
        runtime_paths.RUNTIME_SETTINGS_PATH,
        llm_override={
            "provider": "vertexai",
            "api_key": "",
            "base_url": value,
            "model": get_provider_defaults("vertexai")["model"],
        },
        loader=load_settings,
    )
    return resolve_vertex_ai_project_location(settings.llm_base_url)


def provider_auth_label(provider: str) -> str:
    provider = normalize_provider_name(provider)
    if provider == "anthropic":
        return "x-api-key"
    if provider == "gemini":
        return "API key"
    if provider == "ollama":
        return "optional"
    if provider == "vertexai":
        from backend.providers.vertex_account import vertex_fingerprint
        return "Google service account" if vertex_fingerprint() else "Google ADC"
    return "Authorization: Bearer"
