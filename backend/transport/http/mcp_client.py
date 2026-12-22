"""Authenticated desktop settings for outbound MCP connections."""
from fastapi import APIRouter, HTTPException

from backend.tools.mcp_client.manager import McpClients


def build_mcp_client_router(clients: McpClients) -> APIRouter:
    router = APIRouter()

    @router.get("/api/app/mcp-client")
    async def mcp_client_status() -> dict:
        try:
            return clients.status()
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @router.post("/api/app/mcp-client")
    async def configure_mcp_client(request: dict) -> dict:
        try:
            return await clients.change(request)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except OSError:
            raise HTTPException(500, "Could not save MCP settings.") from None

    return router
