from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from backend.unity.core_inventory import apply_core_inventory, required_for_project
from backend.unity.editor_compile_log import read_project_compile_errors
from core_upgrade_readiness import (
    CORE_COMPILE_BLOCKER, CORE_COMPILE_FAILURE_MESSAGE, compile_snapshot_is_fresh,
    core_compile_failure_guidance, core_update_action,
)
from unity_mcp_core_client import UnityMcpCoreClient, UnityMcpCoreError
from unity_editor_window_probe import probe_unity_reload_dialog
from unity_mcp_tool_contract import (
    CORE_CONTRACT_UNKNOWN_CAUSE, CORE_UPDATE_REQUIRED_CAUSE, PRODUCT_VERSION,
    TOOL_CONTRACT_VERSION, core_tool_contract_blocker,
)


@dataclass(frozen=True)
class UnityStatusPorts:
    """Read-only Dashboard dependencies for Unity Core readiness snapshots."""

    load_settings: Callable[[], Any]
    selected_project_path: Callable[[], str]
    normalize_path: Callable[[str], str]
    core_installed: Callable[[Path], bool]
    required_tools: tuple[str, ...]
    dependency_preflight: Callable[[Path], dict[str, Any]] | None = None


class UnityStatusService:
    """Build stateless project-scoped VRCForge MCP Core readiness snapshots.

    The caller owns Dashboard state, monitoring, routes, caches and lifecycle.
    Each snapshot creates only the existing request-scoped Core client; this
    service owns no threads, locks, tasks, files or external listener.
    """

    __slots__ = ("_ports",)

    def __init__(self, ports: UnityStatusPorts) -> None:
        self._ports = ports

    def build_unity_status_snapshot(
        self,
        settings: Any | None = None,
        project_root: Path | None = None,
    ) -> dict[str, Any]:
        settings = settings or self._ports.load_settings()
        settings.unity_mcp_timeout_seconds = min(settings.unity_mcp_timeout_seconds, 10)
        requested_project = (
            str(project_root)
            if project_root is not None
            else str(getattr(settings, "unity_project_path", "") or self._ports.selected_project_path())
        )
        selected_project = self._ports.normalize_path(requested_project)
        selected_project_path = Path(selected_project) if selected_project else None
        if selected_project_path is None:
            return self.build_vrcforge_mcp_core_unavailable_status(
                None,
                "No Unity project is selected.",
                cause_code="unity_project_not_selected",
            )
        status = self.build_vrcforge_mcp_core_status(selected_project_path, settings)
        if status["connected"]:
            return status
        if not self._ports.core_installed(selected_project_path):
            status = self.build_vrcforge_mcp_core_unavailable_status(
                selected_project_path,
                "The selected project does not contain the VRCForge MCP2 unitypackage.",
                cause_code="unity_core_package_incomplete",
            )
        elif read_project_compile_errors(selected_project_path):
            return _with_compile_error_status(status)
        dependency_preflight = (
            self._ports.dependency_preflight(selected_project_path)
            if self._ports.dependency_preflight is not None
            else None
        )
        if dependency_preflight is not None:
            dependency_blocker = (
                isinstance(dependency_preflight, dict)
                and dependency_preflight.get("ready") is False
                and str(dependency_preflight.get("blockerCode") or "")
            )
            if dependency_blocker:
                status["blockerCode"] = str(dependency_preflight["blockerCode"])
                status["causeCode"] = str(dependency_preflight["blockerCode"])
                status["error"] = str(
                    dependency_preflight.get("message")
                    or status.get("error")
                    or "Unity project dependencies are missing."
                )
                status["readiness"] = self.readiness(status)
            status["dependencyPreflight"] = dependency_preflight
        return status

    @staticmethod
    def readiness(status: dict[str, Any]) -> dict[str, Any]:
        """Return the single project-scoped execution-readiness decision.

        The raw connection, instance, version and tool fields remain available
        for diagnostics.  Consumers that need to decide whether Unity tools
        may be used must consume this projection instead of rebuilding the
        conjunction independently.
        """
        missing = status.get("missingRequiredVrcForgeTools") or []
        if not missing and isinstance(status.get("tools"), dict):
            missing = status["tools"].get("missingRequiredVrcForgeTools") or []
        checks = {
            "connected": status.get("connected") is True,
            "mcpServerReachable": status.get("mcpServerReachable") is True,
            "executionReady": status.get("executionReady") is True,
            "unityInstanceRegistered": status.get("unityInstanceRegistered") is True,
            "selectedInstanceMatched": status.get("selectedInstanceMatched") is True,
            "vrcForgeToolsRegistered": status.get("vrcForgeToolsRegistered") is True,
            "requiredToolsComplete": len(missing) == 0,
        }
        blocker = str(status.get("blockerCode") or "")
        if not all(checks.values()) and not blocker:
            blocker = next((name for name, passed in checks.items() if not passed), "unity_readiness_unknown")
        return {
            "ready": all(checks.values()),
            "blockerCode": "" if all(checks.values()) else blocker,
            "inspectionMode": (status.get("tools") or {}).get("inspectionMode") if isinstance(status.get("tools"), dict) else None,
            "inspectionSkipped": (status.get("tools") or {}).get("inspectionSkipped") is True if isinstance(status.get("tools"), dict) else False,
            **({"versionMismatch": status["versionMismatch"]} if "versionMismatch" in status else {}),
        }

    def build_vrcforge_mcp_core_unavailable_status(
        self,
        project_root: Path | None,
        error: str,
        *,
        cause_code: str = "unity_core_unavailable",
    ) -> dict[str, Any]:
        project_path = self._ports.normalize_path(str(project_root)) if project_root is not None else ""
        missing = list(self._ports.required_tools)
        status = {
            "connected": False,
            "executionReady": False,
            "blockerCode": cause_code,
            "mcpServerReachable": False,
            "unityInstanceRegistered": False,
            "selectedInstanceMatched": False,
            "host": "127.0.0.1",
            "port": 0,
            "instance": "project-scoped",
            "projectPath": project_path,
            "activeInstance": None,
            "instances": [],
            "activeInstanceCount": 0,
            "tools": {
                "ok": False,
                "reachable": False,
                "connected": False,
                "totalTools": 0,
                "vrcForgeToolsCount": 0,
                "toolNames": [],
                "vrcForgeToolNames": [],
                "missingRequiredVrcForgeTools": missing,
                "error": error,
            },
            "mcpHealth": {"ok": False, "protocolVersion": "2026-07-28", "transport": "vrcforge-mcp-core"},
            "unityMcpPackageVersion": "",
            "vrcForgeToolsRegistered": False,
            "missingRequiredVrcForgeTools": missing,
            "output": "",
            "parsed": None,
            "error": error,
            "causeCode": cause_code,
        }
        status["readiness"] = self.readiness(status)
        return status

    def build_unity_tools_snapshot(self, settings: Any | None = None) -> dict[str, Any]:
        settings = settings or self._ports.load_settings()
        status = self.build_unity_status_snapshot(settings)
        result = dict(status["tools"])
        if not status.get("connected") or status.get("blockerCode") == CORE_COMPILE_BLOCKER or status.get("causeCode") in {
            CORE_UPDATE_REQUIRED_CAUSE, CORE_CONTRACT_UNKNOWN_CAUSE,
        }:
            return result
        try:
            tools = UnityMcpCoreClient(
                Path(status["projectPath"]),
                timeout_seconds=max(1, min(int(settings.unity_mcp_timeout_seconds or 10), 10)),
            ).list_tools(exposure_layer="execution")
        except UnityMcpCoreError as exc:
            if getattr(exc, "cause_code", None) in {CORE_UPDATE_REQUIRED_CAUSE, CORE_CONTRACT_UNKNOWN_CAUSE}:
                return {**result, **_core_update_tool_status(status["projectPath"], exc.cause_code, str(exc))}
            return {**result, "ok": False, "inspectionMode": "tools_list",
                    "inspectionSkipped": False, "error": str(exc)}
        names = [tool["name"] for tool in tools]
        owned = [name for name in names if name.startswith("vrc_")]
        missing = sorted(required_for_project(self._ports.required_tools, status.get("enabledModules", ())) - set(names))
        return {**result, "ok": not missing, "inspectionMode": "tools_list", "inspectionSkipped": False,
                "toolNameNamespace": "unity_core", "agentCallable": False,
                "totalTools": len(names), "defaultToolsCount": len(names) - len(owned),
                "vrcForgeToolsCount": len(owned), "toolNames": names, "vrcForgeToolNames": owned,
                "missingRequiredVrcForgeTools": missing,
                **({"error": f"Missing required VRCForge Unity tools: {', '.join(missing)}"} if missing else {})}

    def build_vrcforge_mcp_core_status(self, project_root: Path, settings: Any) -> dict[str, Any]:
        try:
            core_info = UnityMcpCoreClient(
                project_root,
                timeout_seconds=max(1, min(int(settings.unity_mcp_timeout_seconds or 10), 30)),
            ).core_info()
            core_version = str(core_info.get("coreVersion") or "")
            tools = {
                "ok": True,
                "reachable": True,
                "connected": True,
                "host": "127.0.0.1",
                "port": 0,
                "instance": "project-scoped",
                "totalTools": 0,
                "defaultToolsCount": 0,
                "vrcForgeToolsCount": 0,
                "toolNames": [],
                "vrcForgeToolNames": [],
                "missingRequiredVrcForgeTools": [],
                "inspectionMode": "core_version_only",
                "inspectionSkipped": True,
                "onlyDefaultTools": False,
                "output": "",
                "parsed": None,
                "error": "",
            }
            active_instance = {
                "projectPath": str(project_root.resolve()),
                "transport": "vrcforge-mcp-core",
                "cliSelectorStable": True,
                "cliInstanceId": "project-scoped",
            }
            process_id = core_info.get("processId")
            if type(process_id) is int and process_id > 0:
                active_instance["processId"] = process_id
            status = {
                "connected": True,
                "executionReady": True,
                "blockerCode": "",
                "mcpServerReachable": True,
                "unityInstanceRegistered": True,
                "selectedInstanceMatched": True,
                "host": "127.0.0.1",
                "port": 0,
                "instance": "project-scoped",
                "projectPath": self._ports.normalize_path(str(project_root)),
                "activeInstance": active_instance,
                "instances": [active_instance],
                "activeInstanceCount": 1,
                "tools": tools,
                "mcpHealth": {
                    "ok": True,
                    "protocolVersion": "2026-07-28",
                    "transport": "vrcforge-mcp-core",
                    "version": core_version,
                },
                "unityMcpPackageVersion": "vrcforge-core-2026-07-28",
                "coreVersion": core_version,
                "coreVersionMatched": core_version == PRODUCT_VERSION,
                "vrcForgeToolsRegistered": True,
                "missingRequiredVrcForgeTools": [],
                "output": "",
                "parsed": None,
                "error": "",
            }
            apply_core_inventory(status, core_info, self._ports.required_tools)
            compile_snapshot = core_info.get("compileSnapshot")
            if (
                compile_snapshot_is_fresh(compile_snapshot, "")
                and (
                    compile_snapshot.get("hasErrors") is True
                    or compile_snapshot.get("errorCount", 0) > 0
                )
            ):
                return _with_compile_error_status(status)
            revision = core_info.get("toolContractVersion")
            blocker = core_tool_contract_blocker(revision)
            unknown_revision = blocker is not None and blocker[0] == CORE_CONTRACT_UNKNOWN_CAUSE
            if not unknown_revision:
                status["toolContractVersion"] = str(revision)
            if blocker:
                cause, message = blocker
                tools.update(_core_update_tool_status(status["projectPath"], cause, message))
                status.update(executionReady=False, blockerCode="unity_core_version_mismatch",
                              error=message, causeCode=cause,
                              nextAction=tools["nextAction"], versionMismatch={
                                  "appVersion": PRODUCT_VERSION, "coreVersion": core_version,
                                  "relation": "unknown" if unknown_revision else "core_older", "action": "update_core",
                                  "toolContractVersion": "" if unknown_revision else str(revision),
                                  "requiredToolContractVersion": TOOL_CONTRACT_VERSION,
                              })
            else:
                status = _apply_editor_readiness(status, project_root)
            status["readiness"] = self.readiness(status)
            return status
        except UnityMcpCoreError as exc:
            status = {
                "connected": False,
                "executionReady": False,
                "blockerCode": getattr(exc, "cause_code", "unity_core_contract_invalid"),
                "mcpServerReachable": False,
                "unityInstanceRegistered": False,
                "selectedInstanceMatched": False,
                "host": "127.0.0.1",
                "port": 0,
                "instance": "project-scoped",
                "projectPath": self._ports.normalize_path(str(project_root)),
                "activeInstance": None,
                "instances": [],
                "activeInstanceCount": 0,
                "tools": {
                    "ok": False,
                    "reachable": False,
                    "totalTools": 0,
                    "vrcForgeToolsCount": 0,
                    "missingRequiredVrcForgeTools": list(self._ports.required_tools),
                    "error": str(exc),
                },
                "mcpHealth": {"ok": False, "transport": "vrcforge-mcp-core"},
                "unityMcpPackageVersion": "vrcforge-core-2026-07-28",
                "coreVersion": "",
                "coreVersionMatched": False,
                "vrcForgeToolsRegistered": False,
                "missingRequiredVrcForgeTools": list(self._ports.required_tools),
                "output": "",
                "parsed": None,
                "error": str(exc),
                "causeCode": getattr(exc, "cause_code", "unity_core_contract_invalid"),
            }
            status["readiness"] = self.readiness(status)
            return status


def _with_compile_error_status(status: dict[str, Any]) -> dict[str, Any]:
    status.update(executionReady=False, blockerCode=CORE_COMPILE_BLOCKER, causeCode=CORE_COMPILE_BLOCKER,
                  error=CORE_COMPILE_FAILURE_MESSAGE, **core_compile_failure_guidance())
    status["tools"].update(ok=False, causeCode=CORE_COMPILE_BLOCKER, error=CORE_COMPILE_FAILURE_MESSAGE)
    status["readiness"] = UnityStatusService.readiness(status)
    return status


def _core_update_tool_status(project_path: str, cause: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": message, "causeCode": cause,
            "missingRequiredVrcForgeTools": [], "nextAction": core_update_action(project_path)}


def _apply_editor_readiness(status: dict[str, Any], project_root: Path) -> dict[str, Any]:
    """Inspect, but never act on, the exact project's native Reload dialog."""

    blocker = probe_unity_reload_dialog(project_root)
    if blocker.get("blocked") is True:
        status["executionReady"] = False
        status["blockerCode"] = str(blocker.get("blockerCode") or "unity_editor_reload_dialog")
        status["editorBlocker"] = blocker
    elif isinstance(blocker.get("probeError"), dict):
        status["executionReady"] = False
        status["blockerCode"] = str(
            blocker["probeError"].get("code") or "unity_editor_window_probe_failed"
        )
        status["editorBlocker"] = blocker
    return status
