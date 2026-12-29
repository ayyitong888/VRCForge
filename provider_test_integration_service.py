"""Typed Provider connectivity-test ownership for app composition."""

from __future__ import annotations

from backend.providers import errors as provider_errors
from backend.providers.gateway import (
    Gateway, gateway_args, anthropic_auth, google_gateway_client, google_stream_options, google_sync_options, openai_auth,
)

import json
from backend.providers.clients import ProviderClients, configured_client
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any, Callable, Protocol

from backend.providers.vertex_account import vertex_client, vertex_fingerprint
from backend.providers.configuration_service import (
    ProviderApiConfig,
    ProviderApiConfigRequestPort,
)
from provider_endpoint_policy import custom_gemini_http_options, endpoint_for_protocol
from provider_protocol_negotiation import (
    is_explicit_protocol_compatibility_error,
    provider_protocol_candidates,
)


class ProviderTestRequestPort(ProviderApiConfigRequestPort, Protocol):
    capability: str


class ResponsesAdapterPort(Protocol):
    def send_request(self, request: Any) -> Any: ...


class ProbeSettingsFactoryPort(Protocol):
    def __call__(
        self,
        *,
        llm_provider: str,
        llm_api_key: str,
        llm_base_url: str,
        llm_model: str,
        llm_api_key_env: str,
        gemini_thinking_level: str,
        unity_mcp_command: list[str],
        unity_mcp_host: str,
        unity_mcp_port: int,
        unity_mcp_instance: str,
        unity_mcp_retries: int,
        unity_mcp_retry_backoff_seconds: float,
        unity_mcp_timeout_seconds: int,
        export_tool_name: str,
        execute_tool_name: str,
        export_path: Path,
        min_confidence: float,
        llm_api_type: str | None,
    ) -> Any: ...


class RuntimeRequestFactoryPort(Protocol):
    def __call__(
        self,
        *,
        model: str,
        prompt: str,
        instructions: str,
        reasoning_effort: str,
        max_output_tokens: int,
        mode: str,
        structured_output: bool,
        cancel_event: Any | None = None,
    ) -> Any: ...


class ProviderTextProbePort(Protocol):
    def probe(
        self,
        config: ProviderApiConfig,
        prompt: str,
        *,
        structured: bool = False,
        cancel_event: Any | None = None,
        instructions: str | None = None,
        max_output_tokens: int | None = None,
    ) -> str: ...


@dataclass(frozen=True, slots=True)
class ProviderTestServicePorts:
    """Configuration and display policy used by the high-level test owner."""

    resolve_api_request: Callable[[ProviderApiConfigRequestPort], ProviderApiConfig]
    normalize_provider_name: Callable[[str], str]
    provider_display_name: Callable[[str], str]
    provider_config_descriptor: Callable[[ProviderApiConfig], dict[str, Any]]
    provider_requires_api_key: Callable[[str], bool]
    extract_json_block: Callable[[str], str]


@dataclass(frozen=True, slots=True)
class ProviderProbePolicyPorts:
    """Production request-shaping policy used by the bounded text probe."""

    validate_provider_api_key: Callable[[str], None]
    normalize_provider_api_type: Callable[[str, str, str | None], tuple[str, str]]
    resolve_vertex_project_location: Callable[[str], tuple[str, str]]
    build_gemini_generate_config: Callable[[Any, Any], Any]
    build_anthropic_request_payload: Callable[[Any, str], dict[str, Any]]
    build_openai_compatible_request_payload: Callable[[Any, str], dict[str, Any]]
    model_rejects_fixed_temperature: Callable[[str], bool]
    settings_factory: ProbeSettingsFactoryPort
    runtime_request_factory: RuntimeRequestFactoryPort


@dataclass(frozen=True, slots=True)
class ProviderProbeSdkPorts:
    """Lazy SDK factories; unit tests inject fakes and never use credentials."""

    responses_adapter: Callable[[str, str], ResponsesAdapterPort]
    google_client: Callable[[ProviderApiConfig, tuple[str, str] | None], Any]
    google_types: Callable[[], Any]
    anthropic_client: Callable[[str, str], Any]
    openai_client: Callable[[str, str | None, float], Any]


class ProviderTestIntegrationService:
    """Return the existing bounded connectivity-test result envelope."""

    def __init__(
        self,
        ports: ProviderTestServicePorts,
        probe: ProviderTextProbePort,
    ) -> None:
        self._ports = ports
        self._probe = probe
        # This runner is also used by approval review, chat titles and MCP selection.
        self._test_probe = (
            partial(probe.probe, connectivity_test=True) if isinstance(probe, ProviderTextProbeRunner) else probe.probe
        )

    def run(self, request: ProviderTestRequestPort) -> dict[str, Any]:
        capability = request.capability
        try:
            config = self._ports.resolve_api_request(request)
        except ValueError as exc:
            provider = self._ports.normalize_provider_name(request.provider)
            return {
                "ok": False,
                "status": "error",
                "capability": capability,
                "provider": provider,
                "providerLabel": self._ports.provider_display_name(provider),
                "model": str(request.model or ""),
                "message": str(exc),
            }
        provider_label = self._ports.provider_display_name(config.provider)
        descriptor = self._ports.provider_config_descriptor(config)
        if (
            self._ports.provider_requires_api_key(config.provider)
            and config.gateway.mode != "none" and not config.api_key.strip()
        ):
            return {
                "ok": False,
                "status": "error",
                "capability": capability,
                "provider": config.provider,
                "providerLabel": provider_label,
                "model": config.model,
                "apiType": descriptor["apiType"],
                "resolvedApiType": descriptor["resolvedApiType"],
                "message": f"{provider_label} API key is empty.",
            }
        if capability == "vision":
            return {
                "ok": True,
                "status": "skipped",
                "skipped": True,
                "capability": capability,
                "provider": config.provider,
                "providerLabel": provider_label,
                "model": config.model,
                "apiType": descriptor["apiType"],
                "resolvedApiType": descriptor["resolvedApiType"],
                "message": (
                    "Vision test requires an explicit user-selected image; no Unity "
                    "screenshot or project asset was sent."
                ),
            }
        prompt = (
            "Return exactly: VRCForge provider test OK"
            if capability == "text"
            else 'Return compact JSON exactly like {"ok":true,"name":"vrcforge"}.'
        )
        candidates = provider_protocol_candidates(
            config.provider,
            config.model,
            config.api_type,
        )
        fingerprint = vertex_fingerprint() if config.provider == "vertexai" else config.gateway.fingerprint(config.api_key) if config.api_key or config.provider == "custom" else ""
        attempts: list[dict[str, Any]] = []
        successful: tuple[Any, str] | None = None
        for candidate in candidates:
            candidate_config = replace(
                config,
                provider=candidate.provider,
                model=candidate.model,
                api_type=candidate.api_type,
            )
            try:
                text = self._test_probe(
                    candidate_config,
                    prompt,
                    structured=capability == "structured",
                )
                verified = (
                    self._structured_ok(text) if capability == "structured"
                    else isinstance(text, str) and bool(text.strip())
                )
                attempts.append(
                    {
                        "model": candidate.model,
                        "apiType": candidate.api_type,
                        "status": "verified" if verified else "failed",
                    }
                )
                if verified:
                    successful = candidate, text
                break
            except Exception as exc:  # noqa: BLE001
                compatibility_error = is_explicit_protocol_compatibility_error(exc)
                attempts.append(
                    {
                        "model": candidate.model,
                        "apiType": candidate.api_type,
                        "status": (
                            "unsupported"
                            if compatibility_error
                            else "failed"
                        ),
                        "message": self._bounded_probe_error(exc, config),
                    }
                )
                if not compatibility_error:
                    break
        if successful is None:
            failure = attempts[-1].get("message")
            validation_message = (
                "Provider responded, but structured JSON did not validate." if capability == "structured"
                else "Provider responded, but returned no usable text for the text test."
            )
            return {
                "ok": False,
                "status": "error" if failure else "warning",
                "capability": capability,
                "provider": config.provider,
                "providerLabel": provider_label,
                "model": config.model,
                "apiType": descriptor["apiType"],
                "resolvedApiType": descriptor["resolvedApiType"],
                "attempts": attempts,
                "message": failure or validation_message,
            }
        recommended, text = successful
        return {
            "ok": True,
            "status": "ok",
            "capability": capability,
            "provider": config.provider,
            "providerLabel": provider_label,
            "model": config.model,
            "apiType": descriptor["apiType"],
            "resolvedApiType": recommended.api_type,
            "recommendedModel": recommended.model,
            "recommendedApiType": recommended.api_type,
            "attempts": attempts,
            "message": "Provider test succeeded.",
            "responsePreview": config.gateway.redact(text, config.api_key)[:240],
            "credentialFingerprint": fingerprint,
        }

    def _structured_ok(self, text: str) -> bool:
        try:
            parsed = json.loads(self._ports.extract_json_block(text) or text)
            return isinstance(parsed, dict) and bool(parsed.get("ok"))
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _bounded_probe_error(error: Exception, config: ProviderApiConfig) -> str:
        source = provider_errors.transport_error(error)
        response = getattr(source, "response", None)
        status = getattr(source, "status_code", None) or getattr(response, "status_code", None)
        if "text/html" in getattr(response, "headers", {}).get("content-type", "").lower():
            message = f"HTTP {status} · Provider returned an HTML page."
        else:
            message = provider_errors.public_error_text(error)
        if not message:
            if status:
                message = f"HTTP {status}"
            elif isinstance(error, (TypeError, json.JSONDecodeError)):
                message = "Provider test could not read the response format."
            else:
                message = str(error)
        if delay := provider_errors.retry_headers(error).get("retry-after"):
            message = f"{message} · Retry-After: {delay}"
        return config.gateway.redact(message, config.api_key)[:500]

    def probe_text(
        self,
        config: ProviderApiConfig,
        prompt: str,
        *,
        structured: bool = False,
    ) -> str:
        return self._probe.probe(config, prompt, structured=structured)


class ProviderTextProbeRunner:
    """Perform one Provider text request through injected SDK factories."""

    def __init__(
        self,
        policy: ProviderProbePolicyPorts,
        sdk: ProviderProbeSdkPorts | None = None,
        *,
        clients: ProviderClients | None = None,
    ) -> None:
        self._clients = clients
        self._policy = policy
        self._sdk = sdk or default_provider_probe_sdk_ports()
        self._test_options = {"connectivity_test": True} if sdk is None else {}

    def probe(
        self,
        config: ProviderApiConfig,
        prompt: str,
        *,
        structured: bool = False,
        cancel_event: Any | None = None,
        instructions: str | None = None,
        max_output_tokens: int | None = None,
        connectivity_test: bool = False,
    ) -> str:
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("Provider review was cancelled.")
        from backend.diagnostics.request_details import RequestDetails, observe

        options = self._test_options if connectivity_test else {}
        self._policy.validate_provider_api_key(config.api_key)
        _requested_api_type, resolved_api_type = self._policy.normalize_provider_api_type(
            config.provider,
            config.model,
            config.api_type,
        )
        if config.provider == "custom" and resolved_api_type in {"responses", "chat_completions"}:
            config = replace(config, base_url=endpoint_for_protocol(config.base_url, resolved_api_type, provider="custom"))
        if resolved_api_type == "responses":
            if config.provider == "chatgpt":
                from chatgpt_integration.adapter import ChatGPTResponsesAdapter

                adapter = ChatGPTResponsesAdapter(
                    api_key=config.api_key, base_url=config.base_url,
                    **({"fast_mode": True} if config.chatgpt_fast_mode else {}),
                )
            else:
                extra = {"clients": self._clients, "provider": config.provider} if self._clients else {}
                adapter = self._sdk.responses_adapter(config.api_key, config.base_url, **gateway_args(config), **options, **extra)
            response = adapter.send_request(
                self._policy.runtime_request_factory(
                    model=config.model,
                    prompt=prompt,
                    instructions=instructions if instructions is not None else (
                        "You are a provider connectivity probe. Return only the "
                        "requested result."
                    ),
                    reasoning_effort=config.thinking_level,
                    max_output_tokens=max_output_tokens if max_output_tokens is not None else (512 if structured else 64),
                    mode="probe",
                    structured_output=structured,
                    **({"cancel_event": cancel_event} if cancel_event is not None else {}),
                )
            )
            return response.text
        def acquire(factory):
            return configured_client(self._clients, factory, "probe", config, resolved_api_type,
                                     cancel_event=cancel_event, policy=connectivity_test)

        settings = self.probe_settings(config)
        if instructions is not None:
            settings.llm_system_instruction = instructions
        if max_output_tokens is not None:
            settings.llm_max_output_tokens = max_output_tokens
        if resolved_api_type == "generate_content":
            vertex_location: tuple[str, str] | None = None
            if config.provider == "vertexai":
                vertex_location = self._policy.resolve_vertex_project_location(
                    config.base_url
                )
            with acquire(lambda: self._sdk.google_client(config, vertex_location, **options)) as lease:
                client = lease.client
                generate_kwargs: dict[str, Any] = {
                    "model": config.model,
                    "contents": prompt,
                }
                if config.thinking_level or instructions is not None or max_output_tokens is not None:
                    generate_config = self._policy.build_gemini_generate_config(
                        settings,
                        self._sdk.google_types(),
                    )
                    if generate_config is not None:
                        generate_kwargs["config"] = generate_config
                observe(RequestDetails.start, "generate_content")
                response = client.models.generate_content(**generate_kwargs)
                observe(RequestDetails.google, response)
                if connectivity_test:
                    return getattr(response, "text", None) or ""
                return str(getattr(response, "text", "") or response)
        if resolved_api_type == "messages":
            base_url = (
                endpoint_for_protocol(config.base_url, "messages", provider=config.provider)
                if config.base_url
                else ""
            )
            with acquire(lambda: self._sdk.anthropic_client(config.api_key, base_url, **gateway_args(config), **options)) as lease:
                client = lease.client
                request_payload = self._policy.build_anthropic_request_payload(
                    settings,
                    prompt,
                )
                observe(RequestDetails.start, "messages")
                response = client.messages.create(**request_payload)
                observe(RequestDetails.messages, response)
                parts = getattr(response, "content", []) or []
                if connectivity_test:
                    _check_probe_document(response, *parts)
                texts = [getattr(part, "text", "") or "" for part in parts]
                if connectivity_test:
                    texts = [text for text in texts if isinstance(text, str)]
                return "\n".join(str(text) for text in texts if text).strip()
        if not config.base_url.strip() and config.provider not in {"openai"}:
            raise RuntimeError("Base URL is empty.")
        kwargs = self._policy.build_openai_compatible_request_payload(
            settings,
            prompt,
        )
        if self._policy.model_rejects_fixed_temperature(config.model):
            kwargs["max_completion_tokens"] = max_output_tokens if max_output_tokens is not None else 512
        else:
            kwargs["max_tokens"] = max_output_tokens if max_output_tokens is not None else 64
        if structured:
            kwargs["response_format"] = {"type": "json_object"}
        with acquire(lambda: self._sdk.openai_client(
            config.api_key if config.provider == "custom" else config.api_key or "ollama",
            config.base_url or None,
            30.0, **gateway_args(config), **options,
        )) as lease:
            client = lease.client
            observe(RequestDetails.start, "chat_completions")
            response = client.chat.completions.create(**kwargs)
            observe(RequestDetails.chat_response, response)
            choices = getattr(response, "choices", []) or []
            choice = choices[0] if choices else None
            message = getattr(choice, "message", None)
            if connectivity_test:
                _check_probe_document(response, choice, message)
            content = getattr(message, "content", "") or ""
            if connectivity_test and not isinstance(content, str):
                return ""
            return str(content)

    def probe_settings(self, config: ProviderApiConfig) -> Any:
        return self._policy.settings_factory(
            llm_provider=config.provider,
            llm_api_key=config.api_key,
            llm_base_url=config.base_url,
            llm_model=config.model,
            llm_api_key_env="",
            gemini_thinking_level=config.thinking_level,
            unity_mcp_command=[],
            unity_mcp_host="127.0.0.1",
            unity_mcp_port=0,
            unity_mcp_instance="",
            unity_mcp_retries=0,
            unity_mcp_retry_backoff_seconds=0.0,
            unity_mcp_timeout_seconds=0,
            export_tool_name="",
            execute_tool_name="",
            export_path=Path("Assets/VRCForge/blendshapes_export.json"),
            min_confidence=0.0,
            llm_api_type=config.api_type, **gateway_args(config),
            **({"chatgpt_fast_mode": True} if config.chatgpt_fast_mode else {}),
        )


def _check_probe_document(response: Any, *parts: Any) -> None:
    if isinstance(response, str):
        raise RuntimeError("Provider returned a non-JSON document instead of a model response.")
    provider_errors.raise_for_reported_error("Provider", response, *parts)


def default_provider_probe_sdk_ports() -> ProviderProbeSdkPorts:
    return ProviderProbeSdkPorts(
        responses_adapter=_default_responses_adapter,
        google_client=_default_google_client,
        google_types=_default_google_types,
        anthropic_client=_default_anthropic_client,
        openai_client=_default_openai_client,
    )


def _default_responses_adapter(api_key: str, base_url: str, *, gateway: Gateway | None = None,
                               connectivity_test: bool = False, clients=None, provider="openai") -> ResponsesAdapterPort:
    from provider_runtime_adapters import OpenAIResponsesAdapter

    return OpenAIResponsesAdapter(api_key=api_key, base_url=base_url, gateway=gateway,
                                  max_retries=0 if connectivity_test else None, provider=provider, clients=clients)


def _default_google_client(
    config: ProviderApiConfig,
    vertex_location: tuple[str, str] | None,
    *, connectivity_test: bool = False,
) -> Any:
    try:
        from google import genai
    except ImportError as exc:
        raise RuntimeError("The google-genai package is not installed.") from exc
    if config.provider == "vertexai":
        if vertex_location is None:
            raise RuntimeError("Vertex AI project and location are unavailable.")
        project, location = vertex_location
        return vertex_client(project, location, http_options=google_stream_options() if connectivity_test else None)
    if config.provider == "custom":
        try:
            from google.genai import types as genai_types
        except ImportError as exc:
            raise RuntimeError("The installed google-genai package does not expose custom endpoint options.") from exc
        return google_gateway_client(
            config.api_key, genai_types.HttpOptions(**custom_gemini_http_options(config.base_url)), config.gateway,
            streaming=connectivity_test,
        )
    options = google_stream_options(config.api_key) if connectivity_test else None
    return genai.Client(api_key=config.api_key, http_options=google_sync_options(options))


def _default_google_types() -> Any:
    try:
        from google.genai import types as genai_types
    except ImportError as exc:
        raise RuntimeError(
            "The installed google-genai package does not expose thinking "
            "configuration."
        ) from exc
    return genai_types


def _default_anthropic_client(api_key: str, base_url: str, *, gateway: Gateway | None = None,
                              connectivity_test: bool = False) -> Any:
    try:
        import anthropic
        import httpx
    except ImportError as exc:
        raise RuntimeError("The anthropic package is not installed.") from exc
    transport = httpx.Client(follow_redirects=False)
    kwargs: dict[str, Any] = {
        **anthropic_auth(gateway, transport, api_key),
        "http_client": transport,
    }
    if base_url:
        kwargs["base_url"] = base_url
    if connectivity_test:
        kwargs["max_retries"] = 0
    return anthropic.Anthropic(**kwargs)


def _default_openai_client(
    api_key: str,
    base_url: str | None,
    timeout: float,
    *, gateway: Gateway | None = None,
    connectivity_test: bool = False,
) -> Any:
    from provider_runtime_adapters import ensure_openai_resources_loaded

    ensure_openai_resources_loaded()
    try:
        from openai import OpenAI
        import httpx
    except ImportError as exc:
        raise RuntimeError("The openai package is not installed.") from exc
    transport = httpx.Client(follow_redirects=False)
    options = {"max_retries": 0} if connectivity_test else {}
    return OpenAI(**openai_auth(gateway, transport, api_key), base_url=base_url, timeout=timeout, http_client=transport, **options)
