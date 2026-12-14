"""Project the registered tool and write catalogs with their current approval policies."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from agent_skill_registry import SkillToolDescriptor, SkillWriteHandlerDescriptor

from backend.external.config import AgentGatewayConfig, ExternalConfigStore
from backend.external.gateway_catalog import ExternalMcpGatewayCatalog
from backend.tools import catalog as tool_catalog
from backend.tools.catalog import EXTERNAL_AGENT_INTERNAL_TOOLS
from backend.tools.contracts import (
    AgentWriteHandler, EXPOSURE_LAYER_EXECUTION, WRAPPER_ONLY_WRITE_TARGETS, normalize_exposure_layer,
)
from mcp_tool_descriptor import canonical_mcp_tool_name


@dataclass
class RegistryProjection:
    external_catalog: ExternalMcpGatewayCatalog
    external_config: ExternalConfigStore
    rollback_policy: Callable[[AgentWriteHandler, bool], dict[str, Any]]

    def config_path(self) -> Path:
        return self.external_config.path

    def skill_tools(self) -> tuple[SkillToolDescriptor, ...]:
        return tuple(
            SkillToolDescriptor(
                name=tool.name,
                description=tool.description,
                category=tool.category,
                write=tool.write,
                advanced=tool.advanced,
                requires_user_activation=tool.requires_user_activation,
            )
            for tool in self.external_catalog.registered_definitions()[0]
        )

    def skill_write_handlers(self) -> tuple[SkillWriteHandlerDescriptor, ...]:
        return tuple(
            SkillWriteHandlerDescriptor(
                name=handler.name,
                description=handler.description,
                risk_level=handler.risk_level,
                advanced=handler.advanced,
            )
            for handler in self.external_catalog.registered_definitions()[1]
        )

    def tool_visible(self, name: str, config: AgentGatewayConfig) -> bool:
        tool = self.external_catalog.tool_by_name(name)
        return tool is not None and self.external_catalog.tool_available(tool, config)

    def write_handler_visible(self, name: str, config: AgentGatewayConfig) -> bool:
        handler = self.external_catalog.write_handler_by_name(name)
        return handler is not None and self.external_catalog.write_handler_available(handler, config)

    def build_tool_registry(
        self,
        config: AgentGatewayConfig | None = None,
        exposure_layer: str = EXPOSURE_LAYER_EXECUTION,
    ) -> dict[str, Any]:
        exposure_layer = normalize_exposure_layer(exposure_layer)
        config = config or self.external_config.ensure_config()
        tools, write_handlers = self.external_catalog.registered_definitions()
        registered_names = {entry.name for group in (tools, write_handlers) for entry in group}

        def canonical(name: str) -> bool:
            display_name = canonical_mcp_tool_name(name)
            return display_name == name or display_name not in registered_names

        direct = []
        for tool in tools:
            if tool.name in EXTERNAL_AGENT_INTERNAL_TOOLS or not self.external_catalog.tool_available(tool, config, exposure_layer):
                continue
            entry = self.external_catalog.registry_tool_entry(tool, config)
            if canonical(tool.name):
                direct.append(entry)
        writes = []
        for handler in write_handlers:
            if handler.name in WRAPPER_ONLY_WRITE_TARGETS or not self.external_catalog.write_handler_available(handler, config, exposure_layer):
                continue
            if canonical(handler.name):
                available = self.external_catalog.write_handler_available(handler, config)
                shared = self.external_catalog.shared_agent_tool_descriptor(handler.name, write=True, config=config)
                policy = self.rollback_policy(handler, config.auto_checkpoints_enabled)
                writes.append(tool_catalog.registry_write_entry(handler, available, shared, policy))
        return tool_catalog.project_registry(exposure_layer, direct, writes)
