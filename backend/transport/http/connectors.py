from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from backend.application.external_agent import ExternalAgentConnections
from backend.external.config import ExternalConfigStore
from backend.external.connectors import ExternalConnectors
from backend.transport.auth import DashboardAuth, authenticate_agent_request
from backend.transport.errors import runtime_http_error
from dashboard_api_models import (
    ExternalAgentConnectorActionRequest, ExternalAgentConnectorRequest, ExternalAgentGatewayUpdateRequest,
)
from external_agent_connector_installer import ConnectorInstallError


def build_connectors_router(config: ExternalConfigStore, connectors: ExternalConnectors) -> APIRouter:
    router = APIRouter()

    @router.get("/api/agent/external-agent/connectors")
    def read_agent_external_connectors(request: Request) -> dict[str, Any]:
        authenticate_agent_request(request, config, allow_disabled=True)
        return connectors.connector_bundle_sync({})

    return router


def build_app_connectors_router(connections: ExternalAgentConnections, auth: DashboardAuth) -> APIRouter:
    router = APIRouter()

    @router.get("/api/app/external-agent/connectors")
    def app_external_agent_connectors(
        projectPath: str | None = None,
        project_path: str | None = None,
        configPath: str | None = None,
        config_path: str | None = None,
    ) -> dict[str, Any]:
        return connections.external_agent_status_sync(projectPath or project_path, configPath or config_path)

    @router.post("/api/app/external-agent/connectors")
    def app_external_agent_connectors_custom(request: ExternalAgentConnectorRequest) -> dict[str, Any]:
        try:
            return connections.custom_connector_status(request.model_dump(by_alias=True))
        except (ConnectorInstallError, ValueError) as exc:
            raise runtime_http_error("internal_error", 400, exc) from exc

    @router.post("/api/app/external-agent/gateway")
    def app_update_external_agent_gateway(request: ExternalAgentGatewayUpdateRequest, http: Request) -> dict[str, Any]:
        if request.delete_checkpoint_archive_ids or request.checkpoint_archive_directory:
            auth.require_checkpoint_owner(http)
        return connections.update_external_agent_gateway_sync(request.model_dump(by_alias=True))

    @router.post("/api/app/external-agent/connectors/install")
    def app_install_external_agent_connector(request: ExternalAgentConnectorActionRequest) -> dict[str, Any]:
        return connections.install_external_agent_connector_sync(request.model_dump(by_alias=True))

    @router.post("/api/app/external-agent/connectors/uninstall")
    def app_uninstall_external_agent_connector(request: ExternalAgentConnectorActionRequest) -> dict[str, Any]:
        return connections.uninstall_external_agent_connector_sync(request.model_dump(by_alias=True))

    return router
