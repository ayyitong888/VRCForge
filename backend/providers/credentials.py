"""Resolve persisted provider credentials without sharing mutable configuration state."""
from __future__ import annotations

from typing import Any, Callable, Protocol

from backend.providers.gateway import Gateway


class Credential(Protocol):
    provider: str
    api_key: str


def request_gateway(raw: Gateway | dict | None, endpoint: str, saved_endpoint: str | None, saved: Gateway) -> Gateway:
    if isinstance(raw, Gateway):
        # A session selection carries a frozen profile, never a header editor draft.
        return raw
    return Gateway.parse(raw, saved if endpoint == saved_endpoint else None)


def provider_key_maps(
    config_document: dict[str, Any], api: Credential | None, vision: Credential | None,
    normalize_provider: Callable[[str], str],
) -> tuple[dict[str, str], dict[str, str]]:
    raw_provider_keys = config_document.get("provider_keys")
    provider_keys = raw_provider_keys if isinstance(raw_provider_keys, dict) else {}

    def normalized_map(value: Any) -> dict[str, str]:
        result: dict[str, str] = {}
        if not isinstance(value, dict):
            return result
        for raw_provider, raw_key in value.items():
            if not isinstance(raw_key, str) or not raw_key.strip():
                continue
            try:
                provider = normalize_provider(str(raw_provider))
            except (AttributeError, RuntimeError, TypeError, ValueError):
                continue
            if provider:
                result[provider] = raw_key.strip()
        return result

    api_keys = normalized_map(provider_keys.get("api"))
    vision_keys = normalized_map(provider_keys.get("vision"))

    def merge_section(target: dict[str, str], value: Any) -> None:
        if not isinstance(value, dict):
            return
        raw_provider = str(value.get("provider") or "").strip()
        raw_key = str(value.get("api_key") or "").strip()
        if not raw_provider or not raw_key:
            return
        try:
            provider = normalize_provider(raw_provider)
        except (AttributeError, RuntimeError, TypeError, ValueError):
            return
        if provider:
            target[provider] = raw_key

    def merge_config(
        target: dict[str, str],
        config: Credential | None,
    ) -> None:
        if config is not None and config.provider and config.api_key.strip():
            target[config.provider] = config.api_key.strip()

    # Legacy current-section credentials remain authoritative for their lane.
    merge_section(api_keys, config_document.get("api"))
    merge_section(vision_keys, config_document.get("vision"))
    merge_config(api_keys, api)
    merge_config(vision_keys, vision)
    return api_keys, vision_keys
