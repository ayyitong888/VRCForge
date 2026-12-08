"""Provider-facing helpers for the Reflection/Memory Review lane."""

from __future__ import annotations

from dataclasses import replace

from backend.providers.configuration_service import ProviderApiConfig
from backend.providers.model_catalog_service import ProviderModelCatalogService
from vrchat_blendshape_agent import Settings, normalize_provider_name


def _resolve_memory_review_settings(
    settings: Settings, *, provider_model_catalog: ProviderModelCatalogService,
) -> Settings:
    """Resolve the active provider's advertised lightweight review model."""

    config = ProviderApiConfig(
        provider=normalize_provider_name(settings.llm_provider),
        api_key=str(settings.llm_api_key or ""),
        base_url=str(settings.llm_base_url or ""),
        model=str(settings.llm_model or ""),
        api_type=getattr(settings, "llm_api_type", None),
        thinking_level=str(settings.gemini_thinking_level or ""),
    )
    resolved = provider_model_catalog.resolve_review_config(config, discover=False)
    if resolved.model == config.model and resolved.api_type == config.api_type:
        return settings
    return replace(
        settings,
        llm_model=resolved.model,
        llm_api_type=resolved.api_type,
        gemini_thinking_level=resolved.thinking_level,
    )
