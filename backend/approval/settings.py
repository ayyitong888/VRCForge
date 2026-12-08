"""Advanced Gateway settings read/write operations."""

from __future__ import annotations

from collections.abc import Callable
from threading import RLock
from typing import Any

from agent_budget_policy import freeze_agent_budget_policy
from backend.external.config import AgentGatewayConfig, ExternalConfigStore


class AdvancedSettings:
    def __init__(self, config: ExternalConfigStore, lock: RLock, append_audit: Callable[[dict[str, Any]], None]) -> None:
        self._config = config
        self._lock = lock
        self._append_audit = append_audit

    def advanced_settings_state(self, config: AgentGatewayConfig | None = None) -> dict[str, Any]:
        config = config or self._config.ensure_config()
        return {
            "developerOptionsEnabled": bool(config.developer_options_enabled),
            "developerOptionsEverEnabled": bool(config.developer_options_ever_enabled),
            "computerUseEnabled": bool(config.computer_use_enabled and config.developer_options_enabled),
            "computerUseEverEnabled": bool(config.computer_use_ever_enabled),
            "computerUseApps": list(config.computer_use_apps),
            "backgroundGoalNotificationsEnabled": bool(config.background_goal_notifications_enabled),
            "roslynFullAutoEverEnabled": bool(config.roslyn_full_auto_ever_enabled),
            "maxAgenticTurns": freeze_agent_budget_policy(config.agent_budget_policy).max_model_turns,
        }

    def update_advanced_settings(
        self,
        *,
        developer_options_enabled: bool,
        computer_use_enabled: bool,
        background_goal_notifications_enabled: bool | None = None,
        max_agentic_turns: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            config = self._config.ensure_config()
            previous = self.advanced_settings_state(config)
            config.developer_options_enabled = bool(developer_options_enabled)
            if config.developer_options_enabled:
                config.developer_options_ever_enabled = True
            config.computer_use_enabled = bool(computer_use_enabled and config.developer_options_enabled)
            if config.computer_use_enabled:
                config.computer_use_ever_enabled = True
            if background_goal_notifications_enabled is not None:
                config.background_goal_notifications_enabled = bool(
                    background_goal_notifications_enabled
                )
            if max_agentic_turns is not None:
                config.agent_budget_policy = {"maxAgenticTurns": max(1, min(int(max_agentic_turns), 4096))}
            self._config.save_config(config)
            updated = self.advanced_settings_state(config)
        self._append_audit(
            {
                "event": "advanced_settings_updated",
                "previous": previous,
                "updated": updated,
            }
        )
        return {"ok": True, "schema": "vrcforge.advanced_settings.v1", "settings": updated}
