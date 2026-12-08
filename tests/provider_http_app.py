"""Compose the production provider routes with isolated configuration and catalog owners."""
from fastapi import FastAPI

from backend.host import composition as server
from backend.providers.configuration_service import ProviderConfigurationService
from backend.providers.model_catalog_service import ProviderModelCatalogService
from backend.transport.http.providers import build_configuration_router, build_provider_tools_router


def provider_http_app(configuration: ProviderConfigurationService, catalog: ProviderModelCatalogService) -> FastAPI:
    app = FastAPI(middleware=server.app.user_middleware)
    app.include_router(build_configuration_router(
        configuration, catalog, server.APP_AUTH, server.EVENT_BUS, server.DASHBOARD_LOGS,
        lambda: server.AGENT_GATEWAY.turns.runtime_planner.work_context_budget,
    ))
    app.include_router(build_provider_tools_router(
        configuration, catalog, server.PROVIDER_TESTS, server.EVENT_BUS, server.DASHBOARD_LOGS,
    ))
    return app
