"""Short, authority-scoped input signatures for native calls."""
from __future__ import annotations

import json
from copy import deepcopy

from backend.tasks.question_guidance import QUESTION_CONFIRMATION_INSTRUCTION, QUESTION_LANGUAGE_INSTRUCTION
from backend.tools.approval_fields import checkpoint_choice_schema
from backend.tools.contracts import resolve_catalog_tool
from backend.tools.modes import mode_schema
from internal_tool_blocks import CANONICAL_TOOL_BLOCKS
from tool_effect import ToolEffect
from tool_usage_contract import CHECKPOINT_GUIDANCE, tool_usage_description


class SessionDirectory:
    """Reuse the conversation's first display rows, never an earlier dispatch inventory."""

    def __init__(self, sessions, session_id, binding):
        self._sessions = sessions
        self._session_id = session_id
        self._binding = binding
        self._initial = {}
        self.pending = None

    def setdefault(self, scope, current):
        # A reprojected or rejected request must never establish the baseline.
        # Only the final admitted state is persisted by the native turn.
        self.pending = None
        if scope not in self._initial:
            key = json.dumps(scope, separators=(",", ":"))
            rows = self._sessions.native_directory(self._session_id, binding=self._binding, scope=key)
            if rows is None:
                self.pending = (key, current)
                return current
            self._initial[scope] = rows
        return self._initial[scope]


def web_research_tools(catalog, selected, navigation, directory) -> tuple[str, bool]:
    """Use the same permitted tools for client guidance and hosted search."""
    block = "research/web_research"
    active = {tool.name for tool in selected if tool.block == block}
    loadable = set()
    if (any(tool.name == "load_internal_tool_block" for tool in navigation)
            and resolve_catalog_tool(catalog.visible_tools, "vrcforge_load_internal_tool_block")):
        loadable = {tool.name for tool in directory if tool.block == block} - active
    if not active and not loadable:
        return "External query tools are unavailable. Use available read-only evidence and state any remaining uncertainty.", False
    guidance = "External query tools available now: " + ", ".join(sorted(active)) + "." if active else ""
    if loadable:
        arguments = json.dumps({"block": block, "tools": sorted(loadable)}, separators=(",", ":"))
        guidance += " For client-side web tools, call load_internal_tool_block with " + arguments + ", then call the loaded tool."
    return guidance.strip(), "web_search" in active | loadable


def request_tool_metadata(tools):
    metadata = {}
    for tool in tools:
        effect = tool.effective_effect
        metadata[tool.name] = {
            "effect": effect.value,
            "permission": "Write" if tool.write else "ReadOnly" if effect is ToolEffect.READ else "Session",
            **({"previewTarget": tool.mode_targets[0].name} if tool.mode_targets else {}),
        }
    return {"toolMetadata": metadata}


def native_definition(tool):
    """The native dispatcher already carries the shared, quoted checkpoint choice."""
    if tool.block == "core" and tool.write and "checkpointChoice" not in tool.input_schema.get("properties", {}):
        return resident_definition(tool)
    parameters = deepcopy(dict(tool.input_schema))
    fields = parameters.get("properties", {})
    description = tool_usage_description(tool.name, tool.description, write=tool.write)
    if tool.write:
        description = description.removesuffix(CHECKPOINT_GUIDANCE)
    if tool.write and fields.get("checkpointChoice") == checkpoint_choice_schema():
        del fields["checkpointChoice"]
        if tool.mode_targets:
            parameters = mode_schema(*tool.mode_targets, shared_checkpoint=True)
    return {"name": tool.name, "description": description, "parameters": parameters,
            **({"batchMode": tool.batch_mode} if tool.write else {})}


def _signature(tool, *, full=False):
    schema = tool.input_schema
    fields = schema.get("properties", {})
    required = set(schema.get("required", ()))
    if tool.mode_targets:
        # mode_schema places required inputs inside each alternative when apply
        # has extra fields. Common inputs are still required in every mode.
        required.update(set.intersection(*(set(t.input_schema.get("required", ())) for t in tool.mode_targets)))
    parts = []
    for name, spec in fields.items():
        if name not in required and not full:
            continue
        if (name == "mode" and tool.mode_targets) or (full and tool.write and isinstance(spec, dict) and spec.get("enum")):
            kind = "|".join(map(str, spec["enum"]))
        else:
            kind = spec.get("type", "any") if isinstance(spec, dict) else "any"
            if isinstance(kind, list):
                kind = "|".join(kind)
        parts.append(name + ("" if name in required else "?") + ":" + kind)
    if len(parts) < len(fields) or schema.get("additionalProperties") is True:
        parts.append("...")
    return "(" + ",".join(parts) + ")"


def resident_definition(tool):
    definition = {"name": tool.name, "description": tool_usage_description(tool.name, tool.description, write=tool.write)}
    if tool.write:
        definition["description"] = definition["description"].removesuffix(CHECKPOINT_GUIDANCE)
        definition["batchMode"] = tool.batch_mode
    # Alternative required sets cannot be expressed by a flat signature.
    if ("delegate" in tool.capabilities or not tool.input_schema.get("properties")
            or any(key in tool.input_schema for key in ("oneOf", "anyOf", "allOf", "if"))):
        definition["parameters"] = dict(tool.input_schema)
    else:
        definition["signature"] = _signature(tool, full=True)
    return definition


def share_resident_inputs(definitions):
    """Reuse only exact shapes within this request's resident data array."""
    seen = {}
    shared = []
    for instruction in (QUESTION_CONFIRMATION_INSTRUCTION, QUESTION_LANGUAGE_INSTRUCTION):
        matching = [item for item in definitions if instruction in item["description"]]
        if len(matching) > 1:
            shared.append("For " + ", ".join(item["name"] for item in matching) + ": " + instruction)
            for item in matching:
                item["description"] = item["description"].replace(instruction, "")

    def project(value, pointer):
        if isinstance(value, list):
            return [project(child, f"{pointer}/{i}") for i, child in enumerate(value)]
        if not isinstance(value, dict):
            return value
        if isinstance(value.get("type"), (str, list)):
            key = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            if len(key) > 120:
                if key in seen:
                    return {"$ref": seen[key]}
                seen[key] = pointer
        return {k: project(child, pointer + "/" + k.replace("~", "~0").replace("/", "~1"))
                for k, child in value.items()}

    for i, definition in enumerate(definitions):
        if "parameters" in definition:
            definition["parameters"] = project(definition["parameters"], f"#/{i}/parameters")
    if seen:
        shared.append("In resident data $ref is a JSON Pointer into this array (zero-based). Use the referenced fields inline.")
    return "\n".join(shared)


def _rows(tools):
    rows = {}
    for tool in tools:
        effect = "RW" if len(tool.mode_targets) == 2 else (
            "W" if tool.write else "R" if tool.effective_effect is ToolEffect.READ else "S")
        rows[tool.name] = [tool.block, effect + " " + tool.name + _signature(tool)]
        hint = tool.input_schema.get("x-vrcforge-directory")
        if hint and not tool.server_id and tool.runtime_name.startswith("vrcforge_"):
            rows[tool.name][1] += " " + hint
    return rows


def directory_at_turn_start(cache, tools, base, observe, layer, project, profile, catalog):
    """Freeze display data per exposure scope. Only live tools grant authority."""
    if tools is None:
        return "", {}
    current = _rows(tools or ())
    if cache is None:
        initial = _rows(base) if base is not None else current
    else:
        scope = (layer, project, profile, observe.get("agentMode"), bool(observe.get("planMode")),
                 bool(observe.get("childReadOnly")), catalog.computer_use_model_invocable,
                 tuple(sorted(tool.runtime_name for tool in catalog.visible_tools if tool.advanced)))
        initial = cache.setdefault(scope, current)
    changes = {}
    if initial != current:
        removed = sorted(initial.keys() - current.keys())
        if len(removed) > len(current):
            changes["only"] = sorted(current)
        elif removed:
            changes["unavailable"] = removed
        additions = [row for name, row in current.items() if initial.get(name) != row]
        if additions:
            changes["addedOrReplaced"] = sorted(additions)
    if not initial:
        return "", changes
    rows = ["Use eligible directory names in call_batch or call_tool without loading. R read, W supervised write, "
            "RW choose advertised mode (preview reads, apply writes). Load writer definitions to see batchMode. "
            "S session only via top-level call_tool. Signatures show required inputs, ? optional, ... more fields. "
            "Apply the latest directoryChanges relative to this list. Only current permissions allow calls. "
            "Load a definition for full constraints. Never guess targets or approval."]
    leaves = {}
    for leaf, line in initial.values():
        leaves.setdefault(leaf, []).append(line)
    for root, spec in CANONICAL_TOOL_BLOCKS.items():
        for child in spec["children"]:
            leaf = root + "/" + child
            if leaf in leaves:
                rows.extend(("[" + leaf + "]", *sorted(leaves[leaf])))
    return "\n" + "\n".join(rows), changes
