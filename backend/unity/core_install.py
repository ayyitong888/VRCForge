"""Install, verify, and restore the bundled Unity Core in a selected project."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import sys
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import vrcforge_runtime_paths as runtime_paths
from backend.common.paths import path_is_reparse_or_link
from backend.common.values import ensure_dict
from backend.tools.contracts import AgentGatewayError
from backend.unity.editor_compile_log import read_project_compile_errors
from backend.workspace import processes as workspace_processes, projects as workspace_projects
from core_upgrade_readiness import CORE_COMPILE_FAILURE_MESSAGE, core_compile_failure_guidance
from unity_mcp_core_client import probe_unity_mcp_core_diagnostics
from unity_mcp_tool_contract import CORE_UPDATE_REQUIRED_CAUSE, CORE_UPDATE_REQUIRED_MESSAGE, is_outdated_core_tool_contract


def _resolve_install_source_assets() -> Path:
    candidates = [
        runtime_paths.ROOT_DIR / "Assets" / "VRCForge",
        runtime_paths.ROOT_DIR / "unity_plugin" / "Assets" / "VRCForge",
    ]
    for candidate in candidates:
        if candidate.is_dir():
            return candidate.resolve()
    raise RuntimeError("Source Assets/VRCForge folder was not found in the source tree or packaged payload.")


def _unity_core_tree_identity(root: Path) -> dict[str, Any]:
    resolved = root.resolve()
    if not resolved.is_dir() or path_is_reparse_or_link(resolved):
        raise RuntimeError(f"Unity Core tree is unavailable or unsafe: {resolved}")
    digest = hashlib.sha256(b"vrcforge.unity-core-tree.v1\0")
    file_count = 0
    for path in sorted(resolved.rglob("*"), key=lambda item: item.relative_to(resolved).as_posix()):
        if path_is_reparse_or_link(path):
            raise RuntimeError(f"Unity Core tree contains a link or reparse point: {path}")
        if path.is_dir():
            continue
        if not path.is_file():
            raise RuntimeError(f"Unity Core tree contains an unsupported entry: {path}")
        relative = path.relative_to(resolved).as_posix()
        content = path.read_bytes()
        content_sha256 = hashlib.sha256(content).hexdigest()
        digest.update(relative.encode("utf-8", errors="strict"))
        digest.update(b"\0")
        digest.update(str(len(content)).encode("ascii"))
        digest.update(b"\0")
        digest.update(content_sha256.encode("ascii"))
        digest.update(b"\0")
        file_count += 1
    if file_count <= 0:
        raise RuntimeError("Unity Core tree is empty.")
    return {
        "schema": "vrcforge.unity_core_tree_identity.v1",
        "root": str(resolved),
        "fileCount": file_count,
        "sha256": digest.hexdigest(),
    }


def _unity_core_compiled_identity(source_assets: Path) -> dict[str, Any]:
    """Read the compatibility constants used by the shipped Core."""

    required = (
        (source_assets / "Editor" / "MCP" / "VRCForgeMcpCoreServer.cs", "Unity Core server source"),
        (source_assets / "Editor" / "MCP" / "VRCForgeMcpToolContract.cs", "Unity Core tool contract"),
    )
    for path, label in required:
        if not path.is_file():
            raise RuntimeError(f"The {label} is missing: {path}")
    contract_text = (source_assets / "Editor" / "MCP" / "VRCForgeMcpToolContract.cs").read_text(
        encoding="utf-8-sig"
    )
    server_text = (source_assets / "Editor" / "MCP" / "VRCForgeMcpCoreServer.cs").read_text(
        encoding="utf-8-sig"
    )

    def compiled_constant(source: str, name: str) -> str:
        match = re.search(
            rf'\b(?:internal|private)\s+const\s+string\s+{re.escape(name)}\s*=\s*"([^"]+)"\s*;',
            source,
        )
        if match is None:
            raise RuntimeError(f"The packaged Unity Core compiled identity is missing {name}.")
        return match.group(1)

    return {
        "coreIdentity": compiled_constant(contract_text, "CoreIdentity"),
        "coreVersion": compiled_constant(contract_text, "ProductVersion"),
        "handshakeProtocol": compiled_constant(contract_text, "HandshakeProtocol"),
        "toolContractVersion": compiled_constant(contract_text, "ToolContractVersion"),
        "protocolRange": {
            "minimum": compiled_constant(server_text, "MinimumProtocolVersion"),
            "maximum": compiled_constant(server_text, "MaximumProtocolVersion"),
        },
        "versionSource": "compiled_constant",
    }


def _verified_unity_core_source_identity(source_assets: Path) -> dict[str, Any]:
    """Read compatibility identity and fingerprint the tree for installation."""

    compiled_identity = _unity_core_compiled_identity(source_assets)
    return {
        "schema": "vrcforge.unity_core_source.v1",
        "sourceAssets": str(source_assets),
        "coreTree": _unity_core_tree_identity(source_assets),
        "compiledIdentity": compiled_identity,
    }


def _new_install_backup_path(backup_root: Path, prefix: str) -> Path:
    backup_root.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    candidate = backup_root / f"{prefix}_{timestamp}"
    suffix = 1
    while candidate.exists() or candidate.with_suffix(candidate.suffix + ".meta").exists():
        candidate = backup_root / f"{prefix}_{timestamp}_{suffix}"
        suffix += 1
    return candidate


def _remove_path_with_meta(path: Path) -> None:
    if path.exists():
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
    meta = Path(str(path) + ".meta")
    if meta.exists():
        if meta.is_dir():
            shutil.rmtree(meta)
        else:
            meta.unlink()


def _move_path_with_meta(source: Path, destination: Path) -> None:
    shutil.move(str(source), str(destination))
    meta = Path(str(source) + ".meta")
    if meta.exists():
        shutil.move(str(meta), str(Path(str(destination) + ".meta")))


def _copy_tree_clean_with_meta(source: Path, destination: Path) -> None:
    expected_identity = _unity_core_tree_identity(source)
    _remove_path_with_meta(destination)
    shutil.copytree(source, destination)
    source_meta = Path(str(source) + ".meta")
    destination_meta = Path(str(destination) + ".meta")
    if source_meta.exists() and not destination_meta.exists():
        if source_meta.is_dir():
            shutil.copytree(source_meta, destination_meta)
        else:
            shutil.copy2(source_meta, destination_meta)
    installed_identity = _unity_core_tree_identity(destination)
    if (
        installed_identity["fileCount"] != expected_identity["fileCount"]
        or installed_identity["sha256"] != expected_identity["sha256"]
    ):
        raise RuntimeError("Unity Core copy readback does not match the source tree.")


def _preserve_unmanaged_unity_core_entries(
    previous_tree: Path,
    verified_source_tree: Path,
    installed_tree: Path,
) -> dict[str, Any]:
    """Restore project files that are not owned by the verified Core payload."""

    _unity_core_tree_identity(previous_tree)
    _unity_core_tree_identity(verified_source_tree)
    _unity_core_tree_identity(installed_tree)
    source_entries = {
        path.relative_to(verified_source_tree).as_posix(): path.is_dir()
        for path in verified_source_tree.rglob("*")
    }
    preserved_files: list[str] = []
    preserved_directories: list[str] = []
    preserved_bytes = 0

    for previous_path in sorted(
        previous_tree.rglob("*"),
        key=lambda item: item.relative_to(previous_tree).as_posix(),
    ):
        if path_is_reparse_or_link(previous_path):
            raise RuntimeError(f"Retained Unity project content contains a link or reparse point: {previous_path}")
        relative = previous_path.relative_to(previous_tree)
        relative_posix = relative.as_posix()
        if relative_posix in source_entries:
            continue
        destination = installed_tree / relative
        for parent in relative.parents:
            if str(parent) == ".":
                continue
            parent_posix = parent.as_posix()
            if parent_posix in source_entries and source_entries[parent_posix] is False:
                raise RuntimeError(
                    "Verified Unity Core payload conflicts with retained project content at "
                    f"{relative_posix}."
                )
        if previous_path.is_dir():
            destination.mkdir(parents=True, exist_ok=True)
            preserved_directories.append(relative_posix)
            continue
        if not previous_path.is_file():
            raise RuntimeError(f"Retained Unity project content contains an unsupported entry: {previous_path}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(previous_path, destination)
        if hashlib.sha256(destination.read_bytes()).digest() != hashlib.sha256(previous_path.read_bytes()).digest():
            raise RuntimeError(f"Retained Unity project content failed copy verification: {relative_posix}")
        preserved_files.append(relative_posix)
        preserved_bytes += previous_path.stat().st_size

    return {
        "schema": "vrcforge.unity_core_unmanaged_preservation.v1",
        "fileCount": len(preserved_files),
        "directoryCount": len(preserved_directories),
        "byteCount": preserved_bytes,
        "paths": preserved_files,
    }


def _signal_installed_unity_core_refresh(target_vrcforge: Path) -> dict[str, Any]:
    """Advance one installed Core source timestamp so Unity notices the replacement."""

    signal_path = target_vrcforge / "Editor" / "MCP" / "VRCForgeMcpCoreServer.cs"
    if not signal_path.is_file():
        raise RuntimeError("Installed Unity Core refresh signal source is missing.")
    before = signal_path.stat()
    requested_mtime_ns = max(time.time_ns(), before.st_mtime_ns + 1_000_000)
    os.utime(signal_path, ns=(before.st_atime_ns, requested_mtime_ns))
    after = signal_path.stat()
    if after.st_mtime_ns <= before.st_mtime_ns:
        raise RuntimeError("Installed Unity Core refresh signal timestamp did not advance.")
    return {
        "schema": "vrcforge.unity_core_refresh_signal.v1",
        "assetPath": "Assets/VRCForge/Editor/MCP/VRCForgeMcpCoreServer.cs",
        "previousModifiedUnixNs": before.st_mtime_ns,
        "modifiedUnixNs": after.st_mtime_ns,
        "contentChanged": False,
    }


def _restore_install_backup(backup_path: Path | None, target_path: Path) -> None:
    if backup_path is None or not backup_path.exists():
        return
    expected_identity = _unity_core_tree_identity(backup_path)
    failed_target: Path | None = None
    if target_path.exists() or Path(str(target_path) + ".meta").exists():
        failed_target = _new_install_backup_path(backup_path.parent, "FailedVRCForgeInstall")
        _move_path_with_meta(target_path, failed_target)
    try:
        _copy_tree_clean_with_meta(backup_path, target_path)
        restored_identity = _unity_core_tree_identity(target_path)
        if (
            restored_identity["fileCount"] != expected_identity["fileCount"]
            or restored_identity["sha256"] != expected_identity["sha256"]
        ):
            raise RuntimeError("Restored Unity Core readback does not match the retained backup.")
    except Exception:
        # The retained backup is never moved or deleted. Preserve any failed
        # target separately so an explicitly approved recovery still has both
        # sides of the transaction available.
        raise


def install_vrcforge_into_unity_project(
    project_root: Path,
    *,
    migrate_legacy: bool = True,
    require_verified_source: bool = False,
) -> dict[str, Any]:
    resolved_project = project_root.expanduser().resolve()
    target_assets_root = resolved_project / "Assets"
    target_packages_root = resolved_project / "Packages"
    target_manifest = target_packages_root / "manifest.json"
    target_project_version = resolved_project / "ProjectSettings" / "ProjectVersion.txt"
    target_vrcforge = target_assets_root / "VRCForge"
    legacy_target = target_assets_root / "VRCAutoRig"
    state_root = resolved_project / ".vrcforge"
    backup_root = state_root / "backups"
    source_assets = _resolve_install_source_assets()
    if require_verified_source:
        _verified_unity_core_source_identity(source_assets)

    for required, label in (
        (target_assets_root, "Assets"),
        (target_manifest, "Packages/manifest.json"),
        (target_project_version, "ProjectSettings/ProjectVersion.txt"),
    ):
        if not required.exists():
            raise RuntimeError(f"Target Unity project is missing {label}: {required}")

    try:
        manifest = json.loads(target_manifest.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Target Packages/manifest.json is invalid: {exc}") from exc
    if not isinstance(manifest, dict):
        raise RuntimeError("manifest root is not an object")

    backups: dict[str, str] = {}
    install_started = False
    refresh_signal: dict[str, Any] | None = None
    unmanaged_preservation: dict[str, Any] | None = None
    legacy_backup: Path | None = None
    vrcforge_backup: Path | None = None
    try:
        backup_root.mkdir(parents=True, exist_ok=True)
        if migrate_legacy and legacy_target.exists():
            legacy_backup = _new_install_backup_path(backup_root, "VRCAutoRig")
            _move_path_with_meta(legacy_target, legacy_backup)
            backups["legacy"] = str(legacy_backup)

        if target_vrcforge.exists():
            vrcforge_backup = _new_install_backup_path(backup_root, "VRCForge")
            _move_path_with_meta(target_vrcforge, vrcforge_backup)
            backups["vrcforge"] = str(vrcforge_backup)

        install_started = True
        _copy_tree_clean_with_meta(source_assets, target_vrcforge)
        if vrcforge_backup is not None:
            unmanaged_preservation = _preserve_unmanaged_unity_core_entries(
                vrcforge_backup,
                source_assets,
                target_vrcforge,
            )
        refresh_signal = _signal_installed_unity_core_refresh(target_vrcforge)

    except Exception:
        if legacy_backup is not None:
            _restore_install_backup(legacy_backup, legacy_target)
        if vrcforge_backup is not None:
            _restore_install_backup(vrcforge_backup, target_vrcforge)
        elif install_started:
            _remove_path_with_meta(target_vrcforge)
        raise

    from unity_editor_refresh import request_installed_core_refresh
    refresh_signal["editorRequest"] = request_installed_core_refresh(resolved_project)
    summary_parts = [
        f"Installed Assets/VRCForge into: {resolved_project}",
        f"Project backups are under: {backup_root}",
        "VRCForge MCP Core is bundled; no separate Unity MCP package is required.",
    ]
    return {
        "summary": "\n".join(summary_parts),
        "projectPath": str(resolved_project),
        "sourceAssets": str(source_assets),
        "sourceMcpPackage": "",
        "backupRoot": str(backup_root),
        "backups": backups,
        "installedMcp": False,
        "configuredMcp": True,
        "mcpCoreBundled": True,
        "unmanagedPreservation": unmanaged_preservation,
        "refreshSignal": refresh_signal,
    }


async def install_project_core(project_path: str, *, launch_unity: bool) -> dict[str, Any]:
    project_root = Path(project_path)
    result = await asyncio.to_thread(
        install_vrcforge_into_unity_project, project_root, require_verified_source=bool(getattr(sys, "frozen", False)),
    )
    if launch_unity:
        editor, _ = await asyncio.to_thread(workspace_processes.resolve_unity_editor_path_for_repair, project_root)
        result["launchedUnity"] = editor is not None
        if editor is None:
            result["unityLaunchMessage"] = "Open the project with its matching Unity editor using Unity Hub."
        else:
            workspace_processes.launch_unity_subprocess([str(editor), "-projectPath", project_path], editor, project_root)
    return result


def _compile_snapshot_payload(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    structured = value.get("structuredContent")
    if not isinstance(structured, dict):
        return None
    data = structured.get("data")
    if isinstance(data, dict):
        return data
    return structured if isinstance(structured.get("errorCount"), int) else None


def _latest_vrcforge_core_startup_diagnostic() -> dict[str, Any] | None:
    """Return the latest bounded Core startup failure from Unity's local Editor log."""

    local_app_data = str(os.environ.get("LOCALAPPDATA") or "").strip()
    if not local_app_data:
        return None
    log_path = Path(local_app_data) / "Unity" / "Editor" / "Editor.log"
    try:
        with log_path.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - 512 * 1024), os.SEEK_SET)
            text = stream.read().decode("utf-8", errors="replace")
        matches = re.findall(r"\[VRCForge MCP\] Core failed to start:\s*([^\r\n]+)", text)
        if not matches:
            return None
        return {
            "schema": "vrcforge.core_startup_diagnostic.v1",
            "message": matches[-1].strip()[:2000],
            "source": "unity_editor_log",
            "logModifiedAt": datetime.fromtimestamp(
                log_path.stat().st_mtime,
                tz=timezone.utc,
            ).isoformat(),
        }
    except OSError:
        return None


def _unity_core_startup_route(
    project_path: str,
    expected_identity: dict[str, Any],
    status_args: dict[str, Any],
    *,
    startup_failed: bool = False,
) -> dict[str, Any]:
    project_root = Path(project_path)
    core_assets = project_root / "Assets" / "VRCForge"
    try:
        installed_identity = _unity_core_compiled_identity(core_assets)
    except (OSError, RuntimeError, UnicodeError):
        return {}

    if installed_identity != expected_identity:
        return {
            "recommendedAction": "diagnose_installed_core_mismatch",
            "installedCoreIdentity": installed_identity,
        }

    editor_state = workspace_processes._unity_editor_process_state(project_root)
    if editor_state == "closed":
        return {
            "recommendedAction": "open_matching_unity_editor",
            "installedCoreIdentity": installed_identity,
            "nextAction": {"tool": "unity_open_project", "arguments": {"projectPath": project_path}},
        }
    if startup_failed:
        return {"recommendedAction": "inspect_unity_startup_error", "installedCoreIdentity": installed_identity}
    return {
        "recommendedAction": "recheck_core_after_editor_startup" if editor_state == "running" else "verify_editor_state",
        "installedCoreIdentity": installed_identity,
        **(_unity_core_status_retry(project_path, status_args) if editor_state == "running" else {}),
    }


def _unity_core_status_retry(project_path: str, status_args: dict[str, Any]) -> dict[str, Any]:
    return {
        "nextAction": {
            "tool": "unity_core_upgrade_status",
            "arguments": {
                "projectPath": project_path,
                **{key: status_args[key] for key in ("installedAt", "refreshedAt", "timeoutSeconds", "maxErrors") if key in status_args},
            },
        },
    }


def core_upgrade_status_sync(params: dict[str, Any]) -> dict[str, Any]:
    """Read live Core readiness or verify a known installation's compilation."""

    project_value = str((params or {}).get("projectPath") or "").strip()
    if not project_value:
        raise AgentGatewayError("projectPath is required for Core upgrade status.", status_code=400)
    project_path = workspace_projects.resolve_target_project(project_value)
    refreshed_at = str((params or {}).get("refreshedAt") or "").strip()
    expected = _unity_core_compiled_identity(_resolve_install_source_assets())
    descriptor_path = Path(project_path) / "Library" / "VRCForge" / "mcp-core.json"
    if not descriptor_path.is_file():
        source_present = (
            Path(project_path) / "Assets" / "VRCForge" / "Editor" / "MCP" / "VRCForgeMcpCoreServer.cs"
        ).is_file()
        install_boundary = str((params or {}).get("installedAt") or "").strip()
        compile_failure = read_project_compile_errors(Path(project_path), after=install_boundary or refreshed_at) if source_present else None
        startup_diagnostic = _latest_vrcforge_core_startup_diagnostic() if source_present and not compile_failure else None
        # Shared Editor.log cannot settle this installation.
        unscoped_startup_failure = startup_diagnostic is not None and not install_boundary
        status = (
            "compile_failed"
            if compile_failure
            else "core_start_failed"
            if unscoped_startup_failure
            else "waiting_for_domain_reload"
            if source_present
            else "core_not_installed"
        )
        return {
            "ok": True,
            "schema": "vrcforge.core_upgrade_status.v1",
            "projectPath": project_path,
            "status": status,
            "toolExecutionStatus": "failed" if compile_failure else "ok",
            "ready": False,
            "coreConnected": False,
            "handshakeVerified": False,
            "compileReplyReceived": False,
            "processIdentityStatus": "unknown",
            "compileSnapshotAfterRefresh": None,
            "refreshedAt": refreshed_at,
            **(
                {"errorCode": status, "error": CORE_COMPILE_FAILURE_MESSAGE, **core_compile_failure_guidance()}
                if compile_failure
                else _unity_core_startup_route(project_path, expected, params, startup_failed=unscoped_startup_failure)
                if source_present
                else {"recommendedAction": "install_missing_core"}
            ),
            "expectedCompiledIdentity": expected,
            "runtimeCoreInfo": None,
            "runtimeIdentityMatchesTarget": False,
            "console": compile_failure or {
                "captureComplete": False,
                "isCompiling": None,
                "errorCount": None,
                "warningCount": None,
                "source": "unavailable_without_runtime_descriptor",
            },
            "consoleErrorCount": compile_failure["errorCount"] if compile_failure else None,
            "consoleCaptureComplete": False,
            "installedAt": install_boundary,
            "diagnostics": {
                "schema": "vrcforge.core_diagnostics.v1",
                "descriptorPresent": False,
                "coreSourcePresent": source_present,
                "startupDiagnostic": startup_diagnostic,
                "transportError": "Core runtime descriptor is missing; no Core tool was routed.",
                "toolRoutingStarted": False,
                "mutationStarted": False,
                "committed": False,
                "commitState": "not_started",
            },
        }
    diagnostics = probe_unity_mcp_core_diagnostics(
        project_path,
        timeout_seconds=float((params or {}).get("timeoutSeconds") or 3.0),
        max_errors=int((params or {}).get("maxErrors") or 30),
    )
    core_info = diagnostics.get("coreInfo") if isinstance(diagnostics.get("coreInfo"), dict) else None
    installed_at_value = str((params or {}).get("installedAt") or "").strip()
    compile_result = diagnostics.get("compileResult")
    live_read = _compile_snapshot_payload(compile_result)
    process_id = (core_info or {}).get("processId")
    compile_process_id = (live_read or {}).get("unityProcessId")
    # The speculative compile snapshot copied from Core info has no tool envelope.
    tool_is_error = (compile_result or {}).get("isError") if isinstance(compile_result, dict) else None
    compile_reply_received = diagnostics.get("compileReplyReceived") is True
    handshake_verified = diagnostics.get("handshakeVerified") is True and not diagnostics.get("handshakeError")
    process_identity = "unknown"
    missing_fields = []
    if compile_reply_received and tool_is_error is not True:
        if not handshake_verified:
            missing_fields.append("handshakeVerified")
        elif (type(process_id) is int and process_id > 0
              and type(compile_process_id) is int and compile_process_id > 0):
            process_identity = "matched" if compile_process_id == process_id else "mismatch"
        if tool_is_error is not False or (live_read or {}).get("ok") is not True:
            missing_fields.append("compileResult.success")
        if type((live_read or {}).get("isCompiling")) is not bool:
            missing_fields.append("compileResult.isCompiling")
    live_tool_answered = (
        handshake_verified and compile_reply_received and tool_is_error is False
        and not missing_fields and process_identity != "mismatch"
    )
    compile_snapshot = (core_info or {}).get("compileSnapshot")
    if (not installed_at_value and live_tool_answered) or not isinstance(compile_snapshot, dict):
        compile_snapshot = live_read if live_tool_answered else None
    if core_info:
        missing_fields.extend(f"coreInfo.{key}" for key in (
            "coreIdentity", "coreVersion", "toolContractVersion", "protocolRange", "versionSource",
        ) if not core_info.get(key))
    identity_matches = bool(
        core_info
        and core_info.get("coreIdentity") == expected["coreIdentity"]
        and core_info.get("coreVersion") == expected["coreVersion"]
        and core_info.get("toolContractVersion") == expected["toolContractVersion"]
        and core_info.get("protocolRange") == expected["protocolRange"]
        and core_info.get("versionSource") == "compiled_constant"
    )
    error_count = (compile_snapshot or {}).get("errorCount")
    error_count = error_count if type(error_count) is int and error_count >= 0 else None
    is_compiling = (compile_snapshot or {}).get("isCompiling") is True
    capture_complete = (compile_snapshot or {}).get("captureComplete") is True
    from core_upgrade_readiness import compile_snapshot_is_fresh, core_update_action, snapshot_captured_after
    after_install = snapshot_captured_after(compile_snapshot, installed_at_value)
    after_refresh = snapshot_captured_after(compile_snapshot, refreshed_at)
    freshness_boundary = installed_at_value or refreshed_at
    snapshot_fresh = bool(freshness_boundary) and compile_snapshot_is_fresh(compile_snapshot, freshness_boundary)
    if process_identity == "mismatch":
        status = "core_process_mismatch"
    elif error_count and (after_install is True or (not installed_at_value and after_refresh is True)):
        status = "compile_failed_old_assembly_retained" if not identity_matches else "compile_failed"
    elif diagnostics.get("transportError") and (not handshake_verified or compile_reply_received):
        status = "core_unreachable"
    elif diagnostics.get("handshakeError"):
        status = "core_unreachable"
    elif tool_is_error is True:
        status = "core_read_failed"
    elif missing_fields or (compile_reply_received and not live_tool_answered):
        status = "core_read_incomplete"
    elif installed_at_value and is_compiling:
        status = "compiling"
    elif not identity_matches:
        status = "waiting_for_domain_reload"
    elif not live_tool_answered:
        status = "waiting_for_core_read"
    elif not installed_at_value:
        status = "compiling" if is_compiling else "ready"
    elif not capture_complete:
        status = "waiting_for_console_snapshot"
    elif not snapshot_fresh:
        status = "waiting_for_post_install_compile"
    else:
        status = "ready"
    editor_wait = None
    if handshake_verified and not compile_reply_received and diagnostics.get("businessReadTimedOut") is True:
        from unity_editor_wait_diagnostics import diagnose_unity_editor_wait

        editor_wait = diagnose_unity_editor_wait(project_path, core_info)
        wait_state = editor_wait["state"]
        if wait_state == "native_dialog":
            status = "waiting_for_user_editor_dialog"
        elif wait_state in {"compiling", "editor_not_responding"}:
            status = wait_state
        elif wait_state in {"importing", "editor_progress"}:
            status = "editor_busy"
    startup_route = {}
    transport_error = str(diagnostics.get("transportError") or "").casefold()
    connection_refused = any(text in transport_error for text in ("winerror 10061", "connection refused", "actively refused"))
    if status == "waiting_for_domain_reload" or (status == "core_unreachable" and connection_refused):
        startup_route = _unity_core_startup_route(project_path, expected, params)
        installed = startup_route.get("installedCoreIdentity")
        if (status == "waiting_for_domain_reload" and not freshness_boundary and handshake_verified
                and (core_info or {}).get("versionSource") == "compiled_constant"
                and is_outdated_core_tool_contract((core_info or {}).get("toolContractVersion"))
                and not is_outdated_core_tool_contract(expected["toolContractVersion"])
                and (installed is None or is_outdated_core_tool_contract(installed.get("toolContractVersion")))):
            status = CORE_UPDATE_REQUIRED_CAUSE
            startup_route.update(reason=CORE_UPDATE_REQUIRED_MESSAGE,
                                 recommendedAction="update_core", nextAction=core_update_action(project_path))
    elif status == "waiting_for_core_read":
        startup_route = _unity_core_status_retry(project_path, params)
    elif status == "core_read_incomplete":
        startup_route = {
            "missingFields": missing_fields,
            "reason": "Core replied but the receipt cannot verify a successful live compile read for the selected project.",
            "recommendedAction": "Inspect the missing fields and the installed Core identity before choosing another read or updating Core.",
        }
    elif status == "core_process_mismatch":
        startup_route = {
            "reason": "The compile reply and Core info identify different editor processes.",
            "recommendedAction": "Check the exact project's active editor before retrying the status read.",
        }
    elif status == "core_read_failed":
        startup_route = {
            "reason": "Core returned a tool error from the live compile read.",
            "recommendedAction": "Inspect diagnostics.compileResult before choosing another read.",
        }
    elif status in {"compiling", "waiting_for_console_snapshot", "waiting_for_post_install_compile"}:
        startup_route = {
            "recommendedAction": "recheck_core_after_compilation",
            **_unity_core_status_retry(project_path, params),
        }
    elif status == "editor_busy":
        startup_route = _unity_core_status_retry(project_path, params)
    elif status == "waiting_for_user_editor_dialog":
        startup_route = {"recommendedAction": "resolve_observed_unity_editor_dialog"}
    elif status == "editor_not_responding":
        startup_route = {"recommendedAction": "check_unresponsive_unity_editor"}
    if editor_wait:
        startup_route.update(
            editorDiagnostics=editor_wait, reason=editor_wait["reason"], next=editor_wait["next"],
        )
    return {
        "ok": True,
        "schema": "vrcforge.core_upgrade_status.v1",
        "projectPath": project_path,
        "status": status,
        "ready": status == "ready",
        "coreConnected": bool(core_info),
        "handshakeVerified": handshake_verified,
        "compileReplyReceived": compile_reply_received,
        "processIdentityStatus": process_identity,
        "toolExecutionStatus": "failed" if status.startswith("compile_failed") else "ok",
        **({"errorCode": status,
            "error": f"Unity compilation reported {error_count} error(s). See console.errors for diagnostics.",
            **core_compile_failure_guidance()}
           if status.startswith("compile_failed") else {}),
        **startup_route,
        "expectedCompiledIdentity": expected,
        "runtimeCoreInfo": core_info,
        "runtimeIdentityMatchesTarget": identity_matches,
        "console": compile_snapshot,
        "consoleErrorCount": (
            error_count
            if compile_snapshot and (after_refresh if refreshed_at else after_install) is True
            else None
        ),
        "consoleCaptureComplete": capture_complete,
        "compileSnapshotFresh": snapshot_fresh,
        "compileSnapshotAfterRefresh": after_refresh,
        "refreshedAt": refreshed_at,
        "installedAt": installed_at_value,
        "diagnostics": diagnostics,
    }


def agent_core_upgrade_status_sync(
    params: dict[str, Any], *, confirm_selection: Callable[[dict[str, Any], Any], None],
) -> dict[str, Any]:
    receipt = core_upgrade_status_sync(params)
    if receipt.get("ready") is True and receipt.get("handshakeVerified") is True:
        core = receipt.get("runtimeCoreInfo") or {}
        confirm_selection(receipt, core.get("processId"))
    return receipt


def install_verified_unity_core_sync(params: dict[str, Any]) -> dict[str, Any]:
    """Install one package-verified Core tree with a retained project backup."""

    project_value = str((params or {}).get("projectPath") or "").strip()
    if not project_value:
        raise AgentGatewayError(
            "projectPath is required for the atomic Unity Core install.",
            status_code=400,
        )
    project_path = workspace_projects.resolve_target_project(project_value)
    installed_at = datetime.now(timezone.utc).isoformat()
    source_assets = _resolve_install_source_assets()
    source_identity = _verified_unity_core_source_identity(source_assets)
    target_path = Path(project_path) / "Assets" / "VRCForge"
    before_identity = _unity_core_tree_identity(target_path) if target_path.is_dir() else None
    try:
        result = install_vrcforge_into_unity_project(
            Path(project_path),
            migrate_legacy=False,
            require_verified_source=True,
        )
    except Exception as exc:
        after_identity = _unity_core_tree_identity(target_path) if target_path.is_dir() else None
        restored = (
            before_identity is None and after_identity is None
        ) or (
            before_identity is not None
            and after_identity is not None
            and before_identity["fileCount"] == after_identity["fileCount"]
            and before_identity["sha256"] == after_identity["sha256"]
        )
        return {
            "ok": False,
            "schema": "vrcforge.unity_core_install.v1",
            "status": "failed",
            "failureLayer": "project_file_transaction",
            "error": str(exc),
            "projectPath": project_path,
            "installedAt": installed_at,
            "sourceIdentity": source_identity,
            "mutationStarted": True,
            "committed": False,
            "commitState": "rolled_back" if restored else "unknown",
            "checkpointRecoveryRequired": not restored,
        }
    backup_path = str((result.get("backups") or {}).get("vrcforge") or "")
    installed_identity = _unity_core_tree_identity(target_path)
    from core_upgrade_readiness import installed_core_receipt
    return installed_core_receipt({
        "ok": True,
        "schema": "vrcforge.unity_core_install.v1",
        "status": "executed",
        "projectPath": project_path,
        "installedAt": installed_at,
        "sourceIdentity": source_identity,
        "backupPath": backup_path,
        "backupSha256": before_identity["sha256"] if before_identity is not None else "",
        "installedSha256": installed_identity["sha256"],
        "restoreRequiresApproval": bool(backup_path),
        "mutationStarted": True,
        "committed": True,
        "checkpointRecoveryRequired": False,
        "details": result,
    })


def prepare_verified_unity_core_install_request(
    params: dict[str, Any],
    _context: Any = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate and freeze the exact bundled-Core install before confirmation."""

    project_value = str((params or {}).get("projectPath") or (params or {}).get("project_path") or "").strip()
    if not project_value:
        raise AgentGatewayError(
            "projectPath is required for the atomic Unity Core install.",
            status_code=400,
        )
    project_path = workspace_projects.resolve_target_project(project_value)
    source_identity = _verified_unity_core_source_identity(_resolve_install_source_assets())
    compiled_identity = ensure_dict(source_identity.get("compiledIdentity"))
    return (
        {"projectPath": project_path},
        {
            "projectPath": Path(project_path).name,
            "source": "running_vrcforge_bundle",
            "coreVersion": str(compiled_identity.get("coreVersion") or ""),
            "toolContractVersion": str(compiled_identity.get("toolContractVersion") or ""),
            "coreTreeSha256": str(ensure_dict(source_identity.get("coreTree")).get("sha256") or ""),
        },
    )


def _require_core_tree_sha256(value: Any, field_name: str) -> str:
    normalized = str(value or "").strip().casefold()
    if not re.fullmatch(r"[0-9a-f]{64}", normalized):
        raise AgentGatewayError(f"{field_name} must be an exact SHA-256 receipt value.", status_code=400)
    return normalized


def _resolve_retained_core_backup(project_path: Path, value: Any) -> Path:
    raw = str(value or "").strip()
    if not raw:
        raise AgentGatewayError("backupPath is required for Unity Core restore.", status_code=400)
    requested = Path(raw).expanduser()
    if not requested.is_absolute():
        raise AgentGatewayError("backupPath must be the exact absolute path from the install receipt.", status_code=400)
    resolved = requested.resolve()
    backup_root = (project_path / ".vrcforge" / "backups").resolve()
    if resolved.parent != backup_root or not resolved.name.startswith("VRCForge"):
        raise AgentGatewayError(
            "backupPath must name one retained VRCForge Core backup directly inside this project's .vrcforge/backups folder.",
            status_code=400,
        )
    return resolved


def restore_unity_core_sync(params: dict[str, Any]) -> dict[str, Any]:
    """Restore one retained Core backup after an exact, approved receipt check."""

    raw = params or {}
    project_value = str(raw.get("projectPath") or "").strip()
    if not project_value:
        raise AgentGatewayError("projectPath is required for Unity Core restore.", status_code=400)
    project_path = Path(workspace_projects.resolve_target_project(project_value)).resolve()
    backup_path = _resolve_retained_core_backup(project_path, raw.get("backupPath"))
    expected_backup_sha256 = _require_core_tree_sha256(raw.get("backupSha256"), "backupSha256")
    expected_installed_sha256 = _require_core_tree_sha256(raw.get("installedSha256"), "installedSha256")
    target_path = project_path / "Assets" / "VRCForge"
    if not target_path.is_dir():
        raise AgentGatewayError("The currently installed Assets/VRCForge tree is missing; no restore was started.", status_code=409)

    backup_identity = _unity_core_tree_identity(backup_path)
    installed_identity = _unity_core_tree_identity(target_path)
    if backup_identity["sha256"] != expected_backup_sha256:
        raise AgentGatewayError("The retained Core backup no longer matches the install receipt.", status_code=409)
    if installed_identity["sha256"] != expected_installed_sha256:
        raise AgentGatewayError(
            "The installed Core changed after the receipt was issued; restore was refused without writing.",
            status_code=409,
        )

    backup_root = project_path / ".vrcforge" / "backups"
    safety_backup = _new_install_backup_path(backup_root, "VRCForgePreRestore")
    restored_at = datetime.now(timezone.utc).isoformat()
    _copy_tree_clean_with_meta(target_path, safety_backup)
    try:
        _copy_tree_clean_with_meta(backup_path, target_path)
    except Exception as restore_error:  # noqa: BLE001 - return the complete transaction state.
        compensation_error = ""
        compensated = False
        try:
            _copy_tree_clean_with_meta(safety_backup, target_path)
            compensated_identity = _unity_core_tree_identity(target_path)
            compensated = compensated_identity["sha256"] == installed_identity["sha256"]
            if not compensated:
                compensation_error = "Transaction compensation readback did not match the pre-restore Core."
        except Exception as exc:  # noqa: BLE001 - retained trees remain available for manual recovery.
            compensation_error = str(exc)
        return {
            "ok": False,
            "schema": "vrcforge.unity_core_restore.v1",
            "status": "failed",
            "failureLayer": "project_file_transaction",
            "error": str(restore_error),
            "compensationError": compensation_error,
            "projectPath": str(project_path),
            "backupPath": str(backup_path),
            "safetyBackupPath": str(safety_backup),
            "restoredAt": restored_at,
            "mutationStarted": True,
            "committed": False,
            "commitState": "rolled_back" if compensated else "unknown",
            "manualRecoveryRequired": not compensated,
        }

    restored_identity = _unity_core_tree_identity(target_path)
    if restored_identity["sha256"] != backup_identity["sha256"]:
        raise RuntimeError("Unity Core restore readback does not match the selected retained backup.")
    return {
        "ok": True,
        "schema": "vrcforge.unity_core_restore.v1",
        "status": "executed",
        "projectPath": str(project_path),
        "backupPath": str(backup_path),
        "backupSha256": backup_identity["sha256"],
        "replacedInstalledSha256": installed_identity["sha256"],
        "restoredSha256": restored_identity["sha256"],
        "persistenceState": "persisted",
        "readbackVerified": True,
        "safetyBackupPath": str(safety_backup),
        "safetyBackupSha256": installed_identity["sha256"],
        "restoredAt": restored_at,
        "mutationStarted": True,
        "committed": True,
        "commitState": "complete",
        "manualRecoveryRequired": False,
    }
