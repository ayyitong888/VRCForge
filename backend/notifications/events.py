from __future__ import annotations

from collections.abc import Callable
from typing import Any

from backend.common.values import utc_now_iso


def build_event_message(event_type: str, payload: Any) -> dict[str, Any]:
    return {"type": event_type, "payload": payload, "timestamp": utc_now_iso()}


def publish_sub_agent_task_status(
    broadcast_from_sync: Callable[[str, dict[str, Any]], None], payload: dict[str, Any],
) -> None:
    broadcast_from_sync("subAgentTasks", payload)
