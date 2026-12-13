"""Browse the current role-scoped tool catalog and update session selections."""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from backend.common.values import ensure_dict
from backend.tools import scoped_catalog
from backend.tools.contracts import (
    EXPOSURE_LAYER_EXECUTION as RUNTIME_PLANNER_EXECUTION_LAYER,
    PlannerCatalogPort,
    normalize_exposure_layer,
)
from backend.tools.scoped_catalog import CatalogScope
from internal_tool_blocks import (
    CANONICAL_TOOL_BLOCKS,
    build_internal_tool_block_tree,
    canonical_tool_tree,
    group_tool_selection,
    project_internal_tool_block_level,
    resolve_internal_tool_block_selector,
)


@dataclass
class InternalToolBlocks:
    catalog: PlannerCatalogPort
    scope: CatalogScope
    sessions: Any
    desktop: Any
    build_registry: Callable
    skill_scope: ContextVar

    def _available_names(self, catalog):
        loop = self.skill_scope.get()
        if loop is None:
            return None
        names = self.sessions.native_available_tool_names(loop.session_id, loop.turn_id)
        if names is None:
            return None
        return {tool.name for tool in catalog.visible_tools
                if tool.name in names and not loop.skill_policy_block_reason(tool.runtime_name)}

    def inventory(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = str(params.get("sessionId") or params.get("session_id") or "").strip()
        exposure_layer = normalize_exposure_layer(params.get("exposureLayer"))
        project_context_active = params.get("projectContextActive") is True
        result = build_internal_tool_block_tree(
            selector=params.get("block") or params.get("index"),
            loaded_blocks=self.sessions.internal_tool_blocks(session_id),
            leaves=scoped_catalog.internal_tool_block_leaves(self.scope.view(self.catalog).read(
                exposure_layer, project_context_active=project_context_active,
            )),
        )
        result["internalToolSelections"] = self.sessions.internal_tool_selections(session_id)
        return result

    def load(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = str(params.get("sessionId") or params.get("session_id") or "").strip()
        selector = params.get("block") or params.get("index")
        branch = str(selector or "").strip().casefold()
        requested_tools = params.get("tools")
        all_tools = params.get("allTools", False)
        if not isinstance(requested_tools, list) or not isinstance(all_tools, bool) or (all_tools and requested_tools):
            return {"ok": False, "status": "failed", "errorCode": "internal_tool_selection_invalid", "error": "tools is required: use [] to browse, or exact names to load. To explicitly request ALL tools in one leaf, use tools:[] and allTools:true. allTools must be boolean and cannot be combined with non-empty tools.", "mutationStarted": False}
        if "query" in params:
            query = params["query"]
            if not isinstance(query, str) or not query.strip() or branch or requested_tools or all_tools:
                return {"ok": False, "status": "failed", "errorCode": "internal_tool_selection_invalid", "error": "Use a non-empty query with tools:[] and omit block/allTools. Search uses the first whole keywords within 160 characters and reports truncation.", "mutationStarted": False}
            from tool_discovery_search import search_tool_leaves
            catalog = self.scope.view(self.catalog).read(normalize_exposure_layer(params.get("exposureLayer")), project_context_active=params.get("projectContextActive") is True)
            visible = [t for t in catalog.visible_tools if not t.requires_user_activation or catalog.computer_use_model_invocable]
            loop = self.skill_scope.get()
            if loop is not None:
                visible = [tool for tool in visible if not loop.skill_policy_block_reason(tool.runtime_name)]
            return search_tool_leaves(
                query.strip(),
                visible,
                {},
                available_tool_names=self._available_names(catalog) or set(),
            )
        infer_leaf = bool(requested_tools) and "block" not in params and "index" not in params
        if (not branch and not infer_leaf) or branch in CANONICAL_TOOL_BLOCKS:
            if requested_tools or all_tools:
                return {"ok": False, "status": "failed", "errorCode": "internal_tool_selection_invalid", "error": "Select a leaf before specifying tools.", "mutationStarted": False}
            return project_internal_tool_block_level(self.inventory({**params, "block": branch}))
        block = resolve_internal_tool_block_selector(selector)
        if not block and not infer_leaf:
            reason = f"Unknown internal tool block: {selector or 'missing'}"
            response = {
                "ok": False,
                "status": "failed",
                "error": reason,
                "errorCode": "internal_tool_block_selector_invalid",
                "reason": reason,
                "failureLayer": "internal_tool_catalogue",
                "failurePhase": "selection",
                "toolRoutingStarted": False,
                "mutationStarted": False,
                "committed": False,
                "commitState": "not_started",
            }
            response["legalBlocks"] = ["core", *(row["id"] for row in canonical_tool_tree()["roots"])]
            response["nextActions"] = [
                "Call load_internal_tool_block with no block to browse root categories, then copy a returned selector."
            ]
            return response
        if all_tools:
            requested_tools = [
                str(item["name"]) for item in scoped_catalog.internal_tool_block_leaves(self.scope.view(self.catalog).read(
                    normalize_exposure_layer(params.get("exposureLayer")),
                    project_context_active=params.get("projectContextActive") is True,
                )) if item.get("block") == block
            ]
        if not requested_tools:
            # Directory navigation must not silently enlarge the next model request.
            return project_internal_tool_block_level(self.inventory({**params, "block": block}))
        if requested_tools is not None:
            if not isinstance(requested_tools, list) or not requested_tools:
                return {"ok": False, "status": "failed", "errorCode": "internal_tool_selection_invalid", "error": "tools must be a non-empty array of exact tool names", "mutationStarted": False}
            if any(not isinstance(name, str) or not name.strip() for name in requested_tools) or len(set(requested_tools)) != len(requested_tools):
                return {"ok": False, "status": "failed", "errorCode": "internal_tool_selection_invalid", "error": "tools must contain unique non-empty exact names", "mutationStarted": False}
            exposure_layer = normalize_exposure_layer(params.get("exposureLayer"))
            routable_catalog = self.scope.view(self.catalog).read(
                exposure_layer, project_context_active=params.get("projectContextActive") is True,
            )
            leaves = scoped_catalog.internal_tool_block_leaves(routable_catalog)
            by_name = {str(item["name"]): str(item.get("block") or "") for item in leaves}
            if infer_leaf:
                loop = self.skill_scope.get()
                if loop is not None:
                    for tool in routable_catalog.visible_tools:
                        if tool.name in requested_tools and loop.skill_policy_block_reason(tool.runtime_name):
                            by_name.pop(tool.name, None)
                # The same validation below rejects unknown or mixed owners before any selection is saved.
                block = by_name.get(requested_tools[0], "")
            invalid = [name for name in requested_tools if by_name.get(name) != block]
            if invalid:
                invalid_name = invalid[0]
                expected_block = by_name.get(invalid_name, "")
                response = {
                    "ok": False,
                    "status": "failed",
                    "errorCode": "internal_tool_selection_invalid",
                    "error": f"Unknown or cross-block tool: {invalid_name}",
                    "mutationStarted": False,
                    # Always report the authoritative owner block so a typo (empty
                    # string) is distinguishable from a valid tool owned by
                    # another leaf.
                    "expectedBlock": expected_block,
                    "commitState": "not_started",
                }
                activation_required = {
                    tool.name: tool.block for tool in routable_catalog.routable_tools
                    if tool.name in invalid and tool.requires_user_activation
                    and not routable_catalog.computer_use_model_invocable
                }
                if exposure_layer != RUNTIME_PLANNER_EXECUTION_LAYER and len(requested_tools) == 1 and not activation_required:
                    hidden_write = next(
                        (
                            tool for tool in routable_catalog.routable_tools
                            if tool.name == invalid_name
                            and tool.write
                            and tool.block == block
                        ),
                        None,
                    )
                    if hidden_write is not None:
                        return {
                            "ok": False,
                            "status": "failed",
                            "errorCode": "execution_mode_required",
                            "error": f"Tool {invalid_name} is a write tool and requires execution mode.",
                            "tool": invalid_name,
                            "expectedBlock": block,
                            "requiredExposureLayer": RUNTIME_PLANNER_EXECUTION_LAYER,
                            "requestedTools": list(requested_tools),
                            "nextActions": [
                                "Enter execution with action=enter_execution, then retry "
                                f"load_internal_tool_block with block={block} and the exact requested tools.",
                            ],
                            "mutationStarted": False,
                            "commitState": "not_started",
                        }
                available = self._available_names(routable_catalog)
                callable_names = [name for name in requested_tools if available and name in available]
                resident = [name for name in requested_tools if by_name.get(name) == "core" and name not in callable_names]
                groups, unavailable = group_tool_selection(
                    (name for name in requested_tools if name not in callable_names and name not in resident), by_name,
                )
                if callable_names:
                    response["alreadyAvailableTools"] = callable_names
                    response["nextActions"] = ["Use call_tool for the names in alreadyAvailableTools."]
                if resident and available is None:
                    response["data"] = {"expectedBlock": "core", "requestedTools": resident}
                else:
                    unavailable.extend(resident)
                if unavailable:
                    response["unavailableTools"] = unavailable
                if groups:
                    response["loadCalls"] = [
                        {"name": "load_internal_tool_block", "arguments": {"block": owner, "tools": names}}
                        for owner, names in groups.items()
                    ]
                if expected_block and len(groups) == 1 and not unavailable and not resident and not callable_names:
                    response["data"] = {
                        "expectedBlock": expected_block,
                        "tool": invalid_name,
                        "requestedTools": list(requested_tools),
                    }
                    response["nextActions"] = [
                        f"Retry load_internal_tool_block with block={expected_block} and the exact requested tools."
                    ]
                elif groups:
                    response["expectedBlock"] = ""
                    response["error"] = "The requested selection needs separate leaf calls or includes unavailable tools."
                    response["nextActions"] = [
                        "Submit each loadCalls entry separately with its exact block and tool names."
                    ]
                if activation_required:
                    activation_reason = self.desktop.computer_use_activation_reason()
                    response["activationRequiredTools"] = sorted(activation_required)
                    response["activationReason"] = activation_reason
                    if set(invalid) == activation_required.keys():
                        response["errorCode"] = "computer_use_activation_required"
                        response["error"] = activation_reason
                        if len(invalid) == 1:
                            response["expectedBlock"] = activation_required[invalid_name]
                    response.setdefault("nextActions", []).append(
                        "Once Computer Use is enabled, the user can start a Desktop Rescue turn with + or /desktop."
                    )
                return response
        existing = self.sessions.internal_tool_selections(session_id)
        if block in existing and (existing[block] is None or set(requested_tools) <= set(existing[block])):
            return {"ok": True, "status": "reused", "block": block,
                    "exposureLayer": normalize_exposure_layer(params.get("exposureLayer")),
                    "loadedBlocks": sorted(self.sessions.internal_tool_blocks(session_id)),
                    "selectedTools": requested_tools, "definitionSource": "existing_session_history"}
        loaded = self.sessions.load_internal_tool_block_selected(session_id, block, requested_tools)
        return {
            "ok": True,
            "status": "loaded",
            "block": block,
            "exposureLayer": normalize_exposure_layer(params.get("exposureLayer")),
            "loadedBlocks": sorted(loaded),
            "selectionMode": "subset",
            "selectedTools": requested_tools,
        }

    def unload(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = str(params.get("sessionId") or params.get("session_id") or "").strip()
        selector = params.get("block") or params.get("index")
        block = resolve_internal_tool_block_selector(selector)
        if not block:
            reason = f"Unknown or branch-only internal tool block: {selector or 'missing'}"
            return {
                "ok": False,
                "status": "blocked",
                "error": reason,
                "errorCode": "internal_tool_block_selector_invalid",
                "reason": reason,
                "failureLayer": "internal_tool_catalogue",
                "failurePhase": "selection",
                "toolRoutingStarted": False,
                "mutationStarted": False,
                "committed": False,
                "commitState": "not_started",
                "legalBlocks": ["core", *(row["id"] for row in canonical_tool_tree()["roots"] if row["parentId"] is not None)],
            }
        loaded = self.sessions.unload_internal_tool_block(session_id, block)
        selections = self.sessions.internal_tool_selections(session_id)
        return {
            "ok": True,
            "status": "loaded" if block == "core" else "unloaded",
            "block": block,
            "loadedBlocks": sorted(loaded),
            "selectionMode": "whole" if selections.get(block) is None else "subset",
            "selectedTools": selections.get(block),
        }

    def registry(self, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Return planner aliases only for the trusted internal App planner path."""

        arguments = ensure_dict(params or {})
        exposure_layer = normalize_exposure_layer(arguments.get("exposureLayer"))
        registry = self.build_registry(exposure_layer=exposure_layer)
        if self.skill_scope.get() is None:
            return registry
        catalog = self.scope.view(self.catalog).read(
            exposure_layer,
            project_context_active=arguments.get("projectContextActive") is True,
        )
        return scoped_catalog.app_planner_tool_registry(registry, catalog)
