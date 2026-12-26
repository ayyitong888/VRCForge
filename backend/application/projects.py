"""Coordinate Unity project removal with chat and runtime retention."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from threading import Lock
from typing import Any

from fastapi import HTTPException

import vrcforge_runtime_paths as runtime_paths
from backend import engram
from backend.common import atomic_io
from backend.common.values import normalize_path_string
from backend.sessions import attachments, project_index, transcripts
from backend.sessions.runs import AgentRuntimeRunLedger
from backend.tools.contracts import AgentGatewayError
from backend.workspace import processes as workspace_processes
from backend.workspace import projects as workspace_projects
from backend.workspace import selection as workspace_selection
from backend.workspace import readiness as workspace_readiness
from dashboard_api_models import ConnectionRequest
from chat_attachment_vault import ChatAttachmentVaultError
from chat_transcript_archive import prune_unreferenced_blobs as prune_chat_archive_blobs
from project_recycle import ProjectRemoval, classify_project_path, inspect_project_for_removal, remove_project_folder
from session_store_integrity import load_strict_json, path_has_link_like_segment

_PROJECT_RECYCLE_LOCK = Lock()
_PROJECT_MANAGER_PROCESS_NAMES = {
    "unityHub": {"unity hub.exe"},
    "vcc": {"creatorcompanion.exe", "vrchat creator companion.exe"},
    "alcom": {"alcom.exe", "vrc-get.exe"},
}


def project_manager_busy(catalog: str) -> bool:
    names = _PROJECT_MANAGER_PROCESS_NAMES["unityHub"] if catalog == "unityHub" else (
        _PROJECT_MANAGER_PROCESS_NAMES["vcc"] | _PROJECT_MANAGER_PROCESS_NAMES["alcom"]
    )
    rows = workspace_processes._enumerate_windows_process_names(require_discovery_evidence=True)
    return any(row["name"].casefold() in names for row in rows)


def registered_project_paths() -> dict[str, str]:
    prefs = workspace_projects.load_project_prefs(project_index.state_root() / workspace_projects.PROJECT_PREFS_FILENAME)
    custom_projects = prefs.get("customProjects", [])
    seen = {row["path"].casefold() for row in custom_projects if row.get("projectType") == "general"}
    paths: dict[str, str] = {}

    def add(path: Any, source: str) -> None:
        if not isinstance(path, str) or not Path(path).is_absolute():
            return
        normalized = normalize_path_string(path)
        key = normalized.casefold()
        if key not in seen:
            seen.add(key)
            paths[normalized] = source

    for row in custom_projects:
        add(row["path"], "custom")
    selected_path = workspace_selection.PROJECT_SNAPSHOT_SELECTION.selection_path
    if not path_has_link_like_segment(selected_path, selected_path.parent):
        try:
            selection = load_strict_json(selected_path.read_text(encoding="utf-8-sig"))
            if isinstance(selection, dict) and selection.get("schema") == workspace_selection.PROJECT_SNAPSHOT_SELECTION.selection_schema:
                add(selection.get("selectedProjectPath"), "manual")
        except (OSError, ValueError):
            pass
    for project_path in project_index.load_chat_project_index_paths():
        add(project_path, "chat-history")
    app, _, _ = transcripts._read_packed_chat_source(transcripts.chat_store_target(project_index.chat_transcripts_path(), scope="app"), "app")
    for chat in app.get("chats", []):
        if chat.get("projectType") != "general":
            add(chat.get("projectPath"), "chat-history")
    return paths


def recycle_unity_project_sync(
    path: str, *, runs: AgentRuntimeRunLedger, unregister_only: bool = False,
) -> tuple[dict[str, Any], set[str]]:
    if os.name != "nt":
        raise ValueError("Project deletion is available on Windows only.")
    protected = (runtime_paths.ROOT_DIR, runtime_paths.USER_DATA_DIR, Path.home())
    project, directory_state = inspect_project_for_removal(path, protected)
    recycle_directory = directory_state == "complete"
    if unregister_only and recycle_directory:
        raise ValueError("This is now a complete Unity project. Refresh the project list and confirm folder deletion separately.")
    identity = project.stat() if recycle_directory else None
    display = normalize_path_string(str(project))
    key = display.casefold()

    def matches(value: Any) -> bool:
        return isinstance(value, str) and normalize_path_string(value).casefold() == key

    def require_closed_managers(catalogs: set[str]) -> None:
        if not catalogs:
            return
        manager_names = set().union(*(_PROJECT_MANAGER_PROCESS_NAMES[name] for name in catalogs))
        running = {row["name"].casefold() for row in workspace_processes._enumerate_windows_process_names(require_discovery_evidence=True)}
        running_managers = sorted(running & manager_names)
        if running_managers:
            raise ValueError(f"Exit {', '.join(running_managers)} completely before deleting the project. Check the system tray.")

    with _PROJECT_RECYCLE_LOCK, transcripts.CHAT_TRANSCRIPTS_LOCK:
        snapshot = workspace_selection.PROJECT_SNAPSHOT_SELECTION.project_snapshot_payload(use_cache=True, refresh_async=False)
        known = any(matches(row.get("path")) and row.get("projectType", "unity") == "unity"
                    for row in snapshot.get("projects", []))
        if not known and not any(matches(registered) for registered in registered_project_paths()):
            raise ValueError("Select a Unity project from the current project list.")
        if recycle_directory:
            require_closed_managers(set(_PROJECT_MANAGER_PROCESS_NAMES))
            for process in workspace_processes.list_running_unity_processes(require_discovery_evidence=True):
                opened = workspace_processes.extract_unity_project_path_from_command_line(process["commandLine"])
                if not opened or Path(opened).resolve().is_relative_to(project):
                    raise ValueError("Close the Unity Editor for this project before deleting it.")
        project_runs = runs.list_runs(limit=50, project_root=display, notification_only=True)["runs"]
        if any(row.get("status") in {"queued", "running", "stopping", "waiting_approval", "waiting_for_approval", "waiting_for_input"}
               for row in project_runs):
            raise ValueError("Stop the active Agent run for this project before deleting it.")

        removal = ProjectRemoval("unregistered", "The remaining folder and its files were kept because it is not a complete Unity project."
                                 if directory_state == "incomplete" else "")
        source_revisions: list[dict[str, Any]] = []
        app_path = project_index.chat_transcripts_path()
        removed_chats: list[dict[str, Any]] = []
        kept_chats: list[dict[str, Any]] = []

        def commit_locked(selection: Path) -> None:
            nonlocal removal
            index = project_index.chat_project_index_path()
            prefs_path = project_index.state_root() / workspace_projects.PROJECT_PREFS_FILENAME
            changes: dict[Path, tuple[bytes, dict[str, Any]]] = {}
            for target, fields in ((index, ("projectPaths",)), (prefs_path, ("customPaths", "customProjects", "hiddenPaths")),
                                   (selection, ())):
                if path_has_link_like_segment(target, target.parent):
                    raise ValueError("A project index or preference file is linked. Deletion was stopped.")
                if not target.is_file():
                    continue
                original = target.read_bytes()
                document = load_strict_json(original.decode("utf-8-sig"))
                updated = dict(document)
                for field in fields:
                    if isinstance(document.get(field), list):
                        updated[field] = [entry for entry in document[field]
                                          if not matches(entry.get("path") if isinstance(entry, dict) else entry)]
                if target == selection and matches(document.get("selectedProjectPath")):
                    updated["selectedProjectPath"] = ""
                if updated != document:
                    changes[target] = (original, updated)
            app_target = transcripts.chat_store_target(app_path, scope="app")
            app, app_source, recovery = transcripts._read_packed_chat_source(app_target, "app")
            if recovery:
                raise ValueError("App chat storage cannot be read safely. Run Doctor before removing the project.")
            for chat in app.get("chats", []):
                (removed_chats if matches(chat.get("projectPath")) else kept_chats).append(chat)
            if removed_chats:
                original = app_path.read_bytes()
                if hashlib.sha256(original).hexdigest() != app_source["digest"]:
                    raise OSError("VRCForge chat data changed during deletion. Try again.")
                changes[app_path] = (original, {**app, "chats": kept_chats})

            written: dict[Path, bytes] = {}
            try:
                for target, (original, updated) in changes.items():
                    if target.read_bytes() != original:
                        raise OSError("VRCForge project data changed during deletion. Try again.")
                    data = json.dumps(updated, ensure_ascii=False, indent=2).encode("utf-8")
                    atomic_io.atomic_write_bytes(target, data)
                    written[target] = original
                    source = app_source if target == app_path else {
                        "storeId": "chat.project-index", "scope": "app-index",
                    } if target == index else None
                    if source is not None:
                        source_revisions.append({**source, "exists": True, "status": "ok", "digest": hashlib.sha256(data).hexdigest()})
                if identity is not None:
                    require_closed_managers(set(_PROJECT_MANAGER_PROCESS_NAMES))
                if inspect_project_for_removal(path, protected) != (project, directory_state):
                    raise OSError("The project path changed during deletion.")
                if identity is not None:
                    if not os.path.samestat(project.stat(), identity):
                        raise OSError("The project path changed during deletion.")
                    removal = remove_project_folder(project)
            except Exception:
                if not transcripts.restore_chat_storage_files(written, {}):
                    raise OSError("Project deletion failed and VRCForge project metadata could not be fully restored.")
                raise

        def commit() -> None:
            # Selection persistence shares the recycle transaction's rollback window.
            with workspace_selection.removing_project_selection(display) as selection:
                commit_locked(selection)

        catalogs = workspace_projects.PROJECT_CATALOG_REGISTRATIONS.remove_project_from_catalogs(
            project, commit, unregister_only=not recycle_directory,
            before_remove=None if recycle_directory else require_closed_managers,
        )
        if recycle_directory:
            workspace_projects.PROJECT_LIFECYCLES.record_project_deleted(project, mode=removal.mode)
        project_index.forget_chat_project_path(display)
        sessions: set[str] = set()
        if removed_chats:
            prune_chat_archive_blobs(app_path, removed_chats, kept_chats)
            retained_chats = _residual_project_chats(display) if directory_state == "incomplete" else []
            if retained_chats is not None:
                _prune_recycled_project_chat_vault(removed_chats, [*kept_chats, *retained_chats])
                sessions = _chat_session_ids(removed_chats) - _chat_session_ids([*kept_chats, *retained_chats])
    workspace_selection.PROJECT_SNAPSHOT_SELECTION.schedule_project_snapshot_refresh(force=True)
    result = {"ok": True, "path": display, "catalogs": catalogs, "deletionMode": removal.mode,
              "sourceRevisions": source_revisions}
    if removal.cleanup_warning:
        result["cleanupWarning"] = removal.cleanup_warning
    if engram.active is not None and not engram.active.clear(project):
        result["cleanupWarning"] = (result.get("cleanupWarning", "") + " Project structure cache could not be cleared.").strip()
    return result, sessions


def _chat_session_ids(chats: list[dict[str, Any]]) -> set[str]:
    return {str(chat.get("sessionId") or chat.get("session_id") or "").strip() for chat in chats} - {""}


def _residual_project_chats(project_path: str) -> list[dict[str, Any]] | None:
    path = project_index.project_chat_transcripts_path(project_path)
    if path is None:
        return None
    document, _, recovery = transcripts._read_packed_chat_source(
        transcripts.chat_store_target(path, scope="project", project_path=project_path), "project",
    )
    return None if recovery else document.get("chats", [])


def _prune_recycled_project_chat_vault(removed_chats: list[dict[str, Any]], kept_chats: list[dict[str, Any]]) -> None:
    pending_ids = {chat["id"] for chat in removed_chats} - {chat["id"] for chat in kept_chats}
    _, recovery, indexed_paths = transcripts._scan_chat_project_index()
    if recovery:
        return
    for path in dict.fromkeys([*indexed_paths, *project_index.requested_chat_project_paths()]):
        target = project_index.project_chat_transcripts_path(path)
        if target is None:
            if classify_project_path(Path(path)) != "missing":
                return
            continue
        document, _, recovery = transcripts._read_packed_chat_source(transcripts.chat_store_target(target, scope="project", project_path=path), "project")
        if recovery:
            return
        pending_ids.difference_update(chat["id"] for chat in document.get("chats", []))
    for chat_id in pending_ids:
        try:
            attachments.chat_attachment_vault_store().retain_chat(chat_id, set())
        except (ChatAttachmentVaultError, OSError, ValueError):
            continue


async def recycle_project(
    path: str, *, unregister_only: bool, runs: AgentRuntimeRunLedger,
    discard_runtime_session: Callable[[str], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    result, sessions = await asyncio.to_thread(
        recycle_unity_project_sync, path, unregister_only=unregister_only, runs=runs,
    )
    runtime_cleanup_failed = False
    for session_id in sorted(sessions):
        try:
            await discard_runtime_session(session_id)
        except (AgentGatewayError, HTTPException, OSError):
            runtime_cleanup_failed = True
    if runtime_cleanup_failed:
        result["cleanupWarning"] = (
            result.get("cleanupWarning", "") + " Some runtime history could not be cleared safely."
        ).strip()
    return result


def workspace_project_snapshot(*, load_settings, unity_status) -> dict[str, Any]:
    catalogue_scan = workspace_projects.scan_project_catalogues()
    running = workspace_processes.discover_running_unity_projects()
    registered_paths = registered_project_paths()
    status = workspace_readiness.CURRENT_UNITY_STATUS
    if status is None:
        try:
            settings = load_settings(ConnectionRequest(settings_path=str(workspace_selection.DASHBOARD_STATE.settings_path)))
            status = unity_status.build_unity_status_snapshot(settings)
        except Exception:  # Discovery can still report registered projects while the Editor is unavailable.
            status = None
    return workspace_projects.build_project_snapshot_payload(catalogue_scan, registered_paths, running, status)
