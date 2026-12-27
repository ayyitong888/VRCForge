from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

try:
    import winreg
except ImportError:  # pragma: no cover - non-Windows hosts.
    winreg = None  # type: ignore[assignment]

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback for source users.
    import tomli as tomllib  # type: ignore[no-redef]

from backend.external.connectors_service import (
    DEFAULT_SERVER_NAME,
    ExternalAgentConnectorOptions,
    build_claude_code_stdio_config,
    build_connector_bundle,
    render_codex_stdio_toml,
    build_deepseek_harness_patch,
    DSH_PATCH_ID,
    DSH_PACKAGE,
)
import yaml

ConnectorClient = Literal["codex", "codexApp", "codexCli", "claudeCode", "claudeCowork", "generic", "deepseekHarness"]


_CONFIG_PATH_LOCKS_GUARD = threading.Lock()
_CONFIG_PATH_LOCKS: dict[str, threading.RLock] = {}
_HIDDEN_EXTERNAL_EXECUTION_TOOLS = frozenset(
    {"vrcforge_apply_approved", "vrcforge_execute_approved_shell", "vrcforge_request_apply"}
)


class ConnectorInstallError(RuntimeError):
    def __init__(self, message: str, *, stage: str, suggestion: str = "") -> None:
        super().__init__(message)
        self.stage = stage
        self.suggestion = suggestion

    def as_result(self, *, client: str, action: str) -> dict[str, Any]:
        return {
            "ok": False,
            "client": client,
            "action": action,
            "stage": self.stage,
            "error": str(self),
            "suggestion": self.suggestion,
        }


@dataclass(frozen=True)
class StdioBridgeSpec:
    command: str
    args: list[str]
    cwd: str
    packaged: bool
    source: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "command": self.command,
            "args": list(self.args),
            "cwd": self.cwd,
            "packaged": self.packaged,
            "source": self.source,
        }

    def to_options(self) -> ExternalAgentConnectorOptions:
        stdio_arg = self.args[0] if self.args else ""
        return ExternalAgentConnectorOptions(
            stdio_command=self.command,
            stdio_script=stdio_arg,
            stdio_extra_args=tuple(self.args[1:]),
            stdio_cwd=self.cwd,
        )


@dataclass(frozen=True)
class ConfigSnapshot:
    exists: bool
    content: bytes
    digest: str
    mtime_ns: int
    size: int
    device: int
    inode: int


def resolve_stdio_bridge(root_dir: Path, *, gateway_config_path: Path | None = None) -> StdioBridgeSpec:
    root = root_dir.expanduser().resolve()
    # Bind the external process to the App's profile without copying its token.
    bridge_args = ["--no-start"]
    if gateway_config_path is not None:
        bridge_args.extend(["--config", str(gateway_config_path.expanduser().resolve())])
    packaged_candidates = [
        root / "backend" / "vrcforge_backend.exe",
        root / "backend" / "vrcforge_backend",
    ]
    for candidate in packaged_candidates:
        if candidate.is_file():
            return StdioBridgeSpec(
                command=str(candidate.resolve()),
                args=["--agent-mcp-stdio", *bridge_args],
                cwd=str(root),
                packaged=True,
                source="packaged-backend",
            )

    script = root / "tools" / "vrcforge_agent_mcp_stdio.py"
    if not script.is_file():
        raise ConnectorInstallError(
            "VRCForge stdio bridge was not found.",
            stage="resolve_stdio_bridge",
            suggestion="Reinstall VRCForge or run from a complete source checkout that contains tools/vrcforge_agent_mcp_stdio.py.",
        )
    executable = Path(sys.executable)
    command = str(executable.resolve()) if executable.is_file() else "python"
    return StdioBridgeSpec(
        command=command,
        args=[str(script.resolve()), *bridge_args],
        cwd=str(root),
        packaged=False,
        source="source-python",
    )


def install_connector(
    client: ConnectorClient,
    *,
    root_dir: Path,
    project_path: str | None = None,
    config_path: str | None = None,
    run_self_test: bool = True,
    gateway_config_path: Path | None = None,
) -> dict[str, Any]:
    bridge = resolve_stdio_bridge(root_dir, gateway_config_path=gateway_config_path)
    options = bridge.to_options()
    if client == "claudeCode":
        result = _install_claude_code(project_path=project_path, options=options)
    elif client == "claudeCowork":
        result = _install_claude_cowork(options=options)
    elif client == "generic":
        result = _install_generic(config_path=config_path, options=options)
    elif client == "deepseekHarness":
        result = _install_deepseek_harness(bridge=bridge, options=options)
    elif client in {"codex", "codexApp", "codexCli"}:
        result = _install_codex(options=options)
    else:  # pragma: no cover - Literal request validation should stop this.
        raise ConnectorInstallError(f"Unsupported connector client: {client}", stage="validate_client")

    configured_bridge = result.pop("configuredBridge", None)
    if configured_bridge:
        bridge = StdioBridgeSpec(**configured_bridge)
    result.update(
        {
            "ok": True,
            "client": client,
            "action": "install",
            "bridge": bridge.as_dict(),
            "restartRequired": client == "claudeCowork",
            "restartInstruction": restart_instruction(client),
        }
    )
    if run_self_test:
        handshake = run_stdio_mcp_handshake(bridge)
        result["handshake"] = handshake
        if not handshake.get("ok"):
            result["ok"] = False
            result["stage"] = "stdio_handshake"
            result["error"] = handshake.get("error") or "MCP stdio handshake failed."
            result["suggestion"] = handshake.get("suggestion") or handshake_suggestion(client)
            if handshake.get("preflightGatewayEnabled") is False:
                result["stage"] = "gateway_disabled"
                result["error"] = "MCP configuration is saved. Enable Agent Gateway, then retry the connection test."
    return result


def uninstall_connector(
    client: ConnectorClient,
    *,
    root_dir: Path | None = None,
    project_path: str | None = None,
    config_path: str | None = None,
    gateway_config_path: Path | None = None,
) -> dict[str, Any]:
    if client == "claudeCode":
        path = claude_code_config_path(project_path)
        result = _update_json_mcp_server(path, DEFAULT_SERVER_NAME, None)
    elif client == "claudeCowork":
        path = claude_cowork_config_path()
        result = _update_json_mcp_server(path, DEFAULT_SERVER_NAME, None)
    elif client == "generic":
        path = generic_config_path(config_path)
        if root_dir is None:
            raise ConnectorInstallError(
                "Generic MCP connector removal needs the VRCForge installation root to verify ownership.",
                stage="verify_ownership",
                suggestion="Remove the connector from VRCForge Settings, or delete the vrcforge entry manually after verifying it belongs to VRCForge.",
            )
        expected = build_claude_code_stdio_config(resolve_stdio_bridge(root_dir, gateway_config_path=gateway_config_path).to_options())["mcpServers"][DEFAULT_SERVER_NAME]
        result = _update_generic_json_mcp_server(path, expected, install=False)
    elif client == "deepseekHarness":
        if root_dir is None:
            raise ConnectorInstallError(
                "DeepSeek Harness connector removal needs the VRCForge installation root to verify ownership.",
                stage="verify_ownership",
            )
        path = deepseek_harness_config_path()
        expected = build_deepseek_harness_patch(resolve_stdio_bridge(root_dir, gateway_config_path=gateway_config_path).to_options())
        result = _update_deepseek_harness_patch(expected, install=False)
    elif client in {"codex", "codexApp", "codexCli"}:
        path = codex_config_path()
        if root_dir is None:
            raise ConnectorInstallError("The current installation is required to verify MCP ownership.", stage="verify_ownership")
        expected = render_codex_stdio_toml(resolve_stdio_bridge(root_dir, gateway_config_path=gateway_config_path).to_options())
        result = _update_codex_toml_server(path, DEFAULT_SERVER_NAME, None, expected_text=expected)
    else:  # pragma: no cover - Literal request validation should stop this.
        raise ConnectorInstallError(f"Unsupported connector client: {client}", stage="validate_client")
    return {
        "ok": True,
        "client": client,
        "action": "uninstall",
        "configPath": str(path),
        **result,
    }


def connector_client_statuses(
    *,
    root_dir: Path,
    project_path: str | None = None,
    generic_config_path_value: str | None = None,
    gateway_config_path: Path | None = None,
) -> dict[str, Any]:
    bridge: dict[str, Any]
    try:
        bridge = resolve_stdio_bridge(root_dir, gateway_config_path=gateway_config_path).as_dict()
    except ConnectorInstallError as exc:
        bridge = {"ok": False, "error": str(exc), "suggestion": exc.suggestion}
    return {
        "codexApp": _codex_status("codexApp", bridge),
        "codexCli": _codex_status("codexCli", bridge),
        "claudeCode": _claude_code_status(project_path, bridge),
        "claudeCowork": _claude_cowork_status(bridge),
        "generic": _generic_status(bridge, generic_config_path_value),
        "deepseekHarness": _deepseek_harness_status(bridge),
    }


def build_runtime_connector_bundle(root_dir: Path, *, gateway_config_path: Path | None = None) -> dict[str, Any]:
    bridge = resolve_stdio_bridge(root_dir, gateway_config_path=gateway_config_path)
    return build_connector_bundle(bridge.to_options())


def restart_instruction(client: str) -> str:
    if client == "claudeCowork":
        return "Fully quit and reopen the Claude desktop app, then start a new Cowork session."
    if client == "claudeCode":
        return "Start a new Claude Code session in the selected project."
    if client == "codexApp":
        return "Start a new Codex App session so it reloads the MCP server list."
    if client == "codex":
        return "Start a new Codex App or CLI session so it reloads the MCP server list."
    if client == "codexCli":
        return "Start a new Codex CLI session so it reloads ~/.codex/config.toml."
    if client == "generic":
        return "Restart or reconnect the MCP client so it reloads the edited mcpServers config file."
    if client == "deepseekHarness":
        return "DeepSeek Harness hot-reloads cordis.patch.yml; start a session if no Harness instance is running."
    return "Start a new client session so it reloads MCP servers."


def handshake_suggestion(client: str) -> str:
    label = CLIENT_LABELS.get(client, client)
    return (
        f"{label} config was written, but VRCForge could not prove the stdio MCP bridge. "
        "Open VRCForge, enable Agent Gateway if needed, then run Doctor and retry."
    )


def _install_claude_code(*, project_path: str | None, options: ExternalAgentConnectorOptions) -> dict[str, Any]:
    path = claude_code_config_path(project_path)
    block = build_claude_code_stdio_config(options)["mcpServers"][DEFAULT_SERVER_NAME]
    return {"configPath": str(path), **_update_json_mcp_server(path, DEFAULT_SERVER_NAME, block)}


def _install_claude_cowork(*, options: ExternalAgentConnectorOptions) -> dict[str, Any]:
    path = claude_cowork_config_path()
    block = dict(build_claude_code_stdio_config(options)["mcpServers"][DEFAULT_SERVER_NAME])
    block["type"] = "sdk"
    return {"configPath": str(path), **_update_json_mcp_server(path, DEFAULT_SERVER_NAME, block)}


def _install_codex(*, options: ExternalAgentConnectorOptions) -> dict[str, Any]:
    path = codex_config_path()
    text = render_codex_stdio_toml(options)
    return {"configPath": str(path), **_update_codex_toml_server(path, DEFAULT_SERVER_NAME, text)}


def _install_generic(*, config_path: str | None, options: ExternalAgentConnectorOptions) -> dict[str, Any]:
    path = generic_config_path(config_path)
    block = build_claude_code_stdio_config(options)["mcpServers"][DEFAULT_SERVER_NAME]
    return {"configPath": str(path), **_update_generic_json_mcp_server(path, block, install=True)}


def deepseek_harness_config_path() -> Path:
    """Target the desktop profile, not preferences shared by every CLI profile."""
    value = os.environ.get("DSH_HOME", "").strip()
    root = Path(value).expanduser() if value else Path.home() / ".dsh"
    return root / "profiles" / "desktop" / "cordis.patch.yml"


def _install_deepseek_harness(*, bridge: StdioBridgeSpec, options: ExternalAgentConnectorOptions) -> dict[str, Any]:
    path = deepseek_harness_config_path()
    patch = build_deepseek_harness_patch(options)
    return {"configPath": str(path), **_update_deepseek_harness_patch(patch, install=True)}


def _dsh_insert_rows(patches: list[Any]) -> list[tuple[dict[str, Any], list[Any]]]:
    rows: list[tuple[dict[str, Any], list[Any]]] = []
    for operation in patches:
        if not isinstance(operation, dict):
            continue
        inserted = operation.get("insert")
        if not isinstance(inserted, list):
            continue
        for row in inserted:
            if isinstance(row, dict):
                rows.append((row, inserted))
    return rows


def _dsh_direct_managed_operations(patches: list[Any]) -> list[dict[str, Any]]:
    """Return non-insert patch operations that target VRCForge's managed row."""
    return [
        operation
        for operation in patches
        if isinstance(operation, dict)
        and "insert" not in operation
        and operation.get("id") == DSH_PATCH_ID
    ]


def _update_deepseek_harness_patch(patch: list[dict[str, Any]] | None, *, install: bool) -> dict[str, Any]:
    path = deepseek_harness_config_path()
    lock = _config_path_lock(path)
    with lock:
        existing: list[Any] = []
        if path.exists():
            try:
                loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or []
            except Exception as exc:
                raise ConnectorInstallError(f"DeepSeek Harness patch is invalid YAML: {exc}", stage="parse_config") from exc
            if not isinstance(loaded, list):
                raise ConnectorInstallError("DeepSeek Harness patch must be a YAML patch list.", stage="parse_config")
            existing = loaded
        inserted_rows = _dsh_insert_rows(existing)
        matches = [(row, owner) for row, owner in inserted_rows if row.get("id") == DSH_PATCH_ID]
        direct_managed_operations = _dsh_direct_managed_operations(existing)
        managed_row = patch[0]["insert"][0] if patch else None
        namespace_conflicts = [
            row for row, _owner in inserted_rows
            if row.get("id") != DSH_PATCH_ID
            and row.get("name") == DSH_PACKAGE
            and isinstance(row.get("config"), dict)
            and managed_row is not None
            and row["config"].get("serverName") == managed_row["config"].get("serverName")
        ]
        if install:
            if managed_row is None:
                raise ConnectorInstallError("DeepSeek Harness managed row is missing.", stage="validate_config")
            if len(matches) > 1:
                raise ConnectorInstallError("DeepSeek Harness patch contains duplicate vrcforge entries; refusing to modify.", stage="conflict")
            if direct_managed_operations:
                raise ConnectorInstallError("DeepSeek Harness patch already modifies the vrcforge row outside its managed insert; refusing to overwrite.", stage="conflict")
            if namespace_conflicts:
                raise ConnectorInstallError("DeepSeek Harness serverName is already used by another MCP row.", stage="conflict")
            if matches and matches[0][0] != managed_row:
                raise ConnectorInstallError("DeepSeek Harness vrcforge entry conflicts with the pinned connector; refusing to overwrite.", stage="conflict")
            if not matches:
                existing.extend(patch)
        else:
            if len(matches) > 1:
                raise ConnectorInstallError("DeepSeek Harness patch contains duplicate vrcforge entries; refusing to modify.", stage="conflict")
            if direct_managed_operations:
                raise ConnectorInstallError("DeepSeek Harness patch modifies the vrcforge row outside its managed insert; refusing to remove.", stage="verify_ownership")
            if matches:
                if managed_row is not None and matches[0][0] != managed_row:
                    raise ConnectorInstallError("DeepSeek Harness vrcforge entry was modified; refusing to remove it.", stage="verify_ownership")
                row, owner = matches[0]
                owner.remove(row)
                existing = [operation for operation in existing if not (isinstance(operation, dict) and operation.get("insert") == [])]
            else:
                return {"changed": False, "removed": False, "installed": False, "configPath": str(path)}
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(path, yaml.safe_dump(existing, sort_keys=False, allow_unicode=True))
        return {"changed": True, "removed": not install, "installed": install, "entriesPreserved": len(_dsh_insert_rows(existing)), "configPath": str(path)}


def _deepseek_harness_status(bridge: dict[str, Any]) -> dict[str, Any]:
    path = deepseek_harness_config_path()
    installed = False
    conflict = False
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
        patches = loaded if isinstance(loaded, list) else []
        matches = [row for row, _owner in _dsh_insert_rows(patches) if row.get("id") == DSH_PATCH_ID]
        installed = len(matches) == 1
        conflict = len(matches) > 1 or bool(_dsh_direct_managed_operations(patches))
    except Exception:
        conflict = True
    return {"label": "DeepSeek Harness", "scope": "user", "configPath": str(path), "installed": installed, "conflict": conflict, "installable": not conflict, "bridge": bridge}


def _atomic_write_text(path: Path, text: str) -> None:
    path = _canonical_config_path(path)
    temp = path.with_name(f".{path.name}.vrcforge-{uuid.uuid4().hex}.tmp")
    try:
        temp.write_text(text, encoding="utf-8")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def claude_code_config_path(project_path: str | None) -> Path:
    if not project_path or not str(project_path).strip():
        raise ConnectorInstallError(
            "Claude Code project config needs a selected project.",
            stage="resolve_config_path",
            suggestion="Select a Unity project in VRCForge, then install the Claude Code connector again.",
        )
    root = Path(project_path).expanduser().resolve()
    if not root.exists():
        raise ConnectorInstallError(
            "Selected project path does not exist.",
            stage="resolve_config_path",
            suggestion="Select an existing Unity project before installing the project-level .mcp.json connector.",
        )
    return root / ".mcp.json"


def claude_cowork_config_path() -> Path:
    appdata = os.environ.get("APPDATA", "").strip()
    if not appdata:
        raise ConnectorInstallError(
            "APPDATA is not available, so the Claude desktop config path cannot be resolved.",
            stage="resolve_config_path",
            suggestion="Run VRCForge as a normal Windows user session and retry.",
        )
    return Path(appdata).expanduser() / "Claude" / "claude_desktop_config.json"


def codex_config_path() -> Path:
    home = os.environ.get("CODEX_HOME", "").strip()
    if home:
        return Path(home).expanduser() / "config.toml"
    return Path.home() / ".codex" / "config.toml"


def generic_config_path(config_path: str | None) -> Path:
    value = str(config_path or "").strip()
    if not value:
        raise ConnectorInstallError(
            "Generic MCP client install needs the target mcpServers JSON config path.",
            stage="resolve_config_path",
            suggestion="Enter the client's MCP config file path (for example .cursor/mcp.json), then retry.",
        )
    if any(char in value for char in "\r\n\0"):
        raise ConnectorInstallError(
            "Config path must be a single path string.",
            stage="resolve_config_path",
            suggestion="Remove line breaks from the config path and retry.",
        )
    path = Path(value).expanduser()
    if path.suffix.lower() != ".json":
        raise ConnectorInstallError(
            "Generic MCP install only edits JSON config files using the standard mcpServers shape.",
            stage="resolve_config_path",
            suggestion="Point at the client's .json MCP config (TOML/YAML clients: copy the stdio JSON block manually).",
        )
    try:
        resolved = path.resolve()
    except OSError as exc:
        raise ConnectorInstallError(
            f"Config path could not be resolved: {exc}",
            stage="resolve_config_path",
            suggestion="Check the path spelling and drive, then retry.",
        ) from exc
    if not resolved.parent.exists():
        raise ConnectorInstallError(
            "The config file's parent directory does not exist.",
            stage="resolve_config_path",
            suggestion=f"Create {resolved.parent} (or fix the path), then retry. VRCForge only creates the file, not new directory trees.",
        )
    return resolved


def run_stdio_mcp_handshake(bridge: StdioBridgeSpec, *, timeout_seconds: float = 20.0) -> dict[str, Any]:
    started_at = time.monotonic()
    command = [bridge.command, *bridge.args]
    try:
        process = subprocess.Popen(
            command,
            cwd=bridge.cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
        )
    except OSError as exc:
        return {
            "ok": False,
            "stage": "spawn",
            "command": command,
            "cwd": bridge.cwd,
            "error": str(exc),
            "suggestion": "The configured VRCForge backend path could not be started. Reinstall VRCForge, then retry the connector install.",
        }

    stdout_queue: queue.Queue[str] = queue.Queue()
    stderr_queue: queue.Queue[str] = queue.Queue()
    stdout_thread = threading.Thread(target=_read_stream_lines, args=(process.stdout, stdout_queue), daemon=True)
    stderr_thread = threading.Thread(target=_read_stream_lines, args=(process.stderr, stderr_queue), daemon=True)
    stdout_thread.start()
    stderr_thread.start()
    transcript: list[dict[str, Any]] = []
    stderr_lines: list[str] = []
    try:
        _send_json_rpc(
            process,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "server/discover",
                "params": _modern_stdio_request_metadata(),
            },
        )
        discovered = _read_json_rpc_response(process, stdout_queue, stderr_queue, 1, timeout_seconds, transcript, stderr_lines)
        _validate_modern_stdio_result(discovered, "server/discover")
        discover_result = discovered["result"]
        supported_versions = discover_result.get("supportedVersions")
        if not isinstance(supported_versions, list) or supported_versions != ["2026-07-28"]:
            raise RuntimeError("MCP server/discover did not advertise only protocol version 2026-07-28.")
        _send_json_rpc(
            process,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/list",
                "params": {**_modern_stdio_request_metadata(), "exposureLayer": "execution"},
            },
        )
        listed = _read_json_rpc_response(process, stdout_queue, stderr_queue, 2, timeout_seconds, transcript, stderr_lines)
        _validate_modern_stdio_result(listed, "tools/list")
        tools = listed.get("result", {}).get("tools", []) if isinstance(listed.get("result"), dict) else []
        tool_names = [str(tool.get("name") or "") for tool in tools if isinstance(tool, dict)]
        connected = "vrcforge_bridge_preflight" in tool_names
        discovery_ready = {
            "vrcforge_list_tool_blocks", "vrcforge_load_tool_block",
            "vrcforge_invoke_loaded_read_tool",
        }.issubset(tool_names)
        direct_apply_listed = sorted(_HIDDEN_EXTERNAL_EXECUTION_TOOLS.intersection(tool_names))
        preflight_called = False
        preflight_ok = False
        preflight_result: dict[str, Any] = {}
        if connected:
            _send_json_rpc(
                process,
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        **_modern_stdio_request_metadata(),
                        "name": "vrcforge_bridge_preflight",
                        "arguments": {},
                    },
                },
            )
            called = _read_json_rpc_response(
                process,
                stdout_queue,
                stderr_queue,
                3,
                timeout_seconds,
                transcript,
                stderr_lines,
            )
            _validate_modern_stdio_result(called, "tools/call")
            call_result = called.get("result")
            structured = call_result.get("structuredContent") if isinstance(call_result, dict) else None
            if not isinstance(structured, dict):
                raise RuntimeError("MCP tools/call did not return structuredContent for bridge preflight.")
            preflight_called = True
            preflight_result = structured
            outcome = structured.get("outcome")
            status = structured.get("status") or (outcome.get("status") if isinstance(outcome, dict) else None)
            preflight_ok = (
                call_result.get("isError") is not True and status == "ok" and structured.get("readReady") is True
            )
        ready = bool(
            connected and discovery_ready and preflight_ok
            and preflight_result.get("runtimeOnline") is True and not direct_apply_listed
        )
        ok = ready
        return {
            "ok": ok,
            "connected": connected,
            "ready": ready,
            "stage": "tools/list",
            "command": command,
            "cwd": bridge.cwd,
            "durationSeconds": round(time.monotonic() - started_at, 3),
            "toolCount": len(tool_names),
            "toolsSample": tool_names[:12],
            "hasBridgePreflight": connected,
            "hasRequestApply": "vrcforge_request_apply" in tool_names,
            "hasLoadedReadTool": "vrcforge_invoke_loaded_read_tool" in tool_names,
            "hasLoadedWriteTool": "vrcforge_invoke_loaded_write_tool" in tool_names,
            "preflightCalled": preflight_called,
            "preflightOk": preflight_ok,
            "preflightRuntimeOnline": bool(preflight_result.get("runtimeOnline")),
            "preflightGatewayEnabled": (
                preflight_result.get("gatewayEnabled")
                if isinstance(preflight_result.get("gatewayEnabled"), bool) else None
            ),
            "preflightError": str(preflight_result.get("error") or ""),
            "directApplyListed": direct_apply_listed,
            "stderrTail": _tail(stderr_lines),
            "transcriptTail": transcript[-6:],
            "error": "" if ok else "MCP discovery or authenticated bridge preflight did not pass.",
            "warning": "" if ready else "Connector is visible, but Gateway/token readiness may be incomplete. Run bridge preflight from the client or open VRCForge Doctor.",
            "suggestion": "" if ok else "Open VRCForge, run Doctor, then retry connector install.",
        }
    except Exception as exc:  # noqa: BLE001 - user-facing diagnostic path.
        stderr_tail = _tail(stderr_lines)
        error_text = str(exc)
        return {
            "ok": False,
            "stage": "stdio_handshake",
            "command": command,
            "cwd": bridge.cwd,
            "durationSeconds": round(time.monotonic() - started_at, 3),
            "stderrTail": stderr_tail,
            "transcriptTail": transcript[-4:],
            "error": error_text,
            "suggestion": _stdio_failure_suggestion(error_text, stderr_tail),
        }
    finally:
        _terminate_process(process)


def _modern_stdio_request_metadata() -> dict[str, Any]:
    """Return the only protocol metadata accepted by the bundled MCP2 bridge."""
    return {
        "_meta": {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientCapabilities": {},
            "io.modelcontextprotocol/clientInfo": {"name": "VRCForge connector self-test", "version": "1"},
        }
    }


def _validate_modern_stdio_result(response: dict[str, Any], method: str) -> None:
    result = response.get("result")
    if not isinstance(result, dict) or result.get("resultType") != "complete":
        raise RuntimeError(f"MCP {method} did not return a complete 2026-07-28 result.")
    metadata = result.get("_meta")
    server_info = metadata.get("io.modelcontextprotocol/serverInfo") if isinstance(metadata, dict) else None
    if not isinstance(server_info, dict) or not isinstance(server_info.get("name"), str) or not server_info["name"].strip() \
            or not isinstance(server_info.get("version"), str) or not server_info["version"].strip():
        raise RuntimeError(f"MCP {method} did not return valid io.modelcontextprotocol/serverInfo metadata.")


def _read_stream_lines(stream: Any, output: queue.Queue[str]) -> None:
    if stream is None:
        return
    try:
        while True:
            line = stream.readline()
            if not line:
                break
            output.put(line.rstrip("\r\n"))
    except Exception as exc:  # noqa: BLE001 - diagnostic reader must not crash the install action.
        output.put(f"<stream read failed: {exc}>")


def _send_json_rpc(process: subprocess.Popen[str], payload: dict[str, Any]) -> None:
    if process.stdin is None:
        raise RuntimeError("stdio process did not expose stdin.")
    process.stdin.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    process.stdin.flush()


def _read_json_rpc_response(
    process: subprocess.Popen[str],
    stdout_queue: queue.Queue[str],
    stderr_queue: queue.Queue[str],
    expected_id: int,
    timeout_seconds: float,
    transcript: list[dict[str, Any]],
    stderr_lines: list[str],
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        _drain_queue(stderr_queue, stderr_lines)
        if process.poll() is not None and stdout_queue.empty():
            _drain_queue(stderr_queue, stderr_lines)
            raise RuntimeError(f"stdio bridge exited with code {process.returncode}. stderr: {' | '.join(_tail(stderr_lines, 6))}")
        try:
            line = stdout_queue.get(timeout=0.1)
        except queue.Empty:
            continue
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            transcript.append({"raw": line[:500]})
            continue
        transcript.append({"id": payload.get("id"), "method": payload.get("method"), "hasResult": "result" in payload, "hasError": "error" in payload})
        if payload.get("id") != expected_id:
            continue
        if "error" in payload:
            raise RuntimeError(f"MCP response {expected_id} returned error: {payload['error']}")
        return payload if isinstance(payload, dict) else {}
    _drain_queue(stderr_queue, stderr_lines)
    raise TimeoutError(f"Timed out waiting for MCP response id={expected_id}. stderr: {' | '.join(_tail(stderr_lines, 6))}")


def _drain_queue(source: queue.Queue[str], target: list[str]) -> None:
    while True:
        try:
            target.append(source.get_nowait())
        except queue.Empty:
            break


def _terminate_process(process: subprocess.Popen[str]) -> None:
    try:
        if process.stdin:
            process.stdin.close()
    except OSError:
        pass
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)


def _tail(lines: list[str], count: int = 12) -> list[str]:
    return [line[-1000:] for line in lines[-count:]]


def _stdio_failure_suggestion(error: str, stderr_tail: list[str]) -> str:
    combined = "\n".join([error, *stderr_tail]).lower()
    if "no module named 'mcp'" in combined or 'no module named "mcp"' in combined:
        return "The source-checkout bridge is using a Python environment without the mcp package. Use the packaged VRCForge build or install the source Python dependencies, then retry."
    if "gateway token was not found" in combined or "token was not found" in combined:
        return "Open VRCForge once so it creates the local Agent Gateway token, then retry the connector install."
    if "connection refused" in combined or "did not open its loopback port" in combined:
        return "Start VRCForge Desktop, run Doctor, and retry after the runtime is online."
    return "Open VRCForge, run Doctor, confirm the Agent Gateway token exists, then retry connector install."


def _canonical_config_path(path: Path) -> Path:
    try:
        return path.expanduser().resolve(strict=False)
    except OSError:
        return Path(os.path.abspath(os.path.expanduser(str(path))))


def _config_path_lock(path: Path) -> threading.RLock:
    canonical = _canonical_config_path(path)
    key = os.path.normcase(str(canonical))
    with _CONFIG_PATH_LOCKS_GUARD:
        lock = _CONFIG_PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _CONFIG_PATH_LOCKS[key] = lock
        return lock


def _snapshot_identity(stat_result: os.stat_result) -> tuple[int, int, int, int]:
    return (
        int(stat_result.st_mtime_ns),
        int(stat_result.st_size),
        int(stat_result.st_dev),
        int(stat_result.st_ino),
    )


def _read_config_snapshot(path: Path) -> ConfigSnapshot:
    canonical = _canonical_config_path(path)
    for _attempt in range(3):
        try:
            before = canonical.stat()
        except FileNotFoundError:
            try:
                canonical.stat()
            except FileNotFoundError:
                return ConfigSnapshot(False, b"", "", 0, 0, 0, 0)
            continue
        except OSError as exc:
            raise ConnectorInstallError(
                f"Could not inspect config file: {exc}",
                stage="read_config",
                suggestion=f"Close apps that may be locking {canonical}, then retry.",
            ) from exc

        try:
            content = canonical.read_bytes()
            after = canonical.stat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ConnectorInstallError(
                f"Could not read config file: {exc}",
                stage="read_config",
                suggestion=f"Close apps that may be locking {canonical}, then retry.",
            ) from exc

        if _snapshot_identity(before) != _snapshot_identity(after) or len(content) != after.st_size:
            continue
        return ConfigSnapshot(
            True,
            content,
            hashlib.sha256(content).hexdigest(),
            int(after.st_mtime_ns),
            int(after.st_size),
            int(after.st_dev),
            int(after.st_ino),
        )

    raise ConnectorInstallError(
        f"Config file changed while VRCForge was reading it: {canonical}",
        stage="config_changed",
        suggestion="Retry after the other application finishes editing the config. VRCForge did not modify the file.",
    )


def _assert_config_snapshot(path: Path, expected: ConfigSnapshot) -> None:
    current = _read_config_snapshot(path)
    if current != expected:
        raise ConnectorInstallError(
            f"Config file changed after VRCForge read it: {_canonical_config_path(path)}",
            stage="config_changed",
            suggestion="Review the other application's changes, then retry. VRCForge did not overwrite them.",
        )


def _decode_config_snapshot(path: Path, snapshot: ConfigSnapshot) -> str:
    if not snapshot.exists:
        return ""
    try:
        decoded = snapshot.content.decode("utf-8-sig")
        return decoded.replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError as exc:
        raise ConnectorInstallError(
            f"Config file is not valid UTF-8: {exc}",
            stage="parse_config",
            suggestion=f"Save {path} as UTF-8, then retry. VRCForge did not modify the file.",
        ) from exc


def _update_json_mcp_server(path: Path, server_name: str, server_block: dict[str, Any] | None) -> dict[str, Any]:
    path = _canonical_config_path(path)
    with _config_path_lock(path):
        snapshot = _read_config_snapshot(path)
        payload = _load_json_object(path, snapshot=snapshot)
        servers = payload.get("mcpServers")
        if servers is None:
            servers = {}
            payload["mcpServers"] = servers
        if not isinstance(servers, dict):
            raise ConnectorInstallError(
                "mcpServers must be a JSON object.",
                stage="parse_config",
                suggestion=f"Repair {path} so mcpServers is an object, then retry.",
            )

        previous = servers.get(server_name)
        if server_block is None:
            changed = server_name in servers
            servers.pop(server_name, None)
        else:
            changed = previous != server_block
            servers[server_name] = server_block

        text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        backup_path = (
            _write_config_atomically(path, text, _validate_json_object, expected_snapshot=snapshot)
            if changed or not snapshot.exists
            else ""
        )
        return {
            "changed": changed,
            "installed": server_block is not None,
            "removed": server_block is None and changed,
            "backupPath": str(backup_path) if backup_path else "",
        }


def _update_generic_json_mcp_server(path: Path, expected_block: dict[str, Any], *, install: bool) -> dict[str, Any]:
    path = _canonical_config_path(path)
    with _config_path_lock(path):
        snapshot = _read_config_snapshot(path)
        if not snapshot.exists and not install:
            return {"changed": False, "installed": False, "removed": False, "backupPath": ""}

        payload = _load_json_object(path, snapshot=snapshot)
        servers = payload.get("mcpServers")
        if servers is None:
            if not install:
                return {"changed": False, "installed": False, "removed": False, "backupPath": ""}
            servers = {}
            payload["mcpServers"] = servers
        if not isinstance(servers, dict):
            raise ConnectorInstallError(
                "mcpServers must be a JSON object.",
                stage="parse_config",
                suggestion=f"Repair {path} so mcpServers is an object, then retry.",
            )

        existing = servers.get(DEFAULT_SERVER_NAME)
        if existing is not None and existing != expected_block:
            action = "install" if install else "remove"
            raise ConnectorInstallError(
                f"Refusing to {action}: mcpServers.{DEFAULT_SERVER_NAME} already contains a different configuration.",
                stage="config_conflict",
                suggestion=(
                    f"Rename the existing {DEFAULT_SERVER_NAME} server or choose another config file. "
                    "VRCForge did not modify this file."
                ),
            )

        if install:
            if existing == expected_block:
                return {"changed": False, "installed": True, "removed": False, "backupPath": ""}
            servers[DEFAULT_SERVER_NAME] = expected_block
            installed = True
            removed = False
        else:
            if existing is None:
                return {"changed": False, "installed": False, "removed": False, "backupPath": ""}
            del servers[DEFAULT_SERVER_NAME]
            installed = False
            removed = True

        text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        backup_path = _write_config_atomically(path, text, _validate_json_object, expected_snapshot=snapshot)
        return {
            "changed": True,
            "installed": installed,
            "removed": removed,
            "backupPath": str(backup_path) if backup_path else "",
        }


def _load_json_object(path: Path, *, snapshot: ConfigSnapshot | None = None) -> dict[str, Any]:
    snapshot = snapshot or _read_config_snapshot(path)
    if not snapshot.exists:
        return {}
    text = _decode_config_snapshot(path, snapshot)
    if not text.strip():
        return {}
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise ConnectorInstallError(
            f"Config file is not valid JSON: {exc}",
            stage="parse_config",
            suggestion=f"Fix or rename {path}; VRCForge did not write partial changes.",
        ) from exc
    if not isinstance(payload, dict):
        raise ConnectorInstallError(
            "Config file root must be a JSON object.",
            stage="parse_config",
            suggestion=f"Fix {path} so the root value is an object, then retry.",
        )
    return payload


def _update_codex_toml_server(path: Path, server_name: str, server_text: str | None, *, expected_text: str | None = None) -> dict[str, Any]:
    path = _canonical_config_path(path)
    with _config_path_lock(path):
        snapshot = _read_config_snapshot(path)
        original = _decode_config_snapshot(path, snapshot)
        if original.strip():
            _validate_toml_object(original)
            existing = tomllib.loads(original).get("mcp_servers", {}).get(server_name)
            expected = tomllib.loads(server_text or expected_text or "").get("mcp_servers", {}).get(server_name)
            if existing is not None and not _codex_binding_matches(existing, expected):
                raise ConnectorInstallError(
                    "This MCP entry belongs to another installation or profile; it was not changed.",
                    stage="binding_conflict",
                    suggestion="Remove the MCP entry from its original VRCForge installation, then install it here and reload the external client.",
                )
            if existing is not None and server_text is not None:
                return {
                    "changed": False, "installed": True, "removed": False, "backupPath": "",
                    "configuredBridge": {
                        "command": existing["command"], "args": list(existing.get("args", [])),
                        "cwd": existing.get("cwd", ""),
                        "packaged": "--agent-mcp-stdio" in existing.get("args", []),
                        "source": "shared-client-config",
                    },
                }
        without_server = _remove_codex_server_block(original, server_name)
        if server_text is None:
            changed = without_server != original
            new_text = _normalize_terminal_newline(without_server)
        else:
            insertion = _normalize_terminal_newline(server_text)
            new_text = _normalize_terminal_newline(without_server)
            if new_text.strip():
                new_text = new_text.rstrip() + "\n\n" + insertion
            else:
                new_text = insertion
            changed = new_text != original
        backup_path = (
            _write_config_atomically(path, new_text, _validate_toml_object, expected_snapshot=snapshot)
            if changed or (server_text is not None and not snapshot.exists)
            else ""
        )
        return {
            "changed": changed,
            "installed": server_text is not None,
            "removed": server_text is None and changed,
            "backupPath": str(backup_path) if backup_path else "",
        }


def _remove_codex_server_block(text: str, server_name: str) -> str:
    target = f"mcp_servers.{server_name}"
    output: list[str] = []
    skipping = False
    for line in text.splitlines():
        table = _toml_table_name(line)
        if table:
            normalized = _normalize_toml_table_name(table)
            skipping = normalized == target or normalized.startswith(f"{target}.")
        if not skipping:
            output.append(line)
    return "\n".join(output).strip() + ("\n" if output else "")


def _toml_table_name(line: str) -> str:
    stripped = line.strip()
    if not stripped.startswith("[") or not stripped.endswith("]"):
        return ""
    if stripped.startswith("[["):
        return stripped.strip("[]").strip()
    return stripped[1:-1].strip()


def _normalize_toml_table_name(name: str) -> str:
    return name.replace('"', "").replace("'", "").strip()


def _write_config_atomically(
    path: Path,
    text: str,
    validator: Any,
    *,
    expected_snapshot: ConfigSnapshot,
) -> Path | None:
    path = _canonical_config_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    validator(text)
    temp_path = path.with_name(f".{path.name}.vrcforge-{uuid.uuid4().hex}.tmp")
    backup_path: Path | None = None
    try:
        temp_path.write_text(text, encoding="utf-8")
        validator(temp_path.read_text(encoding="utf-8"))
        _assert_config_snapshot(path, expected_snapshot)
        if expected_snapshot.exists:
            backup_path = path.with_name(f"{path.name}.vrcforge-backup-{_timestamp()}-{uuid.uuid4().hex[:8]}")
            backup_path.write_bytes(expected_snapshot.content)
            shutil.copystat(path, backup_path)
            try:
                _assert_config_snapshot(path, expected_snapshot)
            except ConnectorInstallError:
                backup_path.unlink(missing_ok=True)
                backup_path = None
                raise
        _assert_config_snapshot(path, expected_snapshot)
        temp_path.replace(path)
    finally:
        if temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass
    return backup_path


def _validate_json_object(text: str) -> None:
    payload = json.loads(text or "{}")
    if not isinstance(payload, dict):
        raise ConnectorInstallError(
            "Rendered config root is not a JSON object.",
            stage="validate_config",
            suggestion="Retry the install. If it repeats, export a support bundle.",
        )


def _validate_toml_object(text: str) -> None:
    try:
        payload = tomllib.loads(text or "")
    except Exception as exc:  # noqa: BLE001 - tomllib/tomli expose different exception classes.
        raise ConnectorInstallError(
            f"Config file is not valid TOML: {exc}",
            stage="parse_config",
            suggestion="Fix or rename the TOML config; VRCForge did not write partial changes.",
        ) from exc
    if not isinstance(payload, dict):
        raise ConnectorInstallError(
            "TOML config root is not an object.",
            stage="validate_config",
            suggestion="Retry the install. If it repeats, export a support bundle.",
        )


def _normalize_terminal_newline(text: str) -> str:
    stripped = text.rstrip()
    return f"{stripped}\n" if stripped else ""


def _timestamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


CLIENT_LABELS = {
    "codex": "Codex",
    "codexApp": "Codex App",
    "codexCli": "Codex CLI",
    "claudeCode": "Claude Code CLI",
    "claudeCowork": "Claude Cowork App",
    "generic": "Generic MCP client",
    "deepseekHarness": "DeepSeek Harness",
}


def _codex_status(client: Literal["codexApp", "codexCli"], bridge: dict[str, Any]) -> dict[str, Any]:
    path = codex_config_path()
    app_probe = _probe_windows_app("OpenAI.Codex") if client == "codexApp" else {}
    cli_probe = _probe_codex_cli() if client == "codexCli" else {}
    installed = False
    entry = None
    binding_matches = False
    last_error = ""
    try:
        entry = _codex_server_entry(path)
        installed = entry is not None
        binding_matches = installed and _codex_binding_matches(entry, bridge)
    except ConnectorInstallError as exc:
        last_error = str(exc)
    return {
        "label": CLIENT_LABELS[client],
        "scope": "user",
        "configPath": str(path),
        "installed": installed,
        "installable": not installed or binding_matches,
        "bindingMatchesCurrent": binding_matches,
        "bindingConflict": installed and not binding_matches,
        "bindingTarget": str(entry.get("cwd") or "") if entry else "",
        "lastError": last_error,
        "sharedConfigGroup": "codex",
        "cliDetected": bool(cli_probe.get("ok")) if client == "codexCli" else None,
        "cliPath": cli_probe.get("path", "") if cli_probe else "",
        "cliSource": cli_probe.get("source", "") if cli_probe else "",
        "cliError": _probe_error(cli_probe) if cli_probe and not cli_probe.get("ok") else "",
        "appDetected": bool(app_probe.get("ok")) if app_probe else None,
        "appMatches": app_probe.get("matches", []) if app_probe else [],
        "appError": _probe_error(app_probe) if app_probe and not app_probe.get("ok") else "",
        "bridge": bridge,
        "restartInstruction": restart_instruction(client),
    }


def _claude_code_status(project_path: str | None, bridge: dict[str, Any]) -> dict[str, Any]:
    cli_probe = _probe_command(["claude", "--version"], source="PATH")
    installable = bool(project_path and str(project_path).strip())
    path = ""
    installed = False
    last_error = ""
    if installable:
        try:
            resolved = claude_code_config_path(project_path)
            path = str(resolved)
            installed = _json_server_installed(resolved, DEFAULT_SERVER_NAME)
        except ConnectorInstallError as exc:
            last_error = str(exc)
    return {
        "label": CLIENT_LABELS["claudeCode"],
        "scope": "project",
        "configPath": path,
        "installed": installed,
        "installable": installable,
        "lastError": last_error,
        "cliDetected": bool(cli_probe.get("ok")),
        "cliPath": cli_probe.get("path", ""),
        "cliSource": cli_probe.get("source", ""),
        "cliError": _probe_error(cli_probe) if not cli_probe.get("ok") else "",
        "bridge": bridge,
        "restartInstruction": restart_instruction("claudeCode"),
    }


def _claude_cowork_status(bridge: dict[str, Any]) -> dict[str, Any]:
    app_probe = _probe_windows_app("Claude")
    path = ""
    installed = False
    last_error = ""
    try:
        resolved = claude_cowork_config_path()
        path = str(resolved)
        installed = _json_server_installed(resolved, DEFAULT_SERVER_NAME)
    except ConnectorInstallError as exc:
        last_error = str(exc)
    return {
        "label": CLIENT_LABELS["claudeCowork"],
        "scope": "user",
        "configPath": path,
        "installed": installed,
        "installable": bool(path),
        "lastError": last_error,
        "cliDetected": False,
        "appDetected": bool(app_probe.get("ok")),
        "appMatches": app_probe.get("matches", []),
        "appError": _probe_error(app_probe) if not app_probe.get("ok") else "",
        "bridge": bridge,
        "restartInstruction": restart_instruction("claudeCowork"),
    }


def _generic_status(bridge: dict[str, Any], config_path: str | None) -> dict[str, Any]:
    path = ""
    installed = False
    conflict = False
    last_error = ""
    value = str(config_path or "").strip()
    if value:
        try:
            resolved = generic_config_path(value)
            path = str(resolved)
            payload = _load_json_object(resolved)
            servers = payload.get("mcpServers")
            if servers is not None and not isinstance(servers, dict):
                raise ConnectorInstallError(
                    "mcpServers must be a JSON object.",
                    stage="parse_config",
                    suggestion=f"Repair {resolved} so mcpServers is an object, then retry.",
                )
            existing = servers.get(DEFAULT_SERVER_NAME) if isinstance(servers, dict) else None
            expected = _generic_expected_block_from_bridge(bridge)
            installed = existing is not None and expected is not None and existing == expected
            conflict = existing is not None and not installed
            if conflict:
                last_error = f"mcpServers.{DEFAULT_SERVER_NAME} exists but is not managed by this VRCForge installation."
        except ConnectorInstallError as exc:
            last_error = str(exc)
    return {
        "label": CLIENT_LABELS["generic"],
        "scope": "custom",
        "configPath": path or value,
        "requestedConfigPath": value,
        "installed": installed,
        "conflict": conflict,
        "installable": True,
        "requiresConfigPath": True,
        "lastError": last_error,
        "cliDetected": None,
        "appDetected": None,
        "bridge": bridge,
        "restartInstruction": restart_instruction("generic"),
    }


def _generic_expected_block_from_bridge(bridge: dict[str, Any]) -> dict[str, Any] | None:
    command = str(bridge.get("command") or "").strip()
    args = bridge.get("args")
    cwd = str(bridge.get("cwd") or "").strip()
    if not command or not isinstance(args, list):
        return None
    normalized_args = [str(arg) for arg in args]
    options = ExternalAgentConnectorOptions(
        stdio_command=command,
        stdio_script=normalized_args[0] if normalized_args else "",
        stdio_extra_args=tuple(normalized_args[1:]),
        stdio_cwd=cwd,
    )
    return build_claude_code_stdio_config(options)["mcpServers"][DEFAULT_SERVER_NAME]


def _probe_codex_cli() -> dict[str, Any]:
    attempts: list[dict[str, Any]] = []
    seen: set[str] = set()
    env_cli = os.environ.get("CODEX_CLI_PATH", "").strip()
    if env_cli:
        _append_cli_probe_attempt(attempts, seen, env_cli, "env:CODEX_CLI_PATH")
    config_cli = _read_codex_cli_path_from_config(codex_config_path())
    if config_cli:
        _append_cli_probe_attempt(attempts, seen, config_cli, f"config:{codex_config_path()}")
    path_cli = shutil.which("codex")
    if path_cli:
        _append_cli_probe_attempt(attempts, seen, path_cli, "PATH")
    elif not attempts:
        attempts.append(_probe_command(["codex", "--version"], source="PATH"))
    ok_attempt = next((attempt for attempt in attempts if attempt.get("ok")), None)
    best = ok_attempt or next((attempt for attempt in attempts if attempt.get("found")), attempts[-1] if attempts else {})
    result = dict(best)
    result["attempts"] = attempts
    return result


def _append_cli_probe_attempt(attempts: list[dict[str, Any]], seen: set[str], cli_path: str, source: str) -> None:
    normalized = str(Path(cli_path).expanduser())
    key = normalized.lower() if os.name == "nt" else normalized
    if key in seen:
        return
    seen.add(key)
    attempts.append(_probe_command([normalized, "--version"], source=source))


def _read_codex_cli_path_from_config(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return ""
    for line in text.splitlines():
        match = re.match(r"\s*CODEX_CLI_PATH\s*=\s*(['\"])(.*?)\1\s*(?:#.*)?$", line)
        if match:
            return match.group(2).strip()
    return ""


def _probe_command(command: list[str], *, source: str, timeout_seconds: float = 5.0) -> dict[str, Any]:
    exe = _resolve_command_exe(command[0])
    payload: dict[str, Any] = {
        "found": bool(exe),
        "path": exe or "",
        "source": source,
        "ok": False,
        "stdout": "",
        "stderr": "",
        "error": "",
    }
    if not exe:
        payload["error"] = f"{command[0]} was not found."
        return payload
    try:
        completed = subprocess.run(
            [exe, *command[1:]],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            check=False,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW") else 0,
        )
    except Exception as exc:  # noqa: BLE001 - user-facing status detail.
        payload["error"] = str(exc)
        return payload
    payload.update(
        {
            "ok": completed.returncode == 0,
            "exitCode": completed.returncode,
            "stdout": (completed.stdout or "").strip()[:500],
            "stderr": (completed.stderr or "").strip()[:500],
        }
    )
    return payload


def _resolve_command_exe(command_name: str) -> str:
    command_path = Path(command_name).expanduser()
    if command_path.is_file():
        return str(command_path)
    return shutil.which(command_name) or ""


def _probe_windows_app(name_fragment: str) -> dict[str, Any]:
    if os.name != "nt":
        return {"found": False, "ok": False, "reason": "not-windows", "matches": []}
    appx_probe = _probe_appx_package(name_fragment)
    roots = [
        Path(os.environ.get("ProgramFiles", "")) / "WindowsApps",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WindowsApps",
    ]
    matches: list[str] = []
    path_matches: list[str] = []
    for path_item in os.environ.get("PATH", "").split(os.pathsep):
        if name_fragment.lower() in path_item.lower():
            path_matches.append(path_item)
    for root in roots:
        if not root.is_dir():
            continue
        try:
            for item in root.iterdir():
                if name_fragment.lower() in item.name.lower():
                    matches.append(str(item))
        except OSError:
            continue
    all_matches = []
    seen: set[str] = set()
    for candidate in [*matches, *path_matches, *appx_probe.get("matches", [])]:
        key = candidate.lower() if os.name == "nt" else candidate
        if key in seen:
            continue
        seen.add(key)
        all_matches.append(candidate)
    error = ""
    if not all_matches:
        error = _probe_error(appx_probe) or f"No installed app matching {name_fragment} was found."
    return {"found": bool(all_matches), "ok": bool(all_matches), "matches": all_matches[:10], "error": error}


def _probe_appx_package(name_fragment: str) -> dict[str, Any]:
    result: dict[str, Any] = {"found": False, "ok": False, "matches": []}
    if os.name != "nt" or winreg is None:
        result["error"] = "AppX package registry is unavailable on this platform."
        return result

    package_key_path = (
        r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion"
        r"\AppModel\Repository\Packages"
    )
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, package_key_path, 0, winreg.KEY_READ) as packages_key:
            package_count = winreg.QueryInfoKey(packages_key)[0]
            for index in range(package_count):
                package_name = winreg.EnumKey(packages_key, index)
                if name_fragment.casefold() not in package_name.casefold():
                    continue
                try:
                    with winreg.OpenKey(packages_key, package_name, 0, winreg.KEY_READ) as package_key:
                        package_root, _ = winreg.QueryValueEx(package_key, "PackageRootFolder")
                        package_id, _ = winreg.QueryValueEx(package_key, "PackageID")
                except FileNotFoundError:
                    continue
                if not isinstance(package_root, str) or not package_root:
                    continue
                if not isinstance(package_id, str) or not package_id:
                    package_id = package_name
                root_path = Path(package_root)
                try:
                    if not root_path.is_dir():
                        continue
                except OSError as exc:
                    result["error"] = f"Unable to verify registered AppX package path: {exc}"
                    return result
                result["matches"].append(str(root_path))
                result["packageIds"] = [*result.get("packageIds", []), package_id]
    except PermissionError as exc:
        result["error"] = f"Unable to read current-user AppX package registry: {exc}"
        return result
    except OSError as exc:
        result["error"] = f"Unable to read current-user AppX package registry: {exc}"
        return result

    if result["matches"]:
        result["found"] = True
        result["ok"] = True
    else:
        result["error"] = f"No registered AppX package matching {name_fragment} was found."
    return result


def _probe_error(probe: dict[str, Any]) -> str:
    return str(probe.get("error") or probe.get("stderr") or probe.get("stdout") or "").strip()


def _json_server_installed(path: Path, server_name: str) -> bool:
    payload = _load_json_object(path)
    servers = payload.get("mcpServers")
    if servers is None:
        return False
    if not isinstance(servers, dict):
        raise ConnectorInstallError(
            "mcpServers must be a JSON object.",
            stage="parse_config",
            suggestion=f"Repair {_canonical_config_path(path)} so mcpServers is an object, then retry.",
        )
    if server_name not in servers:
        return False
    entry = servers[server_name]
    if not isinstance(entry, dict):
        raise ConnectorInstallError(
            f"mcpServers.{server_name} must be a JSON object.",
            stage="parse_config",
            suggestion=f"Repair {_canonical_config_path(path)} so the VRCForge server entry is an object, then retry.",
        )
    return True


def _codex_binding_matches(entry: Any, expected: Any) -> bool:
    if not isinstance(entry, dict) or not isinstance(expected, dict):
        return False
    if all(entry.get(key, default) == expected.get(key, default)
           for key, default in (("command", ""), ("args", []), ("cwd", ""), ("env", {}), ("url", ""))):
        return True
    # Versions may use different executables while sharing one authenticated
    # Gateway. Preserve the already installed launch entry and test that entry.
    shared = _codex_gateway_identity(entry)
    return shared is not None and shared == _codex_gateway_identity(expected)


def _codex_gateway_identity(entry: dict[str, Any]) -> str | None:
    args = entry.get("args")
    if entry.get("env") or entry.get("url") or not isinstance(args, list) or len(args) != 4:
        return None
    if not all(isinstance(arg, str) for arg in args) or args[1:3] != ["--no-start", "--config"]:
        return None
    command = Path(str(entry.get("command") or ""))
    config = Path(args[3])
    if not command.is_absolute() or not command.is_file() or not config.is_absolute():
        return None
    if args[0] == "--agent-mcp-stdio":
        if command.name.lower() not in {"vrcforge_backend.exe", "vrcforge_backend"}:
            return None
    else:
        script = Path(args[0])
        if not script.is_absolute() or script.name != "vrcforge_agent_mcp_stdio.py" or not script.is_file():
            return None
    return os.path.normcase(str(config.resolve()))


def _codex_server_installed(path: Path) -> bool:
    return _codex_server_entry(path) is not None


def _codex_server_entry(path: Path) -> dict[str, Any] | None:
    snapshot = _read_config_snapshot(path)
    if not snapshot.exists:
        return None
    try:
        parsed = tomllib.loads(_decode_config_snapshot(path, snapshot) or "")
    except Exception as exc:  # noqa: BLE001 - tomllib/tomli expose different exception classes.
        raise ConnectorInstallError(
            f"Config file is not valid TOML: {exc}",
            stage="parse_config",
            suggestion=f"Fix or rename {path}; VRCForge did not modify the file.",
        ) from exc
    servers = parsed.get("mcp_servers")
    if servers is None:
        return None
    if not isinstance(servers, dict):
        raise ConnectorInstallError(
            "mcp_servers must be a TOML table.",
            stage="parse_config",
            suggestion=f"Repair {path} so mcp_servers is a table, then retry.",
        )
    if DEFAULT_SERVER_NAME not in servers:
        return None
    entry = servers[DEFAULT_SERVER_NAME]
    if not isinstance(entry, dict):
        raise ConnectorInstallError(
            f"mcp_servers.{DEFAULT_SERVER_NAME} must be a TOML table.",
            stage="parse_config",
            suggestion=f"Repair {path} so the VRCForge server entry is a table, then retry.",
        )
    return entry
