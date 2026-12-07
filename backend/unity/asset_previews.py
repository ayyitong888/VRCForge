"""Authoritative Unity preview invocation helpers."""

from __future__ import annotations

from typing import Any, Callable

from backend.common import values as backend_values
from backend.workspace.connection import build_agent_connection_request
from vrchat_blendshape_agent import Settings, invoke_unity_mcp

load_dashboard_settings: Callable[[Any], Settings]


def _invoke_authoritative_unity_preview(
    params: dict[str, Any],
    tool_name: str,
    preview_arguments: dict[str, Any],
) -> Any:
    settings = load_dashboard_settings(build_agent_connection_request(params))
    result = invoke_unity_mcp(
        settings,
        tool_name,
        preview_arguments,
        execution_context={"lane": "app_preview"},
        preserve_tool_error=True,
    )
    envelope = result.payload if isinstance(result.payload, dict) else {}
    structured = (
        envelope.get("structuredContent")
        if isinstance(envelope.get("structuredContent"), dict)
        else envelope
    )
    if (
        envelope.get("isError") is True
        or structured.get("success") is False
        or structured.get("ok") is False
        or ("code" in structured and "schema" not in structured)
    ):
        return envelope
    if result.exit_code != 0:
        raise RuntimeError("Authoritative Unity preview failed.")
    return backend_values.extract_tool_result_payload(result)
