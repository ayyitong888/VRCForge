"""External MCP discovery over the Gateway's registered tools."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Mapping

from external_mcp_tool_blocks import (
    EXTERNAL_MCP_DEFAULT_TOOL_BLOCK,
    EXTERNAL_MCP_READ_TOOL_BLOCKS,
    EXTERNAL_MCP_TOOL_BLOCK_BRANCHES,
    EXTERNAL_MCP_TOOL_BLOCK_ROOTS,
    EXTERNAL_MCP_TOOL_BLOCKS,
    EXTERNAL_MCP_WRITE_TOOL_BLOCKS,
)
from mcp_tool_descriptor import canonical_mcp_tool_name, canonical_tool_name, standardize_tool_descriptor
from runtime_planner_service import EXPOSURE_LAYER_EXECUTION, EXPOSURE_LAYER_PLANNING, ensure_dict
from tool_effect import ToolEffect
from tool_usage_contract import tool_usage_description

if TYPE_CHECKING:
    from agent_gateway import AgentGatewayConfig, AgentTool, AgentWriteHandler


_EXTERNAL_PROJECT_PATH_KEYS = ("projectPath", "project_path", "projectRoot", "project_root")


def _external_tool_requires_project_path(name: str, schema: Mapping[str, Any]) -> bool:
    # Checkpoint IDs carry their own scope, and catalogue availability is global.
    return name not in {
        "vrcforge_preview_restore_checkpoint", "vrcforge_restore_checkpoint",
        "vrcforge_project_catalog_registration_status",
    } and "projectPath" in ensure_dict(schema.get("properties"))


def _external_project_input_schema(name: str, schema: dict[str, Any]) -> dict[str, Any]:
    if not _external_tool_requires_project_path(name, schema):
        return schema
    required = list(schema.get("required") or [])
    properties = dict(schema["properties"])
    project_property = properties["projectPath"]
    guidance = "Supply the absolute project root on each external call. App project selection is unnecessary."
    properties["projectPath"] = {
        **project_property,
        "type": "string", "minLength": 1,
        "description": " ".join(filter(None, (project_property.get("description"), guidance))),
    }
    paths = [{"required": [key]} for key in _EXTERNAL_PROJECT_PATH_KEYS if key in properties]
    paths.extend(
        {"required": [key], "properties": {key: {"required": ["projectPath"]}}}
        for key in ("arguments", "params")
        if "projectPath" in ensure_dict(ensure_dict(properties.get(key)).get("properties"))
    )
    if len(paths) == 1:
        return {**schema, "properties": properties, "required": list(dict.fromkeys([*required, "projectPath"]))}
    return {**schema, "properties": properties, "allOf": [*schema.get("allOf", []), {"anyOf": paths}]}


def _external_mcp_tool_block(name: str, *, write: bool) -> str:
    catalogue = EXTERNAL_MCP_WRITE_TOOL_BLOCKS if write else EXTERNAL_MCP_READ_TOOL_BLOCKS
    matches = [block for block, names in catalogue.items() if name in names]
    if len(matches) > 1:
        raise RuntimeError(f"External MCP tool is assigned to multiple blocks: {name}")
    return matches[0] if matches else ""


def normalize_external_mcp_tool_blocks(value: Any) -> frozenset[str]:
    from agent_gateway import AgentGatewayError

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


class ExternalMcpGatewayCatalog:
    """Projection of the shared registry for external MCP clients."""

    def build_external_mcp_tools(
        self,
        exposure_layer: str = EXPOSURE_LAYER_EXECUTION,
        tool_blocks: Any = None,
    ) -> list[dict[str, Any]]:
        """Return the block-scoped external view of the shared Agent Tool surface."""
        from agent_gateway import normalize_exposure_layer

        layer = normalize_exposure_layer(exposure_layer)
        selected_blocks = normalize_external_mcp_tool_blocks(tool_blocks)
        config = self.ensure_config()
        tools: list[dict[str, Any]] = []
        for tool in self._tools.values():
            block = self._external_mcp_read_tool_block(tool, config)
            if (not block or block not in selected_blocks
                    or (layer == EXPOSURE_LAYER_PLANNING and tool.effective_effect is ToolEffect.WRITE)):
                continue
            serialized = self.shared_agent_tool_descriptor(
                tool.name,
                write=False,
                config=config,
                exposure_layer=layer,
                block=block,
            )
            serialized["_meta"] = {
                **dict(serialized.get("_meta") or {}),
                "permission": serialized["permission"],
                "toolBlock": block,
            }
            tools.append(serialized)
        if layer == EXPOSURE_LAYER_EXECUTION:
            for handler in self._write_handlers.values():
                block = self._external_mcp_write_handler_block(handler, config)
                if not block or block not in selected_blocks:
                    continue
                tools.append(self.shared_agent_tool_descriptor(
                    handler.name,
                    write=True,
                    config=config,
                    exposure_layer=layer,
                    block=block,
                ))
        tools.sort(key=lambda item: str(item.get("name") or ""))
        for tool in tools:
            tool["inputSchema"] = _external_project_input_schema(tool["name"], tool["inputSchema"])
        return tools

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
        config = config if config is not None else self.ensure_config()
        if write:
            handler = self._write_handlers.get(normalized)
            return self._external_mcp_write_handler_block(handler, config) if handler else ""
        tool = self._tools.get(normalized)
        return self._external_mcp_read_tool_block(tool, config) if tool else ""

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
        from agent_gateway import AgentGatewayError


        descriptions = {
            "core": "Connection, compile state, avatar roots, and tool-block discovery.",
            "project": "Project lifecycle, manager catalogues, and package management.",
            "avatar": "Hierarchy, components, descriptors, animation, parameters, and menus.",
            "assets": "Assets, prefabs, outfit packages, and wardrobes.",
            "materials": "Materials, shaders, textures, and tuning.",
            "integrations": "Installed Unity plugin adapters; expand this branch before loading a family.",
            "integrations/modular-avatar": "Modular Avatar inspection, Setup Outfit, and atomic component authoring.",
            "integrations/vrcfury": "VRCFury inspection and public-API-backed Toggle or Armature Link authoring.",
            "integrations/gesture-manager": "Gesture Manager Play Mode status, menu identity, and atomic runtime parameters.",
            "behavior/interaction_generated_systems": "Generated interaction systems runtime observation and state.",
            "skills": "Installed user Skills and package operations; expand this branch before loading one family.",
            "skills/installed": "Discover, read, and safely create enabled user Skills in the shared registry.",
            "skills/vsk": "Skill capture previews, approved source/package creation, and .vsk import/export.",
            "optimization": "Avatar performance audits and optimization applies.",
            "checkpoint": "Checkpoint, backup, recovery, and explicit restore tools.",
            "diagnostics": "Screenshots, validation, logs, and runtime diagnostics.",
            "encryption": "Optional private avatar-encryption compatibility tools.",
        }
        config = self.ensure_config()
        requested_block = str((params or {}).get("block") or "").strip().casefold()
        if requested_block and requested_block not in EXTERNAL_MCP_TOOL_BLOCKS:
            raise AgentGatewayError(
                f"Unknown external MCP tool block: {requested_block}",
                status_code=400,
            )

        def compact_tools(block: str) -> list[dict[str, str]]:
            items = [
                {"name": tool.name, "shortName": tool.name.removeprefix("vrcforge_"), "mode": tool.effective_effect.value}
                for tool in self._tools.values()
                if self._external_mcp_read_tool_block(tool, config) == block
            ]
            items.extend(
                {"name": handler.name, "shortName": handler.name.removeprefix("vrcforge_"), "mode": "write"}
                for handler in self._write_handlers.values()
                if self._external_mcp_write_handler_block(handler, config) == block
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

    def _external_mcp_read_tool_block(
        self,
        tool: AgentTool,
        config: AgentGatewayConfig,
    ) -> str:
        """Resolve the existing external direct lane for registered host tools."""
        from agent_gateway import EXTERNAL_MCP_INTERNAL_LOOP_TOOLS

        declared_block = _external_mcp_tool_block(tool.name, write=False)
        block = self._external_mcp_tool_block_overrides.get((tool.name, False), declared_block)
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

    def _external_mcp_read_tool_visible(
        self,
        tool: AgentTool,
        config: AgentGatewayConfig,
    ) -> bool:
        return bool(self._external_mcp_read_tool_block(tool, config))

    def _external_mcp_write_handler_block(
        self,
        handler: AgentWriteHandler,
        config: AgentGatewayConfig,
    ) -> str:
        from agent_gateway import WRAPPER_ONLY_WRITE_TARGETS, external_mcp_typed_wrapper_allowed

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

    def _serialize_external_mcp_write_handler(
        self,
        handler: AgentWriteHandler,
        block: str,
        *,
        exposure_layer: str = EXPOSURE_LAYER_EXECUTION,
    ) -> dict[str, Any]:
        from agent_gateway import normalize_risk_level

        risk_level = normalize_risk_level(handler.risk_level)
        descriptor = standardize_tool_descriptor({
            "name": handler.name,
            "title": handler.name.replace("vrcforge_", "").replace("_", " ").title(),
            "description": tool_usage_description(
                handler.name,
                handler.description,
                write=True,
            ),
            "category": self._registry_category("supervised-write", handler.name),
            "write": True,
            "riskLevel": risk_level,
            "effectDeclared": handler.effect_declared,
            "requiresApproval": not handler.effect_declared,
            "inputSchema": self._write_tool_input_schema(handler.name),
            "outputSchema": {"type": "object", "additionalProperties": True},
            "_meta": {
                "permission": "Write",
                "toolBlock": block,
                "confirmationPolicy": "explicit" if not handler.effect_declared else "risk_based",
                "baseRiskLevel": risk_level,
                "checkpointPolicy": (
                    "required_unless_user_explicitly_skips"
                    if handler.pre_write_checkpoint_required
                    else "handler_managed_atomic_receipt"
                ),
            },
        }, write=True, block=block, exposure_layer=exposure_layer)
        if not handler.effect_declared:
            descriptor["approval"]["mode"] = "explicit"
        fresh_readback = {
            "required": bool(handler.fresh_readback_required),
            "mustUseExactTarget": bool(handler.requires_approved_execution_context),
        }
        descriptor["freshReadback"] = fresh_readback
        metadata = dict(descriptor.get("_meta") or {})
        metadata["freshReadback"] = fresh_readback
        descriptor["_meta"] = metadata
        return descriptor
