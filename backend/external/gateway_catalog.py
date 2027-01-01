"""External MCP discovery over the Gateway's registered tools."""
from __future__ import annotations

from typing import Any, Iterator, Mapping

from external_mcp_tool_blocks import (
    EXTERNAL_MCP_DEFAULT_TOOL_BLOCK,
    EXTERNAL_MCP_READ_TOOL_BLOCKS,
    EXTERNAL_MCP_TOOL_BLOCK_BRANCHES,
    EXTERNAL_MCP_TOOL_BLOCK_ROOTS,
    EXTERNAL_MCP_TOOL_BLOCKS,
    EXTERNAL_MCP_WRITE_TOOL_BLOCKS,
)
from mcp_tool_descriptor import canonical_mcp_tool_name, canonical_tool_name, standardize_tool_descriptor
from backend.common.values import ensure_dict
from backend.external.catalog import CONTEXT_PROPERTY, EXTERNAL_MCP_INTERNAL_LOOP_TOOLS, external_mcp_typed_wrapper_allowed
from backend.external.config import AgentGatewayConfig, ExternalConfigStore, roslyn_available
from backend.tools import catalog as tool_catalog
from backend.tools.catalog import ToolCatalog
from backend.tools.schemas import build_sub_agent_input_schema
from backend.unity.job_status import AsyncJobWriter
from sub_agent_roles import ORCHESTRATOR_ROLE_NOTE
from unity_tool_schema_projection import canonical_unity_read_tool_input_schema, canonical_unity_write_tool_input_schema
from backend.tools.contracts import (
    AgentGatewayError, AgentTool, AgentWriteHandler, PlannerTool, EXPOSURE_LAYER_EXECUTION, EXPOSURE_LAYER_PLANNING,
    WRAPPER_ONLY_WRITE_TARGETS, normalize_exposure_layer,
)
from tool_effect import ToolEffect


def _external_tool_requires_project_path(name: str, schema: Mapping[str, Any]) -> bool:
    # Checkpoint IDs carry their own scope, and catalogue availability is global.
    return name not in {
        "vrcforge_preview_restore_checkpoint", "vrcforge_restore_checkpoint",
        "vrcforge_project_catalog_registration_status", "vrcforge_query_engram",
    } and "projectPath" in ensure_dict(schema.get("properties"))


def _external_project_input_schema(name: str, schema: dict[str, Any]) -> dict[str, Any]:
    if not _external_tool_requires_project_path(name, schema):
        return schema
    properties = dict(schema["properties"])
    project_property = properties["projectPath"]
    guidance = "Supply the absolute project root when multiple Unity projects are connected. With one connected project, this field may be omitted."
    properties["projectPath"] = {
        **project_property,
        "type": "string", "minLength": 1,
        "description": " ".join(filter(None, (project_property.get("description"), guidance))),
    }
    required = [key for key in schema.get("required", []) if key != "projectPath"]
    return {**schema, "properties": properties, **({"required": required} if "required" in schema else {})}


def _external_mcp_tool_block(name: str, *, write: bool) -> str:
    catalogue = EXTERNAL_MCP_WRITE_TOOL_BLOCKS if write else EXTERNAL_MCP_READ_TOOL_BLOCKS
    matches = [block for block, names in catalogue.items() if name in names]
    if len(matches) > 1:
        raise RuntimeError(f"External MCP tool is assigned to multiple blocks: {name}")
    return matches[0] if matches else ""


def normalize_external_mcp_tool_blocks(value: Any) -> frozenset[str]:
    if value is None:
        return frozenset({EXTERNAL_MCP_DEFAULT_TOOL_BLOCK})
    if isinstance(value, str):
        raw = [value]
    elif isinstance(value, (list, tuple, set, frozenset)):
        raw = list(value)
    else:
        raise AgentGatewayError("toolBlocks must be an array of block names.", status_code=400)
    blocks = {str(item or "").strip().lower() for item in raw if str(item or "").strip()}
    if "*" in blocks:
        return EXTERNAL_MCP_TOOL_BLOCKS
    known = EXTERNAL_MCP_TOOL_BLOCKS | frozenset(EXTERNAL_MCP_TOOL_BLOCK_BRANCHES)
    unknown = blocks - known
    if unknown:
        raise AgentGatewayError(
            f"Unknown external MCP tool block: {sorted(unknown)[0]}",
            status_code=400,
        )
    expanded: set[str] = set()
    for block in blocks or {EXTERNAL_MCP_DEFAULT_TOOL_BLOCK}:
        expanded.update(EXTERNAL_MCP_TOOL_BLOCK_BRANCHES.get(block, (block,)))
    return frozenset(expanded)


class ExternalMcpGatewayCatalog(ToolCatalog):
    """Projection of the shared registry for external MCP clients."""

    def __init__(self, tools, write_handlers, block_overrides, registration_lock, config: ExternalConfigStore):
        super().__init__(tools, write_handlers, block_overrides, registration_lock)
        self._config = config
        self.roles = None
        self.profile_scope = None
        self.unity_status = dict

    def registered_definitions(self) -> tuple[tuple[AgentTool, ...], tuple[AgentWriteHandler, ...]]:
        with self._registration_lock:
            return tuple(self._tools.values()), tuple(self._write_handlers.values())

    def tool_by_name(self, name: str) -> AgentTool | None:
        return self._tools.get(name)

    def write_handler_by_name(self, name: str) -> AgentWriteHandler | None:
        return self._write_handlers.get(name)


    def project_visibility(self):
        from backend.tools.project_visibility import project_visibility

        return project_visibility(self.unity_status())

    def selected_entries(
        self, layer: str, blocks: frozenset[str], config: AgentGatewayConfig,
    ) -> Iterator[tuple[str, bool, str]]:
        visible = self.project_visibility()
        for tool in self._tools.values():
            if not visible(tool.name):
                continue
            block = self.read_tool_block(tool, config)
            if block and block in blocks and (layer != EXPOSURE_LAYER_PLANNING or tool.effective_effect is not ToolEffect.WRITE):
                yield tool.name, False, block
        if layer == EXPOSURE_LAYER_EXECUTION:
            for handler in self._write_handlers.values():
                if not visible(handler.name):
                    continue
                block = self.write_handler_block(handler, config)
                if block and block in blocks:
                    yield handler.name, True, block

    def external_mcp_tool_block_for_name(
        self,
        name: str,
        *,
        write: bool,
        config: AgentGatewayConfig | None = None,
    ) -> str:
        """Return the canonical external Unity block reused by the internal Unity tree."""

        normalized = canonical_mcp_tool_name(name)
        # Catalog projections pass their already-resolved config snapshot so
        # every tool in one planner turn sees the same exposure policy without
        # rereading the config file for each Unity tool.
        config = config if config is not None else self._config.ensure_config()
        if write:
            handler = self._write_handlers.get(normalized)
            return self.write_handler_block(handler, config) if handler else ""
        tool = self._tools.get(normalized)
        return self.read_tool_block(tool, config) if tool else ""

    def resolve_external_mcp_tool_name(self, name: str) -> str:
        """Resolve a canonical/legacy name to the existing registered entry."""

        normalized = canonical_mcp_tool_name(name)
        if normalized in self._tools or normalized in self._write_handlers:
            return normalized
        for candidate in (*self._tools.keys(), *self._write_handlers.keys()):
            if canonical_tool_name(candidate) == normalized:
                return candidate
        return normalized

    def external_mcp_tool_block_index(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Return a compact external-only tree; definitions stay lazy per block."""

        descriptions = {
            "core": "Connection, compile state, avatar roots, and tool-block discovery.",
            "project": "Project lifecycle, manager catalogues, and package management.",
            "avatar": "Hierarchy, components, descriptors, animation, parameters, and menus.",
            "assets": "Assets, prefabs, outfit packages, and wardrobes.",
            "materials": "Materials, shaders, textures, and tuning.",
            "integrations": "Installed Unity plugin adapters; expand this branch before loading a family.",
            "integrations/modular-avatar": "Modular Avatar inspection, Setup Outfit, and atomic component authoring.",
            "integrations/vrcfury": "VRCFury inspection and public-API-backed Toggle or Armature Link authoring.",
            "integrations/gesture-manager": "Gesture Manager scene status, Play Mode entry and avatar binding, menu identity, and runtime parameters.",
            "behavior/interaction_generated_systems": "Generated interaction systems runtime observation and state.",
            "skills": "Installed user Skills and package operations; expand this branch before loading one family.",
            "skills/installed": "Discover, read, and safely create enabled user Skills in the shared registry.",
            "skills/vsk": "Skill capture previews, approved source/package creation, and .vsk import/export.",
            "optimization": "Avatar performance audits and optimization applies.",
            "checkpoint": "Checkpoint, backup, recovery, and explicit restore tools.",
            "diagnostics": "Screenshots, validation, logs, and runtime diagnostics.",
            "encryption": "Optional private avatar-encryption compatibility tools.",
        }
        config = self._config.ensure_config()
        requested_block = str((params or {}).get("block") or "").strip().casefold()
        if requested_block and requested_block not in EXTERNAL_MCP_TOOL_BLOCKS:
            raise AgentGatewayError(
                f"Unknown external MCP tool block: {requested_block}",
                status_code=400,
            )

        visible = self.project_visibility()

        def compact_tools(block: str) -> list[dict[str, str]]:
            items = [
                {"name": tool.name, "shortName": tool.name.removeprefix("vrcforge_"), "mode": tool.effective_effect.value}
                for tool in self._tools.values()
                if visible(tool.name) and self.read_tool_block(tool, config) == block
            ]
            items.extend(
                {"name": handler.name, "shortName": handler.name.removeprefix("vrcforge_"), "mode": "write"}
                for handler in self._write_handlers.values()
                if visible(handler.name) and self.write_handler_block(handler, config) == block
            )
            return sorted(items, key=lambda item: item["name"])

        def counts(items: list[dict[str, str]]) -> dict[str, int]:
            return {f"{effect.value}ToolCount": sum(item["mode"] == effect.value for item in items) for effect in ToolEffect}

        children: list[dict[str, Any]] = []
        for index, block in enumerate(EXTERNAL_MCP_TOOL_BLOCK_ROOTS, start=1):
            descendants = EXTERNAL_MCP_TOOL_BLOCK_BRANCHES.get(block, ())
            if descendants:
                branch_children = []
                branch_items = []
                for child_index, child in enumerate(descendants, start=1):
                    items = compact_tools(child)
                    branch_items.extend(items)
                    branch_children.append(
                        {
                            "index": f"external.{index}.{child_index}",
                            "block": child,
                            "description": descriptions[child],
                            **counts(items),
                            "toolNames": [item["name"] for item in items],
                            **({"tools": items} if requested_block == child else {}),
                            "loadWith": {"method": "tools/list", "toolBlocks": [child]},
                        }
                    )
                children.append(
                    {
                        "index": f"external.{index}",
                        "block": block,
                        "description": descriptions[block],
                        **counts(branch_items),
                        "children": branch_children,
                    }
                )
                continue
            items = compact_tools(block)
            children.append(
                {
                    "index": f"external.{index}",
                    "block": block,
                    "description": descriptions[block],
                    **counts(items),
                    "toolNames": [item["name"] for item in items],
                    **({"tools": items} if requested_block == block else {}),
                    "loadWith": {"method": "tools/list", "toolBlocks": [block]},
                }
            )
        return {
            "ok": True,
            "schema": "vrcforge.external_tool_blocks.v1",
            "root": "external",
            "definitionsLoaded": False,
            "selectedBlock": requested_block,
            "children": (
                [item for item in children if item.get("block") == requested_block]
                if requested_block
                and not any(
                    requested_block in descendants
                    for descendants in EXTERNAL_MCP_TOOL_BLOCK_BRANCHES.values()
                )
                else [
                    {
                        **item,
                        "children": (
                            list(item.get("children", []))
                            if not requested_block
                            else [
                                child
                                for child in item.get("children", [])
                                if child.get("block") == requested_block
                            ]
                        ),
                    }
                    for item in children
                    if not requested_block or any(
                        child.get("block") == requested_block
                        for child in item.get("children", [])
                    )
                ]
            ),
        }

    def read_tool_block(
        self,
        tool: AgentTool,
        config: AgentGatewayConfig,
    ) -> str:
        """Resolve the existing external direct lane for registered host tools."""
        declared_block = _external_mcp_tool_block(tool.name, write=False)
        block = self._external_mcp_tool_block_overrides.get((tool.name, False), declared_block)
        if not block and tool.polling and tool.effective_effect is ToolEffect.READ:
            # A registered waiting writer shares its own reader in the same block.
            # Other polling tools do not become external through this declaration.
            for writer in self._write_handlers.values():
                if (writer.await_observation and isinstance(writer.handler, AsyncJobWriter)
                        and writer.handler.status_reader is tool):
                    block = self.write_handler_block(writer, config)
                    if block:
                        break
        if not block:
            return ""
        if tool.name in EXTERNAL_MCP_INTERNAL_LOOP_TOOLS:
            return ""
        if tool.name.startswith("vrcforge_progress_"):
            return ""
        if tool.name.endswith("_request"):
            return ""
        if tool.effect is None or tool.write or tool.advanced or tool.requires_user_activation:
            return ""
        # App-owned artifact effects have an explicit direct route in the
        # first-party block declaration. Dynamic discoveries cannot inherit it.
        if tool.effect is ToolEffect.WRITE and not declared_block:
            return ""
        return block

    def read_tool_visible(
        self,
        tool: AgentTool,
        config: AgentGatewayConfig,
    ) -> bool:
        return bool(self.read_tool_block(tool, config))

    def write_handler_block(
        self,
        handler: AgentWriteHandler,
        config: AgentGatewayConfig,
    ) -> str:
        del config
        block = self._external_mcp_tool_block_overrides.get(
            (handler.name, True),
            _external_mcp_tool_block(handler.name, write=True),
        )
        if not block and not handler.effect_declared:
            block = self._external_mcp_tool_block_overrides.get(
                (handler.name, False),
                _external_mcp_tool_block(handler.name, write=False),
            )
        if not block or handler.advanced:
            return ""
        tool = self._tools.get(handler.name)
        if not handler.effect_declared and tool is not None and tool.requires_user_activation:
            return ""
        if (
            handler.name in WRAPPER_ONLY_WRITE_TARGETS
            and not external_mcp_typed_wrapper_allowed(handler)
        ):
            return ""
        return block


    def shared_agent_tool_descriptor(
        self, name: str, *, write: bool, config: AgentGatewayConfig | None = None,
        exposure_layer: str = EXPOSURE_LAYER_EXECUTION, block: str = "",
    ) -> dict[str, Any]:
        config = config or self._config.ensure_config()
        layer = normalize_exposure_layer(exposure_layer)
        key = str(name or "").strip()
        tool = self._tools.get(key)
        if not write and tool is None:
            raise AgentGatewayError(f"Unknown read Tool descriptor: {name}", status_code=404)
        if write or (tool.write and key in self._write_handlers):
            handler = self._write_handlers.get(key)
            if handler is None:
                raise AgentGatewayError(f"Unknown write Tool descriptor: {name}", status_code=404)
            owner_block = block or self.write_handler_block(handler, config)
            return tool_catalog.serialize_write_descriptor(
                handler, owner_block, self.write_input_schema(handler.name), exposure_layer=layer,
                auto_checkpoints_enabled=config.auto_checkpoints_enabled,
            )
        return standardize_tool_descriptor(
            self.serialize_tool(tool, config), write=bool(tool.write), effect=tool.effective_effect,
            block=block or self.read_tool_block(tool, config), exposure_layer=layer,
        )

    def write_input_schema(self, name: str, *, schema_name: str = "") -> dict[str, Any]:
        schema = canonical_unity_write_tool_input_schema(schema_name or name)
        return tool_catalog.write_tool_input_schema(schema, self._write_handlers.get(name))

    def serialize_tool(self, tool: AgentTool, config: AgentGatewayConfig) -> dict[str, Any]:
        model_invocable = not tool.requires_user_activation or self.desktop.computer_use_model_invocable(config)
        available = self.tool_available(tool, config)
        delegate = tool.name == "vrcforge_delegate_subagent"
        read_only = delegate and (self.profile_scope is None or self.profile_scope.get() != "orchestrator")
        schema = (build_sub_agent_input_schema(self.roles, read_only_roles_only=read_only)
                  if delegate else canonical_unity_read_tool_input_schema(tool.name))
        descriptor = tool_catalog.serialize_tool(tool, schema, available=available, model_invocable=model_invocable)
        if read_only:
            descriptor["description"] = descriptor["description"].replace(ORCHESTRATOR_ROLE_NOTE, "")
        return descriptor

    def registry_tool_entry(self, tool: AgentTool, config: AgentGatewayConfig) -> dict[str, Any]:
        available = self.tool_available(tool, config)
        model_invocable = not tool.requires_user_activation or self.desktop.computer_use_model_invocable(config)
        shared = self.shared_agent_tool_descriptor(
            tool.name,
            write=False,
            config=config,
            exposure_layer=EXPOSURE_LAYER_EXECUTION,
        )
        return tool_catalog.registry_tool_entry(tool, available, model_invocable, shared)

    def tool_available(
        self, tool: AgentTool, config: AgentGatewayConfig, exposure_layer: str = EXPOSURE_LAYER_EXECUTION,
        *, external: bool = True,
    ) -> bool:
        visible = tool_catalog.tool_visibility(tool, exposure_layer, external=external, roslyn_allowed=roslyn_available(config))
        if visible is not None:
            return visible
        if tool.name == "vrcforge_browser":
            return self.desktop.browser_model_invocable()
        return self.desktop.computer_use_model_invocable(config)

    def write_handler_available(
        self, handler: AgentWriteHandler, config: AgentGatewayConfig, exposure_layer: str = EXPOSURE_LAYER_EXECUTION,
    ) -> bool:
        visible = tool_catalog.write_handler_visibility(
            handler, self._tools.get(handler.name), exposure_layer, roslyn_allowed=roslyn_available(config),
        )
        return visible if visible is not None else self.desktop.computer_use_model_invocable(config)


def project_external_descriptors(entries: list[tuple[dict[str, Any], bool, str]]) -> list[dict[str, Any]]:
    tools = []
    for descriptor, write, block in entries:
        if not write:
            descriptor["_meta"] = {
                **dict(descriptor.get("_meta") or {}),
                "permission": descriptor["permission"],
                "toolBlock": block,
            }
        schema = _external_project_input_schema(descriptor["name"], descriptor["inputSchema"])
        descriptor["inputSchema"] = {**schema, "properties": {**schema.get("properties", {}), "contextId": CONTEXT_PROPERTY}}
        tools.append(descriptor)
    return sorted(tools, key=lambda item: str(item.get("name") or ""))


def batch_operations(catalog, entries, wanted=None):
    # Project only the requested contracts. Authorization still comes from the
    # current external catalog, never the native conversation's selection.
    for name, write, block in entries:
        if wanted is not None and name not in wanted:
            continue
        definition = catalog.write_handler_by_name(name) if write else catalog.tool_by_name(name)
        if write:
            schema = _external_project_input_schema(name, catalog.write_input_schema(name))
            properties = dict(schema.get("properties", {}))
            properties.pop("checkpointChoice", None)
            preview = properties.get("preview")
            yield PlannerTool(name, definition.description, "supervised-write", write=True, block=block,
                              preview_parameter="preview" if (definition.batch_member and preview
                                                               and preview.get("const") is not False) else "",
                              batch_boundary=definition.shared_batch_boundary,
                              batch_independent=definition.batch_independent,
                              input_schema={**schema, "properties": properties})
        elif not definition.write:
            schema = canonical_unity_read_tool_input_schema(name)
            yield PlannerTool(name, definition.description, definition.category, write=False, block=block,
                              capabilities=definition.capabilities, effect=definition.effective_effect,
                              advanced=definition.advanced, requires_user_activation=definition.requires_user_activation,
                              input_schema=_external_project_input_schema(name, schema))


def batch_descriptor(name, batch, schema):
    return standardize_tool_descriptor({
        "name": name, "write": True,
        "description": batch.description + " Use the visible external tool names. Supply a batchId before sending to "
            "look up the same request after disconnect. Continue with batchId alone after App review or while waiting. "
            "Do not resend steps. Each write uses the normal external approval and checkpoint policy.",
        "inputSchema": schema, "_meta": {"permission": "Write", "toolBlock": "core"},
    }, write=True, block="core", exposure_layer="execution")
