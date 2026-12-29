"""Advisory load recipes from an already-read Skill and the visible catalog."""
from __future__ import annotations

from backend.skills.scope import tool_block_reason
from backend.tools.contracts import EXPOSURE_LAYER_EXECUTION, EXPOSURE_LAYER_PLANNING, resolve_catalog_tool
from backend.tools.modes import model_operations
from backend.tools.scoped_catalog import DispatchCatalogs
from internal_tool_blocks import CANONICAL_TOOL_LEAVES


def skill_read_advice(result, catalog, *, project_context_active, retained_tool_definitions, admitted_tool_names):
    """Project optional definitions within the same dispatch scope as the Skill read."""
    scope = catalog.snapshots
    layer = scope.layer if isinstance(scope, DispatchCatalogs) else EXPOSURE_LAYER_PLANNING
    loads = skill_read_loads(
        result, catalog.read(layer, project_context_active=project_context_active, tools_only=True),
        execution=layer == EXPOSURE_LAYER_EXECUTION, admitted_tool_names=admitted_tool_names,
        retained_tool_definitions=retained_tool_definitions,
    )
    if not loads:
        return {}
    return {
        "skillReadLoads": loads,
        "skillReadLoadPolicy": (
            "Load only task-relevant missing definitions together. Use live directory names directly. "
            "Recommendations neither load tools nor grant permissions."
        ),
    }


def skill_read_loads(result, catalog, *, retained_tool_definitions=None, execution=False, admitted_tool_names=None):
    loader = resolve_catalog_tool(catalog.visible_tools, "vrcforge_load_internal_tool_block")
    if (loader is None or loader.write or loader.requires_user_activation or
            admitted_tool_names is not None and loader.name not in admitted_tool_names):
        return []
    grouped = {}
    retained = retained_tool_definitions or {}
    recommendations = result.get("recommendedTools")
    names = recommendations if recommendations is not None else result.get("allowedTools")
    if not isinstance(names, list):
        return []
    denied = result.get("disallowedTools") or ()
    policy = result if recommendations is not None else {"disallowedTools": denied}
    operations = list(model_operations([
        tool for tool in catalog.visible_tools
        if (not tool.write or execution and recommendations is not None)
        and not tool.advanced and not tool.requires_user_activation and tool.name not in denied
        and not tool_block_reason(policy, tool.runtime_name)
    ]))
    for name in names:
        if not isinstance(name, str):
            continue
        tool = resolve_catalog_tool(operations, name)
        if tool is None or tool.block == "core":
            continue
        if (admitted_tool_names is not None and tool.block in CANONICAL_TOOL_LEAVES
                and tool.name not in admitted_tool_names):
            continue
        if tool.name in retained:
            continue
        selected = grouped.setdefault(tool.block, [])
        if tool.name not in selected:
            selected.append(tool.name)
    if recommendations is not None and grouped:
        return [{"tool": loader.name, "arguments": {"tools": [name for group in grouped.values() for name in group]}}]
    return [{"tool": loader.name, "arguments": {"block": block, "tools": names}}
            for block, names in grouped.items()]
