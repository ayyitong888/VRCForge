"""Typed Provider configuration ownership for app composition.

The owner keeps the API, Vision and lane-specific provider-key history behind
one app-lifetime reentrant lock.  A save writes them atomically and publishes
the new in-memory state only after the disk commit succeeds.  Safe projections
expose provider IDs with saved credentials, never credential values.  Callers
inject persistence and provider policy explicitly; this module has no
Dashboard or route dependency.
"""

from __future__ import annotations

import hashlib
import json
import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

from backend.providers.vertex_account import vertex_account_status, vertex_fingerprint
from backend.providers.gateway import Gateway
from backend.providers.credentials import provider_key_maps, request_gateway
from provider_protocol_negotiation import require_explicit_provider_model


class ReentrantLockPort(Protocol):
    def __enter__(self) -> object: ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object | None,
    ) -> bool | None: ...


class ProviderRuntimeSettingsPort(Protocol):
    llm_provider: str
    llm_api_key: str
    llm_model: str
    gemini_thinking_level: str


class ProviderApiConfigRequestPort(Protocol):
    provider: str
    api_key: str
    base_url: str | None
    model: str | None
    api_type: str | None
    thinking_level: str
    context_window: int | None
    gateway: dict[str, Any] | None


class ProviderVisionConfigRequestPort(Protocol):
    provider: str
    api_key: str
    base_url: str | None
    model: str | None
    api_type: str | None
    enabled: bool
    gateway: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class ProviderApiConfig:
    provider: str
    api_key: str
    base_url: str
    model: str
    api_type: str | None = None
    thinking_level: str = ""
    context_window: int = 0
    chatgpt_fast_mode: bool = False
    gateway: Gateway = Gateway()

    def native_binding(self) -> str:
        """Return the private replay binding for a native or negotiated route."""

        if self.provider == "chatgpt" and self.api_type in {"auto", "responses"}:
            credential_fingerprint_field = "accountIdFingerprint"
        elif self.api_type in {"auto", "chat_completions", "responses", "messages", "generate_content"}:
            credential_fingerprint_field = "apiKeyFingerprint"
        else:
            return ""
        key_fingerprint = (vertex_fingerprint() if self.provider == "vertexai" else
                           self.gateway.fingerprint(self.api_key) if self.provider == "custom" else
                           hashlib.sha256(self.api_key.encode("utf-8")).hexdigest())
        payload = {
            "provider": self.provider,
            "baseUrl": self.base_url,
            "model": self.model,
            "apiType": self.api_type,
            "thinkingLevel": self.thinking_level,
            credential_fingerprint_field: key_fingerprint,
        }
        return hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()


@dataclass(frozen=True, slots=True)
class ProviderVisionConfig:
    provider: str = ""
    api_key: str = ""
    base_url: str = ""
    model: str = ""
    enabled: bool = False
    api_type: str | None = None
    gateway: Gateway = Gateway()

    @property
    def configured(self) -> bool:
        return bool(self.provider and self.model)


@dataclass(frozen=True, slots=True)
class ProviderConfigurationPersistencePorts:
    """Durable Provider document capabilities owned by the application."""

    config_path: Path
    load_runtime_settings: Callable[[], ProviderRuntimeSettingsPort]
    atomic_write_json: Callable[[Path, Mapping[str, Any]], None]
    path_is_reparse_or_link: Callable[[Path], bool]
    fsync: Callable[[int], None] = os.fsync


@dataclass(frozen=True, slots=True)
class ProviderConfigurationPolicyPorts:
    """Provider registry and request-normalization policy."""

    default_provider: str
    normalize_provider_name: Callable[[str], str]
    get_provider_defaults: Callable[[str], Mapping[str, str]]
    normalize_base_url: Callable[[str | None, str, str], str]
    normalize_provider_api_type: Callable[[str, str, str | None], tuple[str, str]]
    normalize_reasoning_effort: Callable[[str | None], str]
    reasoning_effort_variants: Callable[[str, str, str | None], list[str]]
    validate_provider_api_key: Callable[[str], None]
    provider_display_name: Callable[[str], str]
    provider_auth_label: Callable[[str], str]
    provider_requires_api_key: Callable[[str], bool]
    provider_config_descriptor: Callable[[ProviderApiConfig], dict[str, Any]]
    official_context_window: Callable[[ProviderApiConfig], int | None] | None = None
    cached_reasoning_efforts: Callable[[ProviderApiConfig], list[str] | None] | None = None
    catalog_reasoning_efforts: Callable[[ProviderApiConfig], list[str] | None] | None = None


class ProviderConfigurationBusyError(RuntimeError):
    """A live task owns the model configuration until its current lifecycle exits."""


class ProviderConfigurationService:
    """Own current Provider configuration, persistence and projections."""

    def __init__(
        self,
        persistence: ProviderConfigurationPersistencePorts,
        policy: ProviderConfigurationPolicyPorts,
        lock: ReentrantLockPort,
        *,
        invalidate_clients: Callable[[], None] = lambda: None,
    ) -> None:
        self._invalidate_clients = invalidate_clients
        self._persistence = persistence
        self._policy = policy
        self._lock = lock
        self._api_config: ProviderApiConfig | None = None
        self._vision_config: ProviderVisionConfig | None = None
        self._context_windows: dict[str, dict[str, int]] | None = None
        self._runtime_bindings = 0
        self._configuration_change: str | None = None
        self._configuration_change_owner: ContextVar[bool] = ContextVar("provider_configuration_change", default=False)
        self.runtime_waiting: Callable[[], bool] = lambda: False

    def runtime_configuration_locked(self) -> bool:
        with self._lock:
            return bool(self._runtime_bindings or self.runtime_waiting())

    def _assert_configuration_idle(self, api_config: ProviderApiConfig | None = None, *, verified_account: bool = False) -> None:
        if self._configuration_change_owner.get():
            return
        if self._configuration_change:
            raise ProviderConfigurationBusyError("An account change is in progress. Try again when it finishes.")
        if self.runtime_configuration_locked() and not verified_account:
            if api_config is not None:
                current = self.current_api_config()
                if api_config.provider == current.provider:
                    if (api_config.base_url, api_config.api_key, api_config.gateway) == (current.base_url, current.api_key, current.gateway):
                        return
                else:
                    keys, vision_keys = self._load_provider_key_maps_locked()
                    endpoints = self._saved_api_endpoints_locked()
                    if api_config.provider not in endpoints and not (keys.get(api_config.provider) or vision_keys.get(api_config.provider)):
                        return
                    if api_config.provider == "custom" and api_config.gateway != self._saved_gateway_locked():
                        raise ProviderConfigurationBusyError("Finish or stop the active task before changing gateway credentials.")
                    if (api_config.provider in endpoints and api_config.base_url == endpoints[api_config.provider]
                            and api_config.api_key == (keys.get(api_config.provider) or vision_keys.get(api_config.provider) or "")):
                        return
            raise ProviderConfigurationBusyError(
                "Finish or stop the active task before changing account credentials or connection settings."
            )

    @contextmanager
    def configuration_change(self, *, api_config: ProviderApiConfig | None = None, verified_account: bool = False):
        """Reserve one async account/config mutation without holding a lock across awaits."""
        with self._lock:
            self._assert_configuration_idle(api_config, verified_account=verified_account)
            self._configuration_change = "account" if api_config is None else "model"
        token = self._configuration_change_owner.set(True)
        try:
            yield
            if api_config is None:
                self._invalidate_clients()
        finally:
            self._configuration_change_owner.reset(token)
            with self._lock:
                self._configuration_change = None

    @contextmanager
    def bind_runtime_config(self, *, provider: str = "", model: str = "", inherit_reasoning: bool = True,
                            thinking_level: str | None = None):
        """Bind before turn admission; every exit releases this process-only lease."""
        with self._lock:
            if self._configuration_change == "account":
                raise ProviderConfigurationBusyError("Model settings are being changed. Try again when the change finishes.")
            config = self.resolve_session_config(provider=provider, model=model, inherit_reasoning=inherit_reasoning,
                                                 thinking_level=thinking_level)
            self._runtime_bindings += 1
        try:
            yield config
        finally:
            with self._lock:
                self._runtime_bindings -= 1

    @property
    def config_path(self) -> Path:
        return self._persistence.config_path

    def load_config_document(self) -> dict[str, Any]:
        with self._lock:
            return self._load_config_document_locked()

    def _load_config_document_locked(self) -> dict[str, Any]:
        path = self._persistence.config_path
        if not path.exists():
            return {}
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return {}
        return payload if isinstance(payload, dict) else {}

    def current_api_config(self) -> ProviderApiConfig:
        with self._lock:
            if self._api_config is None:
                self._api_config = self._load_initial_api_config_locked()
            return self._api_config

    def _context_windows_locked(self, document: dict[str, Any] | None = None) -> dict[str, dict[str, int]]:
        if self._context_windows is None:
            document = self._load_config_document_locked() if document is None else document
            saved = document.get("model_context_windows")
            if isinstance(saved, dict):
                self._context_windows = {provider: {model: value for model, value in models.items()
                                                     if type(value) is int and value > 0}
                                         for provider, models in saved.items() if isinstance(models, dict)}
            else:
                legacy = document.get("api")
                legacy = legacy if isinstance(legacy, dict) else {}
                provider = legacy.get("provider")
                model = legacy.get("model")
                tokens = self._normalize_context_window(legacy.get("context_window"), strict=False)
                self._context_windows = {provider: {model: tokens}} if provider and model and tokens else {}
        return self._context_windows

    def model_context_window(self, provider: str, model: str) -> int | None:
        with self._lock:
            return self._context_windows_locked().get(provider, {}).get(model)

    def save_model_context_window(self, provider: str, model: str, tokens: int | None) -> None:
        with self._lock:
            document = self._load_config_document_locked()
            windows = dict(self._context_windows_locked(document))
            models = dict(windows.get(provider, {}))
            if tokens is None:
                models.pop(model, None)
            else:
                models[model] = tokens
            windows[provider] = models
            document["model_context_windows"] = windows
            api = document.get("api")
            if isinstance(api, dict) and (api.get("provider"), api.get("model")) == (provider, model):
                api["context_window"] = tokens or 0
            self._persistence.atomic_write_json(self._persistence.config_path, document)
            self._context_windows = windows

    def resolve_session_config(
        self, *, provider: str = "", model: str = "", inherit_reasoning: bool = True,
        thinking_level: str | None = None,
    ) -> ProviderApiConfig:
        """Resolve one turn's choice without changing configured defaults.

        A model-only choice retains its provider endpoint and credential (including
        a ChatGPT account reference). A different provider resolves its own saved
        key and saved endpoint; it must never borrow the current provider's URL.
        """
        current = self.current_api_config()
        if thinking_level is not None:
            current = replace(current, thinking_level=self._policy.normalize_reasoning_effort(thinking_level))
        elif not inherit_reasoning:
            current = replace(current, thinking_level="")
        selected_provider = self._policy.normalize_provider_name(provider) if str(provider or "").strip() else current.provider
        selected_model = str(model or "").strip()
        same_provider = selected_provider == current.provider
        if same_provider and (not selected_model or selected_model == current.model):
            return current
        if same_provider:
            request = replace(current, model=selected_model,
                              context_window=self.model_context_window(selected_provider, selected_model) or 0)
        else:
            with self._lock:
                base_url = self._saved_api_endpoints_locked().get(selected_provider, self._policy.get_provider_defaults(selected_provider)["base_url"])
                protocol = self._load_config_document_locked().get("custom_api_type") if selected_provider == "custom" else None
                gateway = self._saved_gateway_locked() if selected_provider == "custom" else Gateway()
            request = ProviderApiConfig(api_type=protocol, provider=selected_provider, api_key="", base_url=base_url, model=selected_model,
                                        gateway=gateway,
                                        thinking_level=current.thinking_level if thinking_level is not None else "")
        return self.resolve_api_request(request)

    def supported_reasoning_efforts(self, config: ProviderApiConfig) -> list[str]:
        if self._policy.catalog_reasoning_efforts is not None:
            levels = self._policy.catalog_reasoning_efforts(config)
            if levels is not None:
                return levels
        return self._policy.reasoning_effort_variants("openai" if config.provider == "chatgpt" else config.provider, config.model, config.api_type)

    def current_vision_config(self) -> ProviderVisionConfig:
        with self._lock:
            if self._vision_config is None:
                self._vision_config = self._load_initial_vision_config_locked()
            return self._vision_config

    def reload_from_disk(self) -> tuple[ProviderApiConfig, ProviderVisionConfig]:
        """Reload both sections under the same lock after an external repair."""

        with self._lock:
            document = self._load_config_document_locked()
            self._context_windows = None
            api_config = self._load_initial_api_config_locked(document)
            vision_config = self._load_initial_vision_config_locked(document)
            changed = (self._api_config, self._vision_config) != (api_config, vision_config)
            self._api_config = api_config
            self._vision_config = vision_config
        if changed:
            self._invalidate_clients()
        return api_config, vision_config

    def _load_initial_api_config_locked(
        self,
        document: dict[str, Any] | None = None,
    ) -> ProviderApiConfig:
        settings = self._persistence.load_runtime_settings()
        config_document = document if document is not None else self._load_config_document_locked()
        raw_api_section = config_document.get("api")
        api_section = raw_api_section if isinstance(raw_api_section, dict) else {}

        def build(section: dict[str, Any]) -> ProviderApiConfig:
            provider = self._policy.normalize_provider_name(
                section.get("provider")
                or settings.llm_provider
                or self._policy.default_provider
            )
            defaults = self._policy.get_provider_defaults(provider)
            # A cleared ChatGPT account must stay cleared after a reload; do not
            # rehydrate its explicit empty key from legacy runtime settings.
            if provider == "vertexai":
                api_key = ""
            elif provider == "custom" and section.get("provider"):
                api_key = str(section.get("api_key") or "").strip()
            elif section.get("provider") == "chatgpt" and "api_key" in section:
                api_key = str(section.get("api_key") or "").strip()
            else:
                api_key = str(section.get("api_key") or settings.llm_api_key).strip()
            gateway = Gateway.parse(section.get("gateway"), Gateway()) if provider == "custom" else Gateway()
            if provider == "custom" and gateway.mode == "none":
                api_key = ""
            base_url = self._policy.normalize_base_url(
                section.get("base_url"),
                provider,
                defaults["base_url"],
            )
            model = (
                str(section.get("model") or settings.llm_model or defaults["model"]).strip()
                or defaults["model"]
            )
            raw_thinking_level = (
                section.get("thinking_level")
                if "thinking_level" in section
                else settings.gemini_thinking_level
            )
            return ProviderApiConfig(
                provider=provider,
                api_key=api_key,
                base_url=base_url,
                model=model,
                api_type=self._policy.normalize_provider_api_type(
                    provider,
                    model,
                    section.get("api_type"),
                )[0],
                thinking_level=self._policy.normalize_reasoning_effort(raw_thinking_level),
                chatgpt_fast_mode=provider == "chatgpt" and bool(api_key) and section.get("chatgpt_fast_mode") is True,
                context_window=self._context_windows_locked(config_document).get(provider, {}).get(model, 0),
                gateway=gateway,
            )

        try:
            return build(api_section)
        except (AttributeError, RuntimeError, TypeError, ValueError):
            try:
                return build({})
            except (AttributeError, RuntimeError, TypeError, ValueError):
                defaults = self._policy.get_provider_defaults(self._policy.default_provider)
                return ProviderApiConfig(
                    provider=self._policy.default_provider,
                    api_key="",
                    base_url=defaults["base_url"],
                    model=defaults["model"],
                )

    def _load_initial_vision_config_locked(
        self,
        document: dict[str, Any] | None = None,
    ) -> ProviderVisionConfig:
        config_document = document if document is not None else self._load_config_document_locked()
        vision_section = config_document.get("vision") or {}
        if not isinstance(vision_section, dict):
            return ProviderVisionConfig()
        provider = str(vision_section.get("provider") or "").strip()
        if not provider:
            return ProviderVisionConfig()
        try:
            provider = self._policy.normalize_provider_name(provider)
            defaults = self._policy.get_provider_defaults(provider)
            model = str(vision_section.get("model") or "").strip()
            try:
                require_explicit_provider_model(provider, model)
            except ValueError:
                # Old files may contain a model-selection placeholder. Keep
                # the rest of the profile available as an inactive draft.
                model = ""
            return ProviderVisionConfig(
                provider=provider,
                api_key="" if provider == "vertexai" else str(vision_section.get("api_key") or "").strip(),
                base_url=self._policy.normalize_base_url(
                    vision_section.get("base_url"),
                    provider,
                    defaults["base_url"],
                ),
                model=model,
                api_type=self._policy.normalize_provider_api_type(provider, model, vision_section.get("api_type"))[0]
                if provider == "custom" else None,
                gateway=Gateway.parse(vision_section.get("gateway"), Gateway()) if provider == "custom" else Gateway(),
                # An existing vision profile must be explicitly enabled before
                # it can receive image bytes; omitted legacy fields stay off.
                enabled=bool(model and vision_section.get("enabled", False)),
            )
        except (AttributeError, RuntimeError, TypeError, ValueError):
            return ProviderVisionConfig()

    def normalize_api_request(
        self,
        request: ProviderApiConfigRequestPort,
        *,
        catalog_only: bool = False,
        saved_endpoint: str | None = None,
    ) -> ProviderApiConfig:
        provider = self._policy.normalize_provider_name(request.provider)
        defaults = self._policy.get_provider_defaults(provider)
        model = "" if catalog_only else (str(request.model or defaults["model"]).strip() or defaults["model"])
        base_url = self._policy.normalize_base_url(
            request.base_url,
            provider,
            defaults["base_url"] if saved_endpoint is None else saved_endpoint,
        )
        # Custom gateways use the selected protocol for discovery even without a model.
        requested_api_type = None
        if not catalog_only or provider == "custom":
            requested_api_type, _resolved_api_type = self._policy.normalize_provider_api_type(
                provider, model, request.api_type,
            )
        thinking_level = "" if catalog_only else self._policy.normalize_reasoning_effort(request.thinking_level)
        raw_thinking_level = "" if catalog_only else str(request.thinking_level or "").strip()
        if raw_thinking_level and raw_thinking_level.lower() not in {"off", "default"}:
            if not thinking_level:
                raise ValueError(f"Reasoning variant '{raw_thinking_level}' is not recognized; select a supported variant.")
            # Catalog validation requires the resolved credential and endpoint.
            if self._policy.catalog_reasoning_efforts is None:
                supported = self._policy.reasoning_effort_variants(
                    "openai" if provider == "chatgpt" else provider, model, requested_api_type,
                )
                if thinking_level not in supported:
                    supported_text = ", ".join(supported) if supported else "provider default only"
                    raise ValueError(
                        f"Reasoning variant '{raw_thinking_level}' is not supported by "
                        f"{provider}/{model}; supported: {supported_text}."
                    )
        gateway = Gateway()
        if provider == "custom":
            with self._lock:
                gateway = request_gateway(getattr(request, "gateway", None), base_url, saved_endpoint, self._saved_gateway_locked())
        return ProviderApiConfig(
            provider=provider,
            api_key="" if provider == "vertexai" or gateway.mode == "none" else self._validated_key(request.api_key),
            base_url=base_url,
            model=model,
            api_type=requested_api_type,
            thinking_level=thinking_level,
            context_window=self._normalize_context_window(
                getattr(request, "context_window", 0),
                strict=True,
            ),
            gateway=gateway,
        )

    def normalize_vision_request(
        self,
        request: ProviderVisionConfigRequestPort,
    ) -> ProviderVisionConfig:
        provider = str(request.provider or "").strip()
        if not provider:
            if request.enabled:
                raise ValueError("Choose a vision provider before enabling the vision profile.")
            return ProviderVisionConfig()
        provider = self._policy.normalize_provider_name(provider)
        model = str(request.model or "").strip()
        require_explicit_provider_model(provider, model)
        if request.enabled and not model:
            raise ValueError("Choose a model before enabling the vision profile.")
        defaults = self._policy.get_provider_defaults(provider)
        normalized_base_url = self._policy.normalize_base_url(request.base_url, provider, defaults["base_url"])
        gateway = Gateway()
        if provider == "custom":
            with self._lock:
                saved = self.current_vision_config()
                gateway = request_gateway(getattr(request, "gateway", None), normalized_base_url,
                                          saved.base_url if saved.provider == "custom" else None, saved.gateway)
        return ProviderVisionConfig(
            provider=provider,
            api_key="" if provider == "vertexai" or gateway.mode == "none" else self._validated_key(request.api_key),
            base_url=normalized_base_url,
            model=model,
            api_type=self._policy.normalize_provider_api_type(provider, model, request.api_type)[0]
            if provider == "custom" else None,
            enabled=bool(request.enabled),
            gateway=gateway,
        )

    def resolve_api_request(
        self,
        request: ProviderApiConfigRequestPort,
        *,
        catalog_only: bool = False,
    ) -> ProviderApiConfig:
        """Normalize a request, reuse the provider's saved key, then revalidate."""

        provider = self._policy.normalize_provider_name(request.provider)
        with self._lock:
            saved_endpoint = self._saved_api_endpoints_locked().get(provider)
        config = self.normalize_api_request(request, catalog_only=catalog_only, saved_endpoint=saved_endpoint)
        if config.provider != "vertexai" and config.gateway.mode != "none" and not config.api_key.strip():
            with self._lock:
                saved = self.current_api_config()
                api_keys, vision_keys = self._load_provider_key_maps_locked()
                saved_key = (
                    saved.api_key
                    if saved.provider == config.provider and saved.api_key.strip()
                    else api_keys.get(config.provider) or vision_keys.get(config.provider) or ""
                )
                if config.provider == "custom" and not api_keys.get("custom"):
                    saved_endpoint = self._custom_vision_endpoint_locked()
            if saved_key and (saved_endpoint is not None or config.provider == "custom") and config.base_url != saved_endpoint:
                raise ValueError("Enter a credential for the new endpoint, or choose the saved provider endpoint.")
            if saved_key:
                config = replace(config, api_key=saved_key)
        self._policy.validate_provider_api_key(config.api_key)
        if config.thinking_level and self._policy.catalog_reasoning_efforts is not None:
            supported = self.supported_reasoning_efforts(config)
            if config.thinking_level not in supported:
                supported_text = ", ".join(supported) if supported else "provider default only"
                raise ValueError(
                    f"Reasoning variant '{config.thinking_level}' is not supported by "
                    f"{config.provider}/{config.model}; supported: {supported_text}."
                )
        return config

    def resolve_vision_request(
        self,
        request: ProviderVisionConfigRequestPort,
    ) -> ProviderVisionConfig:
        """Normalize a Vision request with the same provider-key contract."""

        config = self.normalize_vision_request(request)
        if config.provider and config.provider != "vertexai" and config.gateway.mode != "none" and not config.api_key.strip():
            with self._lock:
                saved = self.current_vision_config()
                api_keys, vision_keys = self._load_provider_key_maps_locked()
                saved_key = (
                    saved.api_key
                    if saved.provider == config.provider and saved.api_key.strip()
                    else vision_keys.get(config.provider) or api_keys.get(config.provider) or ""
                )
                if saved_key and config.provider == "custom":
                    endpoint = (self._custom_vision_endpoint_locked() if vision_keys.get("custom")
                                else self._saved_api_endpoints_locked().get("custom"))
                    if config.base_url != endpoint:
                        raise ValueError("Enter a credential for the new endpoint, or choose the saved provider endpoint.")
            if saved_key:
                config = replace(config, api_key=saved_key)
        self._policy.validate_provider_api_key(config.api_key)
        return config

    def _saved_gateway_locked(self) -> Gateway:
        current = self.current_api_config()
        if current.provider == "custom":
            return current.gateway
        return Gateway.parse(self._load_config_document_locked().get("custom_gateway"))

    def _custom_vision_endpoint_locked(self) -> str | None:
        saved = self.current_vision_config()
        if saved.provider == "custom":
            return saved.base_url
        return self._load_config_document_locked().get("custom_vision_base_url")

    def _load_provider_key_maps_locked(
        self,
        document: dict[str, Any] | None = None,
    ) -> tuple[dict[str, str], dict[str, str]]:
        config_document = document if document is not None else self._load_config_document_locked()
        return provider_key_maps(config_document, self._api_config, self._vision_config, self._policy.normalize_provider_name)

    def _saved_key_providers(self) -> list[str]:
        with self._lock:
            api_keys, vision_keys = self._load_provider_key_maps_locked()
            return sorted(set(api_keys) | set(vision_keys))

    def _saved_api_endpoints_locked(self, document: dict[str, Any] | None = None) -> dict[str, str]:
        document = document if document is not None else self._load_config_document_locked()
        stored = document.get("provider_base_urls")
        endpoints = {k: v for k, v in stored.items() if isinstance(v, str)} if isinstance(stored, dict) else {}
        for section in ("vision", "api"):
            entry = document.get(section)
            if isinstance(entry, dict) and isinstance(entry.get("base_url"), str) and entry.get("provider"):
                if section == "vision":
                    endpoints.setdefault(entry["provider"], entry["base_url"])
                else:
                    endpoints[entry["provider"]] = entry["base_url"]
        # Older files remembered other providers' keys but used their registered
        # default URLs. A custom provider has no default endpoint to recover.
        api_keys, vision_keys = self._load_provider_key_maps_locked(document)
        for provider in (api_keys.keys() | vision_keys.keys()) - endpoints.keys() - {"custom"}:
            default = self._policy.get_provider_defaults(provider)["base_url"]
            endpoints[provider] = self._policy.normalize_base_url(None, provider, default)
        return endpoints

    def _validated_key(self, value: str) -> str:
        self._policy.validate_provider_api_key(value)
        return value

    def save_api_config(self, config: ProviderApiConfig, *, context_window_update: int | None = None) -> None:
        self.save_config_document(api_config=config, context_window_update=context_window_update)

    def clear_active_chatgpt_account(self, account_id: str) -> bool:
        """Clear ChatGPT credential references that name account_id."""

        with self._lock:
            current = self.current_api_config()
            vision = self.current_vision_config()
            api_keys, vision_keys = self._load_provider_key_maps_locked()
            has_reference = (
                (current.provider == "chatgpt" and current.api_key == account_id)
                or (vision.provider == "chatgpt" and vision.api_key == account_id)
                or api_keys.get("chatgpt") == account_id
                or vision_keys.get("chatgpt") == account_id
            )
            if not has_reference:
                return False
            api = current
            if current.provider == "chatgpt" and current.api_key == account_id:
                api = replace(current, api_key="", chatgpt_fast_mode=False)
            if vision.provider == "chatgpt" and vision.api_key == account_id:
                vision = replace(vision, api_key="")
            self.save_config_document(
                api_config=api,
                vision_config=vision,
                _clear_chatgpt_account_id=account_id,
            )
            return True

    def save_vision_config(self, config: ProviderVisionConfig) -> None:
        self.save_config_document(vision_config=config)

    def save_config_document(
        self,
        *,
        api_config: ProviderApiConfig | None = None,
        vision_config: ProviderVisionConfig | None = None,
        context_window_update: int | None = None,
        _clear_chatgpt_account_id: str | None = None,
    ) -> None:
        """Persist both sections, then publish both in-memory values."""

        with self._lock:
            if api_config is not None:
                require_explicit_provider_model(api_config.provider, api_config.model)
            if vision_config is not None:
                require_explicit_provider_model(vision_config.provider, vision_config.model)
            document = self._load_config_document_locked()
            committed_api = self._api_config or self._load_initial_api_config_locked()
            committed_vision = self._vision_config or self._load_initial_vision_config_locked()
            api = api_config if api_config is not None else committed_api
            vision = vision_config if vision_config is not None else committed_vision
            windows = dict(self._context_windows_locked(document))
            models = dict(windows.get(api.provider, {}))
            if context_window_update is not None:
                if context_window_update:
                    models[api.model] = context_window_update
                else:
                    models.pop(api.model, None)
            elif api_config is not None and api.context_window and "model_context_windows" not in document:
                models.setdefault(api.model, api.context_window)
            windows[api.provider] = models
            if api.context_window != models.get(api.model, 0):
                api = replace(api, context_window=models.get(api.model, 0))
            if api != committed_api or _clear_chatgpt_account_id:
                self._assert_configuration_idle(api if not _clear_chatgpt_account_id else None)
            api_keys, vision_keys = self._load_provider_key_maps_locked(document)
            for target, config in (
                (api_keys, committed_api),
                (vision_keys, committed_vision),
                (api_keys, api),
                (vision_keys, vision),
            ):
                if config.provider and config.api_key.strip():
                    target[config.provider] = config.api_key.strip()
            if api.provider == "custom" and api.gateway.mode == "none":
                api_keys.pop("custom", None)
            if vision.provider == "custom" and vision.gateway.mode == "none":
                vision_keys.pop("custom", None)
            if _clear_chatgpt_account_id:
                for target in (api_keys, vision_keys):
                    if target.get("chatgpt") == _clear_chatgpt_account_id:
                        target.pop("chatgpt", None)
            api_descriptor = self._policy.provider_config_descriptor(api)
            endpoints = self._saved_api_endpoints_locked(document)
            endpoints[committed_api.provider] = committed_api.base_url
            endpoints[api.provider] = api.base_url
            payload: dict[str, Any] = {
                "model_context_windows": windows,
                "provider_base_urls": endpoints,
                "api": {
                    "provider": api.provider,
                    "api_key": api.api_key,
                    "base_url": api.base_url,
                    "model": api.model,
                    "api_type": api_descriptor["api_type"],
                    "thinking_level": api.thinking_level,
                    "context_window": api.context_window,
                    **({"chatgpt_fast_mode": True} if api.chatgpt_fast_mode else {}),
                    **({"gateway": api.gateway.document(public=False)} if api.provider == "custom" else {}),
                },
                "provider_keys": {
                    "api": api_keys,
                    "vision": vision_keys,
                },
            }
            if api.provider != "custom" and "custom" in endpoints:
                payload["custom_gateway"] = self._saved_gateway_locked().document()
            custom_protocol = document.get("custom_api_type")
            for profile in (committed_api, api):
                if profile.provider == "custom":
                    custom_protocol = profile.api_type
            if custom_protocol:
                payload["custom_api_type"] = custom_protocol
            vision_endpoint = document.get("custom_vision_base_url")
            for profile in (committed_vision, vision):
                if profile.provider == "custom":
                    vision_endpoint = profile.base_url
            if vision_endpoint:
                payload["custom_vision_base_url"] = vision_endpoint
            if vision.provider:
                payload["vision"] = {
                    "provider": vision.provider,
                    "api_key": vision.api_key,
                    "base_url": vision.base_url,
                    "model": vision.model,
                    "enabled": vision.enabled,
                    **({"api_type": vision.api_type} if vision.api_type else {}),
                    **({"gateway": vision.gateway.document(public=False)} if vision.provider == "custom" else {}),
                }
            self._write_backup_if_needed_locked()
            self._persistence.atomic_write_json(self._persistence.config_path, payload)
            self._context_windows = windows
            self._api_config = api
            self._vision_config = vision
        if (committed_api, committed_vision) != (api, vision):
            self._invalidate_clients()

    def _write_backup_if_needed_locked(self) -> None:
        path = self._persistence.config_path
        if not path.is_file():
            return
        original = path.read_bytes()
        digest = hashlib.sha256(original).hexdigest()
        backup = path.with_name(f"{path.name}.backup-{digest}.bak")
        if backup.exists() or backup.is_symlink():
            if (
                self._persistence.path_is_reparse_or_link(backup)
                or not backup.is_file()
                or backup.read_bytes() != original
            ):
                raise OSError("Provider configuration backup collision or verification failure.")
            return
        backup.parent.mkdir(parents=True, exist_ok=True)
        with backup.open("xb") as handle:
            handle.write(original)
            handle.flush()
            self._persistence.fsync(handle.fileno())
        if (
            self._persistence.path_is_reparse_or_link(backup)
            or not backup.is_file()
            or backup.read_bytes() != original
        ):
            raise OSError("Provider configuration backup verification failed.")

    def serialize_api_config(self, include_secret: bool, *, include_context_window: bool = True) -> dict[str, Any]:
        config = self.current_api_config()
        with self._lock:
            document = self._load_config_document_locked()
            endpoints = self._saved_api_endpoints_locked(document)
            custom_type = config.api_type if config.provider == "custom" else document.get("custom_api_type")
        efforts = None
        if config.provider != "chatgpt" and config.model:
            if self._policy.cached_reasoning_efforts:
                efforts = self._policy.cached_reasoning_efforts(config)
            if efforts is None:
                efforts = self._policy.reasoning_effort_variants(config.provider, config.model, config.api_type)
        requires_key = self._policy.provider_requires_api_key(config.provider)
        api_key_required = requires_key and not (config.provider == "custom" and config.gateway.mode == "none")
        vertex = vertex_account_status()
        credential_fingerprint = (vertex["credentialFingerprint"] if config.provider == "vertexai" else
                                  config.gateway.fingerprint(config.api_key) if config.provider == "custom" else
                                  hashlib.sha256(config.api_key.encode("utf-8")).hexdigest() if config.api_key else "")
        return {
            "provider": config.provider,
            "providerLabel": self._policy.provider_display_name(config.provider),
            "api_key": config.api_key if include_secret else self.mask_secret(config.api_key),
            "apiKeyPresent": bool(config.api_key),
            "credentialFingerprint": credential_fingerprint,
            **({"gateway": config.gateway.document(public=not include_secret)} if config.provider == "custom" else {}),
            "vertexAccount": vertex,
            "base_url": config.base_url,
            "model": config.model,
            **self._policy.provider_config_descriptor(config),
            "thinking_level": config.thinking_level,
            **({"reasoningEfforts": efforts} if efforts is not None else {}),
            **({"chatgpt_fast_mode": True} if config.chatgpt_fast_mode else {}),
            **(self._context_window_projection(config) if include_context_window else {}),
            "usesBaseUrl": config.provider not in {"anthropic", "gemini"},
            "authHeader": self._policy.provider_auth_label(config.provider),
            "apiKeyRequired": api_key_required,
            "configured": not api_key_required or bool(config.api_key),
            "runtimeLocked": self.runtime_configuration_locked(),
            "savedProviderBaseUrls": endpoints,
            **({"savedCustomApiType": custom_type} if custom_type else {}),
            "savedKeyProviders": self._saved_key_providers(),
        }

    def serialize_vision_config(self, include_secret: bool) -> dict[str, Any]:
        config = self.current_vision_config()
        return {
            "provider": config.provider,
            "providerLabel": (
                self._policy.provider_display_name(config.provider)
                if config.provider
                else ""
            ),
            "api_key": config.api_key if include_secret else self.mask_secret(config.api_key),
            "apiKeyPresent": bool(config.api_key),
            "base_url": config.base_url,
            "model": config.model,
            "enabled": config.enabled,
            **({"gateway": config.gateway.document(public=not include_secret)} if config.provider == "custom" else {}),
            **({"api_type": config.api_type} if config.api_type else {}),
            "configured": config.configured,
            "apiKeyRequired": (
                self._policy.provider_requires_api_key(config.provider)
                and not (config.provider == "custom" and config.gateway.mode == "none")
                if config.provider
                else False
            ),
            "savedKeyProviders": self._saved_key_providers(),
        }

    def serialize_app_api_config(self) -> dict[str, Any]:
        config = self.serialize_api_config(include_secret=False)
        config.pop("api_key", None)
        return config

    def serialize_app_vision_config(self) -> dict[str, Any]:
        config = self.serialize_vision_config(include_secret=False)
        config.pop("api_key", None)
        return config

    def build_effective_model_summary(self) -> dict[str, Any]:
        config = self.current_api_config()
        descriptor = self._policy.provider_config_descriptor(config)
        context = self._context_window_projection(config)
        return {
            "provider": config.provider,
            "providerLabel": self._policy.provider_display_name(config.provider),
            "model": config.model,
            "baseUrl": config.base_url,
            **descriptor,
            **context,
            "configuredContextWindow": context["contextWindow"],
            "contextWindow": context["effectiveContextWindow"],
            "authHeader": self._policy.provider_auth_label(config.provider),
            "apiKeyRequired": self._policy.provider_requires_api_key(config.provider) and config.gateway.mode != "none",
        }

    def _context_window_projection(self, config: ProviderApiConfig) -> dict[str, Any]:
        configured = self.model_context_window(config.provider, config.model)
        official = self._policy.official_context_window(config) if self._policy.official_context_window else None
        return {"contextWindow": configured or 0, "effectiveContextWindow": configured or official or 0,
                "contextWindowSource": "user" if configured else "official" if official else "default"}

    @staticmethod
    def mask_secret(value: str) -> str:
        if not value:
            return ""
        if len(value) <= 8:
            return "*" * len(value)
        return f"{value[:4]}{'*' * max(len(value) - 8, 4)}{value[-4:]}"

    @staticmethod
    def _normalize_context_window(value: Any, *, strict: bool) -> int:
        try:
            if value is None:
                return 0
            if type(value) is not int and not (isinstance(value, str) and value.isascii() and value.isdecimal()):
                raise ValueError
            parsed = int(value)
            if parsed < 0:
                raise ValueError
        except (TypeError, ValueError):
            if strict:
                raise ValueError("Context window must be 0 (automatic) or a whole number.")
            return 0
        return parsed
