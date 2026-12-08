"""Current workspace selection and its durable project snapshot."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from threading import RLock
from typing import Any

from backend.common.values import ensure_dict, normalize_path_string, resolve_local_path
from backend.tools.contracts import AgentGatewayError
from backend.workspace.snapshot_selection_service import ProjectSnapshotSelectionService


@dataclass
class DashboardState:
    settings_path: Path
    project_roots: list[Path] = field(default_factory=list)
    unity_editor_path: str = ""
    status_push_interval_seconds: float = 2.5
    selected_project_path: str = ""
    unity_host: str = "127.0.0.1"
    unity_port: int = 0
    unity_instance: str = ""
    project_selection_generation: int = 0
    pending_agent_project_selection: tuple[str, int] | None = None


DASHBOARD_STATE: DashboardState | None = None
PROJECT_SNAPSHOT_SELECTION: ProjectSnapshotSelectionService
_PROJECT_SELECTION_LOCK = RLock()


def load_initial_dashboard_state(settings_path: Path, settings: Any, raw: dict[str, Any]) -> DashboardState:
    raw_dashboard_settings = raw.get("dashboard")
    dashboard_settings = raw_dashboard_settings if isinstance(raw_dashboard_settings, dict) else {}

    raw_project_roots = dashboard_settings.get("project_roots", [])
    project_roots: list[Path] = []
    if isinstance(raw_project_roots, list):
        for value in raw_project_roots:
            if not isinstance(value, str) or not value.strip():
                continue
            try:
                project_roots.append(Path(value))
            except (OSError, ValueError):
                continue
    raw_unity_editor_path = dashboard_settings.get("unity_editor_path", "")
    unity_editor_path = str(raw_unity_editor_path).strip() if isinstance(raw_unity_editor_path, (str, Path)) else ""
    try:
        status_push_interval_seconds = float(dashboard_settings.get("status_push_interval_seconds", 2.5))
    except (TypeError, ValueError):
        status_push_interval_seconds = 2.5
    if not math.isfinite(status_push_interval_seconds) or not 0.25 <= status_push_interval_seconds <= 300:
        status_push_interval_seconds = 2.5

    selected_project_path = PROJECT_SNAPSHOT_SELECTION.load_persisted_selected_project_path()
    unity_instance = Path(selected_project_path).name if selected_project_path else settings.unity_mcp_instance

    return DashboardState(
        settings_path=settings_path,
        project_roots=project_roots,
        unity_editor_path=unity_editor_path,
        status_push_interval_seconds=status_push_interval_seconds,
        selected_project_path=selected_project_path,
        unity_host=settings.unity_mcp_host,
        unity_port=settings.unity_mcp_port,
        unity_instance=unity_instance,
    )


def selected_project_path_or(project_path: str | None = None) -> str:
    value = str(project_path or "").strip()
    if value:
        return value
    return DASHBOARD_STATE.selected_project_path if DASHBOARD_STATE else ""


@contextmanager
def removing_project_selection(project_path: str) -> Iterator[Path]:
    """Preserve the removal transaction's selection lock and clear its live binding on commit."""
    key = normalize_path_string(project_path).casefold()
    with _PROJECT_SELECTION_LOCK:
        yield PROJECT_SNAPSHOT_SELECTION.selection_path
        if normalize_path_string(DASHBOARD_STATE.selected_project_path).casefold() == key:
            DASHBOARD_STATE.selected_project_path = ""
            DASHBOARD_STATE.unity_instance = ""
        pending = DASHBOARD_STATE.pending_agent_project_selection
        if pending and pending[0] == key:
            DASHBOARD_STATE.pending_agent_project_selection = None


def sync_dashboard_project_selection(project_path: str) -> tuple[str, str, bool]:
    with _PROJECT_SELECTION_LOCK:
        previous_path = DASHBOARD_STATE.selected_project_path
        selected_path = PROJECT_SNAPSHOT_SELECTION.canonical_selected_project_path(project_path)
        persisted_path = PROJECT_SNAPSHOT_SELECTION.load_persisted_selected_project_path()
        selected_key = normalize_path_string(selected_path).casefold()
        changed = any(normalize_path_string(path).casefold() != selected_key for path in (previous_path, persisted_path))
        if changed or not selected_path:
            selected_path = PROJECT_SNAPSHOT_SELECTION.persist_selected_project_path(selected_path)
        DASHBOARD_STATE.selected_project_path = selected_path
        DASHBOARD_STATE.unity_instance = Path(selected_path).name if selected_path else ""
        DASHBOARD_STATE.project_selection_generation += 1
        DASHBOARD_STATE.pending_agent_project_selection = None
        return selected_path, previous_path, changed


def select_project_lifecycle_sync(params: dict[str, Any]) -> dict[str, Any]:
    values = ensure_dict(params or {})
    raw_project_path = str(
        values.get("projectPath")
        or values.get("project_path")
        or values.get("projectRoot")
        or values.get("project_root")
        or ""
    ).strip()
    if not raw_project_path:
        raise AgentGatewayError("projectPath is required.", status_code=400)

    try:
        selected_path, previous_path, changed = sync_dashboard_project_selection(raw_project_path)
    except ValueError as exc:
        raise AgentGatewayError(str(exc), status_code=400) from exc
    except OSError as exc:
        raise AgentGatewayError(f"Unable to persist the selected Unity project: {exc}", status_code=500) from exc

    PROJECT_SNAPSHOT_SELECTION.schedule_project_snapshot_refresh(force=True)
    return {
        "ok": True,
        "schema": "vrcforge.project_select_result.v1",
        "action": "select_project",
        "projectPath": selected_path,
        "previousProjectPath": previous_path,
        "unityInstance": Path(selected_path).name,
        "mutationStarted": changed,
        "committed": True,
        "commitState": "complete",
        "readbackVerified": True,
    }


def begin_agent_project_open() -> int:
    with _PROJECT_SELECTION_LOCK:
        DASHBOARD_STATE.project_selection_generation += 1
        DASHBOARD_STATE.pending_agent_project_selection = None
        return DASHBOARD_STATE.project_selection_generation


def record_agent_project_open(generation: int, project_path: str, process_id: int) -> None:
    project_key = normalize_path_string(project_path).casefold()
    with _PROJECT_SELECTION_LOCK:
        if generation == DASHBOARD_STATE.project_selection_generation:
            DASHBOARD_STATE.pending_agent_project_selection = (project_key, process_id)


def confirm_agent_project_selection(project_path: str, process_id: int) -> tuple[str, str, bool] | None:
    project_key = normalize_path_string(project_path).casefold()
    with _PROJECT_SELECTION_LOCK:
        if DASHBOARD_STATE.pending_agent_project_selection == (project_key, process_id):
            return sync_dashboard_project_selection(project_path)
    return None


async def update_selection(
    project_path: str | None, settings_path: str, unity_host: str | None,
    unity_port: int | None, unity_instance: str | None,
) -> None:
    if project_path is not None:
        await asyncio.to_thread(sync_dashboard_project_selection, project_path)
    DASHBOARD_STATE.settings_path = resolve_local_path(settings_path)
    if unity_host is not None:
        DASHBOARD_STATE.unity_host = unity_host.strip() or DASHBOARD_STATE.unity_host
    if unity_port is not None:
        DASHBOARD_STATE.unity_port = int(unity_port)
    if unity_instance is not None:
        DASHBOARD_STATE.unity_instance = unity_instance.strip()


def serialize_dashboard_state(config_path: Path, runtime: Any) -> dict[str, Any]:
    return {
        "settingsPath": str(DASHBOARD_STATE.settings_path),
        "configPath": str(config_path),
        "selectedProjectPath": DASHBOARD_STATE.selected_project_path,
        "unityHost": DASHBOARD_STATE.unity_host,
        "unityPort": DASHBOARD_STATE.unity_port,
        "unityInstance": DASHBOARD_STATE.unity_instance,
        "unityEditorPath": DASHBOARD_STATE.unity_editor_path,
        "statusPushIntervalSeconds": DASHBOARD_STATE.status_push_interval_seconds,
        "currentAvatarName": runtime.current_avatar_name,
        "currentAvatarPath": runtime.current_avatar_path,
        "latestScreenshotUrl": runtime.latest_screenshot_url,
    }
