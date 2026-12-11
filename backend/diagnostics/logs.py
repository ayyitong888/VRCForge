from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from backend.common.values import utc_now_iso
from diagnostic_logging import DiagnosticLogManager, parse_log_line, parse_log_timestamp


def current_diagnostic_identity_context(project_path: Any, avatar_path: Any, avatar_name: Any) -> dict[str, str]:
    return {
        "projectPath": str(project_path or ""),
        "avatarPath": str(avatar_path or ""),
        "avatarName": str(avatar_name or ""),
    }


def build_log_entry(level: str, scope: str, message: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "timestamp": utc_now_iso(),
        "level": level,
        "scope": scope,
        "message": message,
        "data": data or {},
    }


def should_keep_log_line(line: str, cutoff: datetime) -> bool:
    payload = parse_log_line(line)
    if payload is None:
        try:
            candidate = json.loads(line)
        except json.JSONDecodeError:
            return False
        payload = candidate if isinstance(candidate, dict) else {}
    timestamp = parse_log_timestamp(payload.get("timestamp"))
    return timestamp is not None and timestamp >= cutoff


class DashboardLogs:
    def __init__(
        self,
        manager: DiagnosticLogManager,
        identity_context: Callable[[], dict[str, Any]],
        broadcast_from_sync: Callable[[str, Any], None],
        broadcast: Callable[[str, Any], Awaitable[None]],
    ) -> None:
        self.manager = manager
        self.identity_context = identity_context
        self.broadcast_from_sync = broadcast_from_sync
        self.broadcast = broadcast

    def write_socket_warning(self, message: str, data: dict[str, Any]) -> None:
        self.manager.emit("warn", "socket", message, data, context=self.identity_context())

    def emit_log(
        self,
        level: str,
        scope: str,
        message: str,
        data: dict[str, Any] | None = None,
        *,
        essential: bool = False,
    ) -> None:
        entry = self.manager.emit(
            level,
            scope,
            message,
            data,
            context=self.identity_context(),
            essential=essential,
        )
        if entry is not None:
            self.broadcast_from_sync("log", entry)

    async def emit_log_async(
        self,
        level: str,
        scope: str,
        message: str,
        data: dict[str, Any] | None = None,
        *,
        essential: bool = False,
    ) -> None:
        entry = self.manager.emit(
            level,
            scope,
            message,
            data,
            context=self.identity_context(),
            essential=essential,
        )
        if entry is not None:
            await self.broadcast("log", entry)

    def record_debug_interaction(self, entry: dict[str, Any], *, component: str = "http") -> None:
        normalized_component = "ipc" if component == "ipc" else "http"
        method = str(entry.get("method") or "").strip().upper()
        try:
            status = int(entry.get("status") or 0)
        except (TypeError, ValueError):
            status = 0
        has_error = bool(str(entry.get("error") or "").strip())
        if status >= 500 or (has_error and not 400 <= status < 500):
            level = "error"
        elif 400 <= status < 500:
            level = "warn"
        elif method in {"GET", "HEAD", "OPTIONS"} and 0 < status < 400:
            level = "trace"
        else:
            level = "debug"
        payload = {
            **entry,
            "component": normalized_component,
            "kind": "tauri_ipc_bridge" if normalized_component == "ipc" else "direct_http",
        }
        message = "Tauri IPC bridge interaction." if normalized_component == "ipc" else "Direct HTTP interaction."
        self.emit_log(level, normalized_component, message, payload, essential="responseBody" in entry)

    def record_log_entry(self, entry: dict[str, Any]) -> None:
        self.manager.emit(
            entry.get("level"),
            entry.get("scope"),
            entry.get("message"),
            entry.get("data"),
            context=self.identity_context(),
        )

    def recent_log_snapshot(self) -> list[dict[str, Any]]:
        return self.manager.recent_snapshot()

    def prune_recent_logs(self) -> None:
        self.manager.cleanup()

    def append_local_log(self, entry: dict[str, Any]) -> None:
        self.record_log_entry(entry)

    def prune_local_log_file(self) -> None:
        self.manager.cleanup()

    def prune_jsonl_log_file(self, path: Path) -> None:
        # Legacy JSONL diagnostics are never rewritten: startup cleanup removes
        # the known raw files after the unified pre-redaction logger is active.
        if path.parent == self.manager.log_dir and path.name in {"dashboard.log", "interactions.jsonl"}:
            path.unlink(missing_ok=True)

    def prune_stale_dashboard_log_files(self) -> None:
        self.manager.cleanup()


def summarize_debug_payload(value: Any) -> Any:
    """Keep local diagnostic input intact; support exports redact their copy."""
    return value
