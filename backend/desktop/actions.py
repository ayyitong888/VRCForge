"""Desktop action projections for tool audit records."""

from __future__ import annotations

from typing import Any

from backend.common.values import ensure_dict
from desktop_computer_use_service import DesktopComputerUseService


def desktop_tool_params_audit(params: dict[str, Any]) -> dict[str, Any]:
    desktop_params = ensure_dict(params.get("params"))
    try:
        wait_timeout_ms = int(params.get("waitTimeoutMs") or 60_000)
    except (TypeError, ValueError):
        wait_timeout_ms = 60_000
    return {
        "action": str(params.get("action") or ""),
        "waitForCompletion": params.get("waitForCompletion") is not False,
        "waitTimeoutMs": wait_timeout_ms,
        "desktop": DesktopComputerUseService.desktop_action_params_audit(desktop_params),
    }
