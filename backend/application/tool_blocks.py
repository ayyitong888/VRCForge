"""Browse the current role-scoped tool catalog and update session selections."""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any, Callable, Mapping

from backend.common.values import ensure_dict
from backend.tools import scoped_catalog
from backend.tools.contracts import (
    EXPOSURE_LAYER_EXECUTION as RUNTIME_PLANNER_EXECUTION_LAYER,
    PlannerCatalogPort,
    normalize_exposure_layer,
    resolve_catalog_tool,
)
from backend.tools.scoped_catalog import CatalogScope
from backend.tools.modes import model_operations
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
    build_registry: Callable
    skill_scope: ContextVar

    def _catalog(self, params):
        catalog = self.scope.view(self.catalog).read(
            normalize_exposure_layer(params.get("exposureLayer")),
            project_context_active=params.get("projectContextActive") is True,
        )
        loop = self.skill_scope.get()
        visible = [tool for tool in catalog.visible_tools
                   if loop is None or not loop.skill_policy_block_reason(tool)]
        return replace(catalog, visible_tools=tuple(model_operations(visible)))

    def _available_names(self, catalog):
        loop = self.skill_scope.get()
        if loop is None:
            return None
        names = self.sessions.native_available_tool_names(loop.session_id, loop.turn_id)
        if names is None:
            return None
        return {tool.name for tool in catalog.visible_tools if tool.name in names}

    def inventory(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = str(params.get("sessionId") or params.get("session_id") or "").strip()
        result = build_internal_tool_block_tree(
            selector=params.get("block") or params.get("index"),
            loaded_blocks=self.sessions.internal_tool_blocks(session_id),
            leaves=scoped_catalog.internal_tool_block_leaves(self._catalog(params)),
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
        if any(key in params for key in ("query", "queries", "source", "cursor")):
            query = params.get("queries", params.get("query"))
            if "queries" in params:
                valid = (isinstance(query, list) and query and "query" not in params and "cursor" not in params
                         and all(isinstance(term, str) and term.strip() for term in query))
            else:
                valid = isinstance(query, str) and query.strip()
            if not valid or branch or requested_tools or all_tools:
                return {"ok": False, "status": "failed", "errorCode": "internal_tool_selection_invalid", "error": "Use a non-empty query or queries array with tools:[] and omit block/allTools. Use cursor only with one query. Each search uses the first whole keywords within 160 characters and reports truncation.", "mutationStarted": False}
            from tool_discovery_search import search_tool_leaves
            catalog = self._catalog(params)
            visible = [t for t in catalog.visible_tools if not t.requires_user_activation or catalog.computer_use_model_invocable]
            return search_tool_leaves(
                query,
                visible,
                {},
                source=params.get("source", ""), cursor=params.get("cursor", 0),
                available_tool_names=self._available_names(catalog) or set(),
            )
        if not requested_tools and (not branch or branch in (*CANONICAL_TOOL_BLOCKS, "mcp")):
            if all_tools:
                return {"ok": False, "status": "failed", "errorCode": "internal_tool_selection_invalid", "error": "Select a leaf before specifying tools.", "mutationStarted": False}
            return project_internal_tool_block_level(self.inventory({**params, "block": branch}))
        block = resolve_internal_tool_block_selector(selector)
        if not block and not requested_tools:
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
        if all_tools or requested_tools:
            routable_catalog = self._catalog(params)
            leaves = scoped_catalog.internal_tool_block_leaves(routable_catalog)
            if all_tools:
                requested_tools = [item["name"] for item in leaves if item.get("block") == block]
        if not requested_tools:
            # Directory navigation must not silently enlarge the next model request.
            return project_internal_tool_block_level(self.inventory({**params, "block": block}))
        if any(not isinstance(name, str) or not name.strip() for name in requested_tools):
            return {"ok": False, "status": "failed", "errorCode": "internal_tool_selection_invalid", "error": "tools must contain non-empty exact names", "mutationStarted": False}
        exposure_layer = normalize_exposure_layer(params.get("exposureLayer"))
        by_name = {item["name"]: item["block"] for item in leaves}
        # Resolve public names only here. Leaves enforce activation and current visibility.
        canonical = {}
        for name in requested_tools:
            if name not in by_name:
                tool = resolve_catalog_tool(routable_catalog.visible_tools, name)
                if tool is not None and tool.name in by_name:
                    name = tool.name
            canonical[name] = None
        available = self._available_names(routable_catalog)
        callable_names = [name for name in canonical if available and name in available and name in by_name]
        resident = [name for name in canonical if by_name.get(name) == "core" and name not in callable_names]
        pending = [name for name in canonical if by_name.get(name) != "core"
                   and (all_tools or name not in callable_names)]
        selected, unavailable = group_tool_selection(pending, by_name)
        details = {}
        if callable_names:
            details["alreadyAvailableTools"] = callable_names
        # Outside a turn, an explicit core selection confirms catalog membership only.
        confirm_core = bool(resident) and block == "core" and not all_tools and self.skill_scope.get() is None
        if available is not None:
            unavailable.extend(resident)
        elif resident and not confirm_core:
            details["data"] = {"expectedBlock": "core", "requestedTools": resident}
        if unavailable:
            details["unavailableTools"] = unavailable
        if not selected and confirm_core:
            return {"ok": True, "status": "reused", "block": "core", "selectedTools": resident,
                    "exposureLayer": exposure_layer,
                    "loadedBlocks": sorted(self.sessions.internal_tool_blocks(session_id)), **details}
        if not selected and callable_names:
            return {"ok": True, "status": "reused", "block": "", "selectedTools": [],
                    "exposureLayer": exposure_layer, "definitionSource": "existing_session_history",
                    "loadedBlocks": sorted(self.sessions.internal_tool_blocks(session_id)), **details}
        if not selected:
            requested_tools = list(canonical)
            invalid_name = (unavailable or resident)[0]
            if exposure_layer != RUNTIME_PLANNER_EXECUTION_LAYER and len(requested_tools) == 1:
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
            return {
                "ok": False, "status": "failed", "errorCode": "internal_tool_selection_invalid",
                "error": f"No requested tool can be loaded: {invalid_name}",
                "mutationStarted": False, "commitState": "not_started",
                "expectedBlock": by_name.get(invalid_name, ""), **details,
            }
        loaded, changed = self.sessions.load_internal_tool_selections(session_id, selected)
        if confirm_core:
            selected = {"core": resident, **selected}
        requested_tools = [name for name in (canonical if confirm_core else pending) if by_name.get(name) in selected]
        reused = bool(session_id) and not changed
        return {
            "ok": True,
            "status": "reused" if reused else "loaded",
            "block": next(iter(selected)) if len(selected) == 1 else "",
            **({"selectedBlocks": list(selected)} if len(selected) > 1 else {}),
            "exposureLayer": exposure_layer,
            "loadedBlocks": sorted(loaded),
            **({"definitionSource": "existing_session_history"} if reused else {"selectionMode": "subset"}),
            "selectedTools": requested_tools,
            **details,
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
