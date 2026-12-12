"""Model discovery on a Custom gateway with no implicit provider hosts."""

from __future__ import annotations

from backend.providers.gateway import Gateway, gateway_args, anthropic_auth, google_gateway_client

from typing import Any, Callable

from backend.providers.configuration_service import ProviderApiConfig
from provider_endpoint_policy import custom_gemini_http_options, endpoint_for_protocol
from provider_protocol_negotiation import is_explicit_protocol_compatibility_error, provider_protocol_candidates


def fetch_custom_models(
    config: ProviderApiConfig,
    google_client: Callable[[str, dict[str, object]], Any],
    anthropic_client: Callable[[str, str], Any],
    normalize: Callable[..., list[dict[str, Any]]],
    fetch_openai: Callable[[ProviderApiConfig], list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    # Responses and Chat Completions share one GET /models request.
    protocols = dict.fromkeys(
        "chat_completions" if candidate.api_type == "responses" else candidate.api_type
        for candidate in provider_protocol_candidates("custom", config.model, config.api_type or "chat_completions")
    )
    for protocol in protocols:
        try:
            if protocol == "chat_completions":
                return fetch_openai(config)
            if protocol == "messages":
                base = endpoint_for_protocol(config.base_url, protocol, provider="custom")
                client = anthropic_client(config.api_key, base, **gateway_args(config))
            else:
                client = google_client(config.api_key, custom_gemini_http_options(config.base_url), **gateway_args(config))
            try:
                return normalize(client.models.list(), "Custom")
            finally:
                if callable(close := getattr(client, "close", None)):
                    close()
        except Exception as exc:
            if protocol == next(reversed(protocols)) or not is_explicit_protocol_compatibility_error(exc):
                raise
    return []


def default_custom_google_client(api_key: str, http_options: dict[str, object], *, gateway: Gateway) -> Any:
    from google.genai import types

    return google_gateway_client(api_key, types.HttpOptions(**http_options), gateway)


def default_custom_anthropic_client(api_key: str, base_url: str, *, gateway: Gateway) -> Any:
    import anthropic
    import httpx

    transport = httpx.Client(follow_redirects=False)
    return anthropic.Anthropic(**anthropic_auth(gateway, transport, api_key), base_url=base_url, http_client=transport)
