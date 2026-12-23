"""Unity project discovery, registration, creation and preferences."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from threading import Lock
from typing import Any, Literal

from fastapi import HTTPException

from backend.common import atomic_io
from backend.common.values import normalize_path_string, resolve_local_path
from backend.diagnostics.logs import DashboardLogs
from backend.tools.contracts import AgentGatewayError
from backend.workspace import selection
from project_catalog_discovery import ProjectCatalogDiscovery
from project_catalog_registration_service import ProjectCatalogRegistrationError, ProjectCatalogRegistrationService
from project_lifecycle_service import ProjectLifecycleError, ProjectLifecycleService
from project_manager_registration import register_project_managers, resolve_template_packages
from project_memory_index import scan_project_memory
from project_recycle import project_directory_state
from runtime_error_schema import runtime_error_from_exception

PROJECT_CATALOG_DISCOVERY: ProjectCatalogDiscovery
PROJECT_CATALOG_REGISTRATIONS: ProjectCatalogRegistrationService
PROJECT_LIFECYCLES: ProjectLifecycleService
PROJECT_MEMORY_INDEX_DIR: Path
PROJECT_PREFS_MAX_PATHS = 64
PROJECT_PREFS_FILENAME = "custom-projects.json"
_DESKTOP_MANAGER_REGISTRATION_LOCK = Lock()
ManagerLocator = Callable[[], Iterable[Mapping[str, Any]]]


def extract_project_root(payload: dict[str, Any]) -> Path | None:
    raw = str(payload.get("projectRoot") or payload.get("project_root") or payload.get("projectPath") or payload.get("project_path") or "").strip()
    if not raw:
        return None
    try:
        return Path(raw).expanduser().resolve()
    except (OSError, RuntimeError):
        return None


def project_prefs_path(constraints_path: Path) -> Path:
    return constraints_path.parent / PROJECT_PREFS_FILENAME


def load_project_prefs(path: Path) -> dict[str, Any]:
    custom_paths: list[str] = []
    hidden_paths: list[str] = []
    custom_projects: list[dict[str, str]] = []
    if path.exists():
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                custom_paths = [item for item in payload.get("customPaths") or [] if isinstance(item, str) and item.strip()]
                for item in payload.get("customProjects") or []:
                    if not isinstance(item, dict):
                        continue
                    project_path = normalize_path_string(str(item.get("path") or ""))
                    project_type = str(item.get("projectType") or "").strip().casefold()
                    if project_path and project_type in {"general", "unity"}:
                        custom_projects.append({"path": project_path, "projectType": project_type})
                hidden_paths = [item for item in payload.get("hiddenPaths") or [] if isinstance(item, str) and item.strip()]
        except (OSError, ValueError):
            # 配置损坏时退回空配置，不阻断主流程；下次保存会覆盖修复。
            pass
    seen = {item["path"].casefold() for item in custom_projects}
    for legacy_path in custom_paths:
        normalized = normalize_path_string(legacy_path)
        if normalized and normalized.casefold() not in seen:
            custom_projects.append({"path": normalized, "projectType": "unity"})
            seen.add(normalized.casefold())
    return {
        "customPaths": [item["path"] for item in custom_projects],
        "customProjects": custom_projects,
        "hiddenPaths": hidden_paths,
    }


def save_project_prefs(
    path: Path, custom_project_entries: list[dict[str, Any]], custom_paths: list[str], hidden_path_entries: list[str],
) -> dict[str, Any]:
    custom_projects: list[dict[str, str]] = []
    seen: set[str] = set()
    previous_entries = {
        (normalize_path_string(str(item.get("path") or "")).casefold(), item.get("projectType"))
        for item in load_project_prefs(path).get("customProjects", [])
    }
    requested_projects = list(custom_project_entries)
    requested_projects.extend({"path": raw, "projectType": "unity"} for raw in custom_paths)
    for raw in requested_projects[:PROJECT_PREFS_MAX_PATHS]:
        normalized = normalize_path_string(str(raw.get("path") or "")) if isinstance(raw, dict) else ""
        project_type = str(raw.get("projectType") or "").strip().casefold() if isinstance(raw, dict) else ""
        if not normalized or normalized.casefold() in seen:
            continue
        candidate = Path(normalized)
        preserved = (normalized.casefold(), project_type) in previous_entries
        valid = candidate.is_absolute() and candidate.is_dir() and project_type in {"general", "unity"}
        if valid and project_type == "unity":
            valid = is_unity_project_path(candidate)
        if not valid and not preserved:
            raise ValueError("Invalid project folder. Select an existing folder; Unity projects must contain Assets, Packages and ProjectSettings. No project list changes were saved.")
        seen.add(normalized.casefold())
        custom_projects.append({"path": normalized, "projectType": project_type})
    hidden_paths: list[str] = []
    hidden_seen: set[str] = set()
    for raw in hidden_path_entries[:PROJECT_PREFS_MAX_PATHS]:
        normalized = normalize_path_string(raw)
        if not normalized or normalized.casefold() in hidden_seen:
            continue
        hidden_seen.add(normalized.casefold())
        hidden_paths.append(normalized)
    with PROJECT_LIFECYCLES.prefs_lock:
        atomic_io.atomic_write_json(path, {"version": 2, "customProjects": custom_projects, "hiddenPaths": hidden_paths})
    return {
        "ok": True,
        "path": str(path),
        "customPaths": [item["path"] for item in custom_projects],
        "customProjects": custom_projects,
        "hiddenPaths": hidden_paths,
    }


def project_lifecycle_template_roots() -> tuple[Path, ...]:
    local_app_data = Path(os.environ.get("LOCALAPPDATA") or "")
    app_data = Path(os.environ.get("APPDATA") or "")
    return (
        local_app_data / "Programs" / "VRChat Creator Companion" / "Templates",
        local_app_data / "VRChatCreatorCompanion" / "VRCTemplates",
        local_app_data / "VRChatCreatorCompanion" / "Templates",
        local_app_data / "Programs" / "ALCOM" / "Templates",
        local_app_data / "ALCOM" / "Templates",
        app_data / "ALCOM" / "Templates",
        app_data / "vrc-get" / "Templates",
    )


def project_catalog_registration_paths() -> dict[str, tuple[Path, ...]]:
    local_app_data = Path(os.environ.get("LOCALAPPDATA") or "")
    app_data = Path(os.environ.get("APPDATA") or "")
    return {
        "vcc": (
            local_app_data / "VRChatCreatorCompanion" / "settings_v2.json",
            local_app_data / "VRChatCreatorCompanion" / "settings.json",
            app_data / "VRChatCreatorCompanion" / "settings_v2.json",
            app_data / "VRChatCreatorCompanion" / "settings.json",
        ),
        "alcom": (
            local_app_data / "ALCOM" / "settings.json",
            app_data / "ALCOM" / "settings.json",
            local_app_data / "Alcom" / "settings.json",
            app_data / "Alcom" / "settings.json",
            local_app_data / "vrc-get" / "settings.json",
            app_data / "vrc-get" / "settings.json",
            local_app_data / "VRChatCreatorCompanion" / "vrc-get-settings.json",
            app_data / "VRChatCreatorCompanion" / "vrc-get-settings.json",
            local_app_data / "VRChatCreatorCompanion" / "vrc-get" / "settings.json",
            app_data / "VRChatCreatorCompanion" / "vrc-get" / "settings.json",
        ),
        "unityHub": (
            app_data / "UnityHub" / "projects-v1.json",
            local_app_data / "UnityHub" / "projects-v1.json",
        ),
    }


def refresh_projects_after_lifecycle(result: dict[str, Any]) -> dict[str, Any]:
    selection.PROJECT_SNAPSHOT_SELECTION.schedule_project_snapshot_refresh(force=True)
    return result


def create_project_lifecycle_sync(params: dict[str, Any]) -> dict[str, Any]:
    try:
        return refresh_projects_after_lifecycle(PROJECT_LIFECYCLES.create_project(params or {}))
    except ProjectLifecycleError as exc:
        raise AgentGatewayError(str(exc), status_code=409) from exc


def register_project_lifecycle_sync(params: dict[str, Any]) -> dict[str, Any]:
    try:
        return refresh_projects_after_lifecycle(PROJECT_LIFECYCLES.register_project(params or {}))
    except ProjectLifecycleError as exc:
        raise AgentGatewayError(str(exc), status_code=409) from exc


def register_project_catalog_sync(params: dict[str, Any]) -> dict[str, Any]:
    try:
        return refresh_projects_after_lifecycle(PROJECT_CATALOG_REGISTRATIONS.register(params or {}))
    except ProjectCatalogRegistrationError as exc:
        raise AgentGatewayError(str(exc), status_code=409) from exc


def rollback_project_lifecycle_sync(params: dict[str, Any]) -> dict[str, Any]:
    try:
        return refresh_projects_after_lifecycle(PROJECT_LIFECYCLES.rollback(params or {}))
    except ProjectLifecycleError as exc:
        raise AgentGatewayError(str(exc), status_code=409) from exc


def rollback_project_catalog_registration_sync(params: dict[str, Any]) -> dict[str, Any]:
    try:
        return refresh_projects_after_lifecycle(PROJECT_CATALOG_REGISTRATIONS.rollback(params or {}))
    except ProjectCatalogRegistrationError as exc:
        raise AgentGatewayError(str(exc), status_code=409) from exc


def scan_project_index_sync(params: dict[str, Any]) -> dict[str, Any]:
    project_path = str(params.get("projectPath") or params.get("project_path") or "").strip()
    max_files = int(params.get("maxFiles") or params.get("max_files") or 100000)
    if not project_path:
        raise AgentGatewayError("projectPath is required.", status_code=400)
    return scan_project_memory(project_path, PROJECT_MEMORY_INDEX_DIR, max_files=max_files)


def register_desktop_project_managers(project: Path, locate_managers: ManagerLocator) -> list[dict[str, Any]]:
    with _DESKTOP_MANAGER_REGISTRATION_LOCK:
        return register_project_managers(project, package_managers=locate_managers(), catalogs=PROJECT_CATALOG_REGISTRATIONS)


class DesktopProjectRequestError(Exception):
    def __init__(self, cause: Exception) -> None:
        super().__init__(str(cause))
        self.cause = cause


def desktop_create_project_options() -> dict[str, Any]:
    return {"ok": True, "templates": PROJECT_LIFECYCLES.desktop_template_options(parse_editor_version)}


async def desktop_create_unity_project(
    name: str, parent_path: str, template_path: str, locate_managers: ManagerLocator, logs: DashboardLogs,
    *, progress: Callable[[dict], None] | None = None,
) -> dict[str, Any]:
    try:
        result = await asyncio.to_thread(
            PROJECT_LIFECYCLES.create_installed_project, name, parent_path, template_path,
            resolve_packages=lambda project: resolve_template_packages(project, locate_managers(), progress=progress),
        )
    except (ProjectLifecycleError, OSError, ValueError) as exc:
        raise DesktopProjectRequestError(exc) from exc
    project = Path(result["projectPath"])
    try:
        selected, _, _ = await asyncio.to_thread(selection.sync_dashboard_project_selection, str(project))
        result["appProjectSelection"] = {"status": "confirmed", "projectPath": selected}
    except (OSError, ValueError) as exc:
        result["appProjectSelection"] = {"status": "failed", "code": "project_selection_sync_failed"}
        await logs.emit_log_async("warn", "project", "Created project selection could not be synchronized.", {
            "projectPath": str(project), "error": str(exc),
        })
    result["catalogs"] = await asyncio.to_thread(register_desktop_project_managers, project, locate_managers)
    result.pop("managerRegistration", None)
    await logs.emit_log_async("info", "project", "Unity project created.", {
        "projectPath": str(project), "catalogs": result["catalogs"],
    })
    return refresh_projects_after_lifecycle(result)


async def desktop_register_project_managers(project_path: str, locate_managers: ManagerLocator) -> dict[str, Any]:
    try:
        submitted = Path(project_path)
        if not submitted.is_absolute():
            raise ValueError("An absolute Unity project path is required.")
        project = submitted.resolve(strict=True)
        if not is_unity_project_path(project) or not (project / "Packages" / "manifest.json").is_file():
            raise ValueError("The selected folder is not a Unity project.")
    except (OSError, ValueError) as exc:
        raise DesktopProjectRequestError(exc) from exc
    catalogs = await asyncio.to_thread(register_desktop_project_managers, project, locate_managers)
    return refresh_projects_after_lifecycle({"ok": True, "projectPath": str(project), "catalogs": catalogs})


def scan_project_catalogues() -> dict[str, Any]:
    # Keep a structured read report beside the merged list so an empty Hub or
    # manager catalogue is distinguishable from an unreadable catalogue.
    try:
        return PROJECT_CATALOG_DISCOVERY.scan_catalogues()
    except Exception as exc:  # noqa: BLE001 - the project list remains usable.
        return {
            "status": "error",
            "projectCount": 0,
            "sources": {},
            "errors": [runtime_error_from_exception("project_catalog_scan_failed", exc)],
        }


def build_project_snapshot_payload(
    catalogue_scan: dict[str, Any], registered_paths: dict[str, str],
    running_projects: list[dict[str, Any]], unity_status: dict[str, Any] | None,
) -> dict[str, Any]:
    projects = discover_projects(
        selection.DASHBOARD_STATE.project_roots, include_external=True, catalogue_scan=catalogue_scan,
        registered_paths=registered_paths, running_projects=running_projects, unity_status=unity_status,
    )
    return {
        "selectedProjectPath": selection.DASHBOARD_STATE.selected_project_path,
        "unityEditorPath": selection.DASHBOARD_STATE.unity_editor_path,
        "projects": projects,
        "catalogueScan": catalogue_scan,
    }


def discover_projects(
    project_roots: list[Path],
    include_external: bool = False,
    catalogue_scan: dict[str, Any] | None = None,
    *,
    registered_paths: Mapping[str, str] | None = None,
    running_projects: Iterable[dict[str, Any]] = (),
    unity_status: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    projects_by_key: dict[str, dict[str, Any]] = {}
    name_index: dict[str, str] = {}

    def project_key(path: str, name: str) -> str:
        normalized_path = normalize_path_string(path)
        if normalized_path:
            return normalized_path.casefold()
        return f"name:{name.casefold()}"

    def upsert_project(
        *,
        name: str,
        path: str = "",
        editor_version: str = "Unknown",
        source: str,
        active_instance: dict[str, Any] | None = None,
        project_type: Literal["general", "unity"] = "unity",
        directory_state: str | None = None,
    ) -> None:
        normalized_path = normalize_path_string(path)
        display_name = name or (Path(normalized_path).name if normalized_path else "Active Unity Instance")
        key = project_key(normalized_path, display_name)
        existing_key = name_index.get(display_name.casefold())
        if not normalized_path and existing_key:
            key = existing_key
        project = projects_by_key.get(key)
        if project is None:
            project_path = Path(normalized_path) if normalized_path else None
            if directory_state is None and project_path is not None:
                directory_state = project_directory_state(project_path)
            if (project_path is not None and directory_state != "complete"
                    and source in {"configured-root", "project-folder", "running-unity", "active-mcp"}):
                # An incomplete folder needs a registration to remain listed
                # after its project is unregistered and its files are kept.
                return
            readable = project_path is not None and directory_state in {"complete", "incomplete"}
            version_file = project_path / "ProjectSettings" / "ProjectVersion.txt" if readable else None
            manifest_path = project_path / "Packages" / "manifest.json" if readable else None
            plugin_path = project_path / "Assets" / "VRCForge" / "Editor" if readable else None
            project = {
                "name": display_name,
                "path": normalized_path,
                "editorVersion": parse_editor_version(version_file) if version_file and version_file.exists() else editor_version,
                "hasVrcForge": bool(plugin_path and plugin_path.exists()),
                "hasUnityMcpPackage": bool(manifest_path and has_unity_mcp_dependency(manifest_path)),
                "selected": normalized_path == normalize_path_string(selection.DASHBOARD_STATE.selected_project_path),
                "sources": [],
                "source": source,
                "activeMcp": False,
                "sessionId": "",
                "cliInstanceId": "",
                "unityVersion": "",
                "selectable": bool(normalized_path) and directory_state in {"complete", "incomplete"},
                "projectType": project_type,
            }
            if directory_state and directory_state != "complete":
                project["directoryState"] = directory_state
            projects_by_key[key] = project
            name_index[display_name.casefold()] = key

        if source not in project["sources"]:
            project["sources"].append(source)
        project["source"] = project["sources"][0]
        if project_type == "general":
            project["projectType"] = "general"
        if editor_version and project.get("editorVersion") in {"", "Unknown"}:
            project["editorVersion"] = editor_version
        if active_instance:
            project["activeMcp"] = True
            project["sessionId"] = active_instance.get("sessionId") or ""
            project["cliInstanceId"] = "project-scoped"
            project["unityVersion"] = active_instance.get("unityVersion") or project.get("editorVersion") or ""
            project["editorVersion"] = project["unityVersion"] or project["editorVersion"]

    for project in PROJECT_CATALOG_DISCOVERY.scan_project_folders(project_roots, configured_roots=True):
        upsert_project(name=project.name, path=str(project), source="configured-root")

    if include_external:
        sources = (catalogue_scan or {}).get("sources") if isinstance(catalogue_scan, dict) else None
        vcc_projects = (sources or {}).get("vcc", {}).get("projects") if isinstance(sources, dict) else None
        alcom_projects = (sources or {}).get("alcom", {}).get("projects") if isinstance(sources, dict) else None
        hub_projects = (sources or {}).get("unityHub", {}).get("projects") if isinstance(sources, dict) else None
        for project_path in vcc_projects if isinstance(vcc_projects, list) else PROJECT_CATALOG_DISCOVERY.discover_vcc_projects():
            upsert_project(name=Path(project_path).name, path=project_path, source="vcc")

        for project_path in alcom_projects if isinstance(alcom_projects, list) else PROJECT_CATALOG_DISCOVERY.discover_alcom_projects():
            upsert_project(name=Path(project_path).name, path=project_path, source="alcom")

        for project in hub_projects if isinstance(hub_projects, list) else PROJECT_CATALOG_DISCOVERY.discover_unity_hub_projects():
            upsert_project(
                name=project.get("name") or Path(project.get("path") or "").name,
                path=project.get("path") or "",
                editor_version=project.get("editorVersion") or "Unknown",
                source="unity-hub",
            )

        for project in running_projects:
            upsert_project(
                name=project.get("name") or Path(project.get("path") or "").name,
                path=project.get("path") or "",
                editor_version=project.get("editorVersion") or "Unknown",
                source="running-unity",
            )

        if selection.DASHBOARD_STATE.selected_project_path:
            selected = Path(selection.DASHBOARD_STATE.selected_project_path)
            if project_directory_state(selected) == "complete":
                upsert_project(name=selected.name, path=str(selected), source="manual", directory_state="complete")

        for registered_path, source in (registered_paths or {}).items():
            candidate = Path(registered_path)
            directory_state = project_directory_state(candidate)
            if source != "chat-history" or directory_state != "complete":
                upsert_project(name=candidate.name, path=registered_path, source=source, directory_state=directory_state)

        manager_roots = [
            *PROJECT_CATALOG_DISCOVERY.discover_vcc_project_roots(),
            *PROJECT_CATALOG_DISCOVERY.discover_unity_hub_project_roots(),
        ]
        for folder in PROJECT_CATALOG_DISCOVERY.scan_project_folders(
            root for root in manager_roots if root.is_absolute() and root.parent != root
        ):
            if project_key(str(folder), folder.name) not in projects_by_key:
                upsert_project(name=folder.name, path=str(folder), source="project-folder")

        for instance in (unity_status or {}).get("instances") or []:
            instance_path = instance.get("projectPath") or ""
            upsert_project(
                name=instance.get("project") or instance.get("projectName") or instance.get("sessionId") or "Active Unity Instance",
                path=instance_path,
                editor_version=instance.get("unityVersion") or "Unknown",
                source="active-mcp",
                active_instance=instance,
            )

    return sorted(
        projects_by_key.values(),
        key=lambda item: (not item.get("activeMcp"), str(item.get("name") or "").casefold()),
    )


def is_unity_project_path(path: Path) -> bool:
    return (path / "Assets").exists() and (path / "Packages").exists() and (path / "ProjectSettings" / "ProjectVersion.txt").exists()


def parse_editor_version(version_file: Path) -> str:
    try:
        for line in version_file.read_text(encoding="utf-8-sig").splitlines():
            if line.startswith("m_EditorVersion:"):
                return line.split(":", 1)[1].strip()
    except Exception:
        pass

    return "Unknown"


def has_unity_mcp_dependency(manifest_path: Path) -> bool:
    # Core ships inside Assets/VRCForge; Packages/manifest.json is never a
    # valid substitute for the project-scoped VRCForge descriptor.
    return vrcforge_mcp_core_installed(manifest_path.parent.parent)


def vrcforge_mcp_core_installed(project_root: Path) -> bool:
    core_root = project_root / "Assets" / "VRCForge" / "Core" / "MCP"
    return all(
        (core_root / name).is_file()
        for name in (
            "VRCForgeCommandAttribute.cs",
            "VRCForgeInputAttribute.cs",
            "VRCForgeToolRegistry.cs",
            "VRCForgeToolResult.cs",
        )
    ) and all((core_root.parent.parent / name).is_file() for name in (
        "VRCForge.Editor.asmdef", "Editor/VRCForge.Editor.Json.dll", "Editor/MCP/VRCForgeMcpCoreServer.cs",
        "Editor/Avatar/VRCForge.Avatar.Editor.asmdef", "Editor/World/VRCForge.World.Editor.asmdef",
    ))


def resolve_target_project(project_path: str | None) -> str:
    candidate = project_path or selection.DASHBOARD_STATE.selected_project_path
    if not candidate:
        raise HTTPException(status_code=400, detail="No Unity project is selected.")

    resolved = resolve_local_path(candidate)
    if not resolved.exists():
        raise HTTPException(status_code=404, detail=f"Unity project path does not exist: {resolved}")

    return normalize_path_string(str(resolved))
