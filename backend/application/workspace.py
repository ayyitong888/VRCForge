"""Compose workspace health, desktop bootstrap and runtime snapshots from their domain owners."""

from __future__ import annotations

from backend.providers.configuration import dashboard_profile

import asyncio
import copy
import json
import logging
import os
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any

import vrcforge_runtime_paths as runtime_paths
import workspace_diff_service
from backend.common.values import normalize_path_string
from backend.external.config import roslyn_available
from backend.sessions import timeline as run_timeline
from backend.unity import tuning as avatar_tuning
from backend.workspace import projects, readiness, selection as workspace_selection
from chat_display_projection import display_approval
from runtime_error_schema import runtime_error_from_exception
from runtime_settings_safety import load_runtime_settings_safely
from vrchat_blendshape_agent import DEFAULT_MVP_EXPORT_PATH, Settings, load_settings
from workspace_diff_service import WORKSPACE_DIFF_PATCH_MAX_CHARS, parse_workspace_numstat, run_workspace_git

if TYPE_CHECKING:
    from agent_question_service import AgentQuestionService
    from backend.approval.settings import AdvancedSettings
    from backend.approval.transactions import AgentApprovalTransactionService
    from backend.external.config import ExternalConfigStore
    from backend.memory.store import AcceptedMemory
    from backend.providers.configuration_service import ProviderConfigurationService
    from backend.sessions.runs import AgentRuntimeRunLedger
    from backend.tasks.goals import AgentGoalService
    from backend.tasks.progress import AgentProgressDomain
    from desktop_computer_use_service import DesktopComputerUseService
    from unity_status_service import UnityStatusService


_SNAPSHOT_DIFF_LOCK = Lock()
_SNAPSHOT_DIFFS: dict[tuple[str, bool], tuple[float, dict[str, Any]]] = {}
_RUNTIME_SNAPSHOT_SCHEMA = "vrcforge.desktop_runtime_snapshot.v1"
_LOGGER = logging.getLogger(__name__)


def build_workspace_diff_summary(root: str = "", include_patch: bool = False) -> dict[str, Any]:
    return workspace_diff_service.build_workspace_diff_summary(
        root,
        include_patch,
        default_root=runtime_paths.ROOT_DIR,
        git_runner=run_workspace_git,
        numstat_parser=parse_workspace_numstat,
        patch_max_chars=WORKSPACE_DIFF_PATCH_MAX_CHARS,
    )


def _snapshot_workspace_diff(root: str, include_patch: bool) -> dict[str, Any]:
    path = Path(root).expanduser() if root.strip() else runtime_paths.ROOT_DIR
    key = (os.path.normcase(os.path.abspath(path)), include_patch)
    with _SNAPSHOT_DIFF_LOCK:
        cached = _SNAPSHOT_DIFFS.get(key)
        if cached is not None and time.monotonic() < cached[0]:
            return cached[1]
    result = build_workspace_diff_summary(root, include_patch=include_patch)
    with _SNAPSHOT_DIFF_LOCK:
        _SNAPSHOT_DIFFS.pop(key, None)
        _SNAPSHOT_DIFFS[key] = (time.monotonic() + 5.0, result)
        if len(_SNAPSHOT_DIFFS) > 32:
            _SNAPSHOT_DIFFS.pop(next(iter(_SNAPSHOT_DIFFS)))
    return result


def health_component(status: str, message: str, detail: Any = "") -> dict[str, Any]:
    if status not in {"ok", "warning", "error", "unknown"}:
        status = "unknown"
    return {
        "status": status,
        "message": message,
        "detail": detail,
    }


def probe_directory_write(directory: Path) -> tuple[bool, str]:
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe_path = directory / ".vrcforge_write_probe"
        probe_path.write_text("ok", encoding="utf-8")
        probe_path.unlink(missing_ok=True)
        return True, ""
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


def load_manifest_payload(manifest_path: Path) -> dict[str, Any] | None:
    if not manifest_path.exists():
        return None
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


@dataclass
class WorkspaceSnapshots:
    version: str
    auth_required: Callable[[], bool]
    config_path: Path
    log_dir: Path
    artifacts_dir: Path
    dashboard_dir: Path
    log_retention: timedelta
    providers: ProviderConfigurationService
    unity: UnityStatusService
    agent_manifest: Callable[[], dict[str, Any]]
    agent_health: Callable[[], dict[str, Any]]
    external_activity: Callable[[], dict[str, Any]]
    external_confirmations: Callable[[], list[dict[str, Any]]]
    public_base_url: str
    external_config: ExternalConfigStore
    approvals: AgentApprovalTransactionService
    settings: AdvancedSettings
    runs: AgentRuntimeRunLedger
    desktop: DesktopComputerUseService
    goals: AgentGoalService
    progress: AgentProgressDomain
    questions: AgentQuestionService
    memory: AcceptedMemory
    memory_review_summary: Callable[[str], dict[str, Any]]
    _runtime_views: OrderedDict[tuple[str, str, bool], tuple[dict[str, Any], bool]] = field(
        default_factory=OrderedDict, init=False, repr=False,
    )
    _runtime_refreshes: dict[tuple[str, str, bool], asyncio.Task[None]] = field(
        default_factory=dict, init=False, repr=False,
    )

    async def read_runtime_view(self, session_id: str, project_root: str, include_patch: bool) -> dict[str, Any]:
        """Read a published view, with at most one refresh in flight per scope."""
        scope = (session_id, project_root, include_patch)
        current, ready = self._runtime_views.get(scope, (None, False))
        if ready:
            self._runtime_views[scope] = (current, False)
            return current
        if scope not in self._runtime_refreshes:
            self._runtime_refreshes[scope] = asyncio.create_task(self._refresh_runtime_view(scope))
        return {**(current or {"ok": True, "schema": _RUNTIME_SNAPSHOT_SCHEMA}), "refreshing": True}

    async def _refresh_runtime_view(self, scope: tuple[str, str, bool]) -> None:
        try:
            try:
                view = await asyncio.to_thread(self.runtime_snapshot, *scope)
            except Exception:
                _LOGGER.exception("Could not refresh the desktop runtime snapshot")
                view = {"ok": False, "schema": _RUNTIME_SNAPSHOT_SCHEMA, "error": "Could not refresh the runtime snapshot."}
            self._runtime_views[scope] = (view, True)
            self._runtime_views.move_to_end(scope)
            if len(self._runtime_views) > 32:
                self._runtime_views.popitem(last=False)
        finally:
            self._runtime_refreshes.pop(scope, None)

    async def refresh_unity_readiness(
        self, project_root: Path | None, broadcast: Callable[[str, dict[str, Any]], Awaitable[None]],
    ) -> dict[str, Any]:
        if project_root is not None:
            return await asyncio.to_thread(self.build_scoped_unity_readiness, project_root)

        snapshot = await asyncio.to_thread(self.unity.build_unity_status_snapshot)
        fingerprint = json.dumps(snapshot, ensure_ascii=False, sort_keys=True)
        readiness.CURRENT_UNITY_STATUS = snapshot
        readiness.LAST_STATUS_FINGERPRINT = fingerprint
        readiness.LAST_STATUS_CONNECTED = bool(snapshot.get("connected"))
        await broadcast("unity_status", snapshot)
        health = await asyncio.to_thread(self.build_bootstrap_app_health, refresh_projects=False)
        return {
            "ok": True,
            "schema": "vrcforge.unity_readiness_refresh.v1",
            "unityStatus": snapshot,
            "health": health,
        }

    def build_scoped_unity_readiness(self, project_root: Path) -> dict[str, Any]:
        snapshot = self.unity.build_unity_status_snapshot(project_root=project_root)
        valid_project = projects.is_unity_project_path(project_root)
        core_installed = snapshot["connected"] or bool(snapshot.get("unityMcpPackageVersion"))
        return {
            "ok": True,
            "schema": "vrcforge.unity_readiness_refresh.v1",
            "projectPath": str(project_root),
            "components": {
                "selectedUnityProject": health_component(
                    "ok" if valid_project else "error",
                    "Selected Unity project root is valid." if valid_project else "Selected Unity project is missing required files.",
                    {"path": str(project_root)},
                ),
                "mcpPackageConfigured": health_component(
                    "ok" if core_installed else "error" if valid_project else "unknown",
                    "VRCForge MCP Core is bundled with the plugin." if core_installed
                    else "VRCForge MCP Core is missing from the plugin install." if valid_project
                    else "VRCForge MCP Core status is unknown until a project is selected.",
                ),
                **self.build_bootstrap_unity_connection_components(snapshot),
            },
        }

    def build_public_health_payload(self) -> dict[str, Any]:
        return {
            "ok": True,
            "schema": "vrcforge.public_health.v1",
            "version": self.version,
            "portableMode": runtime_paths.PORTABLE_MODE,
            "authRequired": self.auth_required(),
        }

    def build_full_health_payload(self, project_path: str | None = None) -> dict[str, Any]:
        settings = load_runtime_settings_safely(
            runtime_paths.RUNTIME_SETTINGS_PATH,
            llm_override=self.providers.serialize_api_config(include_secret=True),
            loader=load_settings,
        )
        selected_path = workspace_selection.DASHBOARD_STATE.selected_project_path if project_path is None else project_path
        unity_status = readiness.CURRENT_UNITY_STATUS if project_path is None else None
        if not unity_status or normalize_path_string(str(unity_status.get("projectPath") or "")).casefold() != normalize_path_string(selected_path).casefold():
            unity_status = (
                self.unity.build_unity_status_snapshot(settings, project_root=Path(selected_path)) if selected_path
                else self.unity.build_vrcforge_mcp_core_unavailable_status(
                    None, "No Unity project is selected.", cause_code="unity_project_not_selected",
                )
            )
        components = self.build_health_components(settings, selected_project_path=selected_path, unity_status_override=unity_status)
        return {
            "ok": not any(component["status"] == "error" for component in components.values()),
            "version": self.version,
            "portableMode": runtime_paths.PORTABLE_MODE,
            "projectRoot": str(runtime_paths.ROOT_DIR),
            "settingsPath": str(runtime_paths.RUNTIME_SETTINGS_PATH),
            "configPath": str(self.config_path),
            "paths": {
                "programDir": str(runtime_paths.ROOT_DIR),
                "userDataDir": str(runtime_paths.USER_DATA_DIR),
                "configDir": str(runtime_paths.CONFIG_DIR),
                "logsDir": str(self.log_dir),
                "artifactsDir": str(self.artifacts_dir),
                "dashboardDir": str(self.dashboard_dir),
            },
            "components": components,
            "defaults": {
                "provider": settings.llm_provider,
                "model": settings.llm_model,
                "baseUrl": settings.llm_base_url,
                "sourceMode": "unity_live_export",
                "exportJson": str(DEFAULT_MVP_EXPORT_PATH),
                "planJson": "",
                "mockExecute": False,
                "minConfidence": settings.min_confidence,
                "unityHost": workspace_selection.DASHBOARD_STATE.unity_host,
                "unityPort": workspace_selection.DASHBOARD_STATE.unity_port,
                "unityInstance": workspace_selection.DASHBOARD_STATE.unity_instance,
            },
            "state": workspace_selection.serialize_dashboard_state(self.config_path, avatar_tuning.DASHBOARD_RUNTIME),
            "apiConfig": self.providers.serialize_api_config(include_secret=False),
            "projects": workspace_selection.PROJECT_SNAPSHOT_SELECTION.project_snapshot_payload(use_cache=True, refresh_async=False),
            "logRetentionHours": int(self.log_retention.total_seconds() // 3600),
            "unityStatus": unity_status,
        }

    def build_agentic_app_bootstrap_payload(
        self,
        *,
        refresh_projects: bool = False,
        defer_agent_catalog: bool = False,
        include_continuations: bool = True,
    ) -> dict[str, Any]:
        approval_snapshot = self.safe_approval_snapshot()
        approvals = [display_approval(row) for row in approval_snapshot["approvals"]]
        agent_manifest = None if defer_agent_catalog else self.safe_agent_manifest()
        agent_health = (
            self.safe_startup_agent_health(
                approvals,
                approvals_ok=bool(approval_snapshot["state"].get("ok")),
                approvals_error=str(approval_snapshot["state"].get("error") or ""),
            )
            if defer_agent_catalog
            else self.safe_agent_health()
        )
        api_config = self.providers.serialize_app_api_config()
        payload = {
            "ok": True,
            "app": {
                "name": "VRCForge",
                "version": self.version,
                "surface": "tauri-agentic-desktop",
                "browserRequired": False,
                "legacyDashboardDebugOnly": True,
            },
            "health": self.build_bootstrap_app_health(
                refresh_projects=refresh_projects,
                agent_health=agent_health,
                agent_manifest=agent_manifest,
                api_config=api_config,
            ),
            "apiConfig": api_config,
            "visionConfig": self.providers.serialize_app_vision_config(),
            "permission": self.safe_permission_state(),
            "advancedSettings": self.settings.advanced_settings_state(),
            # Pending writes form one App-wide inbox. Each decision still rechecks
            # the approval's own exact projectRoot before execution.
            "approvals": approvals,
            "approvalsState": approval_snapshot["state"],
            "externalMcpConfirmations": self.external_confirmations(),
        }
        if include_continuations:
            payload["runtimeContinuations"] = [
                run_timeline._desktop_turn(turn) for turn in self.runs.list_runtime_continuations(limit=64)
            ]
        if defer_agent_catalog:
            payload["agentCatalogDeferred"] = True
        else:
            payload["agentManifest"] = agent_manifest
            payload["agentHealth"] = agent_health
        return payload

    def runtime_snapshot(
        self,
        session_id: str = "",
        project_root: str = "",
        include_patch: bool = False,
    ) -> dict[str, Any]:
        scoped_ledgers = bool(str(session_id or "").strip() or str(project_root or "").strip())
        workspace_diff = _snapshot_workspace_diff(project_root, include_patch)
        if scoped_ledgers:
            runs = self.runs.list_runs(limit=40, session_id=session_id, project_root=project_root, include_details=False)
            desktop_actions = self.desktop.list_desktop_actions(limit=8, session_id=session_id, project_root=project_root)
            goals = self.goals.list_agent_goals(limit=8, session_id=session_id, project_root=project_root)
            progress = self.progress.list(limit=12, session_id=session_id, project_root=project_root)
            questions = self.questions.list(
                limit=6, session_id=session_id, project_root=project_root, include_answered=True, keep_active=True,
            )
            memory = self.memory.list(limit=8, project_root=project_root)
        else:
            runs = {"ok": True, "schema": "vrcforge.runtime_runs.v1", "runs": [], "events": [], "count": 0}
            desktop_actions = {"ok": True, "schema": "vrcforge.desktop_actions.v1", "actions": [], "count": 0}
            goals = {"ok": True, "schema": "vrcforge.agent_goals.v1", "goals": [], "count": 0}
            progress = {"ok": True, "schema": "vrcforge.agent_progress.v1", "items": [], "count": 0}
            questions = {"ok": True, "schema": "vrcforge.agent_questions.v1", "questions": [], "count": 0}
            memory = {"ok": True, "schema": "vrcforge.agent_memory_list.v1", "memories": [], "count": 0}
        memory_review_summary = self.memory_review_summary(project_root)
        approval_items = [display_approval(row) for row in self.approvals.list_approvals()]
        return {
            "ok": True,
            "schema": _RUNTIME_SNAPSHOT_SCHEMA,
            "workspaceDiff": workspace_diff,
            # Approvals form one App-wide inbox. Their own projectRoot travels with
            # each item and is rechecked on every decision, so switching chats must
            # not hide a pending write or change its execution scope.
            "approvals": {"approvals": approval_items, "count": len(approval_items)},
            "runs": runs,
            "desktopActions": desktop_actions,
            "activeDesktopActions": self.desktop.list_active_desktop_actions(limit=8),
            "desktopBridge": self.desktop.desktop_bridge_status(),
            "goals": goals,
            "progress": progress,
            "questions": questions,
            "memory": memory,
            "memoryReview": memory_review_summary,
        }

    def build_agentic_app_health(self, project_path: str | None = None) -> dict[str, Any]:
        try:
            payload = copy.deepcopy(self.build_full_health_payload() if project_path is None else self.build_full_health_payload(project_path))
        except Exception as exc:  # noqa: BLE001 - first-run desktop must still open as a normal agent.
            message = str(exc)
            return {
                "ok": False,
                "version": self.version,
                "portableMode": runtime_paths.PORTABLE_MODE,
                "projectRoot": str(runtime_paths.ROOT_DIR),
                "settingsPath": str(runtime_paths.RUNTIME_SETTINGS_PATH),
                "configPath": str(self.config_path),
                "paths": {
                    "programDir": str(runtime_paths.ROOT_DIR),
                    "userDataDir": str(runtime_paths.USER_DATA_DIR),
                    "configDir": str(runtime_paths.CONFIG_DIR),
                    "logsDir": str(self.log_dir),
                    "artifactsDir": str(self.artifacts_dir),
                    "dashboardDir": str(self.dashboard_dir),
                },
                "components": {
                    "backend": health_component(
                        "ok",
                        "Backend process is responding.",
                        {"version": self.version, "programDir": str(runtime_paths.ROOT_DIR), "portableMode": runtime_paths.PORTABLE_MODE},
                    ),
                    "startupDegraded": health_component(
                        "warning",
                        "Startup diagnostics failed; VRCForge is running in normal agent mode.",
                        message,
                    ),
                },
                "defaults": {},
                "state": workspace_selection.serialize_dashboard_state(self.config_path, avatar_tuning.DASHBOARD_RUNTIME),
                "projects": {
                    "selectedProjectPath": workspace_selection.DASHBOARD_STATE.selected_project_path,
                    "unityEditorPath": workspace_selection.DASHBOARD_STATE.unity_editor_path,
                    "projects": [],
                    "warning": message,
                },
                "logRetentionHours": int(self.log_retention.total_seconds() // 3600),
                "unityStatus": readiness.CURRENT_UNITY_STATUS,
            }
        payload.pop("apiConfig", None)
        payload["dataRootNeedsReview"] = runtime_paths.data_root_split() is not None
        return payload

    def build_bootstrap_unity_connection_components(self, unity_status: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
        components: dict[str, dict[str, Any]] = {}
        if isinstance(unity_status, dict):
            connected = bool(unity_status.get("connected"))
            core_version_matched = bool(unity_status.get("coreVersionMatched"))
            dependency_preflight = unity_status.get("dependencyPreflight")
            dependency_blocked = (
                not connected
                and isinstance(dependency_preflight, dict)
                and dependency_preflight.get("status") == "error"
            )
            bridge_message = (
                str(dependency_preflight.get("message") or "Unity project dependencies are missing.")
                if dependency_blocked
                else "Unity MCP bridge is reachable." if connected else "Unity MCP bridge is not reachable."
            )
            components["unityMcpBridgeReachable"] = health_component(
                "error" if dependency_blocked else "ok" if connected else "warning",
                bridge_message,
                unity_status if connected else unity_status.get("error") or unity_status,
            )
            components["unityMcpInstance"] = health_component(
                "ok" if unity_status.get("unityInstanceRegistered") else "warning",
                "Unity instance is registered with MCP." if unity_status.get("unityInstanceRegistered") else "Selected Unity project is not connected.",
                {
                    "activeInstance": unity_status.get("activeInstance"),
                    "activeInstanceCount": unity_status.get("activeInstanceCount"),
                    "selectedInstanceMatched": unity_status.get("selectedInstanceMatched"),
                },
            )
            unity_readiness = unity_status.get("readiness") if isinstance(unity_status.get("readiness"), dict) else self.unity.readiness(unity_status)
            components["vrcForgeUnityTools"] = health_component(
                "ok" if unity_readiness.get("ready") is True else "warning",
                "VRCForge Unity tools are ready."
                if unity_readiness.get("ready") is True
                else "VRCForge Unity tools are not ready.",
                {
                    "coreVersion": unity_status.get("coreVersion"),
                    "coreVersionMatched": core_version_matched,
                    "readiness": unity_readiness,
                    "vrcForgeToolsCount": (unity_status.get("tools") or {}).get("vrcForgeToolsCount"),
                    "dependencyPreflight": dependency_preflight,
                    "inspectionMode": (unity_status.get("tools") or {}).get("inspectionMode"),
                },
            )
        else:
            components["unityMcpBridgeReachable"] = health_component("unknown", "Unity MCP bridge status is refreshing.", "")
            components["unityMcpInstance"] = health_component("unknown", "Unity instance status is refreshing.", "")
            components["vrcForgeUnityTools"] = health_component("unknown", "VRCForge Unity tool status is refreshing.", "")
        return components

    def build_bootstrap_app_health(
        self,
        *,
        refresh_projects: bool = False,
        agent_health: dict[str, Any] | None = None,
        agent_manifest: dict[str, Any] | None = None,
        api_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if api_config is None:
            api_config = self.providers.serialize_app_api_config()
        agent_health = agent_health if agent_health is not None else self.safe_agent_health()
        unity_status = readiness.CURRENT_UNITY_STATUS
        if unity_status and normalize_path_string(str(unity_status.get("projectPath") or "")).casefold() != normalize_path_string(workspace_selection.DASHBOARD_STATE.selected_project_path).casefold():
            unity_status = None
        projects = workspace_selection.PROJECT_SNAPSHOT_SELECTION.bootstrap_project_snapshot_payload() if refresh_projects else workspace_selection.PROJECT_SNAPSHOT_SELECTION.project_snapshot_payload(use_cache=True, refresh_async=False)
        dashboard_index = self.dashboard_dir / "index.html"
        components: dict[str, dict[str, Any]] = {
            "backend": health_component(
                "ok",
                "Backend process is responding.",
                {"version": self.version, "programDir": str(runtime_paths.ROOT_DIR), "portableMode": runtime_paths.PORTABLE_MODE},
            ),
            "dashboardFiles": health_component(
                "ok" if dashboard_index.exists() else "error",
                "Dashboard files are present." if dashboard_index.exists() else "Dashboard index.html is missing.",
                {"index": str(dashboard_index), "dashboardUrl": "http://127.0.0.1:8757/"},
            ),
            "configReadWrite": health_component(
                "ok" if runtime_paths.CONFIG_DIR.exists() and runtime_paths.RUNTIME_SETTINGS_PATH.exists() else "warning",
                "Config path is available." if runtime_paths.CONFIG_DIR.exists() else "Config directory is not initialized yet.",
                {"directory": str(runtime_paths.CONFIG_DIR), "settingsPath": str(runtime_paths.RUNTIME_SETTINGS_PATH)},
            ),
            "logsWrite": health_component("unknown", "Log write diagnostics are refreshing.", {"directory": str(self.log_dir)}),
            "artifactsWrite": health_component("unknown", "Artifact write diagnostics are refreshing.", {"directory": str(self.artifacts_dir)}),
            "selectedUnityProject": health_component(
                "unknown" if workspace_selection.DASHBOARD_STATE.selected_project_path else "warning",
                "Selected Unity project diagnostics are refreshing." if workspace_selection.DASHBOARD_STATE.selected_project_path else "No Unity project selected.",
                {"path": workspace_selection.DASHBOARD_STATE.selected_project_path},
            ),
            "unityPluginInstalled": health_component("unknown", "Unity plugin status is refreshing.", ""),
            "mcpPackageConfigured": health_component("unknown", "VRCForge MCP Core status is refreshing.", ""),
            "providerConfigPresent": health_component(
                "ok" if api_config.get("configured") is True else "warning",
                "Provider configuration is present." if api_config.get("configured") is True else f"{api_config.get('providerLabel') or api_config.get('provider') or 'Provider'} API key is not configured.",
                {"provider": api_config.get("provider"), "model": api_config.get("model")},
            ),
            "agentGateway": health_component(
                "error"
                if agent_health.get("ok") is False or (agent_manifest is not None and agent_manifest.get("ok") is False)
                else "ok"
                if agent_health.get("enabled")
                else "warning",
                "Agent Gateway status could not be loaded."
                if agent_health.get("ok") is False
                else "Agent catalog could not be loaded."
                if agent_manifest is not None and agent_manifest.get("ok") is False
                else "Agent Gateway is enabled."
                if agent_health.get("enabled")
                else "Agent Gateway is disabled until enabled in the Launcher.",
                {
                    "mcpUrl": agent_health.get("mcpUrl"),
                    "restUrl": agent_health.get("restUrl"),
                    "pendingApprovalCount": agent_health.get("pendingApprovalCount"),
                    "allowRoslynAdvanced": agent_health.get("allowRoslynAdvanced"),
                    "error": agent_health.get("error") or (agent_manifest or {}).get("error"),
                },
            ),
            "externalAgentConnection": self.build_external_agent_connection_component(),
        }
        components.update(self.build_bootstrap_unity_connection_components(unity_status))

        return {
            "ok": not any(component["status"] == "error" for component in components.values()),
            "schema": "vrcforge.bootstrap_health.v1",
            "deferredDiagnostics": True,
            "dataRootNeedsReview": runtime_paths.data_root_split() is not None,
            "version": self.version,
            "portableMode": runtime_paths.PORTABLE_MODE,
            "projectRoot": str(runtime_paths.ROOT_DIR),
            "settingsPath": str(runtime_paths.RUNTIME_SETTINGS_PATH),
            "configPath": str(self.config_path),
            "paths": {
                "programDir": str(runtime_paths.ROOT_DIR),
                "userDataDir": str(runtime_paths.USER_DATA_DIR),
                "configDir": str(runtime_paths.CONFIG_DIR),
                "logsDir": str(self.log_dir),
                "artifactsDir": str(self.artifacts_dir),
                "dashboardDir": str(self.dashboard_dir),
            },
            "components": components,
            "defaults": {
                "provider": api_config.get("provider"),
                "model": api_config.get("model"),
                "baseUrl": api_config.get("base_url"),
                "sourceMode": "unity_live_export",
                "exportJson": str(DEFAULT_MVP_EXPORT_PATH),
                "planJson": "",
                "mockExecute": False,
                "minConfidence": 0.65,
                "unityHost": workspace_selection.DASHBOARD_STATE.unity_host,
                "unityPort": workspace_selection.DASHBOARD_STATE.unity_port,
                "unityInstance": workspace_selection.DASHBOARD_STATE.unity_instance,
            },
            "state": workspace_selection.serialize_dashboard_state(self.config_path, avatar_tuning.DASHBOARD_RUNTIME),
            "projects": projects,
            "logRetentionHours": int(self.log_retention.total_seconds() // 3600),
            "unityStatus": unity_status,
        }

    def safe_agent_manifest(self) -> dict[str, Any]:
        try:
            return self.agent_manifest()
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "schema": "vrcforge.agent-gateway.v1",
                "tools": [],
                "toolCount": 0,
                "skills": [],
                "writeTargets": [],
                "error": str(exc),
            }

    def safe_agent_health(self) -> dict[str, Any]:
        try:
            return self.agent_health()
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "enabled": False,
                "pendingApprovalCount": 0,
                "allowRoslynAdvanced": False,
                "error": str(exc),
            }

    def safe_startup_agent_health(
        self,
        approvals: list[dict[str, Any]],
        *,
        approvals_ok: bool = True,
        approvals_error: str = "",
    ) -> dict[str, Any]:
        """Build the status-light subset without scanning tools or Skill storage."""

        try:
            config = self.external_config.ensure_config()
            pending_count = sum(1 for item in approvals if item.get("status") == "pending")
            return {
                "ok": approvals_ok,
                "runtimeAlive": True,
                "enabled": config.enabled,
                "requiresToken": config.require_token,
                "mcpUrl": f"{self.public_base_url}/mcp",
                "restUrl": f"{self.public_base_url}/api/agent",
                "pendingApprovalCount": pending_count if approvals_ok else None,
                "allowRoslynAdvanced": roslyn_available(config),
                **({"error": approvals_error or "Approval state could not be loaded."} if not approvals_ok else {}),
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "enabled": False,
                "pendingApprovalCount": 0,
                "allowRoslynAdvanced": False,
                "error": str(exc),
            }

    def safe_permission_state(self) -> dict[str, Any]:
        try:
            return self.approvals.permission_state()
        except Exception as exc:  # noqa: BLE001
            return {
                "executionMode": "approval",
                "allowRoslynAdvanced": False,
                "roslynFullAuto": False,
                "roslynRiskAcknowledged": False,
                "error": str(exc),
            }

    def safe_approval_snapshot(self, project_root: str = "") -> dict[str, Any]:
        try:
            return {
                "approvals": self.approvals.list_approvals(
                    include_expired=False,
                    project_root=project_root,
                ),
                "state": {"ok": True},
            }
        except Exception as exc:  # noqa: BLE001
            return {"approvals": [], "state": {"ok": False, "error": str(exc)}}

    def safe_approval_list(self, project_root: str = "") -> list[dict[str, Any]]:
        return self.safe_approval_snapshot(project_root)["approvals"]

    def build_external_agent_connection_component(self) -> dict[str, Any]:
        try:
            activity = self.external_activity()
        except Exception as exc:  # noqa: BLE001 - connection status must not block the desktop shell.
            return health_component(
                "unknown",
                "External Agent connection status is unavailable.",
                runtime_error_from_exception("external_agent_status_unavailable", exc),
            )
        if not activity.get("gatewayEnabled"):
            return health_component(
                "unknown",
                "External Agent access is off.",
                activity,
            )
        if activity.get("connected"):
            return health_component(
                "ok",
                "An authenticated external Agent is connected.",
                activity,
            )
        return health_component(
            "unknown",
            "External Agent access is ready; waiting for a connection.",
            activity,
        )

    def build_health_components(
        self,
        settings: Settings,
        *,
        selected_project_path: str | None = None,
        unity_status_override: dict[str, Any] | None = None,
    ) -> dict[str, dict[str, Any]]:
        selected_value = workspace_selection.DASHBOARD_STATE.selected_project_path if selected_project_path is None else selected_project_path
        selected_project = Path(selected_value) if selected_value else None
        manifest_path = selected_project / "Packages" / "manifest.json" if selected_project else None
        manifest_payload = load_manifest_payload(manifest_path) if manifest_path else None
        dependencies = manifest_payload.get("dependencies") if isinstance(manifest_payload, dict) else {}
        dependencies = dependencies if isinstance(dependencies, dict) else {}

        config_writable, config_error = probe_directory_write(runtime_paths.CONFIG_DIR)
        logs_writable, logs_error = probe_directory_write(self.log_dir)
        artifacts_writable, artifacts_error = probe_directory_write(self.artifacts_dir)

        dashboard_index = self.dashboard_dir / "index.html"
        dashboard_url = "http://127.0.0.1:8757/"
        components: dict[str, dict[str, Any]] = {
            "backend": health_component(
                "ok",
                "Backend process is responding.",
                {"version": self.version, "programDir": str(runtime_paths.ROOT_DIR), "portableMode": runtime_paths.PORTABLE_MODE},
            ),
            "dashboardFiles": health_component(
                "ok" if dashboard_index.exists() else "error",
                "Dashboard files are present." if dashboard_index.exists() else "Dashboard index.html is missing.",
                {"index": str(dashboard_index), "dashboardUrl": dashboard_url},
            ),
            "configReadWrite": health_component(
                "ok" if config_writable and runtime_paths.RUNTIME_SETTINGS_PATH.exists() else "warning" if config_writable else "error",
                "Config directory is writable." if config_writable else "Config directory is not writable.",
                {"directory": str(runtime_paths.CONFIG_DIR), "settingsPath": str(runtime_paths.RUNTIME_SETTINGS_PATH), "error": config_error},
            ),
            "logsWrite": health_component(
                "ok" if logs_writable else "error",
                "Logs directory is writable." if logs_writable else "Logs directory is not writable.",
                {"directory": str(self.log_dir), "error": logs_error},
            ),
            "artifactsWrite": health_component(
                "ok" if artifacts_writable else "error",
                "Artifacts directory is writable." if artifacts_writable else "Artifacts directory is not writable.",
                {"directory": str(self.artifacts_dir), "error": artifacts_error},
            ),
        }

        unity_status = (
            unity_status_override
            if unity_status_override is not None
            else readiness.CURRENT_UNITY_STATUS or self.unity.build_unity_status_snapshot(settings)
        )
        if selected_project is None:
            components["selectedUnityProject"] = health_component("warning", "No Unity project selected.", "")
            components["unityPluginInstalled"] = health_component("unknown", "Unity plugin status is unknown until a project is selected.", "")
            components["mcpPackageConfigured"] = health_component("unknown", "VRCForge MCP Core status is unknown until a project is selected.", "")
        else:
            required_paths = {
                "Assets": selected_project / "Assets",
                "Packages/manifest.json": selected_project / "Packages" / "manifest.json",
                "ProjectSettings/ProjectVersion.txt": selected_project / "ProjectSettings" / "ProjectVersion.txt",
            }
            missing = [label for label, path in required_paths.items() if not path.exists()]
            components["selectedUnityProject"] = health_component(
                "ok" if not missing else "error",
                "Selected Unity project root is valid." if not missing else "Selected Unity project is missing required files.",
                {"path": str(selected_project), "missing": missing},
            )

            plugin_path = selected_project / "Assets" / "VRCForge" / "Editor"
            components["unityPluginInstalled"] = health_component(
                "ok" if plugin_path.exists() else "error",
                "VRCForge Unity plugin is installed." if plugin_path.exists() else "VRCForge Unity plugin is missing.",
                str(plugin_path),
            )

            mcp_core_installed = unity_status.get("connected") or unity_status.get("unityMcpPackageVersion")
            components["mcpPackageConfigured"] = health_component(
                "ok" if mcp_core_installed else "error",
                "VRCForge MCP Core is bundled with the plugin."
                if mcp_core_installed
                else "VRCForge MCP Core is missing from the plugin install.",
                {"corePath": str(selected_project / "Assets" / "VRCForge" / "Core" / "MCP")},
            )

        dependency_preflight = unity_status.get("dependencyPreflight") if isinstance(unity_status, dict) else None
        dependency_blocked = (
            not unity_status.get("connected")
            and isinstance(dependency_preflight, dict)
            and dependency_preflight.get("status") == "error"
        )
        if unity_status.get("connected"):
            components["unityMcpBridgeReachable"] = health_component("ok", "Unity MCP bridge is reachable.", unity_status)
        else:
            components["unityMcpBridgeReachable"] = health_component(
                "error" if dependency_blocked else "warning",
                str(dependency_preflight.get("message") or "Unity project dependencies are missing.")
                if dependency_blocked
                else "Unity MCP bridge is not reachable.",
                unity_status.get("error") or unity_status,
            )
        components["unityMcpInstance"] = health_component(
            "ok" if unity_status.get("unityInstanceRegistered") else "warning",
            "Unity instance is registered with MCP." if unity_status.get("unityInstanceRegistered") else "Selected Unity project is not connected.",
            {
                "activeInstance": unity_status.get("activeInstance"),
                "activeInstanceCount": unity_status.get("activeInstanceCount"),
                "selectedInstanceMatched": unity_status.get("selectedInstanceMatched"),
            },
        )
        missing_tools = unity_status.get("missingRequiredVrcForgeTools") or []
        vrcforge_tools_registered = bool(unity_status.get("vrcForgeToolsRegistered"))
        unity_readiness = unity_status.get("readiness") if isinstance(unity_status.get("readiness"), dict) else self.unity.readiness(unity_status)
        components["vrcForgeUnityTools"] = health_component(
            "ok" if unity_readiness.get("ready") is True else "warning",
            "VRCForge Unity tools are ready."
            if unity_readiness.get("ready") is True
            else "VRCForge Unity tools are not ready.",
            {
                "readiness": unity_readiness,
                "totalTools": (unity_status.get("tools") or {}).get("totalTools"),
                "vrcForgeToolsCount": (unity_status.get("tools") or {}).get("vrcForgeToolsCount"),
                "missingRequiredVrcForgeTools": missing_tools,
                "dependencyPreflight": dependency_preflight,
            },
        )

        api_config = self.providers.serialize_app_api_config()
        components["providerConfigPresent"] = health_component(
            "ok" if api_config.get("configured") is True else "warning",
            "Provider configuration is present."
            if api_config.get("configured") is True
            else f"{api_config.get('providerLabel') or api_config.get('provider') or 'Provider'} API key is not configured.",
            {"provider": api_config.get("provider"), "model": api_config.get("model")},
        )
        agent_health = self.agent_health()
        components["agentGateway"] = health_component(
            "ok" if agent_health["enabled"] else "warning",
            "Agent Gateway is enabled." if agent_health["enabled"] else "Agent Gateway is disabled until enabled in the Launcher.",
            {
                "mcpUrl": agent_health["mcpUrl"],
                "restUrl": agent_health["restUrl"],
                "pendingApprovalCount": agent_health["pendingApprovalCount"],
                "allowRoslynAdvanced": agent_health["allowRoslynAdvanced"],
            },
        )
        components["externalAgentConnection"] = self.build_external_agent_connection_component()

        return components

    def build_bootstrap_payload(self) -> dict[str, Any]:
        return self.build_dashboard_socket_payload(include_secret=True)

    def build_dashboard_socket_payload(self, include_secret: bool = False) -> dict[str, Any]:
        if readiness.CURRENT_UNITY_STATUS is None:
            status = self.unity.build_unity_status_snapshot()
        else:
            status = readiness.CURRENT_UNITY_STATUS
        health = self.build_full_health_payload()
        api_config = dashboard_profile(self.providers.serialize_api_config(include_secret=include_secret))
        if not include_secret:
            health_api_config = health.get("apiConfig")
            if isinstance(health_api_config, dict):
                health_api_config.pop("api_key", None)
            api_config.pop("api_key", None)

        return {
            "health": health,
            "state": workspace_selection.serialize_dashboard_state(self.config_path, avatar_tuning.DASHBOARD_RUNTIME),
            "config": {
                "configPath": str(self.config_path),
                "apiConfig": api_config,
                "effective": self.providers.build_effective_model_summary(),
            },
            "projects": workspace_selection.PROJECT_SNAPSHOT_SELECTION.project_snapshot_payload(use_cache=True, refresh_async=False),
            "unityStatus": status,
        }
