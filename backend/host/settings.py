"""Initialize the host's data roots and rebind Gateway storage under its owner lock."""
from __future__ import annotations

from pathlib import Path

import vrcforge_runtime_paths as runtime_paths
from agent_native_history_store import NativeHistoryStore
from agent_scan_result_store import ScanResultStore
from backend.unity import parameters as unity_parameters, results as unity_results
from backend.unity import shaders as unity_shaders, tuning as avatar_tuning
from backend.workspace import selection as workspace_selection
from runtime_settings_safety import load_runtime_settings_safely, read_runtime_settings_document_safely
from vrchat_blendshape_agent import load_settings


def configure_dashboard_paths() -> tuple[Path, Path, Path, Path]:
    runtime_paths.activate_pending_data_root()
    dashboard_dir = runtime_paths.resolve_runtime_path("VRCFORGE_DASHBOARD_DIR", runtime_paths.ROOT_DIR / "dashboard")
    log_dir = runtime_paths.resolve_runtime_path("VRCFORGE_LOG_DIR", runtime_paths.DATA_DIR / "logs")
    artifacts_dir = runtime_paths.resolve_runtime_path("VRCFORGE_ARTIFACTS_DIR", runtime_paths.DATA_DIR / "artifacts")
    unity_results.DASHBOARD_ARTIFACTS_DIR = artifacts_dir / "dashboard"
    unity_parameters.PARAMETER_SNAPSHOT_DIR = unity_results.DASHBOARD_ARTIFACTS_DIR / "parameter_snapshots"
    unity_shaders.SHADER_TUNING_HISTORY_PATH = unity_results.DASHBOARD_ARTIFACTS_DIR / "shader_tuning_history.json"
    unity_shaders.SHADER_TUNING_PRESETS_PATH = unity_results.DASHBOARD_ARTIFACTS_DIR / "shader_tuning_presets.json"
    unity_shaders.SHADER_TUNING_LOCKS_PATH = unity_results.DASHBOARD_ARTIFACTS_DIR / "shader_tuning_locks.json"
    avatar_tuning.TUNING_HISTORY_PATH = unity_results.DASHBOARD_ARTIFACTS_DIR / "tuning_history.json"
    avatar_tuning.TUNING_PRESETS_PATH = unity_results.DASHBOARD_ARTIFACTS_DIR / "tuning_presets.json"
    avatar_tuning.TUNING_LOCKS_PATH = unity_results.DASHBOARD_ARTIFACTS_DIR / "tuning_locks.json"
    config_path = runtime_paths.resolve_runtime_path("VRCFORGE_CONFIG_PATH", runtime_paths.CONFIG_DIR / "config.json")
    return dashboard_dir, log_dir, artifacts_dir, config_path


def configure_paths(gateway, config_path: Path, audit_dir: Path) -> None:
    with gateway._lock:
        gateway.external_config.path = config_path
        gateway.audit.path = audit_dir / "approvals.jsonl"
        gateway.progress.log_path = audit_dir / "agent-progress.jsonl"
        gateway.tool_results.scan_store = ScanResultStore(audit_dir / "scan-results", gateway._lock)
        gateway._approvals.clear()
        gateway._runtime_session_state.configure_native_store(NativeHistoryStore(audit_dir / "native-history"))
        gateway._desktop.configure_paths(audit_dir)


def initial_workspace_selection(configuration) -> workspace_selection.DashboardState:
    settings_path = runtime_paths.RUNTIME_SETTINGS_PATH
    settings = load_runtime_settings_safely(
        settings_path,
        llm_override=configuration.serialize_api_config(include_secret=True, include_context_window=False),
        loader=load_settings,
    )
    return workspace_selection.load_initial_dashboard_state(
        settings_path, settings, read_runtime_settings_document_safely(settings_path),
    )
