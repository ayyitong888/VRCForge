from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from backend.external.config import ExternalConfigStore
from backend.external.connectors import ExternalConnectors
from backend.transport.auth import authenticate_agent_request


def build_connectors_router(config: ExternalConfigStore, connectors: ExternalConnectors) -> APIRouter:
    router = APIRouter()

    @router.get("/api/agent/external-agent/connectors")
    def read_agent_external_connectors(request: Request) -> dict[str, Any]:
        authenticate_agent_request(request, config, allow_disabled=True)
        return connectors.connector_bundle_sync({})

    return router
