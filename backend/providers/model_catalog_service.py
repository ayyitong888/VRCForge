"""Typed Provider model-catalog ownership for app composition."""

from __future__ import annotations

from backend.providers import errors as provider_errors
from backend.providers.gateway import Gateway, gateway_args, openai_auth

import json
import logging
import re
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Lock
from typing import Any, Callable

from backend.providers.vertex_account import vertex_client, vertex_fingerprint
from backend.providers.configuration_service import ProviderApiConfig
from provider_endpoint_policy import endpoint_for_protocol
from provider_protocol_negotiation import OPENAI_COMPATIBLE_EFFORTS, normalize_reasoning_effort
from backend.providers.custom_model_catalog import (
    default_custom_anthropic_client,
    default_custom_google_client,
    fetch_custom_models,
)


@dataclass(frozen=True, slots=True)
class ProviderModelCatalogPolicyPorts:
    validate_provider_api_key: Callable[[str], None]
    provider_requires_api_key: Callable[[str], bool]
    provider_display_name: Callable[[str], str]
    provider_model_descriptor: Callable[[str, str, str | None], dict[str, Any]]
    resolve_vertex_project_location: Callable[[str], tuple[str, str]]


@dataclass(frozen=True, slots=True)
class ProviderModelCatalogSdkPorts:
    """Lazy SDK client factories; unit tests inject fakes with no network."""

    openai_client: Callable[[str, str, float], Any]
    google_ai_studio_client: Callable[[str], Any]
    google_vertex_client: Callable[[str, str], Any]
    anthropic_client: Callable[[str], Any]
    custom_google_client: Callable[[str, dict[str, object]], Any] = default_custom_google_client
    custom_anthropic_client: Callable[[str, str], Any] = default_custom_anthropic_client


class ProviderModelCatalogService:
    """List and shape provider models through explicit policy and SDK ports."""

    def __init__(
        self,
        policy: ProviderModelCatalogPolicyPorts,
        sdk: ProviderModelCatalogSdkPorts | None = None,
        *,
        context_cache_path: Path | None = None,
        write_json: Callable[[Path, Any], None] | None = None,
    ) -> None:
        self._policy = policy
        self._sdk = sdk or default_provider_model_catalog_sdk_ports()
        # The catalog is process-local and keyed by non-secret provider/base URL
        # plus a credential fingerprint.  Values are model metadata only.
        self._model_cache: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        self._context_cache_path = context_cache_path
        self._write_json = write_json
        self._context_lock = Lock()
        self._active_context_model: tuple[tuple[str, str, str], str] | None = None
        self._official_windows = self._load_official_windows()

    def _load_official_windows(self) -> dict[tuple[str, str, str], dict[str, int]]:
        if self._context_cache_path is None:
            return {}
        try:
            payload = json.loads(self._context_cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        # Older provider-only caches cannot identify the source of a value.
        if not isinstance(payload, list):
            return {}
        windows = {}
        for entry in payload:
            if not isinstance(entry, dict):
                continue
            source, models = entry.get("source"), entry.get("models")
            if (isinstance(source, list) and len(source) == 3
                    and all(isinstance(part, str) for part in source) and isinstance(models, dict)):
                windows[tuple(source)] = {model: limit for model, limit in models.items()
                                          if type(limit) is int and limit > 0}
        return windows

    def _cached_official_window(self, config: ProviderApiConfig) -> tuple[int | None, bool]:
        source = self._model_cache_key(config)
        with self._context_lock:
            live = source in self._model_cache
            if config.provider == "chatgpt":
                # The account's OAuth model picker also refreshes this catalog.
                for item in self._catalog_items(config, discover=False):
                    if item.get("id") == config.model and (tokens := self._advertised_context_window(item)) is not None:
                        self._record_official_windows_locked(source, {config.model: tokens})
                        live = True
            return self._official_windows.get(source, {}).get(config.model), live

    def cached_official_window(self, config: ProviderApiConfig) -> int | None:
        return self._cached_official_window(config)[0]

    def _record_official_windows_locked(self, source: tuple[str, str, str], advertised: dict[str, int]) -> None:
        models = self._official_windows.get(source, {})
        if not any(models.get(model) != tokens for model, tokens in advertised.items()):
            return
        models.update(advertised)
        self._official_windows[source] = models
        if self._context_cache_path is not None and self._write_json is not None:
            try:
                self._write_json(self._context_cache_path, [
                    {"source": source, "models": models} for source, models in self._official_windows.items()
                ])
            except OSError:
                logging.getLogger(__name__).warning("Could not persist the provider context-window cache.")

    def provider_config_descriptor(self, config: ProviderApiConfig) -> dict[str, Any]:
        return self._policy.provider_model_descriptor(
            config.provider,
            config.model,
            config.api_type,
        )

    def enrich_provider_model_item(
        self,
        config: ProviderApiConfig,
        item: dict[str, Any],
    ) -> dict[str, Any]:
        enriched = dict(item)
        model_id = str(enriched.get("id") or "").strip()
        descriptor = self._policy.provider_model_descriptor(
            config.provider,
            model_id,
            config.api_type,
        )
        enriched.update(
            provider=config.provider,
            apiType=descriptor["apiType"],
            resolvedApiType=descriptor["resolvedApiType"],
            supportedApiTypes=descriptor["supportedApiTypes"],
            capabilities=descriptor["capabilities"],
            capabilitySource=descriptor["capabilitySource"],
        )
        for key in ("modelContextWindow", "maxOutputTokens", "modelVersion"):
            value = descriptor.get(key)
            if value is not None:
                enriched[key] = value
        return enriched

    def fetch_provider_models(self, config: ProviderApiConfig) -> list[dict[str, Any]]:
        """Fetch a fresh catalog and record the capacities it advertises."""
        source = self._model_cache_key(config)
        if config.provider == "chatgpt":
            from chatgpt_integration.service import get_chatgpt_auth_service

            models = get_chatgpt_auth_service().models(config.api_key)
        else:
            self._policy.validate_provider_api_key(config.api_key)
            if self._policy.provider_requires_api_key(config.provider) and config.gateway.mode != "none" and not config.api_key.strip():
                raise RuntimeError(
                    f"{self._policy.provider_display_name(config.provider)} API key is empty. "
                    "Enter an API key before loading models."
                )
            if config.provider == "gemini":
                models = self.fetch_google_ai_studio_models(config)
            elif config.provider == "vertexai":
                models = self.fetch_vertex_ai_models(config)
            elif config.provider == "anthropic":
                models = self.fetch_anthropic_models(config)
            elif config.provider == "custom":
                models = fetch_custom_models(
                    config, self._sdk.custom_google_client, self._sdk.custom_anthropic_client,
                    self.normalize_provider_model_list, self.fetch_openai_compatible_models,
                )
            else:
                models = self.fetch_openai_compatible_models(config)
        if config.provider == "deepseek":
            for item in models:
                if item.get("reasoningEfforts"):
                    item["reasoningDisabledSupported"] = True
        advertised = {item["id"]: tokens for item in models
                      if (tokens := self._advertised_context_window(item)) is not None}
        with self._context_lock:
            self._model_cache[source] = [dict(item) for item in models]
            self._record_official_windows_locked(source, advertised)
        return [dict(item) for item in models]

    def resolve_context_limit(self, config: ProviderApiConfig, *, discover: bool = True) -> int | None:
        """Resolve the per-model user setting, then the provider window."""
        return self.coerce_positive_int(config.context_window) or self.official_context_window(config, discover=discover)

    def official_context_window(self, config: ProviderApiConfig, *, discover: bool = False) -> int | None:
        """Read a saved value, probing the directory at most once at turn admission."""
        key = (self._model_cache_key(config), config.model)
        refresh = False
        if discover:
            with self._context_lock:
                refresh = self._active_context_model is not None and self._active_context_model != key
                self._active_context_model = key
        cached, live = self._cached_official_window(config)
        if (not refresh or live) and cached is not None or not discover or not config.model:
            return cached
        try:
            self.fetch_provider_models(config)
        except Exception:  # noqa: BLE001 - unknown metadata is not a connection failure
            pass
        return self.cached_official_window(config)

    def _advertised_context_window(self, item: dict[str, Any]) -> int | None:
        known = [value for field in ("contextWindow", "inputTokenLimit", "maxInputTokens")
                 if (value := self.coerce_positive_int(item.get(field))) is not None]
        return min(known, default=None)

    def resolve_output_limit(self, config: ProviderApiConfig) -> int | None:
        """Use existing model metadata; an unknown ceiling must not be guessed."""
        descriptor = self.provider_config_descriptor(config)
        maximum = self.coerce_positive_int(descriptor.get("maxOutputTokens"))
        models = self._catalog_items(config, discover=maximum is None)
        for item in models or []:
            if str(item.get("id") or "").strip() == config.model:
                known = [self.coerce_positive_int(item.get(key)) for key in ("maxOutputTokens", "outputTokenLimit")]
                bounds = [value for value in (maximum, *known) if value is not None]
                if bounds:
                    maximum = min(bounds)
                break
        return maximum

    def _catalog_items(self, config: ProviderApiConfig, *, discover: bool) -> list[dict[str, Any]]:
        try:
            if config.provider == "chatgpt":
                from chatgpt_integration.service import get_chatgpt_auth_service

                return [get_chatgpt_auth_service().model_metadata(config.api_key, config.model, discover=discover)]
            models = self._model_cache.get(self._model_cache_key(config))
            return self.fetch_provider_models(config) if discover and models is None else (models or [])
        except Exception:  # noqa: BLE001 - unknown metadata is not a connection failure
            return []

    def resolve_review_config(self, config: ProviderApiConfig, *, discover: bool = True) -> ProviderApiConfig:
        """Prefer an advertised lightweight text route on the same Provider."""

        models = self._model_cache.get(self._model_cache_key(config))
        if models is None:
            if not discover:
                return config
            try:
                models = self.fetch_provider_models(config)
            except Exception:
                return config
        candidates: list[tuple[int, str]] = []
        for item in models:
            model = str(item.get("id") or "").strip()
            words = set(re.findall(r"[a-z]+", model.casefold()))
            if not model or words & {"embedding", "moderation", "realtime", "transcribe", "tts", "image", "audio"}:
                continue
            for rank, sizes in enumerate(({"luna"}, {"nano", "haiku", "lite"}, {"mini", "flash", "small"})):
                if words & sizes:
                    break
            else:
                continue
            try:
                descriptor = self._policy.provider_model_descriptor(config.provider, model, config.api_type)
            except (RuntimeError, ValueError):
                continue
            capabilities = descriptor.get("capabilities") or []
            if not capabilities or "text" in capabilities:
                candidates.append((rank, model))
        if not candidates:
            return config
        _, model = min(candidates, key=lambda candidate: (candidate[0], candidate[1] != config.model, candidate[1]))
        return config if model == config.model else replace(config, model=model, thinking_level="")

    @staticmethod
    def _model_cache_key(config: ProviderApiConfig) -> tuple[str, str, str]:
        credential_fingerprint = vertex_fingerprint() if config.provider == "vertexai" else config.gateway.fingerprint(config.api_key)
        source = config.base_url.strip()
        if config.provider == "custom":
            source += "#" + (config.api_type or "chat_completions")
        return (config.provider.strip().lower(), source, credential_fingerprint)

    def cached_reasoning_efforts(self, config: ProviderApiConfig) -> list[str] | None:
        return self.supported_reasoning_efforts(config, discover=False)

    def supported_reasoning_efforts(self, config: ProviderApiConfig, *, discover: bool = True) -> list[str] | None:
        """A manual model can be used even when its service has no model directory."""
        models = self._catalog_items(config, discover=discover and config.provider in {"anthropic", "deepseek", "openrouter"})
        for model in models:
            if model.get("id") == config.model and "reasoningEfforts" in model:
                efforts = list(model["reasoningEfforts"])
                if model.get("reasoningDisabledSupported") and "none" not in efforts:
                    efforts.insert(0, "none")
                return efforts
        return None

    def fetch_openai_compatible_models(
        self,
        config: ProviderApiConfig,
    ) -> list[dict[str, Any]]:
        self._policy.validate_provider_api_key(config.api_key)
        if not config.base_url.strip():
            raise RuntimeError(
                "Base URL is empty. Enter a provider API endpoint before loading models."
            )
        # This SDK always lists models on the OpenAI-compatible base, even
        # when generation uses the separate DeepSeek Messages endpoint.
        protocol = "chat_completions" if config.provider == "deepseek" else config.api_type or "chat_completions"
        base_url = endpoint_for_protocol(config.base_url, protocol, provider=config.provider)
        label = self._policy.provider_display_name(config.provider)
        client = self._sdk.openai_client(
            config.api_key if config.provider == "custom" else config.api_key or "ollama",
            base_url,
            20.0, **gateway_args(config),
        )
        try:
            response = client.models.list()
            provider_errors.raise_for_reported_error(label, response)
            return self.normalize_provider_model_list(response, label)
        except Exception as exc:  # noqa: BLE001
            detail = provider_errors.public_error_text(exc) or str(exc)
            raise RuntimeError(f"{label} model list request failed: {detail}") from exc
        finally:
            if callable(close := getattr(client, "close", None)):
                close()

    def fetch_google_ai_studio_models(
        self,
        config: ProviderApiConfig,
    ) -> list[dict[str, Any]]:
        self._policy.validate_provider_api_key(config.api_key)
        client = self._sdk.google_ai_studio_client(config.api_key)
        try:
            response = client.models.list()
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                f"Google AI Studio model list request failed: {exc}"
            ) from exc
        return self.normalize_provider_model_list(response, "Google AI Studio")

    def fetch_vertex_ai_models(
        self,
        config: ProviderApiConfig,
    ) -> list[dict[str, Any]]:
        project, location = self._policy.resolve_vertex_project_location(config.base_url)
        try:
            client = self._sdk.google_vertex_client(project, location)
            response = client.models.list()
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                "Google Vertex AI model list request failed for project "
                f"'{project}' / location '{location}': {exc}"
            ) from exc
        return self.normalize_provider_model_list(response, "Google Vertex AI")

    def fetch_anthropic_models(
        self,
        config: ProviderApiConfig,
    ) -> list[dict[str, Any]]:
        self._policy.validate_provider_api_key(config.api_key)
        client = self._sdk.anthropic_client(config.api_key)
        models_api = getattr(client, "models", None)
        list_models = getattr(models_api, "list", None)
        if not callable(list_models):
            raise RuntimeError(
                "The installed Anthropic SDK does not expose models.list(). "
                "Use manual model input."
            )
        try:
            try:
                response = list_models(limit=100)
            except TypeError:
                response = list_models()
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"Anthropic model list request failed: {exc}") from exc
        return self.normalize_provider_model_list(response, "Anthropic")

    def normalize_provider_model_list(
        self,
        response: Any,
        provider_label: str,
    ) -> list[dict[str, Any]]:
        raw_items: Any = response
        if isinstance(response, dict):
            raw_items = response.get("data") or response.get("models") or []
        else:
            raw_items = getattr(response, "data", response)
        try:
            items = list(raw_items or [])
        except TypeError:
            items = []

        models_by_id: dict[str, dict[str, Any]] = {}
        for item in items:
            model_id = self.read_model_attr(item, "id") or self.read_model_attr(item, "name")
            if not model_id:
                continue
            normalized_id = str(model_id).strip()
            if normalized_id:
                models_by_id.setdefault(
                    normalized_id,
                    self.build_provider_model_info(item, normalized_id),
                )
        models = sorted(
            models_by_id.values(),
            key=lambda model: model["id"].casefold(),
        )
        if not models:
            raise RuntimeError(f"{provider_label} returned no models.")
        return models

    @staticmethod
    def read_model_attr(item: Any, *names: str) -> Any:
        for name in names:
            if isinstance(item, dict) and name in item:
                return item.get(name)
            value = getattr(item, name, None)
            if value is not None:
                return value
        return None

    @staticmethod
    def coerce_positive_int(value: Any) -> int | None:
        if value is None or isinstance(value, bool):
            return None
        try:
            number = int(value)
        except (TypeError, ValueError):
            return None
        return number if number > 0 else None

    def build_provider_model_info(self, item: Any, model_id: str) -> dict[str, Any]:
        label = str(
            self.read_model_attr(
                item,
                "label",
                "display_name",
                "displayName",
                "name",
            )
            or model_id
        ).strip() or model_id
        info: dict[str, Any] = {"id": model_id, "label": label}
        field_map = {
            "contextWindow": (
                "contextWindow",
                "context_window",
                "contextLength",
                "context_length",
                "maxContextTokens",
                "max_context_tokens",
            ),
            "inputTokenLimit": (
                "inputTokenLimit",
                "input_token_limit",
                "inputTokenCountLimit",
                "input_token_count_limit",
            ),
            "maxInputTokens": ("maxInputTokens", "max_input_tokens"),
            "outputTokenLimit": ("outputTokenLimit", "output_token_limit"),
            "maxOutputTokens": ("maxOutputTokens", "max_output_tokens"),
        }
        for out_key, candidates in field_map.items():
            value = self.coerce_positive_int(self.read_model_attr(item, *candidates))
            if value is not None:
                info[out_key] = value
        levels = self.read_model_attr(item, "reasoningEfforts", "reasoning_efforts", "supported_reasoning_efforts")
        if levels is None:
            levels = self.read_model_attr(self.read_model_attr(item, "effort"), "supported_levels")
        reasoning = self.read_model_attr(item, "reasoning")
        fields = dict(self._mapping_items(reasoning)) if reasoning is not None else {}
        if reasoning is False or fields.get("supported") is False:
            levels = []
        elif "supported_efforts" in fields:
            levels = fields["supported_efforts"]
            if levels is None:  # The gateway's explicit null accepts all efforts.
                levels = list(reversed(OPENAI_COMPATIBLE_EFFORTS))
        if isinstance(levels, list):
            info["reasoningEfforts"] = [
                level for level in self._effort_keys(levels)
                if level != "none" or fields.get("mandatory") is not True
            ]
        capabilities = self.read_model_attr(item, "capabilities")
        effort = self.read_model_attr(capabilities, "effort")
        if effort is not None:
            supported_efforts = sorted(
                key
                for level, capability in self._mapping_items(effort)
                if (key := normalize_reasoning_effort(level))
                and self.read_model_attr(capability, "supported") is True
            )
            if supported_efforts or self.read_model_attr(effort, "supported") is False:
                info["reasoningEfforts"] = supported_efforts
        thinking = self.read_model_attr(capabilities, "thinking")
        thinking_types = self.read_model_attr(thinking, "types")
        if thinking_types is not None:
            supported_types = sorted(
                str(kind).strip().lower()
                for kind, capability in self._mapping_items(thinking_types)
                if str(kind).strip()
                and self.read_model_attr(capability, "supported") is True
            )
            if supported_types:
                info["thinkingTypes"] = supported_types
        return info

    @staticmethod
    def _effort_keys(levels: list[Any]) -> list[str]:
        keys = (item.get("effort") if isinstance(item, dict) else item for item in levels)
        return list(dict.fromkeys(filter(None, map(normalize_reasoning_effort, keys))))

    @staticmethod
    def _mapping_items(value: Any) -> list[tuple[str, Any]]:
        if isinstance(value, dict):
            return [(str(key), item) for key, item in value.items()]
        dump = getattr(value, "model_dump", None)
        if callable(dump):
            try:
                dumped = dump(mode="python", exclude_unset=True)
                if isinstance(dumped, dict):
                    return [(str(key), item) for key, item in dumped.items()]
            except (TypeError, ValueError):
                pass
        items = getattr(value, "items", None)
        if callable(items):
            try:
                return [(str(key), item) for key, item in items()]
            except (TypeError, ValueError):
                return []
        try:
            return [(str(key), item) for key, item in vars(value).items() if not str(key).startswith("_")]
        except TypeError:
            fields = getattr(type(value), "model_fields", None) or getattr(type(value), "__fields__", None)
            if isinstance(fields, dict):
                return [
                    (str(name), getattr(value, name))
                    for name in fields
                    if getattr(value, name, None) is not None
                ]
        return []


def default_provider_model_catalog_sdk_ports() -> ProviderModelCatalogSdkPorts:
    return ProviderModelCatalogSdkPorts(
        openai_client=_default_openai_client,
        google_ai_studio_client=_default_google_ai_studio_client,
        google_vertex_client=_default_google_vertex_client,
        anthropic_client=_default_anthropic_client,
    )


def _default_openai_client(api_key: str, base_url: str, timeout: float, *, gateway: Gateway | None = None) -> Any:
    from provider_runtime_adapters import ensure_openai_resources_loaded

    ensure_openai_resources_loaded()
    try:
        from openai import OpenAI
    except ImportError as exc:
        raise RuntimeError(
            "The openai package is not installed, so OpenAI-compatible model "
            "listing is unavailable."
        ) from exc
    import httpx
    transport = httpx.Client(follow_redirects=False)
    return OpenAI(**openai_auth(gateway, transport, api_key), base_url=base_url,
                  timeout=timeout, http_client=transport, max_retries=0)


def _default_google_ai_studio_client(api_key: str) -> Any:
    try:
        from google import genai
    except ImportError as exc:
        raise RuntimeError(
            "The google-genai package is not installed, so Google AI Studio "
            "model listing is unavailable."
        ) from exc
    return genai.Client(api_key=api_key)


def _default_google_vertex_client(project: str, location: str) -> Any:
    try:
        return vertex_client(project, location)
    except ImportError as exc:
        raise RuntimeError(
            "The google-genai package is not installed, so Google Vertex AI "
            "model listing is unavailable."
        ) from exc


def _default_anthropic_client(api_key: str) -> Any:
    try:
        import anthropic
    except ImportError as exc:
        raise RuntimeError(
            "The anthropic package is not installed, so Anthropic model "
            "listing is unavailable."
        ) from exc
    return anthropic.Anthropic(api_key=api_key)
