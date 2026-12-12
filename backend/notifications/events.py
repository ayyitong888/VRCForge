from __future__ import annotations

from collections.abc import Callable
from typing import Any

from backend.common.values import utc_now_iso


def build_event_message(event_type: str, payload: Any) -> dict[str, Any]:
    if event_type == "config" and isinstance(payload, dict):
        payload = dict(payload)
        for section in ("apiConfig", "visionConfig"):
            if isinstance(payload.get(section), dict):
                payload[section] = {k: v for k, v in payload[section].items() if k != "api_key"}
    return {"type": event_type, "payload": payload, "timestamp": utc_now_iso()}


def publish_sub_agent_task_status(
    broadcast_from_sync: Callable[[str, dict[str, Any]], None], payload: dict[str, Any],
) -> None:
    broadcast_from_sync("subAgentTasks", payload)


class RuntimeStatusPublisher:
    """Publish runtime deltas and deliver visible phase changes to the channel observer."""

    def __init__(self, event_bus) -> None:
        self.event_bus = event_bus
        self.observe_phase: Callable[[dict[str, Any]], None] | None = None

    def delta(self, payload: dict[str, Any]) -> None:
        self.event_bus.broadcast_from_sync("agentRuntimeDelta", payload)

    def publish(self, payload: dict[str, Any]) -> None:
        self.delta(payload)
        if self.observe_phase is not None and payload.get("phase"):
            self.observe_phase(payload)
