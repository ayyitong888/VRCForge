"""Read-only tool exposure for the internal runtime planner."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from agent_memory_tool_contract import MEMORY_TOOL_NAMES
from backend.common.atomic_io import stable_hash
from backend.diagnostics.dispatch_timing import included_cost
from backend.external.catalog import EXTERNAL_MCP_TYPED_WRAPPER_CAPABILITIES
from backend.tools.contracts import (
    EXPOSURE_LAYER_EXECUTION as RUNTIME_PLANNER_EXECUTION_LAYER,
)
from backend.tools.contracts import (
    RUNTIME_BLOCKED_SKILLS,
    WRAPPER_ONLY_WRITE_TARGETS,
    AgentTool,
    AgentWriteHandler,
    PlannerCatalogPort,
    PlannerCatalogSnapshot,
    PlannerSkill,
    PlannerTool,
    normalize_exposure_layer,
)
from backend.tools.schemas import planner_tool_input_contract
from internal_tool_blocks import (
    INTERNAL_GENERAL_TOOL_NAMES,
    canonical_tool_owner,
    internal_tool_block_for_name,
)
from model_provider_adapters import normalize_provider_api_type
from profiled_tool_registry import CapabilityProfile, ProfiledToolRegistry, ToolProjection, ToolSet
from skill_packages import SkillPackageError
from tool_effect import ToolEffect
from unity_tool_schema_projection import EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS, UNITY_READ_TOOL_INPUT_SCHEMAS

if TYPE_CHECKING:
    from backend.external.config import AgentGatewayConfig
    from backend.external.gateway_catalog import ExternalMcpGatewayCatalog
    from backend.providers.configuration_service import ProviderApiConfig
    from skill_packages import SkillPackageService


def mcp_trigger_selection_config_binding(config: ProviderApiConfig) -> tuple[str, str, str, str]:
    """Freeze the nonsecret provider identity used by one acceptance receipt."""

    _requested_api_type, resolved_api_type = normalize_provider_api_type(
        config.provider, config.model, config.api_type
    )
    config_digest = hashlib.sha256(
        json.dumps(
            {
                "provider": config.provider,
                "model": config.model,
                "baseUrl": config.base_url,
                "apiType": config.api_type or "auto",
                "resolvedApiType": resolved_api_type,
                "thinkingLevel": config.thinking_level,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return config.provider, config.model, config_digest, resolved_api_type


# Only registry-backed inputs are stable. Generated schemas (including role
# choices) and client tools stay with their producers on every catalog read.
_DescriptorCache = dict[tuple[str, bool], tuple[tuple, dict[str, Any]]]


def _planner_descriptor(
    definitions: ExternalMcpGatewayCatalog, definition: AgentTool | AgentWriteHandler,
    config: AgentGatewayConfig | None, block: str, cache: _DescriptorCache | None,
) -> dict[str, Any]:
    write = isinstance(definition, AgentWriteHandler)
    name = definition.name
    if write:
        source = EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS.get(name)
    else:
        # A direct write can route to a separate handler's descriptor.
        source = None if definition.write else UNITY_READ_TOOL_INPUT_SCHEMAS.get(name)
    if cache is not None and source is not None:
        # Compare values, including nested in-place changes and JSON scalar types.
        inputs = (definition.description, definition.effect_declared if write else None,
                  json.dumps(source, ensure_ascii=False))
        cached = cache.get((name, write))
        if cached is not None and cached[0] == inputs:
            return cached[1]
    descriptor = definitions.shared_agent_tool_descriptor(
        name, write=write, config=config, exposure_layer=RUNTIME_PLANNER_EXECUTION_LAYER, block=block,
    )
    if cache is not None and source is not None:
        # Keep just the presentation fields. PlannerTool projects an independent
        # schema tree, and the internal preview override works on its own copy.
        cache[name, write] = inputs, {k: descriptor[k] for k in ("description", "inputSchema")}
    return descriptor


def planner_tool(
    definitions: ExternalMcpGatewayCatalog,
    tool: AgentTool,
    projection: ToolProjection,
    *,
    gateway_config: AgentGatewayConfig | None = None,
    cache: _DescriptorCache | None = None,
) -> PlannerTool:
    shared_unity_block = definitions.external_mcp_tool_block_for_name(
        str(tool.name), write=False, config=gateway_config
    ) if str(projection.tool_set.value) == "unity" else ""
    shared_descriptor = _planner_descriptor(definitions, tool, gateway_config, shared_unity_block, cache)
    return PlannerTool(
        name=str(projection.model_name),
        runtime_name=str(projection.internal_name),
        capabilities=tuple(projection.capabilities),
        description=str(shared_descriptor["description"]),
        category=str(tool.category),
        write=bool(tool.write),
        batch_independent=tool.batch_independent,
        effect=tool.effect,
        advanced=bool(tool.advanced),
        requires_user_activation=bool(tool.requires_user_activation),
        block=(canonical_tool_owner(f"unity/{shared_unity_block}", str(projection.model_name)) if shared_unity_block else internal_tool_block_for_name(
            str(projection.internal_name), str(projection.tool_set.value)
        )),
        input_contract=planner_tool_input_contract(str(tool.name)),
        input_schema=shared_descriptor["inputSchema"],
    )


def planner_write_tool(
    definitions: ExternalMcpGatewayCatalog,
    handler: AgentWriteHandler,
    projection: ToolProjection,
    *,
    gateway_config: AgentGatewayConfig | None = None,
    cache: _DescriptorCache | None = None,
) -> PlannerTool:
    shared_unity_block = definitions.external_mcp_tool_block_for_name(
        str(handler.name), write=True, config=gateway_config
    ) if str(projection.tool_set.value) == "unity" else ""
    shared_descriptor = _planner_descriptor(definitions, handler, gateway_config, shared_unity_block, cache)
    input_schema = shared_descriptor["inputSchema"]
    properties = input_schema.get("properties", {})
    if handler.await_observation:
        properties = {**properties, "waitForResult": {"type": "boolean", "default": False,
            "description": "Wait for the submitted job and collect its results in this turn. Stop or timeout returns the last observation without restarting the job."}}
        input_schema = {**input_schema, "properties": properties}
    preview_schema = properties.get("preview")
    if handler.requires_approved_execution_context and isinstance(preview_schema, dict):
        # Internal approved writes apply changes; external MCP owns its preview lane.
        preview = {**preview_schema, "const": False, "default": False}
        input_schema = {**input_schema, "properties": {**properties, "preview": preview}}
    return PlannerTool(
        name=str(projection.model_name),
        runtime_name=str(projection.internal_name),
        capabilities=tuple(projection.capabilities),
        description=str(shared_descriptor["description"]),
        category="supervised-write",
        batch_independent=handler.batch_independent,
        batch_boundary=(handler.batch_boundary or ("" if handler.batch_member and handler.batch_verify
                         else "No bounded preview, readback and durable recovery contract. Use a separate top-level call.")),
        write=True,
        advanced=bool(handler.advanced),
        block=(canonical_tool_owner(f"unity/{shared_unity_block}", str(projection.model_name)) if shared_unity_block else internal_tool_block_for_name(
            str(projection.internal_name), str(projection.tool_set.value)
        )),
        input_contract=planner_tool_input_contract(str(handler.name)),
        input_schema=input_schema,
    )


_RUNTIME_PLANNER_VISUAL_AUDIT_TOOLS = frozenset(
    {"vrcforge_vision_audit", "vrcforge_vision_audit_multi"}
)
RUNTIME_PLANNER_GENERAL_AGENT_TOOLS = frozenset(
    {
        "vrcforge_read_tool_result",
        "vrcforge_know_yourself",
        "vrcforge_list_directory",
        "vrcforge_read_text_file",
        "vrcforge_find_files",
        "vrcforge_search_text",
        "vrcforge_edit_file",
        "vrcforge_write_file",
        "vrcforge_delete_path",
        "vrcforge_move_path",
        "vrcforge_apply_patch",
        "vrcforge_web_fetch",
        "vrcforge_web_search",
        "vrcforge_browser",
        "vrcforge_agent_desktop_action",
        "vrcforge_get_goal",
        "vrcforge_create_goal",
        "vrcforge_update_goal",
        "vrcforge_progress_list",
        "vrcforge_progress_replace",
        "vrcforge_progress_create",
        "vrcforge_progress_update",
        "vrcforge_progress_delete",
        "vrcforge_visual_feedback",
        "vrcforge_ask_user",
        "vrcforge_request_project_selection",
        "vrcforge_call_user",
        "vrcforge_delegate_subagent",
        "vrcforge_classify_shell",
        "vrcforge_execute_shell",
        "vrcforge_shell_process",
        "vrcforge_inspect_chat_attachment",
        "vrcforge_vision_audit",
        "vrcforge_vision_audit_multi",
        "vrcforge_list_internal_tool_blocks",
        "vrcforge_load_internal_tool_block",
        "vrcforge_unload_internal_tool_block",
    }
) | INTERNAL_GENERAL_TOOL_NAMES | MEMORY_TOOL_NAMES
RUNTIME_PLANNER_CORE_AGENT_TOOLS = frozenset(
    {
        "vrcforge_agent_desktop_action",
        "vrcforge_get_goal",
        "vrcforge_create_goal",
        "vrcforge_update_goal",
        "vrcforge_progress_list",
        "vrcforge_progress_replace",
        "vrcforge_progress_create",
        "vrcforge_progress_update",
        "vrcforge_progress_delete",
        "vrcforge_visual_feedback",
        "vrcforge_ask_user",
        "vrcforge_request_project_selection",
        "vrcforge_call_user",
        "vrcforge_delegate_subagent",
        "vrcforge_classify_shell",
        "vrcforge_execute_shell",
        "vrcforge_shell_process",
        "vrcforge_inspect_chat_attachment",
        "vrcforge_vision_audit",
        "vrcforge_vision_audit_multi",
        "vrcforge_list_internal_tool_blocks",
        "vrcforge_load_internal_tool_block",
        "vrcforge_unload_internal_tool_block",
    }
) | MEMORY_TOOL_NAMES


def runtime_tool_set(tool_name: str) -> ToolSet:
    if tool_name in RUNTIME_PLANNER_CORE_AGENT_TOOLS:
        return ToolSet.CORE
    if tool_name in RUNTIME_PLANNER_GENERAL_AGENT_TOOLS or tool_name.startswith("mcp__"):
        return ToolSet.GENERAL
    return ToolSet.UNITY


def build_runtime_profiled_tool_registry(
    tools: tuple[AgentTool, ...], write_handlers: tuple[AgentWriteHandler, ...],
    *, registry: ProfiledToolRegistry | None = None,
) -> ProfiledToolRegistry:
    if registry is None:
        registry = ProfiledToolRegistry()
    direct_names = {tool.name for tool in tools}
    for tool in tools:
        registry.register(
            tool.name,
            tool.handler,
            runtime_tool_set(tool.name),
            model_name="shell" if tool.name == "vrcforge_execute_shell" else None,
            capabilities=tool.capabilities,
            metadata={"source": "tool"},
        )
    for handler in write_handlers:
        if handler.name in direct_names:
            continue
        if handler.name in WRAPPER_ONLY_WRITE_TARGETS and not (
            handler.name == "vrcforge_repair_project_chat_store"
            and handler.external_mcp_capability
            == EXTERNAL_MCP_TYPED_WRAPPER_CAPABILITIES["vrcforge_repair_project_chat_store"]
        ):
            continue
        registry.register(
            handler.name,
            handler.handler,
            runtime_tool_set(handler.name),
            model_name="unity_open_project" if handler.name == "vrcforge_open_unity_project" else None,
            metadata={"source": "write"},
        )
    # These host-side operations take an explicit template or project path.
    # They allow setup before a Unity conversation exists.
    setup_tools = {
        "vrcforge_project_lifecycle_status",
        "vrcforge_project_create_plan",
        "vrcforge_create_project",
        "vrcforge_register_project",
        "vrcforge_select_project",
    }
    for projection in registry.project(CapabilityProfile.UNITY_PROJECT):
        if projection.internal_name in setup_tools:
            registry.add_projection(
                projection.internal_name,
                profile=CapabilityProfile.GENERAL,
                model_name=projection.model_name,
            )
    return registry


def provider_capability_visible(tool: AgentTool, vision_capability: Callable[[], dict[str, Any]]) -> bool:
    """Hide visual audit tools unless one configured visual provider can run."""

    tool_name = str(getattr(tool, "name", "") or "")
    if tool_name not in _RUNTIME_PLANNER_VISUAL_AUDIT_TOOLS:
        return True
    try:
        capability = vision_capability()
    except Exception:  # noqa: BLE001 - capability exposure must fail closed.
        return False
    return capability.get("available") is True


@dataclass(frozen=True)
class RuntimePlannerCatalog:
    definitions: ExternalMcpGatewayCatalog
    profiled_tools: ProfiledToolRegistry
    read_config: Callable[[], AgentGatewayConfig]
    desktop_invocable: Callable[[AgentGatewayConfig], bool]
    read_skills: Callable[..., dict[str, Any]]
    package_service: Callable[[], SkillPackageService]
    vision_capability: Callable[[], dict[str, Any]]
    project_selection_available: Callable[[], bool]
    mcp_tools: Callable[[], tuple[PlannerTool, ...]] = tuple
    _descriptors: _DescriptorCache = field(default_factory=dict, init=False, compare=False, repr=False)

    def read_tools(self, exposure_layer: str, *, project_context_active: bool = True) -> PlannerCatalogSnapshot:
        return self.read(exposure_layer, project_context_active=project_context_active, include_skills=False)

    def read(
        self,
        exposure_layer: str,
        *,
        project_context_active: bool = True,
        include_skills: bool = True,
    ) -> PlannerCatalogSnapshot:
        layer = normalize_exposure_layer(exposure_layer)
        gateway_config = self.read_config()
        computer_use_model_invocable = self.desktop_invocable(gateway_config)
        profile = (
            CapabilityProfile.UNITY_PROJECT
            if project_context_active
            else CapabilityProfile.GENERAL
        )
        # Reuse the executor's recursive/control-endpoint exclusions. Shell is
        # routed by the planner to its dedicated owner, never the skill executor.
        projections = (
            projection for projection in self.profiled_tools.project(profile)
            if (projection.internal_name not in RUNTIME_BLOCKED_SKILLS
                or projection.internal_name == "vrcforge_execute_shell")
            if projection.internal_name != "vrcforge_request_project_selection"
            or (not project_context_active and self.project_selection_available())
        )
        visible_direct_tools, visible_write_tools = [], []
        routable_direct_tools, routable_write_tools = [], []
        visible = self.definitions.project_visibility()
        for projection in projections:
            if not visible(projection.internal_name):
                continue
            tool = self.definitions.tool_by_name(projection.internal_name)
            if tool is not None:
                available = self.definitions.tool_available(tool, gateway_config, layer, external=False)
                if tool.name == "vrcforge_browser" and not available:
                    continue
                entry = planner_tool(self.definitions, tool, projection, gateway_config=gateway_config, cache=self._descriptors)
                if tool.preview_for and (writer := self.profiled_tools.registered(tool.preview_for)):
                    entry = replace(entry, preview_for=writer.model_name)
                routable_direct_tools.append(entry)
                if (available and (not tool.requires_user_activation or computer_use_model_invocable)
                        and provider_capability_visible(tool, self.vision_capability)):
                    visible_direct_tools.append(entry)
                continue
            handler = self.definitions.write_handler_by_name(projection.internal_name)
            if handler is not None:
                entry = planner_write_tool(self.definitions, handler, projection, gateway_config=gateway_config, cache=self._descriptors)
                routable_write_tools.append(entry)
                if self.definitions.write_handler_available(handler, gateway_config, layer):
                    visible_write_tools.append(entry)
        # Client tools belong to the internal planner only, never the Gateway registry.
        mcp_tools = self.mcp_tools()
        visible_mcp = (tool for tool in mcp_tools
                       if layer == RUNTIME_PLANNER_EXECUTION_LAYER or tool.effective_effect is ToolEffect.READ)
        visible_tools = (*visible_direct_tools, *visible_write_tools, *visible_mcp)
        routable_tools = (*routable_direct_tools, *routable_write_tools, *mcp_tools)
        if not include_skills:
            return PlannerCatalogSnapshot(visible_tools=visible_tools, routable_tools=routable_tools,
                                         computer_use_model_invocable=computer_use_model_invocable)
        skill_payloads = self.read_skills(
            gateway_config,
            RUNTIME_PLANNER_EXECUTION_LAYER,
        ).get("skills") or []
        package_modes = {}
        if project_context_active and layer == RUNTIME_PLANNER_EXECUTION_LAYER and any(
            skill.get("packageId") and skill.get("source") == "user" for skill in skill_payloads
        ):
            try:
                package_modes = self.package_service().installed_execution_modes()
            except (OSError, SkillPackageError):
                # Ordinary reads and direct tools remain usable if package metadata is unavailable.
                pass
        skills = tuple(
            PlannerSkill(
                name=str(skill.get("name") or ""),
                title=str(skill.get("title") or ""),
                source=str(skill.get("source") or ""),
                distribution=str(skill.get("distribution") or ""),
                skill_type=str(skill.get("skillType") or ""),
                category=str(skill.get("category") or ""),
                description=str(skill.get("description") or ""),
                when_to_use=str(skill.get("whenToUse") or ""),
                enabled=bool(skill.get("enabled", True)),
                available=bool(skill.get("available", True)),
                disable_model_invocation=bool(skill.get("disableModelInvocation")),
                instruction_only=(
                    (
                        skill.get("skillType") == "group"
                        and bool(str(skill.get("instructions") or "").strip())
                    )
                    or (
                        skill.get("skillType") == "package"
                        and (not skill.get("packageId") or skill.get("execution") == "agentic"
                             or package_modes.get(skill.get("packageId")) == "agentic")
                    )
                ),
            )
            for skill in skill_payloads
            if isinstance(skill, dict) and str(skill.get("name") or "").strip()
            and (
                project_context_active
                or (
                    skill.get("skillType") == "package"
                    and (
                        skill.get("source") == "user"
                        or (skill.get("source") == "builtin" and skill.get("distribution") == "bundled")
                    )
                )
            )
        )
        return PlannerCatalogSnapshot(
            visible_tools=visible_tools,
            routable_tools=routable_tools,
            skills=skills,
            computer_use_model_invocable=computer_use_model_invocable,
        )


def internal_tool_block_leaves(catalog: PlannerCatalogSnapshot) -> list[dict[str, Any]]:
    leaves: list[dict[str, Any]] = []
    seen: set[str] = set()
    for tool in catalog.visible_tools:
        if getattr(tool, "requires_user_activation", False) and not catalog.computer_use_model_invocable:
            continue
        if getattr(tool, "runtime_name", "") == "vrcforge_list_internal_tool_blocks":
            continue
        if tool.name in seen:
            continue
        seen.add(tool.name)
        leaves.append(
            {
                "name": tool.name,
                # Core residency is authoritative; preserve the planner's
                # canonical leaf for every non-core tool (including Unity).
                "block": (
                    "core"
                    if internal_tool_block_for_name(
                        str(getattr(tool, "runtime_name", "") or tool.name), ""
                    ) == "core"
                    else str(tool.block)
                ),
                "mode": tool.effective_effect.value,
                **({"source": "mcp:" + tool.server_id, "originalName": tool.original_name} if tool.server_id else {}),
            }
        )
    return leaves


def app_planner_tool_registry(registry: Mapping[str, Any], catalog: PlannerCatalogSnapshot) -> dict[str, Any]:
    aliases = {
        tool.runtime_name: tool.name
        for tool in (*catalog.visible_tools, *catalog.routable_tools)
    }
    projected = dict(registry)
    projected_tools = []
    for entry in registry.get("tools", []):
        item = dict(entry)
        runtime_name = str(item.get("name") or "")
        planner_name = aliases.get(runtime_name)
        if not planner_name:
            continue
        item["runtimeName"] = runtime_name
        item["name"] = planner_name
        item["plannerName"] = planner_name
        projected_tools.append(item)
    projected["tools"] = projected_tools
    projected["count"] = len(projected_tools)
    projected["definitionCount"] = len(projected_tools)
    projected["activeCount"] = len(projected_tools)
    projected["categories"] = sorted({str(item.get("category") or "misc") for item in projected_tools})
    canonical_names = [str(item.get("canonicalName") or item["name"]) for item in projected_tools]
    projected["duplicateCanonicalNameCount"] = len(canonical_names) - len(set(canonical_names))
    projected["registryDigest"] = stable_hash(json.dumps(
        projected_tools, ensure_ascii=True, sort_keys=True, separators=(",", ":")
    ))
    projected["nameScope"] = "app_planner"
    return projected


class DispatchCatalogs(dict):
    """Use the upcoming dispatch scope for common result-reader hints."""

    def __init__(self, layer: str, project_context_active: bool, queued: bool):
        super().__init__()
        self.layer = layer
        self.project_context_active = project_context_active
        self.queued = queued


@dataclass(frozen=True)
class ScopedCatalog:
    source: PlannerCatalogPort
    profile: str
    allowed: frozenset[str] | None
    snapshots: dict | None = field(default=None, compare=False, repr=False)

    def read_for_result_hint(self):
        scope = self.snapshots
        if isinstance(scope, DispatchCatalogs):
            # After dispatch, the permission-checked tool snapshot already has the
            # reader alias. A fresh non-queued scope still primes the next plan.
            tools = scope.get(self._key(scope.layer, scope.project_context_active, True))
            if tools is not None:
                return tools
            return self.read(scope.layer, project_context_active=scope.project_context_active, tools_only=scope.queued)
        return self.read("planning", tools_only=True)

    def allows(self, name: str) -> bool:
        return self.allowed is None or name in self.allowed

    def _key(self, exposure_layer: str, project_context_active: bool, tools_only: bool):
        return (self.profile, self.allowed, exposure_layer, project_context_active, tools_only)

    def read(self, exposure_layer: str, *, project_context_active: bool = True, tools_only: bool = False):
        if self.snapshots is None:
            return self._read(exposure_layer, project_context_active, tools_only)
        key = self._key(exposure_layer, project_context_active, tools_only)
        if key not in self.snapshots:
            full = self.snapshots.get((*key[:-1], False)) if tools_only else None
            self.snapshots[key] = (replace(full, skills=()) if full is not None else
                                   self._read(exposure_layer, project_context_active, tools_only))
        return self.snapshots[key]

    def _read(self, exposure_layer: str, project_context_active: bool, tools_only: bool):
        read = getattr(self.source, "read_tools", self.source.read) if tools_only else self.source.read
        with included_cost("catalogRead"):
            catalog = read(exposure_layer, project_context_active=project_context_active)
        if self.profile == "orchestrator":
            def available(tool: PlannerTool) -> bool:
                return tool.effective_effect is ToolEffect.READ or (
                    tool.effective_effect is ToolEffect.SESSION
                    and bool({"delegate", "user_interaction"}.intersection(tool.capabilities))
                )

            catalog = replace(catalog,
                visible_tools=tuple(tool for tool in catalog.visible_tools if available(tool)),
                routable_tools=tuple(tool for tool in catalog.routable_tools if available(tool)),
                computer_use_model_invocable=False)
        allowed = self.allowed
        if allowed is None:
            return catalog
        def role_allows(tool: PlannerTool) -> bool:
            return tool.runtime_name in allowed and (
                self.profile == "execution-worker" or tool.effective_effect is not ToolEffect.WRITE
            )

        return replace(catalog,
            visible_tools=tuple(tool for tool in catalog.visible_tools if role_allows(tool)),
            routable_tools=tuple(tool for tool in catalog.routable_tools if role_allows(tool)),
            skills=(), computer_use_model_invocable=False)


@dataclass
class CatalogScope:
    """One turn-local exposure scope shared by planning and registered discovery tools."""

    profile: ContextVar = field(default_factory=lambda: ContextVar("runtime_tool_profile", default="worker"))
    allowed: ContextVar = field(default_factory=lambda: ContextVar("runtime_role_tool_names", default=None))

    def view(self, source: PlannerCatalogPort, *, snapshots: dict | None = None) -> ScopedCatalog:
        return ScopedCatalog(source, self.profile.get(), self.allowed.get(), snapshots)
