"""Coordinate settings transitions with desktop decisions, security logging and notifications."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any, TYPE_CHECKING

import data_root_migration
from backend.application.approvals import broadcast_current_approvals
import vrcforge_runtime_paths as runtime_paths
from backend.diagnostics.logs import DashboardLogs
from dashboard_api_models import AdvancedSettingsRequest
from data_root_settings_service import data_root_settings_status
from developer_options_guard import DeveloperOptionsGuard
from diagnostic_safety import advanced_security_state, changed_safety_flags, permission_security_state

if TYPE_CHECKING:
    from backend.approval.transactions import AgentApprovalTransactionService
    from backend.approval.settings import AdvancedSettings
    from desktop_computer_use_service import DesktopComputerUseService


@dataclass
class AppSettings:
    permissions: AgentApprovalTransactionService
    advanced: AdvancedSettings
    desktop: DesktopComputerUseService
    guard: DeveloperOptionsGuard
    transition_lock: Lock
    logs: DashboardLogs
    broadcast: Callable[[str, Any], Awaitable[None]]

    async def update_agentic_app_permission(
        self, execution_mode: str, *, acknowledge_roslyn_risk: bool,
    ) -> dict[str, Any]:
        before = permission_security_state(self.permissions.permission_state())
        payload = self.permissions.update_permission_state(
            execution_mode,
            acknowledge_roslyn_risk=acknowledge_roslyn_risk,
        )
        after = permission_security_state(payload.get("permission"))
        if after["executionMode"] != before["executionMode"]:
            self.desktop.permission_mode_changed()
            await broadcast_current_approvals(list_approvals=self.permissions.list_approvals, broadcast=self.broadcast)
        changed_flags = changed_safety_flags(before, after)
        if changed_flags:
            await self.logs.emit_log_async(
                "info",
                "security",
                "Permission safety flags changed.",
                {
                    "before": before,
                    "after": after,
                    "changedFlags": changed_flags,
                    "source": "app_settings_api",
                    "strongConfirmationCompleted": bool(
                        acknowledge_roslyn_risk and after.get("fullPermission")
                    ),
                },
                essential=True,
            )
        await self.broadcast("agentPermission", payload["permission"])
        return payload

    def advanced_settings_payload(self) -> dict[str, Any]:
        return {
            "ok": True,
            "schema": "vrcforge.advanced_settings.v1",
            "settings": self.advanced.advanced_settings_state(),
        }

    def update_agentic_app_advanced_settings_guarded(self, request: AdvancedSettingsRequest) -> dict[str, Any]:
        with self.transition_lock:
            if request.desktop_app_choice or request.remove_desktop_app:
                if choice := request.desktop_app_choice:
                    self.desktop.decide_application(choice.get("actionId", ""), choice.get("app", ""), choice.get("choice", ""))
                if request.remove_desktop_app:
                    self.desktop.remove_application(request.remove_desktop_app)
                return self.advanced_settings_payload()
            current = self.advanced.advanced_settings_state()
            before = advanced_security_state(current)
            enabling_developer_options = bool(request.developer_options_enabled) and not bool(
                current.get("developerOptionsEnabled")
            )
            strong_confirmation_completed = False
            if enabling_developer_options:
                self.guard.consume(request.developer_challenge_id or "")
                strong_confirmation_completed = True
            previous_log_level = self.logs.manager.log_level
            trace_downgraded = not request.developer_options_enabled and previous_log_level == "trace"
            if trace_downgraded:
                self.logs.manager.update_config(log_level="debug")
            try:
                update_fields: dict[str, Any] = {
                    "developer_options_enabled": request.developer_options_enabled,
                }
                if request.background_goal_notifications_enabled is not None:
                    update_fields["background_goal_notifications_enabled"] = (
                        request.background_goal_notifications_enabled
                    )
                if request.max_agentic_turns is not None:
                    update_fields["max_agentic_turns"] = request.max_agentic_turns
                payload = self.advanced.update_advanced_settings(**update_fields)
            except Exception:
                if trace_downgraded:
                    try:
                        actual = self.advanced.advanced_settings_state()
                        if actual.get("developerOptionsEnabled"):
                            self.logs.manager.update_config(log_level=previous_log_level)
                    except Exception:  # noqa: BLE001 - keep the safer Debug level if rollback state is uncertain.
                        pass
                raise
            after = advanced_security_state(payload.get("settings"))
            changed_flags = changed_safety_flags(before, after)
            if changed_flags:
                self.logs.emit_log(
                    "info",
                    "security",
                    "Advanced safety flags changed.",
                    {
                        "before": before,
                        "after": after,
                        "changedFlags": changed_flags,
                        "source": "app_settings_api",
                        "strongConfirmationCompleted": strong_confirmation_completed,
                    },
                    essential=True,
                )
            return payload


def migrate_legacy_runtime_data_on_startup(emit_log: Callable[..., None]) -> dict[str, Any] | None:
    """One-shot legacy data-root migration entry for the startup path.

    The migration itself is marker-guarded and therefore idempotent; any
    failure is logged with emit_log and never raised, so startup cannot
    crash. Returns the migration report on success, None on failure.
    """
    try:
        source = runtime_paths.resolve_runtime_path("VRCFORGE_USER_DATA_DIR", runtime_paths.default_user_data_root())
        if source == runtime_paths.DATA_DIR or runtime_paths.saved_data_root()[0] is not None or runtime_paths.data_root_split():
            return None
        report = data_root_migration.migrate_legacy_runtime_data(
            source,
            runtime_paths.DATA_DIR,
        )
    except Exception as exc:  # noqa: BLE001 - migration must never block startup.
        emit_log("error", "data-root", "Legacy data root migration failed.", {"error": str(exc)})
        return None
    emit_log(
        "info",
        "data-root",
        "Legacy data root migration checked.",
        {
            "alreadyMigrated": report.get("alreadyMigrated"),
            "moved": report.get("moved"),
            "skipped": report.get("skipped"),
            "preserved": report.get("preserved"),
        },
    )
    return report


def data_root_status_payload(log_dir: Path) -> dict[str, Any]:
    return data_root_settings_status(log_dir)
