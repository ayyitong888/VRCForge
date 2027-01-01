"""Registration and discovery over the host's shared domain services."""
from __future__ import annotations
import threading
from typing import Any, Callable, Iterable, Mapping
from backend.memory.instructions import serialize_user_constraints
from backend.common.values import ensure_list
from backend.external.config import normalize_execution_mode, roslyn_available
from backend.tools.contracts import EXPOSURE_LAYER_PLANNING, EXPOSURE_LAYER_EXECUTION, normalize_exposure_layer, AgentTool, AgentWriteHandler, ToolHandler
from agent_shell_service import SHELL_RUNNER_NATIVE as SHELL_OWNER_RUNNER_NATIVE, SHELL_RUNNER_POWERSHELL as SHELL_OWNER_RUNNER_POWERSHELL
from tool_effect import ToolEffect
from backend.external.catalog import external_mcp_activity_status
from backend.application import external_batch
from backend.external.gateway_catalog import normalize_external_mcp_tool_blocks, project_external_descriptors


class GatewayRegistry:
    """Host registry shared by internal dispatch, REST discovery and external MCP."""

    def __init__(self, lock: threading.RLock) -> None:
        self._lock = lock
        self._tools: dict[str, AgentTool] = {}
        self._write_handlers: dict[str, AgentWriteHandler] = {}
        self._external_mcp_tool_block_overrides: dict[tuple[str, bool], str] = {}

    def registered_tool_names(self) -> set[str]:
        with self._lock:
            return set(self._tools) | set(self._write_handlers)

    def tool_effect(self, name: str) -> ToolEffect | None:
        with self._lock:
            if tool := self._tools.get(name):
                return None if tool.preview_for else tool.effect
            if (handler := self._write_handlers.get(name)) and handler.effect_declared:
                return ToolEffect.WRITE
            return None

    def register_tool(
        self,
        name: str,
        description: str,
        category: str,
        handler: ToolHandler,
        write: bool | None = None,
        advanced: bool = False,
        requires_user_activation: bool = False,
        polling: bool = False,
        progress_diagnostic_fields: tuple[str, ...] = (),
        await_observation: Callable[[Callable, Callable], tuple[dict[str, Any], bool]] | None = None,
        *,
        effect: ToolEffect | str | None = None,
        capabilities: Iterable[str] = (),
        preview_for: str = "",
        batch_independent: bool = False,
    ) -> None:
        tool = AgentTool(
            name=name,
            description=description,
            category=category,
            handler=handler,
            write=write,
            advanced=advanced,
            requires_user_activation=requires_user_activation,
            polling=polling,
            after_poll=(lambda tool, args, result: self.approval_transactions.write_jobs.observe(tool, args, result))
            if polling else None,
            progress_diagnostic_fields=progress_diagnostic_fields,
            await_observation=await_observation,
            effect=effect,
            capabilities=tuple(capabilities),
            preview_for=preview_for,
            batch_independent=batch_independent,
        )
        with self._lock:
            self._tools[name] = tool
            registered_write = self._write_handlers.get(name)
            if tool.effect is None and (registered_write is None or not registered_write.effect_declared):
                self.approval_transactions.register_write_handler(
                    name, description, "high", handler,
                    advanced=advanced, effect_declared=False,
                )
            elif tool.effect is not None and registered_write is not None and not registered_write.effect_declared:
                self._write_handlers.pop(name)
                if block := self._external_mcp_tool_block_overrides.pop((name, True), None):
                    self._external_mcp_tool_block_overrides[(name, False)] = block

    def build_manifest(self, exposure_layer: str = EXPOSURE_LAYER_EXECUTION) -> dict[str, Any]:
        exposure_layer = normalize_exposure_layer(exposure_layer)
        config = self.external_config.ensure_config()
        permission_context = self.approval_transactions.permission_audit_context(config)
        user_constraints = self.instructions.read()
        tools = [
            self.external_catalog.serialize_tool(tool, config)
            for tool in self._tools.values()
            if self.external_catalog.tool_available(tool, config, exposure_layer)
            and (not tool.requires_user_activation or self._desktop.computer_use_model_invocable(config))
        ]
        return {
            "ok": True,
            "name": "VRCForge Agent Gateway",
            "version": "0.1",
            "enabled": config.enabled,
            "mcpUrl": f"{self.public_base_url}/mcp",
            "restUrl": f"{self.public_base_url}/api/agent",
            "requiresToken": config.require_token,
            "allowRoslynAdvanced": roslyn_available(config),
            "executionMode": normalize_execution_mode(config.execution_mode),
            "roslynFullAuto": normalize_execution_mode(config.execution_mode) == "roslyn_full_auto",
            "fullPermission": permission_context["fullPermission"],
            "permissionLabel": permission_context["permissionLabel"],
            "roslynRiskAcknowledged": config.roslyn_risk_acknowledged,
            "advancedSettings": self.settings.advanced_settings_state(config),
            "approvalTimeoutSeconds": config.approval_timeout_seconds,
            "exposureLayer": exposure_layer,
            "tools": tools,
            "toolCount": len(tools),
            "writeTargets": self.approval_transactions.visible_write_targets(config, exposure_layer),
            "skills": self.skills.build_skill_registry(config, exposure_layer)["skills"],
            "userConstraints": serialize_user_constraints(user_constraints),
        }

    def list_mcp_resources(self, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        params = params if isinstance(params, Mapping) else {}
        project_root = str(params.get("projectPath") or "").strip()
        connected = self.workspace_guard.connected_unity_projects() if not project_root else []
        if len(connected) == 1:
            project_root = connected[0]
        planning = self.build_external_mcp_tools(EXPOSURE_LAYER_PLANNING, ["*"])
        execution = self.build_external_mcp_tools(EXPOSURE_LAYER_EXECUTION, ["*"])
        return self.resources.list_mcp_resources(
            params, project_root, planning, execution, publish_identity=len(connected) < 2,
        )

    def build_external_mcp_tools(
        self, exposure_layer: str = EXPOSURE_LAYER_EXECUTION, tool_blocks: Any = None,
    ) -> list[dict[str, Any]]:
        layer = normalize_exposure_layer(exposure_layer)
        blocks = normalize_external_mcp_tool_blocks(tool_blocks)
        config = self.external_config.ensure_config()
        selected = list(self.external_catalog.selected_entries(layer, blocks, config))
        entries = [
            (self.external_catalog.shared_agent_tool_descriptor(name, write=write, config=config, exposure_layer=layer, block=block), write, block)
            for name, write, block in selected
        ]
        if layer == EXPOSURE_LAYER_EXECUTION and "core" in blocks:
            entries.append((external_batch.descriptor(self.external_catalog, selected), True, "core"))
        return project_external_descriptors(entries)

    def build_health(self) -> dict[str, Any]:
        config = self.external_config.ensure_config()
        user_constraints = self.instructions.read()
        pending = [item for item in self.approval_transactions.list_approvals(include_expired=False) if item.get("status") == "pending"]
        skills = self.skills.build_skill_registry()
        return {
            "ok": True,
            "runtimeAlive": True,
            "enabled": config.enabled,
            "requiresToken": config.require_token,
            "configPath": str(self.external_config.path),
            "auditLogPath": str(self.audit.path),
            "mcpUrl": f"{self.public_base_url}/mcp",
            "restUrl": f"{self.public_base_url}/api/agent",
            "pendingApprovalCount": len(pending),
            "allowRoslynAdvanced": roslyn_available(config),
            "permission": self.approval_transactions.permission_state(config),
            "userConstraints": serialize_user_constraints(user_constraints, include_error=True),
            "shellExecutor": {
                "status": "ok",
                "defaultRunner": SHELL_OWNER_RUNNER_NATIVE,
                "fallbackRunner": SHELL_OWNER_RUNNER_POWERSHELL,
                "shell": "powershell",
                "shellRole": "fallback",
                "timeoutSeconds": 120,
            },
            "planner": {
                "mode": "provider_only",
                "providerRequired": True,
            },
            "skills": {
                "schema": skills["schema"],
                "count": skills["count"],
                "availableCount": skills["availableCount"],
                "builtinCount": skills["builtinCount"],
                "userCount": skills["userCount"],
                "roslynPresent": any(
                    "roslyn" in {str(tag).lower() for tag in ensure_list(skill.get("tags"))}
                    for skill in skills["skills"]
                ),
            },
            "runtimeSessions": self._runtime_session_state.session_count(),
        }

    def external_mcp_activity_status(self) -> dict[str, Any]:
        """Read active external requests and bridge presence for the desktop UI."""

        config = self.external_config.ensure_config()
        activity = self._external_mcp_connection_status() if self._external_mcp_connection_status else {"connected": False}
        return external_mcp_activity_status(config.enabled, activity)
