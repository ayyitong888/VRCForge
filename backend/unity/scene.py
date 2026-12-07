"""Unity scene GameObject read helpers."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from backend.common import values as backend_values
from backend.common.values import ensure_dict_payload
from backend.workspace.connection import build_agent_connection_request
from vrchat_blendshape_agent import Settings, invoke_unity_mcp


# The host binds this to the active provider/workspace settings closure.
load_dashboard_settings: Callable[[Any], Settings]


def build_gameobject_target(params: dict[str, Any]) -> str:
    return str(
        params.get("game_object_path")
        or params.get("gameObjectPath")
        or params.get("object_path")
        or params.get("objectPath")
        or ""
    )


def get_gameobject_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    go_path = build_gameobject_target(params)
    if not go_path:
        return {"ok": False, "error": "gameObjectPath is required."}
    request = {"gameObjectPath": go_path}
    settings = load_dashboard_settings(build_agent_connection_request(params))
    result = invoke_unity_mcp(
        settings,
        "vrc_get_gameobject",
        request,
        preserve_tool_error=True,
    )
    envelope = result.payload if isinstance(result.payload, dict) else {}
    structured = envelope.get("structuredContent")
    structured = structured if isinstance(structured, dict) else {}
    if result.exit_code != 0 or envelope.get("isError") is True or structured.get("success") is False:
        data = structured.get("data")
        data = dict(data) if isinstance(data, dict) else {}
        return {
            **data,
            "ok": False,
            "code": str(structured.get("code") or "unity_core_tool_rejected"),
            "error": str(
                structured.get("error")
                or structured.get("message")
                or "Unity rejected the GameObject read."
            ),
        }
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(result),
        "get gameobject",
    )
    payload.setdefault("ok", True)
    return payload
