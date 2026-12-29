"""Discover, identify, open and monitor project-bound Unity Editor processes."""

from __future__ import annotations

import copy
import ctypes
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import vrcforge_runtime_paths as runtime_paths
from backend.common.values import normalize_path_string
from backend.tools.contracts import AgentGatewayError
from backend.workspace import projects, selection
from diagnostic_logging import parse_log_timestamp
from unity_editor_executable import read_unity_editor_version, unity_hub_editor_paths

if TYPE_CHECKING:
    from backend.diagnostics.logs import DashboardLogs
    from unity_status_service import UnityStatusService
    from vrchat_blendshape_agent import Settings

try:
    import psutil
except Exception:  # pragma: no cover - source installs may not include psutil.
    psutil = None  # type: ignore[assignment]


_OPEN_UNITY_PROJECT_LOCK = Lock()


def open_unity_project_sync(params: dict[str, Any], *, select_in_app: bool = False) -> dict[str, Any]:
    try:
        project_path = selection.PROJECT_SNAPSHOT_SELECTION.canonical_selected_project_path(params.get("projectPath"))
    except ValueError as exc:
        raise AgentGatewayError(str(exc), status_code=400) from exc
    if not project_path:
        raise AgentGatewayError("An exact Unity projectPath is required.", status_code=400)
    root = Path(project_path)
    with _OPEN_UNITY_PROJECT_LOCK:
        editors = list_running_unity_processes(exclude_asset_import_workers=True)
        running = next((item for item in editors if unity_process_exactly_matches_project(item, root)), None)
        if running is None:
            editor_path, _ = resolve_unity_editor_path_for_repair(root, running_processes=editors)
            if editor_path is None:
                version = projects.parse_editor_version(root / "ProjectSettings" / "ProjectVersion.txt")
                raise AgentGatewayError(
                    f"No matching Unity Editor ({version}) was found. Install it using Unity Hub or configure its path."
                )
        if select_in_app:
            try:
                selection.sync_dashboard_project_selection(project_path)
            except OSError as exc:
                raise AgentGatewayError(f"Unable to persist the selected Unity project: {exc}", status_code=500) from exc
        from core_upgrade_readiness import editor_process_receipt
        if running is not None:
            return editor_process_receipt({
                "ok": True, "status": "already_open", "projectPath": project_path,
                "unityEditorPath": running.get("executablePath"), "processId": running["processId"],
            })
        try:
            process = launch_unity_subprocess([str(editor_path), "-projectPath", project_path], editor_path, root)
        except OSError as exc:
            raise AgentGatewayError(f"Unable to start the matching Unity Editor: {exc}", status_code=500) from exc
        return editor_process_receipt({
            "ok": True, "status": "launched", "projectPath": project_path,
            "unityEditorPath": str(editor_path), "processId": int(process.pid),
        })


def open_agent_unity_project_sync(params: dict[str, Any]) -> dict[str, Any]:
    generation = selection.begin_agent_project_open()
    receipt = open_unity_project_sync(params)
    process_id = receipt.get("processId")
    if receipt.get("ok") is True and type(process_id) is int and process_id > 0:
        selection.record_agent_project_open(generation, receipt["projectPath"], process_id)
    return receipt


def confirm_agent_project_selection(
    receipt: dict[str, Any], process_id: Any, *, logs: DashboardLogs, publish_state: Callable[[], None],
) -> None:
    project_path = str(receipt.get("projectPath") or "")
    if not project_path or type(process_id) is not int or process_id <= 0:
        return
    try:
        confirmed = selection.confirm_agent_project_selection(project_path, process_id)
    except (OSError, ValueError) as exc:
        receipt["appProjectSelection"] = {"status": "failed", "code": "project_selection_sync_failed"}
        logs.emit_log("warn", "project", "Connected project selection could not be synchronized.", {
            "projectPath": project_path, "error": str(exc),
        })
        return
    if confirmed is None:
        return
    selected, _, changed = confirmed
    receipt["appProjectSelection"] = {"status": "confirmed", "projectPath": selected}
    if changed:
        selection.PROJECT_SNAPSHOT_SELECTION.schedule_project_snapshot_refresh(force=True)
        publish_state()


def agent_unity_status_sync(
    params: dict[str, Any], settings: Settings, status_service: UnityStatusService, *,
    logs: DashboardLogs, publish_state: Callable[[], None],
) -> dict[str, Any]:
    status = status_service.build_unity_status_snapshot(settings)
    scoped = any(str((params or {}).get(key) or "").strip() for key in (
        "projectPath", "project_path", "projectRoot", "project_root",
    ))
    if scoped and status.get("connected") is True and status.get("selectedInstanceMatched") is True:
        instance = status.get("activeInstance") or {}
        confirm_agent_project_selection(status, instance.get("processId"), logs=logs, publish_state=publish_state)
    return status


def read_unity_mcp_package_version(project_root: Path) -> str:
    return "vrcforge-core-2026-07-28" if projects.vrcforge_mcp_core_installed(project_root) else ""


def _process_cmdline_text(
    process: Any,
    *,
    require_discovery_evidence: bool = False,
) -> str:
    try:
        cmdline = process.info.get("cmdline") if hasattr(process, "info") else process.cmdline()
    except Exception as exc:  # noqa: BLE001 - process metadata can disappear while enumerating.
        if require_discovery_evidence:
            raise UnityProcessDiscoveryUnavailable(
                "A process command line could not be read."
            ) from exc
        return ""
    if isinstance(cmdline, (list, tuple)):
        value = subprocess.list2cmdline([str(part) for part in cmdline if part is not None])
    else:
        value = str(cmdline or "")
    if require_discovery_evidence and not value.strip():
        raise UnityProcessDiscoveryUnavailable(
            "A running Unity process has no readable command line."
        )
    return value


def _process_exe_text(process: Any) -> str:
    try:
        value = process.info.get("exe") if hasattr(process, "info") else process.exe()
    except Exception:  # noqa: BLE001
        return ""
    return normalize_path_string(str(value or ""))


class UnityProcessDiscoveryUnavailable(RuntimeError):
    """Raised when running-process evidence cannot be collected reliably."""


def _enumerate_windows_process_names(*, require_discovery_evidence: bool = False) -> list[dict[str, Any]]:
    """Fast native PID/name scan; expensive command-line reads happen only for Unity."""

    if os.name != "nt":
        return []
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        class ProcessEntry32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", wintypes.LONG),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry32W)]
        kernel32.Process32FirstW.restype = wintypes.BOOL
        kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry32W)]
        kernel32.Process32NextW.restype = wintypes.BOOL
        snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
        invalid_handle = ctypes.c_void_p(-1).value
        snapshot_value = getattr(snapshot, "value", snapshot)
        if snapshot is None or snapshot_value is None or snapshot_value == invalid_handle:
            raise ctypes.WinError(ctypes.get_last_error())
        entry = ProcessEntry32W()
        entry.dwSize = ctypes.sizeof(ProcessEntry32W)
        rows: list[dict[str, Any]] = []
        try:
            if not kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
                raise ctypes.WinError(ctypes.get_last_error())
            while True:
                rows.append({"pid": int(entry.th32ProcessID), "name": str(entry.szExeFile or "")})
                if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                        raise ctypes.WinError(ctypes.get_last_error())
                    break
        finally:
            kernel32.CloseHandle(snapshot)
        return rows
    except Exception as exc:  # noqa: BLE001 - strict callers must not accept partial evidence.
        if require_discovery_evidence:
            raise UnityProcessDiscoveryUnavailable("Windows process discovery did not produce usable evidence.") from exc
        return []


def _iter_processes(*, require_discovery_evidence: bool = False) -> list[Any]:
    if psutil is None:
        if require_discovery_evidence:
            raise UnityProcessDiscoveryUnavailable("Process discovery is unavailable.")
        return []
    try:
        return list(psutil.process_iter(["pid", "name", "exe", "cmdline"]))
    except Exception as exc:  # noqa: BLE001
        if require_discovery_evidence:
            raise UnityProcessDiscoveryUnavailable(
                "Process discovery did not produce usable evidence."
            ) from exc
        return []


def list_running_unity_processes(
    *,
    require_discovery_evidence: bool = False,
    exclude_asset_import_workers: bool = False,
) -> list[dict[str, Any]]:
    """Keep all Unity processes by default for callers that need offline proof."""
    if os.name != "nt":
        if require_discovery_evidence:
            raise UnityProcessDiscoveryUnavailable(
                "Unity process discovery is unavailable on this platform."
            )
        return []
    processes: list[dict[str, Any]] = []
    if os.name == "nt":
        candidates = _enumerate_windows_process_names(require_discovery_evidence=require_discovery_evidence)
        if psutil is None:
            if require_discovery_evidence:
                raise UnityProcessDiscoveryUnavailable("Process discovery is unavailable.")
            return []
        process_items: list[Any] = []
        for candidate in candidates:
            if str(candidate.get("name") or "").casefold() != "unity.exe":
                continue
            try:
                process = psutil.Process(int(candidate["pid"]))
                info = process.as_dict(attrs=["pid", "name", "exe", "cmdline"])
                process_items.append(SimpleNamespace(info=info, pid=int(candidate["pid"])))
            except Exception as exc:  # noqa: BLE001 - processes may exit during discovery.
                if require_discovery_evidence:
                    raise UnityProcessDiscoveryUnavailable("A Unity process could not be read.") from exc
    else:
        process_items = _iter_processes(require_discovery_evidence=require_discovery_evidence)

    for process in process_items:
        try:
            process_id = int(process.info.get("pid") if hasattr(process, "info") else process.pid)
        except Exception as exc:  # noqa: BLE001
            if require_discovery_evidence:
                raise UnityProcessDiscoveryUnavailable(
                    "A running Unity process has no readable process id."
                ) from exc
            continue
        command_line = _process_cmdline_text(
            process,
            require_discovery_evidence=require_discovery_evidence,
        )
        if exclude_asset_import_workers:
            raw_args = process.info.get("cmdline")
            if isinstance(raw_args, (list, tuple)):
                args = [str(arg).casefold() for arg in raw_args[1:]]
                if "-adb2" in args and "-batchmode" in args and any(
                    flag == "-name" and re.fullmatch(r"assetimportworker[0-9]*", value)
                    for flag, value in zip(args, args[1:])
                ):
                    continue
        processes.append(
            {
                "processId": process_id,
                "executablePath": _process_exe_text(process),
                "commandLine": command_line,
            }
        )
    return processes


def extract_unity_project_path_from_command_line(command_line: str) -> str:
    value = str(command_line or "")
    if not value:
        return ""
    match = re.search(r"(?i)(?:^|\s)-projectPath(?:\s+|=)(?:\"([^\"]+)\"|'([^']+)'|([^\s]+))", value)
    if not match:
        return ""
    return normalize_path_string(str(next((group for group in match.groups() if group), "")).strip())


def discover_running_unity_projects() -> list[dict[str, str]]:
    running_projects: list[dict[str, str]] = []
    seen: set[str] = set()
    for process in list_running_unity_processes(exclude_asset_import_workers=True):
        path = extract_unity_project_path_from_command_line(str(process.get("commandLine") or ""))
        if not path:
            continue
        project_root = Path(path)
        if not projects.is_unity_project_path(project_root):
            continue
        key = normalize_path_string(str(project_root)).casefold()
        if key in seen:
            continue
        seen.add(key)
        running_projects.append(
            {
                "name": project_root.name,
                "path": normalize_path_string(str(project_root)),
                "editorVersion": projects.parse_editor_version(project_root / "ProjectSettings" / "ProjectVersion.txt"),
            }
        )
    return running_projects


def _project_path_token(path: Path) -> str:
    return normalize_path_string(str(path)).replace("\\", "/").casefold().strip()


def unity_process_matches_project(process: dict[str, Any], project_root: Path) -> bool:
    return unity_process_exactly_matches_project(process, project_root)


def unity_process_exactly_matches_project(process: dict[str, Any], project_root: Path) -> bool:
    observed_path = extract_unity_project_path_from_command_line(
        str(process.get("commandLine") or "")
    )
    return bool(
        observed_path
        and _project_path_token(Path(observed_path)) == _project_path_token(project_root)
    )


def unity_instance_matches_project(instance: dict[str, Any], project_root: Path) -> bool:
    instance_path = normalize_path_string(str(instance.get("projectPath") or "")).casefold()
    project_path = normalize_path_string(str(project_root)).casefold()
    return bool(instance_path and instance_path == project_path)


def request_windows_process_close(process_id: int) -> bool:
    if os.name != "nt":
        return False
    try:
        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        return False
    found_window = False
    enum_proc_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def _enum_window(hwnd: int, _lparam: int) -> bool:
        nonlocal found_window
        window_pid = ctypes.c_ulong()
        try:
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(window_pid))
            if int(window_pid.value) == int(process_id) and user32.IsWindowVisible(hwnd):
                found_window = True
                user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
        except Exception:  # noqa: BLE001
            return True
        return True

    try:
        user32.EnumWindows(enum_proc_type(_enum_window), 0)
    except Exception:  # noqa: BLE001
        return False
    return found_window


def wait_for_process_exit(process_id: int, timeout_seconds: int) -> bool:
    if psutil is None:
        return False
    try:
        process = psutil.Process(process_id)
        process.wait(timeout=max(1, int(timeout_seconds)))
        return True
    except psutil.NoSuchProcess:
        return True
    except Exception:  # noqa: BLE001
        return False


def wait_for_unity_project_registration(
    settings: Settings, project_root: Path, wait_seconds: int, status_service: UnityStatusService,
) -> tuple[bool, dict[str, Any]]:
    deadline = time.monotonic() + max(1, wait_seconds)
    latest: dict[str, Any] = {}
    while time.monotonic() < deadline:
        latest = status_service.build_unity_status_snapshot(settings, project_root)
        instances = latest.get("instances") if isinstance(latest.get("instances"), list) else []
        matched = next(
            (
                instance
                for instance in instances
                if unity_instance_matches_project(instance, project_root)
                and instance.get("cliSelectorStable") and instance.get("cliInstanceId")
            ),
            None,
        )
        if matched:
            selection.DASHBOARD_STATE.unity_instance = matched["cliInstanceId"]
            settings.unity_mcp_instance = matched["cliInstanceId"]
            return True, latest
        time.sleep(2.0)
    return False, latest


def unity_repair_tools_ready(summary: dict[str, Any]) -> bool:
    readiness = summary.get("readiness")
    if not isinstance(readiness, dict):
        from unity_status_service import UnityStatusService

        readiness = UnityStatusService.readiness(summary)
    return readiness.get("ready") is True


def unity_repair_tools_message(summary: dict[str, Any]) -> str:
    tools_error = str(summary.get("toolsError") or summary.get("error") or "")
    readiness = summary.get("readiness")
    blocker_code = str(readiness.get("blockerCode") or "") if isinstance(readiness, dict) else ""
    if blocker_code == "unity_editor_reload_dialog":
        return "Unity is connected, but the editor is waiting for a script reload before execution can continue."
    if blocker_code == "unity_editor_window_probe_failed":
        return "Unity is connected, but editor execution readiness could not be verified."
    if "No Unity instances connected" in tools_error:
        return "MCP server is reachable, but Unity's execution connection is not active."
    if not summary.get("unityInstanceRegistered"):
        return "Unity has not registered with the MCP server yet."
    if not summary.get("selectedInstanceMatched"):
        return "Unity registered, but its active instance is not bound to the selected project."
    return "Unity MCP Core is ready."


def recent_unity_mcp_execution_error(logs: DashboardLogs, window_seconds: int = 300) -> dict[str, Any]:
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=max(30, window_seconds))
    patterns = (
        "disconnected while awaiting command_result",
        "No Unity instances connected",
        "Unity plugin session",
        "Unity MCP disconnected",
    )
    entries = logs.manager.tail_entries(250)
    entries.extend(logs.recent_log_snapshot())
    for entry in reversed(entries):
        timestamp = parse_log_timestamp(entry.get("timestamp"))
        if timestamp is not None and timestamp < cutoff:
            continue
        message = str(entry.get("message") or "")
        data_text = json.dumps(entry.get("data") or {}, ensure_ascii=False)
        haystack = f"{message}\n{data_text}"
        if any(pattern in haystack for pattern in patterns):
            return {
                "timestamp": entry.get("timestamp"),
                "level": entry.get("level"),
                "scope": entry.get("scope"),
                "message": message,
                "detail": entry.get("data") or {},
            }
    return {}


def build_unity_repair_quick_summary(
    settings: Settings, project_root: Path, status_service: UnityStatusService, logs: DashboardLogs,
) -> dict[str, Any]:
    from unity_mcp_tool_contract import CORE_TOOL_NAMES

    instances = status_service.build_unity_status_snapshot(settings, project_root)
    health = instances.get("mcpHealth") or {}
    active_instance = instances.get("activeInstance") if isinstance(instances.get("activeInstance"), dict) else {}
    matched = bool(
        active_instance
        and active_instance.get("cliSelectorStable") and active_instance.get("cliInstanceId")
        and unity_instance_matches_project(active_instance, project_root)
    )
    active_count = int(instances.get("activeInstanceCount") or 0)
    recent_error = recent_unity_mcp_execution_error(logs)
    return {
        "connected": bool(health.get("ok") and active_count),
        "mcpServerReachable": bool(health.get("ok")),
        "mcpServerVersion": str(health.get("version") or ""),
        "unityMcpPackageVersion": read_unity_mcp_package_version(project_root),
        "unityInstanceRegistered": bool(active_count),
        "selectedInstanceMatched": matched,
        "activeInstanceCount": active_count,
        "vrcForgeToolsRegistered": False,
        "totalTools": 0,
        "vrcForgeToolsCount": 0,
        "missingRequiredVrcForgeTools": sorted(CORE_TOOL_NAMES),
        "toolsError": str(recent_error.get("message") or recent_error.get("detail") or ""),
        "error": str(health.get("error") or instances.get("error") or ""),
    }


def verify_unity_mcp_execution_connection(settings: Settings, logs: DashboardLogs) -> tuple[bool, dict[str, Any]]:
    _ = settings
    recent_error = recent_unity_mcp_execution_error(logs)
    if recent_error:
        return False, {
            "mode": "recent-log-scan",
            "error": "Recent Unity MCP execution disconnect detected.",
            "recentError": recent_error,
        }
    return True, {
        "mode": "recent-log-scan",
        "message": "No recent Unity MCP execution disconnect was recorded.",
    }


def unity_repair_stable_tool_poll_settings(settings: Settings, wait_seconds: int) -> Settings:
    poll_settings = copy.copy(settings)
    current_timeout = int(getattr(poll_settings, "unity_mcp_timeout_seconds", 0) or 0)
    stable_timeout = min(max(int(wait_seconds or 0), 8), 10)
    poll_settings.unity_mcp_timeout_seconds = min(max(current_timeout, stable_timeout), 10)
    return poll_settings


def resolve_unity_editor_path_for_repair(
    project_root: Path, requested_path: str = "", *, running_processes: list[dict[str, Any]] | None = None,
) -> tuple[Path | None, str]:
    editor_version = projects.parse_editor_version(project_root / "ProjectSettings" / "ProjectVersion.txt")
    if not editor_version or editor_version == "Unknown":
        return None, "not-found"

    candidates: list[tuple[str, Path]] = []
    if requested_path.strip():
        candidates.append(("request", Path(requested_path.strip()).expanduser()))
    if selection.DASHBOARD_STATE.unity_editor_path.strip():
        candidates.append(("settings", Path(selection.DASHBOARD_STATE.unity_editor_path.strip()).expanduser()))

    if running_processes is None:
        running_processes = list_running_unity_processes()
    for process in running_processes:
        executable = str(process.get("executablePath") or "").strip()
        if executable and unity_process_exactly_matches_project(process, project_root):
            candidates.append(("running-unity-project", Path(executable)))

    candidates.extend(("unity-hub", path) for path in unity_hub_editor_paths(editor_version))
    for base_value in [
        os.environ.get("ProgramFiles", ""),
        os.environ.get("ProgramFiles(x86)", ""),
        os.environ.get("LOCALAPPDATA", ""),
    ]:
        if not base_value:
            continue
        base = Path(base_value)
        candidates.extend(
            [
                ("unity-hub", base / "Unity" / "Hub" / "Editor" / editor_version / "Editor" / "Unity.exe"),
                ("unity-hub", base / "Programs" / "Unity" / "Hub" / "Editor" / editor_version / "Editor" / "Unity.exe"),
            ]
        )

    seen: set[str] = set()
    for source, candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            resolved = candidate
        key = str(resolved).casefold()
        if key in seen:
            continue
        seen.add(key)
        if resolved.is_file() and read_unity_editor_version(resolved) == editor_version:
            return resolved, source
    return None, "not-found"


def close_unity_project_gracefully(project_root: Path, timeout_seconds: int) -> tuple[bool, str, dict[str, Any]]:
    try:
        processes = list_running_unity_processes(require_discovery_evidence=True)
    except UnityProcessDiscoveryUnavailable:
        return False, "Unity process evidence is unavailable, so VRCForge did not close any editor.", {
            "processCount": 0,
            "evidenceAvailable": False,
        }
    matching = [process for process in processes if unity_process_exactly_matches_project(process, project_root)]
    if not processes:
        return True, "Unity is not currently running; launch can proceed.", {"processCount": 0}
    if not matching:
        return False, "No running Unity process clearly matched the selected project, so VRCForge did not close any editor.", {"processCount": len(processes)}

    results: list[dict[str, Any]] = []
    for process in matching:
        process_id = int(process["processId"])
        close_requested = request_windows_process_close(process_id)
        exited = wait_for_process_exit(process_id, timeout_seconds)
        result = {"pid": process_id, "ok": exited, "closeRequested": close_requested, "exited": exited}
        results.append(result)
        if not exited:
            return False, "Unity did not exit after a normal close request. Save or close Unity manually, then Retry.", {"processes": results}

    return True, "Unity closed cleanly.", {"processes": results}


def launch_unity_project(editor_path: Path, project_root: Path) -> tuple[bool, str]:
    try:
        launch_unity_subprocess(
            [
                str(editor_path),
                "-projectPath",
                str(project_root),
                "-executeMethod",
                "VRCForge.Editor.McpBridgeBootstrap.StartBridgeNow",
            ],
            editor_path,
            project_root,
        )
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)
    return True, ""


def launch_unity_subprocess(command: list[str], editor_path: Path, project_root: Path) -> subprocess.Popen[str]:
    internal_dir = pyinstaller_internal_dir()
    if internal_dir:
        set_windows_dll_directory(None)
    try:
        return subprocess.Popen(
            command,
            cwd=unity_launch_working_directory(editor_path, project_root),
            env=unity_launch_environment(),
            # The editor is user-owned and must survive closing the desktop's backend job.
            creationflags=getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0),
        )
    finally:
        if internal_dir:
            set_windows_dll_directory(str(internal_dir))


def unity_launch_working_directory(editor_path: Path, project_root: Path) -> str:
    if editor_path.parent.is_dir():
        return str(editor_path.parent)
    if project_root.is_dir():
        return str(project_root)
    return str(Path.home())


def pyinstaller_internal_dir() -> Path | None:
    candidates = []
    if getattr(sys, "_MEIPASS", ""):
        candidates.append(Path(str(getattr(sys, "_MEIPASS"))))
    candidates.append(runtime_paths.ROOT_DIR / "backend" / "_internal")
    candidates.append(Path(sys.executable).resolve().parent / "_internal")
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return None


def set_windows_dll_directory(path: str | None) -> None:
    if os.name != "nt":
        return
    ctypes.windll.kernel32.SetDllDirectoryW(path)


def unity_launch_environment() -> dict[str, str]:
    env = os.environ.copy()
    path_entries = [entry for entry in env.get("PATH", "").split(os.pathsep) if entry]
    blocked_dirs = [
        runtime_paths.ROOT_DIR / "backend" / "_internal",
        Path(sys.executable).resolve().parent / "_internal",
    ]
    filtered_entries: list[str] = []
    for entry in path_entries:
        entry_path = Path(entry).resolve(strict=False)
        if any(path_is_under(entry_path, blocked) for blocked in blocked_dirs):
            continue
        filtered_entries.append(entry)
    env["PATH"] = os.pathsep.join(filtered_entries)
    for key in list(env):
        if key.startswith("_PYI_"):
            env.pop(key, None)
    return env


def path_is_under(child: Path, parent: Path) -> bool:
    try:
        child.resolve(strict=False).relative_to(parent.resolve(strict=False))
        return True
    except ValueError:
        return False


def resolve_unity_mcp_repair_project(project_path: str) -> Path:
    candidate_text = project_path.strip() or selection.DASHBOARD_STATE.selected_project_path.strip()
    if not candidate_text:
        raise RuntimeError("No Unity project is selected. Select a Unity project first, then run Repair bridge.")
    candidate = Path(normalize_path_string(candidate_text))
    if not projects.is_unity_project_path(candidate):
        raise RuntimeError("Selected path is not a Unity project root. Select the project root containing Assets, Packages, and ProjectSettings.")
    # Unity subprocesses have a different working directory from Doctor.
    return candidate.absolute()


def _unity_editor_process_state(project_root: Path) -> str:
    """Only report a closed Editor when exact-project process discovery proves absence."""
    try:
        processes = list_running_unity_processes(require_discovery_evidence=True)
    except Exception:  # noqa: BLE001 - uncertain process state must preserve the original Core failure.
        return "unknown"
    if any(unity_process_exactly_matches_project(process, project_root) for process in processes):
        return "running"
    if any(not extract_unity_project_path_from_command_line(str(process.get("commandLine") or "")) for process in processes):
        return "unknown"
    return "closed"


def project_editor_state(project_root: Path) -> str:
    """Fresh occupancy snapshot. Only 'absent' permits offline work; this is not a lease."""
    from backend.workspace.editor_occupancy import check_editor_lock, editor_project

    try:
        if os.name != "nt" or psutil is None or not project_root.is_absolute() or not project_root.is_dir():
            return "unknown"
        rows = _enumerate_windows_process_names(require_discovery_evidence=True)
        uncertain = not rows
        for row in rows:
            name = row.get("name")
            if not name:
                uncertain = True
                continue
            if name.casefold() != "unity.exe":
                continue
            pid = row.get("pid")
            if type(pid) is not int or pid <= 0:
                uncertain = True
                continue
            try:
                # Read raw argv for every Editor, including import workers, without a cached process list.
                path = editor_project(psutil.Process(pid).cmdline())
                if path is None:
                    uncertain = True
                elif path.samefile(project_root):
                    return "running"
            except (OSError, ValueError, psutil.Error):
                uncertain = True
        if uncertain:
            return "unknown"
        check_editor_lock(project_root)
    except Exception:  # A failed snapshot or an unattributed lock cannot authorize disk-only recovery.
        return "unknown"
    return "absent"
