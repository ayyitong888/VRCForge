"""Progressive tool discovery and activation for local MCP Stdio clients."""

from __future__ import annotations

import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from backend.tools import QUERIES_GUIDANCE, QUERY_GUIDANCE, QUERY_MAX_CHARS
from external_mcp_result_projection import TOOL_SELECTION, project_tool
from internal_tool_blocks import (
    CANONICAL_TOOL_BLOCKS,
    CANONICAL_TOOL_BLOCK_ALIASES,
    CANONICAL_TOOL_LEAVES,
    canonical_block_routing,
    canonical_external_block,
    canonical_tool_owner,
    group_tool_selection,
)
from mcp_tool_descriptor import standardize_tool_descriptor
from tool_discovery_search import search_tool_leaves


BATCH_TOOL = "vrcforge_call_batch"
DEFAULT_DISCOVERY_TOOLS = frozenset({
    "vrcforge_bridge_preflight", "vrcforge_list_tool_blocks", "vrcforge_load_tool_block",
    "vrcforge_unload_tool_block", "vrcforge_invoke_loaded_read_tool", "vrcforge_invoke_loaded_write_tool",
    "vrcforge_list_execution_targets", "vrcforge_query_engram", BATCH_TOOL,
})
HIDDEN_EXTERNAL_TOOLS = {
    "vrcforge_agent_message",
    "vrcforge_apply_approved",
    "vrcforge_execute_approved_shell",
    "vrcforge_execute_shell",
    "vrcforge_request_apply",
}
EXTERNAL_TOOL_BLOCK_INDEXES = {
    str(position): block_id
    for position, block_id in enumerate(CANONICAL_TOOL_BLOCKS, start=1)
}
EXTERNAL_TOOL_BLOCK_LEAF_INDEXES = {
    f"{root_position}.{leaf_position}": f"{root_id}/{leaf_name}"
    for root_position, (root_id, root_spec) in enumerate(CANONICAL_TOOL_BLOCKS.items(), start=1)
    for leaf_position, leaf_name in enumerate(root_spec["children"], start=1)
}
EXTERNAL_TOOL_BLOCK_NAME_INDEXES = {
    name: index
    for index, name in {
        **EXTERNAL_TOOL_BLOCK_INDEXES,
        **EXTERNAL_TOOL_BLOCK_LEAF_INDEXES,
    }.items()
}
EXTERNAL_TOOL_BLOCK_CONTROL_NAMES = frozenset(
    {
        "vrcforge_list_tool_blocks",
        "vrcforge_load_tool_block",
        "vrcforge_unload_tool_block",
    }
)

ACTIVATION_TOOL_NAMES = frozenset({
    "vrcforge_invoke_loaded_read_tool", "vrcforge_invoke_loaded_write_tool",
})


def is_write_tool(item: Mapping[str, Any]) -> bool:
    meta = item.get("_meta") if isinstance(item.get("_meta"), Mapping) else {}
    return bool(item.get("write")) or str(meta.get("permission") or "").casefold() == "write"


@dataclass(frozen=True)
class _Activation:
    handle: str
    block: str
    exposure_layer: str
    catalog_generation: int


def search_external_tools(query, items, displayed_tools, selected_block="", cursor=0):
    tools = []
    for item in items:
        owner = StdioToolCatalogue.item_owner(item)
        if selected_block and owner != selected_block and not owner.startswith(selected_block + "/"):
            continue
        tools.append(SimpleNamespace(
            name=item["name"], runtime_name=item["name"], block=owner,
            description=str(item.get("description") or ""),
            input_schema=item.get("inputSchema") or {}, write=is_write_tool(item),
        ))
    result = search_tool_leaves(query, tools, displayed_tools, cursor=cursor)
    terms = query if isinstance(query, list) else [query]
    for term, page in zip(terms, result.get("results", [result])):
        if page.get("hasMore"):
            page["nextCall"] = {"name": "vrcforge_list_tool_blocks", "arguments": {
                "query": term, "cursor": page["nextCursor"], **({"block": selected_block} if selected_block else {})}}
        for match in page["matches"]:
            load = match["loadCall"]
            if load:
                match["loadCall"] = {
                    "name": "vrcforge_load_tool_block",
                    "arguments": {"block": load["block"], "toolNames": load["tools"]},
                }
    return result


class StdioToolCatalogue:
    def __init__(
        self,
        bridge: Any,
        exposure_layer: str,
        *,
        reject: Callable[..., dict[str, Any]],
        gateway_rejection: Callable[..., dict[str, Any]],
    ) -> None:
        self.bridge = bridge
        self.exposure_layer = exposure_layer
        self.requested_layer = exposure_layer
        self.reject = reject
        self.gateway_rejection = gateway_rejection
        self.loaded_blocks = {"core"}
        # None shows a whole leaf; sets only select displayed definitions.
        self.displayed_tools: dict[str, set[str] | None] = {}
        self.tool_list_revision = 0
        self.poll_list_revisions = False
        self._catalogue_disconnected = False
        # Each loaded leaf gets one handle per exposure until it unloads.
        self.activations: dict[tuple[str, str], _Activation] = {}

    @staticmethod
    def bridge_tool_block(item: Mapping[str, Any]) -> str:
        meta = item.get("_meta") if isinstance(item.get("_meta"), Mapping) else {}
        return str(meta.get("toolBlock") or "").strip().lower()

    @staticmethod
    def item_owner(item: Mapping[str, Any]) -> str:
        return canonical_tool_owner(
            StdioToolCatalogue.bridge_tool_block(item),
            str(item.get("name") or "").strip(),
        )

    @staticmethod
    def resolve_block_selector(value: Any) -> str:
        selector = str(value or "").strip().lower()
        indexed = EXTERNAL_TOOL_BLOCK_INDEXES.get(
            selector, EXTERNAL_TOOL_BLOCK_LEAF_INDEXES.get(selector, "")
        )
        canonical = indexed or canonical_external_block(selector)
        if canonical in CANONICAL_TOOL_BLOCKS or canonical in CANONICAL_TOOL_LEAVES:
            return canonical
        return ""

    def block_controls(self) -> list[dict[str, Any]]:
        block_enum = [
            *EXTERNAL_TOOL_BLOCK_INDEXES,
            *EXTERNAL_TOOL_BLOCK_LEAF_INDEXES,
            *EXTERNAL_TOOL_BLOCK_NAME_INDEXES,
            *CANONICAL_TOOL_BLOCK_ALIASES,
        ]
        controls = [
            {
                "name": "vrcforge_list_tool_blocks",
                "description": (
                    f'When to use: Find available tools. {QUERY_GUIDANCE} For example, use '
                    '{"query":"preview material scalar propertyChanges"}. '
                    'For independent tasks use {"queries":["inspect material","find object"]}. '
                    'Copy a match\'s loadCall or reuse the already loaded tools. Pass {"block":"appearance"} to browse one directory '
                    "or {} to browse the root. Search uses the current exposure layer and does not load tools.\n"
                    "When NOT to use: Inspect or change Unity, or assume a search match authorizes a write.\n"
                    "Negative example: Do not use it to check a material value. Find and call the material reader."
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "not": {"required": ["queries"], "anyOf": [{"required": ["query"]}, {"required": ["cursor"]}]},
                    "properties": {
                        "block": {
                            "type": "string", "enum": block_enum,
                            "description": "Browse or search within this exact category or leaf.",
                        },
                        "cursor": {"type": "integer", "minimum": 0, "description": "Continue the same query using nextCursor."},
                        "queries": {
                            "type": "array", "minItems": 1, "items": {"type": "string", "pattern": r"\S"},
                            "description": f"{QUERIES_GUIDANCE} The block is optional. Omit query and cursor. "
                                           "Follow each result's nextCall for more matches.",
                        },
                        "query": {
                            "type": "string", "pattern": "\\S",
                            "description": f"{QUERY_GUIDANCE} A schema field or exact tool name also works. "
                                           f"Search uses up to {QUERY_MAX_CHARS} characters.",
                        },
                    },
                },
            },
            {
                "name": "vrcforge_load_tool_block",
                "description": (
                    'When to use: Browse one current directory with {"block":"avatar_structure/mesh_shape_data"} or {"block":"avatar_structure/mesh_shape_data","toolNames":[]}; this returns directory and tool names only. Load exact names across leaves with {"toolNames":["vrcforge_scan_blendshapes","vrcforge_scan_materials"]}. Omit block for this mode and check unavailableTools for misses. Set "allTools":true with one leaf only when you need the entire leaf. Use selectedTools and invocationTemplates from the receipt to call the loaded tool.\n'
                    "When NOT to use: Load unrelated blocks, use allTools on a parent directory, or treat loading as write approval.\n"
                    "Negative example: Do not omit names to load a leaf or use allTools to expand every leaf."
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "anyOf": [
                        {"required": ["block"]},
                        {"required": ["toolNames"], "properties": {"toolNames": {"minItems": 1}}},
                    ],
                    "properties": {
                        "block": {"type": "string", "enum": block_enum,
                                  "description": "Required for browsing or allTools. When supplied, restrict exact names to this leaf."},
                        "toolNames": {"type": "array", "minItems": 0, "maxItems": 32, "uniqueItems": True,
                                      "items": {"type": "string", "pattern": r"^\S(?:[\s\S]*\S)?(?![\s\S])"},
                                      "description": "Load exact names in request order across leaves without block. With block, omit or pass [] to browse only, or set allTools:true for the entire leaf."},
                        "referencesOnly": {"type": "boolean", "default": False,
                                           "description": "Use only if your client can resolve toolReferences against its current tools/list. Omit to get full definitions and invocation examples."},
                        "allTools": {"type": "boolean", "default": False,
                                     "description": "Set true only to load ALL tools in this leaf. This does not load parent or sibling directories and does not change call permissions."},
                    },
                },
            },
            {
                "name": "vrcforge_unload_tool_block",
                "description": (
                    "When to use: Hide one finished block.\n"
                    "When NOT to use: Undo, restore, or delete Unity changes.\n"
                    "Negative example: Unloading avatar to revert an edit."
                ),
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["block"],
                    "properties": {"block": {"type": "string", "enum": block_enum}},
                },
            },
        ]
        return [
            standardize_tool_descriptor(
                item,
                write=False,
                block="core",
                exposure_layer=self.requested_layer,
                catalog_generation=self.tool_list_revision,
            )
            for item in controls
        ]

    def prompt_controls(self) -> list[dict[str, Any]]:
        """Expose the native prompt registry through bounded read controls."""
        return [
            standardize_tool_descriptor(
                {
                    "name": "vrcforge_list_prompts",
                    "description": (
                        "When to use: List the available VRCForge native .vsk prompts with bounded pagination.\n"
                        "When NOT to use: Execute a prompt, inspect Unity, or change project files.\n"
                        "Negative example: Guessing a prompt name instead of listing the prompt registry."
                    ),
                    "inputSchema": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "cursor": {"type": "string", "maxLength": 512},
                            "pageSize": {"type": "integer", "minimum": 1, "maximum": 100},
                        },
                    },
                },
                write=False,
                block="core",
                exposure_layer=self.requested_layer,
                catalog_generation=self.tool_list_revision,
            ),
            standardize_tool_descriptor(
                {
                    "name": "vrcforge_get_prompt",
                    "description": (
                        "When to use: Read one exact native .vsk prompt by name and supply its declared arguments.\n"
                        "When NOT to use: Use arbitrary methods, bypass prompt validation, or mutate Unity.\n"
                        "Negative example: Treating a prompt read as approval to execute its project writes."
                    ),
                    "inputSchema": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["name"],
                        "properties": {
                            "name": {"type": "string", "pattern": "\\S", "maxLength": 240},
                            "arguments": {"type": "object", "additionalProperties": True},
                        },
                    },
                },
                write=False,
                block="core",
                exposure_layer=self.requested_layer,
                catalog_generation=self.tool_list_revision,
            ),
        ]

    def activation_tools(self, requested_exposure: str) -> list[dict[str, Any]]:
        common_schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["activationHandle", "toolName", "arguments"],
            "properties": {
                "activationHandle": {
                    "type": "string",
                    "minLength": 16,
                    "description": "Handle for a leaf loaded in this Stdio process.",
                },
                "toolName": {"type": "string", "minLength": 1},
                "arguments": {"type": "object", "additionalProperties": True},
            },
        }
        tools = [
            standardize_tool_descriptor(
                {
                    "name": "vrcforge_invoke_loaded_read_tool",
                    "description": (
                        "When to use: Invoke one exact read tool with the activationHandle and selected tool name returned by vrcforge_load_tool_block.\n"
                        "When NOT to use: Do not invoke writes, unloaded blocks, guessed Tool names, or reuse a handle after unload/server restart.\n"
                        "Negative example: Calling a material write through the read bridge after loading only the avatar block."
                    ),
                    "inputSchema": common_schema,
                },
                write=False,
                block="core",
                exposure_layer=requested_exposure,
                catalog_generation=self.tool_list_revision,
            )
        ]
        if requested_exposure == "execution":
            tools.append(standardize_tool_descriptor(
                {
                    "name": "vrcforge_invoke_loaded_write_tool",
                    "description": (
                        "When to use: Invoke one exact supervised write Tool from a leaf loaded for execution; normal approval, checkpoint, identity, and readback rules still apply.\n"
                        "When NOT to use: Do not use during planning, for reads, unloaded blocks, guessed Tool names, or to bypass approval.\n"
                        "Negative example: Treating an activation handle as user approval for a destructive write."
                    ),
                    "inputSchema": common_schema,
                },
                write=True,
                block="core",
                exposure_layer=requested_exposure,
                catalog_generation=self.tool_list_revision,
            ))
        return tools

    def manifest_items(self, layer: str, names: list[str] | None = None) -> list[Mapping[str, Any]]:
        try:
            manifest = self.bridge.manifest(layer, ["*"], names)
        except OSError:
            self._catalogue_disconnected = True
            self.poll_list_revisions = False
            raise
        if not isinstance(manifest, Mapping) or not isinstance(manifest.get("tools"), list):
            raise ValueError("Backend tool inventory is unavailable.")
        if self._catalogue_disconnected:
            # The first successful inventory after disconnection is the first
            # point at which the router can refresh its notification baseline.
            self._catalogue_disconnected = False
            self.poll_list_revisions = True
        return [
            item for item in manifest["tools"]
            if isinstance(item, Mapping)
            and (name := str(item.get("name") or "").strip())
            and name not in HIDDEN_EXTERNAL_TOOLS
            and (layer == "execution" or not is_write_tool(item))
        ]

    def block_inventory(self, selector: Any = "", query: str | list[str] | None = None, cursor=0) -> dict[str, Any]:
        selected_block = self.resolve_block_selector(selector)
        if str(selector or "").strip() and not selected_block:
            return self.reject(
                status="invalid_tool_block",
                error=f"Unknown external MCP tool block: {str(selector).strip()}",
                error_code="external_tool_block_unknown",
                failure_layer="external_tool_discovery",
                failure_phase="block_selection",
                operation_kind="discovery",
                details={"selector": str(selector).strip()},
                loadedBlocks=sorted(self.loaded_blocks),
            )
        if query is not None:
            return self.search_blocks(query, selected_block, cursor)
        manifests: dict[str, list[Mapping[str, Any]]] = {"planning": [], "execution": []}
        catalogue_errors: dict[str, Any] = {}
        for layer in manifests:
            try:
                manifests[layer] = self.manifest_items(layer)
            except Exception as exc:
                rejection = self.gateway_rejection(exc, tool="vrcforge_list_tool_blocks", operation_kind="discovery")
                catalogue_errors[layer] = {key: rejection[key] for key in (
                    "error", "errorCode", "failureLayer", "toolRoutingStarted", "mutationStarted", "committed",
                )}
        unavailable_layers = list(catalogue_errors)

        counts = {
            leaf_id: {
                "planningToolCount": None if "planning" in unavailable_layers else sum(self.item_owner(item) == leaf_id for item in manifests["planning"]),
                "executionToolCount": None if "execution" in unavailable_layers else sum(self.item_owner(item) == leaf_id for item in manifests["execution"]),
            }
            for leaf_id in CANONICAL_TOOL_LEAVES
        }

        def routing_fields(block_id: str) -> dict[str, Any]:
            routing = canonical_block_routing(block_id)
            def entries(key: str) -> list[str]:
                value = routing.get(key, ())
                return [value] if isinstance(value, str) else list(value)
            return {
                "whenToUse": entries("useWhen"),
                "doNotUse": entries("doNotUse"),
                "provides": entries("provides"),
                "planningExposure": routing.get("planningExposure", ""),
                "executionExposure": routing.get("executionExposure", ""),
            }

        def leaf_node(leaf_id: str, *, expanded: bool) -> dict[str, Any]:
            tools = sorted(
                (item for item in manifests[self.requested_layer] if self.item_owner(item) == leaf_id),
                key=lambda item: str(item.get("name") or ""),
            )
            node: dict[str, Any] = {
                "index": EXTERNAL_TOOL_BLOCK_NAME_INDEXES[leaf_id],
                "name": leaf_id,
                "title": CANONICAL_TOOL_LEAVES[leaf_id]["title"],
                "loaded": leaf_id in self.loaded_blocks,
                "loadCall": {"name": "vrcforge_load_tool_block", "arguments": {"block": leaf_id}},
                **routing_fields(leaf_id),
                **counts[leaf_id],
            }
            if expanded:
                node["tools"] = [
                    {
                        "index": f"{node['index']}.{position}",
                        "name": str(item.get("name") or ""),
                        "mode": "write" if is_write_tool(item) else "read",
                    }
                    for position, item in enumerate(tools, start=1)
                ]
                if tools:
                    node["nextCall"] = {
                        "name": "vrcforge_load_tool_block",
                        "arguments": {"block": leaf_id, "toolNames": [tools[0]["name"]]},
                    }
            return node

        def root_node(root_id: str, *, expanded: bool) -> dict[str, Any]:
            leaf_ids = [f"{root_id}/{leaf}" for leaf in CANONICAL_TOOL_BLOCKS[root_id]["children"]]
            return {
                "index": EXTERNAL_TOOL_BLOCK_NAME_INDEXES[root_id],
                "name": root_id,
                "title": CANONICAL_TOOL_BLOCKS[root_id]["title"],
                "loaded": any(leaf_id in self.loaded_blocks for leaf_id in leaf_ids),
                "fullyLoaded": all(leaf_id in self.loaded_blocks for leaf_id in leaf_ids),
                "expandable": True,
                **routing_fields(root_id),
                "children": [leaf_node(leaf_id, expanded=False) for leaf_id in leaf_ids] if expanded else [],
            }

        if selected_block in CANONICAL_TOOL_LEAVES:
            tree: dict[str, Any] = leaf_node(selected_block, expanded=True)
        elif selected_block in CANONICAL_TOOL_BLOCKS:
            tree = root_node(selected_block, expanded=True)
        else:
            tree = {
                "index": "0",
                "name": "capabilities",
                "children": [root_node(root_id, expanded=False) for root_id in CANONICAL_TOOL_BLOCKS],
            }
        return {
            "ok": True,
            "schema": "vrcforge.external_tool_blocks.v2",
            "catalogStatus": "unavailable" if len(unavailable_layers) == 2 else ("partial" if unavailable_layers else "complete"),
            "manifestComplete": not unavailable_layers,
            "unavailableLayers": unavailable_layers,
            **({"catalogErrors": catalogue_errors} if catalogue_errors else {}),
            "catalogMessage": (
                "Backend tool inventory is incomplete. Null counts mean unknown, not zero capabilities; "
                "the tree retains local navigation only. Run vrcforge_bridge_preflight to diagnose the connection."
                if unavailable_layers else "Both backend exposure inventories were read successfully."
            ),
            "loadedBlocks": sorted(self.loaded_blocks),
            "exposureLayer": self.requested_layer,
            "catalogGeneration": self.tool_list_revision,
            "selectedBlock": selected_block,
            "selectionHint": (
                f'{QUERY_GUIDANCE} Call vrcforge_list_tool_blocks with '
                '{"query":"preview material scalar propertyChanges"}. '
                'For directory browsing, use tree.tools[].name for exact named loads in the current exposure layer. '
                'Call vrcforge_load_tool_block with toolNames across leaves for selected schemas and invocationTemplates. '
                'Supply block to browse names only or to load an entire leaf with allTools:true. '
                'Loading does not grant write approval. tools/list _meta io.vrcforge/toolNames or resultMode=full also remain available.'
            ),
            "tree": tree,
            **({"nextCall": tree["nextCall"]} if "nextCall" in tree else {}),
        }

    def search_blocks(self, query: str | list[str], selected_block: str, cursor=0) -> dict[str, Any]:
        layer = self.requested_layer
        try:
            items = self.manifest_items(layer)
        except Exception as exc:
            return self.gateway_rejection(exc, tool="vrcforge_list_tool_blocks", operation_kind="discovery")
        result = search_external_tools(query, items, self.displayed_tools, selected_block, cursor)
        return {
            **result,
            "schema": "vrcforge.external_tool_search.v1",
            "exposureLayer": layer,
            "fallbackCall": {
                "name": "vrcforge_list_tool_blocks",
                "arguments": {"block": selected_block} if selected_block else {},
            },
        }

    def list_tools(self, params: Mapping[str, Any], *, stable: bool = False) -> list[dict[str, Any]]:
        requested_exposure = str(params.get("exposureLayer") or self.exposure_layer)
        if stable and self.exposure_layer == "planning":
            requested_exposure = "planning"
        if requested_exposure not in {"planning", "execution"}:
            raise ValueError("exposureLayer must be planning or execution")
        if not stable and "exposureLayer" in params:
            self.requested_layer = requested_exposure
        generation = 0 if stable else self.tool_list_revision
        tools: list[dict[str, Any]] = [
            standardize_tool_descriptor({
                "name": "vrcforge_bridge_preflight",
                "description": (
                    "When to use: Check whether the local VRCForge App gateway is authenticated and ready.\n"
                    "When NOT to use: Inspect or mutate Unity directly.\n"
                    "Negative example: Treating a reachable bridge as proof that a Unity target is bound."
                ),
                "inputSchema": {"type": "object", "additionalProperties": False},
            }, write=False, block="core", exposure_layer=requested_exposure, catalog_generation=generation)
        ]
        tools.extend(self.block_controls())
        tools.extend(self.prompt_controls())
        tools.extend(self.activation_tools(requested_exposure))
        lookup_names = params.get("_lookupToolNames")
        if not isinstance(lookup_names, list):
            lookup_names = None
        # Only STDIO owns these controls. Activated calls look up their actual
        # target in invoke_activated_tool before dispatch.
        self.poll_list_revisions = False
        if lookup_names and len(lookup_names) == 1 and any(item["name"] == lookup_names[0] for item in tools):
            return tools
        try:
            manifest_tools = self.manifest_items(requested_exposure, lookup_names)
        except Exception:
            # Only plain discovery can proceed offline. A target lookup is an
            # authorization precondition and must preserve the backend error.
            if lookup_names:
                raise
            return tools
        self.poll_list_revisions = True
        for item in manifest_tools:
            name = str(item.get("name") or "").strip()
            block = self.item_owner(item)
            if (
                not name
                or name in HIDDEN_EXTERNAL_TOOLS
                or not block
                or (
                    self.bridge_tool_block(item) != "core"
                    and not stable and block not in self.loaded_blocks
                )
            ):
                continue
            metadata = dict(item.get("_meta") or {})
            selection = self.displayed_tools.get(block)
            visible = name in DEFAULT_DISCOVERY_TOOLS or (not stable and block in self.loaded_blocks and (selection is None or name in selection))
            if not visible:
                metadata["io.vrcforge/defaultVisible"] = False
            tools.append(standardize_tool_descriptor(
                {
                    **item,
                    "_meta": metadata,
                    "name": name,
                    "description": str(item.get("description") or name),
                    "inputSchema": item.get("inputSchema")
                    if isinstance(item.get("inputSchema"), dict)
                    else {"type": "object", "additionalProperties": True},
                },
                write=is_write_tool(item),
                block=block,
                exposure_layer=requested_exposure,
                catalog_generation=generation,
            ))
        if stable:
            for item in tools:
                item["catalogGeneration"] = generation
                item["_meta"]["catalogGeneration"] = generation
        return tools

    def invoke_activated_tool(self, arguments: Mapping[str, Any], *, write: bool) -> dict[str, Any]:
        handle = str(arguments.get("activationHandle") or "").strip()
        delegated_name = str(arguments.get("toolName") or "").strip()
        delegated_arguments = arguments.get("arguments")
        activation = next((entry for entry in self.activations.values() if entry.handle == handle), None)
        if activation is None:
            return self.reject(
                status="invalid_activation_handle",
                error="The activation handle is unknown or expired; load the required Tool block again.",
                error_code="external_tool_activation_handle_invalid",
                failure_layer="external_tool_discovery",
                failure_phase="activated_tool_invocation",
                operation_kind="discovery",
                details={"toolName": delegated_name},
                recoveryAction="rediscover_target",
                recoveryToolCall={"name": "vrcforge_list_tool_blocks", "arguments": {"query": delegated_name} if delegated_name else {}},
                catalogGeneration=self.tool_list_revision,
                loadedBlocks=sorted(self.loaded_blocks),
            )
        if not isinstance(delegated_arguments, Mapping) or not delegated_name:
            return self.reject(
                status="invalid_activated_tool_call",
                error="toolName must be non-empty and arguments must be an object.",
                error_code="external_tool_activation_call_invalid",
                failure_layer="external_tool_discovery",
                failure_phase="activated_tool_invocation",
                operation_kind="discovery",
                catalogGeneration=self.tool_list_revision,
                loadedBlocks=sorted(self.loaded_blocks),
            )
        if write and activation.exposure_layer != "execution":
            return self.reject(
                status="planning_activation_cannot_write",
                error="An activation handle minted in planning mode cannot invoke write Tools.",
                error_code="external_tool_activation_planning_write_blocked",
                failure_layer="external_tool_permission",
                failure_phase="activated_tool_invocation",
                operation_kind="write",
                details={"toolName": delegated_name},
                catalogGeneration=self.tool_list_revision,
                loadedBlocks=sorted(self.loaded_blocks),
            )
        try:
            manifest_tools = self.manifest_items("execution" if write else self.requested_layer, [delegated_name])
        except Exception as exc:  # The delegated tool has not been dispatched.
            return self.gateway_rejection(exc, tool=delegated_name, operation_kind="write" if write else "read")
        descriptor = next(
            (
                item
                for item in manifest_tools
                if isinstance(item, Mapping)
                and str(item.get("name") or "").strip() == delegated_name
                and self.item_owner(item) == activation.block
            ),
            None,
        )
        if descriptor is None:
            return self.reject(
                status="tool_not_activated",
                error="The requested Tool is not in the block covered by this activation handle.",
                error_code="external_tool_not_activated",
                failure_layer="external_tool_discovery",
                failure_phase="activated_tool_invocation",
                operation_kind="discovery",
                details={"toolName": delegated_name, "blocks": [activation.block]},
                catalogGeneration=self.tool_list_revision,
                loadedBlocks=sorted(self.loaded_blocks),
            )
        if is_write_tool(descriptor) != write:
            expected = "write" if write else "read"
            return self.reject(
                status="activated_tool_effect_mismatch",
                error=f"The {expected} activation bridge cannot invoke this Tool effect.",
                error_code="external_tool_activation_effect_mismatch",
                failure_layer="external_tool_discovery",
                failure_phase="activated_tool_invocation",
                operation_kind="discovery",
                details={"toolName": delegated_name, "requestedWrite": write},
                catalogGeneration=self.tool_list_revision,
                loadedBlocks=sorted(self.loaded_blocks),
            )
        forwarded_arguments = dict(delegated_arguments)
        # Older hosts may place attribution beside or inside delegated arguments.
        if isinstance(attribution := arguments.get("promptSkillProvenance"), Mapping):
            forwarded_arguments.setdefault("promptSkillProvenance", attribution)
        result = self.bridge.call_tool(delegated_name, forwarded_arguments, agent_name="external-stdio-agent")
        if not isinstance(result, Mapping):
            return {"ok": True, "value": result, "delegatedToolName": delegated_name}
        return {
            **dict(result),
            "delegatedToolName": delegated_name,
            "activationCatalogGeneration": activation.catalog_generation,
            "catalogGeneration": self.tool_list_revision,
        }

    def call_control(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if tool_name == "vrcforge_list_tool_blocks":
            query = arguments.get("queries", arguments.get("query"))
            return self.block_inventory(arguments.get("block"), query, arguments.get("cursor", 0))
        if tool_name == "vrcforge_invoke_loaded_read_tool":
            return self.invoke_activated_tool(arguments, write=False)
        if tool_name == "vrcforge_invoke_loaded_write_tool":
            if self.requested_layer != "execution":
                return self.reject(
                    status="write_tool_unavailable_in_planning",
                    error="The activated write bridge is unavailable in planning mode.",
                    error_code="external_write_tool_planning_blocked",
                    failure_layer="external_tool_permission",
                    failure_phase="activated_tool_invocation",
                    operation_kind="write",
                    catalogGeneration=self.tool_list_revision,
                )
            return self.invoke_activated_tool(arguments, write=True)
        selector = str(arguments.get("block") or "").strip().lower()
        block = self.resolve_block_selector(selector)
        is_load = tool_name == "vrcforge_load_tool_block"
        all_tools = arguments.get("allTools", False) if is_load else False
        selected_names = arguments.get("toolNames", []) if is_load else []
        if not block and ("block" in arguments or not selected_names or all_tools):
            return self.reject(
                status="invalid_tool_block",
                error=f"Unknown external MCP tool block: {selector or 'missing'}",
                error_code="external_tool_block_unknown",
                failure_layer="external_tool_discovery",
                failure_phase="block_selection",
                operation_kind="discovery",
                details={"selector": selector},
                loadedBlocks=sorted(self.loaded_blocks),
            )
        if all_tools and selected_names:
            return self.reject(
                status="invalid_tool_selection",
                error="allTools:true only allows toolNames to be omitted or an empty array.",
                error_code="external_tool_selection_invalid",
                failure_layer="external_tool_discovery",
                failure_phase="block_selection",
                operation_kind="discovery",
                loadedBlocks=sorted(self.loaded_blocks),
            )
        browse = is_load and not all_tools and not selected_names
        if block in CANONICAL_TOOL_BLOCKS and not browse:
            return self.reject(
                status="tool_leaf_required",
                error="A first-level category is routing-only; select and load one second-level Tool leaf.",
                error_code="external_tool_leaf_required",
                failure_layer="external_tool_discovery",
                failure_phase="block_selection",
                operation_kind="discovery",
                details={"selector": selector, "category": block},
                recoveryAction="rediscover_target",
                recoveryToolCall={"name": "vrcforge_list_tool_blocks", "arguments": {"block": block}},
                loadedBlocks=sorted(self.loaded_blocks),
            )
        if browse:
            inventory = self.block_inventory(block)
            if inventory.get("ok") is False:
                return inventory
            return {
                **inventory,
                "ok": True,
                "status": "ok",
                "block": block,
                "changed": False,
                "toolListChanged": False,
                "toolListRevision": self.tool_list_revision,
                "catalogGeneration": self.tool_list_revision,
                "loadedBlocks": sorted(self.loaded_blocks),
            }
        if not is_load:
            changed = block in self.loaded_blocks
            self.loaded_blocks.discard(block)
            self.displayed_tools.pop(block, None)
            for layer in ("planning", "execution"):
                self.activations.pop((block, layer), None)
            return self._selection_receipt("unloaded", block, changed)

        selection_error = None
        try:
            items = self.manifest_items(self.requested_layer, selected_names or None)
        except Exception as exc:
            upstream = getattr(exc, "external_error", {})
            details = upstream.get("details", {})
            if all_tools or details.get("jsonRpcErrorCode") != -32602 or details.get("httpStatus") not in (None, 400):
                return self.gateway_rejection(exc, tool=tool_name, operation_kind="discovery")
            # A missing name rejects the entire exact lookup. Resolve available names in the same layer.
            selection_error = exc
            try:
                items = self.manifest_items(self.requested_layer)
            except Exception as inventory_exc:
                return self.gateway_rejection(inventory_exc, tool=tool_name, operation_kind="discovery",
                                              details={"selectionError": upstream})
        owners = {str(item["name"]): self.item_owner(item) for item in items}
        if all_tools:
            selected_names = [name for name, owner in owners.items() if owner == block]
            groups, unavailable = {block: selected_names}, []
        else:
            groups, unavailable = group_tool_selection(selected_names, owners)
            wrong_leaf = block and (unavailable or set(groups) != {block})
            if not groups or wrong_leaf or (selection_error and not unavailable):
                recovery_calls = [
                    {"name": "vrcforge_load_tool_block", "arguments": {"block": owner, "toolNames": names}}
                    for owner, names in groups.items()
                ] if wrong_leaf else []
                return self.reject(
                    status="invalid_tool_selection",
                    error=str(selection_error) if selection_error else "Select exact tool names available in the requested scope and exposure layer.",
                    error_code="external_tool_selection_invalid", failure_layer="external_tool_discovery",
                    failure_phase="block_selection", operation_kind="discovery", loadedBlocks=sorted(self.loaded_blocks),
                    unavailableTools=unavailable,
                    details={"upstreamError": selection_error.external_error} if selection_error else None,
                    **({"recoveryAction": "load_exact_tool_groups", "recoveryToolCalls": recovery_calls} if recovery_calls else {
                        "recoveryAction": "rediscover_target",
                        "recoveryToolCall": {"name": "vrcforge_list_tool_blocks", "arguments": {"block": block} if block else {}},
                    }),
                )
        by_name = {item["name"]: item for item in items}
        selected = [by_name[name] for name in selected_names if name not in unavailable]
        response = self._load_selection(groups, selected, references_only=arguments.get("referencesOnly", False))
        if unavailable:
            response["unavailableTools"] = unavailable
            response["unavailableReason"] = "These exact names are unavailable in the current exposure layer."
        return response

    def _selection_receipt(self, status, block, changed):
        if changed:
            self.tool_list_revision += 1
        return {
            "ok": True,
            "status": status,
            "block": block,
            **({"blockIndex": EXTERNAL_TOOL_BLOCK_NAME_INDEXES[block]} if block else {}),
            "changed": changed,
            "toolListChanged": changed,
            "toolListRevision": self.tool_list_revision,
            "catalogGeneration": self.tool_list_revision,
            "loadedBlocks": sorted(self.loaded_blocks),
        }

    def _load_selection(self, groups, selected, *, references_only):
        changed = False
        for block, names in groups.items():
            previous = self.displayed_tools.get(block, set())
            if block not in self.loaded_blocks or (previous is not None and not previous.issuperset(names)):
                self.loaded_blocks.add(block)
                self.displayed_tools[block] = set(names) if previous is None else previous.union(names)
                changed = True
        single = next(iter(groups)) if len(groups) == 1 else ""
        response = self._selection_receipt("loaded", single, changed)
        activations = {}
        for block in groups:
            activation_key = (block, self.requested_layer)
            activation = self.activations.get(activation_key)
            if activation is None:
                activation = _Activation(
                    "vrcforge-act-" + secrets.token_urlsafe(24), block, self.requested_layer,
                    self.tool_list_revision,
                )
                self.activations[activation_key] = activation
            activations[block] = {
                "handle": activation.handle,
                "blocks": [block],
                "catalogGeneration": activation.catalog_generation,
                "exposureLayer": activation.exposure_layer,
                "expiresWhen": "covered_block_unloaded_or_stdio_server_exits",
            }
        if single:
            response["activation"] = activations[single]
            response["activationHandle"] = activations[single]["handle"]
        else:
            response["selectedBlocks"] = list(groups)
            response["activations"] = list(activations.values())
        if references_only:
            response["toolReferences"] = [item["name"] for item in selected]
            response["nextAction"] = (
                "Use current definitions for these exact names. Resolve missing definitions with tools/list "
                f"_meta {TOOL_SELECTION['requestMetaKey']} (up to {TOOL_SELECTION['schema']['maxItems']} per request) "
                "or load again without referencesOnly. Use each invocationTemplates "
                "entry with its own handle. Write approvals still apply."
            )
        else:
            response["selectedTools"] = [project_tool(item, mode="full") for item in selected]
            response["nextAction"] = (
                "Choose a selected tool and fill invocationTemplates.arguments.arguments from its inputSchema. "
                "Copy target references from read results. Write approvals still apply."
            )
        response["invocationTemplates"] = [
            {"name": f"vrcforge_invoke_loaded_{'write' if is_write_tool(item) else 'read'}_tool",
             "arguments": {"activationHandle": activations[self.item_owner(item)]["handle"],
                           "toolName": item["name"], "arguments": {}}}
            for item in selected
        ]
        return response
