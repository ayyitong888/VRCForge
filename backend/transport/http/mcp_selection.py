"""Authenticated MCP selection receipt endpoints."""
from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException

from backend.application.mcp_selection import McpSelection
from dashboard_api_models import McpSelectionAcceptanceRequest, McpSelectionAcceptanceVerifyRequest
from mcp_trigger_selection import tools_for_exposure_layer


router = APIRouter()
selection: McpSelection


@router.post("/api/app/provider/mcp-selection")
async def request_mcp_selection_acceptance(request: McpSelectionAcceptanceRequest) -> dict[str, Any]:
    """Issue one process-owned, selection-only receipt through the authenticated App API."""

    visible_tools = tools_for_exposure_layer(request.visible_tools, request.exposure_layer)
    if not visible_tools:
        raise HTTPException(status_code=422, detail="No tools are available in the requested exposure layer.")
    return await asyncio.to_thread(
        selection.issue,
        request.message,
        visible_tools,
        request.exposure_layer,
    )


@router.post("/api/app/provider/mcp-selection/verify")
def verify_mcp_selection_acceptance(request: McpSelectionAcceptanceVerifyRequest) -> dict[str, Any]:
    """Consume a valid receipt; the process-owned authority lives only for this backend lifetime."""

    visible_tools = tools_for_exposure_layer(request.visible_tools, request.exposure_layer)
    accepted = selection.verify(
        request.message,
        visible_tools,
        request.result,
        request.exposure_layer,
    )
    return {
        "ok": accepted,
        "schema": "vrcforge.mcp_selection_verification.v1",
        "accepted": accepted,
    }
