"""HTTP endpoints for Provider settings, model discovery and connectivity tests."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Request

from backend.diagnostics.logs import DashboardLogs
from backend.providers.configuration import (
    configuration_payload,
    model_context_window_status,
    reasoning_variants,
    save_model_context_window,
)
from backend.providers.configuration_service import ProviderConfigurationBusyError, ProviderConfigurationService
from backend.providers.model_catalog_service import ProviderModelCatalogService
from backend.providers.vertex_account import update_vertex_account
from backend.transport.auth import DashboardAuth
from backend.transport.errors import runtime_http_error
from backend.transport.ws import DashboardEventBus
from dashboard_api_models import (
    ApiConfigRequest, ApiModelListRequest, ModelContextWindowRequest, ProviderTestRequest,
    ReasoningVariantsRequest, VisionConfigRequest,
)
from provider_test_integration_service import ProviderTestIntegrationService
from vrchat_blendshape_agent import provider_display_name


def build_configuration_router(
    configuration: ProviderConfigurationService,
    catalog: ProviderModelCatalogService,
    auth: DashboardAuth,
    events: DashboardEventBus,
    logs: DashboardLogs,
    current_work_context_budget: Callable[[], int],
) -> APIRouter:
    router = APIRouter()

    @router.get("/api/config")
    def read_api_config() -> dict[str, Any]:
        return configuration_payload(configuration)

    @router.post("/api/config/vertex-account")
    def save_vertex_account(request: dict[str, Any]) -> dict[str, Any]:
        try:
            with configuration.configuration_change():
                return update_vertex_account(request)
        except ProviderConfigurationBusyError as exc:
            raise runtime_http_error("config_request_failed", 409, exc) from exc
        except Exception:
            raise runtime_http_error("config_request_failed", 400, message="Cannot update Vertex credentials.") from None

    @router.post("/api/config")
    async def update_api_config(request: ApiConfigRequest) -> dict[str, Any]:
        try:
            config = configuration.resolve_api_request(request)
        except ValueError as exc:
            raise runtime_http_error("config_request_failed", 400, exc) from exc
        try:
            configuration.save_api_config(config, context_window_update=request.context_window)
        except ProviderConfigurationBusyError as exc:
            raise runtime_http_error("config_request_failed", 409, exc) from exc
        payload = configuration_payload(configuration)
        await events.broadcast("config", payload)
        await logs.emit_log_async(
            "success", "config", "Dashboard API config saved and applied.",
            {"provider": config.provider, "model": config.model, "baseUrl": config.base_url or "(official endpoint)"},
        )
        return payload

    @router.get("/api/app/models/context-window")
    def read_model_context_window(request: Request, provider: str, model: str) -> dict[str, Any]:
        auth.authenticate_app_request(request)
        try:
            return model_context_window_status(
                configuration, catalog, provider, model, current_work_context_budget(), discover=True,
            )
        except (RuntimeError, ValueError) as exc:
            raise runtime_http_error("config_request_failed", 400, exc) from exc

    @router.put("/api/app/models/context-window")
    async def update_model_context_window(request: Request, body: ModelContextWindowRequest) -> dict[str, Any]:
        auth.authenticate_app_request(request)
        try:
            save_model_context_window(configuration, body.provider, body.model, body.context_window)
        except (RuntimeError, ValueError) as exc:
            raise runtime_http_error("config_request_failed", 400, exc) from exc
        await events.broadcast("config", configuration_payload(configuration))
        return model_context_window_status(
            configuration, catalog, body.provider, body.model, current_work_context_budget(),
        )

    return router


def build_provider_tools_router(
    configuration: ProviderConfigurationService,
    catalog: ProviderModelCatalogService,
    provider_tests: ProviderTestIntegrationService,
    events: DashboardEventBus,
    logs: DashboardLogs,
) -> APIRouter:
    router = APIRouter()

    @router.post("/api/config/vision")
    async def update_vision_config(request: VisionConfigRequest) -> dict[str, Any]:
        try:
            config = configuration.resolve_vision_request(request)
        except ValueError as exc:
            raise runtime_http_error("config_request_failed", 400, exc) from exc
        configuration.save_vision_config(config)
        payload = configuration_payload(configuration)
        await events.broadcast("config", payload)
        await logs.emit_log_async(
            "success", "config", "Vision profile saved." if config.provider else "Vision profile cleared.",
            {"provider": config.provider or "(none)", "model": config.model or "(none)", "enabled": config.enabled},
        )
        return payload

    @router.post("/api/models")
    async def read_api_models(request: ApiModelListRequest) -> dict[str, Any]:
        try:
            config = configuration.resolve_api_request(request, catalog_only=True)
        except ValueError as exc:
            raise runtime_http_error("config_request_failed", 400, exc) from exc
        provider_label = provider_display_name(config.provider)
        try:
            models = await asyncio.to_thread(catalog.fetch_provider_models, config)
        except Exception as exc:  # noqa: BLE001
            await logs.emit_log_async(
                "error", "config", "Provider model list request failed.",
                {"provider": config.provider, "baseUrl": config.base_url or "(official endpoint)", "error": str(exc)},
            )
            raise runtime_http_error("config_request_failed", 400, exc) from exc

        payload = {
            "provider": config.provider,
            "providerLabel": provider_label,
            "baseUrl": config.base_url,
            "models": [catalog.enrich_provider_model_item(config, item) for item in models],
            "modelCount": len(models),
            "selectedModel": str(request.model or "").strip(),
            **catalog.provider_config_descriptor(config),
        }
        await logs.emit_log_async(
            "success", "config", "Provider model list loaded.",
            {"provider": config.provider, "modelCount": len(models)},
        )
        return payload

    @router.post("/api/app/provider/test")
    async def test_api_provider(request: ProviderTestRequest) -> dict[str, Any]:
        return await asyncio.to_thread(provider_tests.run, request)

    @router.post("/api/app/provider/reasoning-variants")
    def read_reasoning_variants(request: ReasoningVariantsRequest) -> dict[str, Any]:
        """Return the backend-owned provider/model reasoning capability descriptor."""
        try:
            return reasoning_variants(request.provider, request.model, request.api_type)
        except ValueError as exc:
            raise runtime_http_error("config_request_failed", 400, exc) from exc

    return router
