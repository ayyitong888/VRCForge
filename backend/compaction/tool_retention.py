"""Keep recently reused, still selected native tools within the fitted handoff budget."""

from __future__ import annotations

import json

from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX, NATIVE_RUNTIME_STATE_PREFIX, native_runtime_observation
from backend.common.values import ensure_dict, ensure_list
from backend.compaction.batch_history import iter_history
from backend.context.budget import estimate_runtime_context_tokens
from backend.context.native import retained_tool_definitions
from backend.context.selection import model_operation, native_call_name
from native_request_composition import copy_native_request


def _recent_in_turn(snapshot, eligible, directory, pending, tools, catalog):
    messages = snapshot["messages"]
    start = snapshot["activeTurnStart"]
    last = next((i for i in range(len(messages) - 1, start - 1, -1) if messages[i]["role"] == "assistant"), None)
    latest = {}
    reused = set()
    in_flight = []
    loaded = []
    for row in iter_history(messages, tools=tools, catalog=catalog, resolve=model_operation):
        if row.not_executed or row.assistant_index < 0:
            continue
        if row.pending:
            if row.call_id in pending:
                in_flight.extend(name for name in row.tools if name in eligible)
            continue
        # A freshly loaded definition gets one request even before its first use.
        if (row.assistant_index == last and "loadedToolDefinitions" in row.observation
                and native_call_name(row.call["function"]) == "load_internal_tool_block"):
            for definition in ensure_list(row.observation["loadedToolDefinitions"]):
                name = ensure_dict(definition).get("name")
                if isinstance(name, str) and name in eligible:
                    loaded.append((row.request_order, name))
        result = row.observation if row.batch else row.observation or row.receipt
        status = ensure_dict(result.get("outcome")).get("status") or result.get("status")
        if status not in ("ok", "done", "completed", "success", "empty", "truncated"):
            continue
        # Replies determine reuse. Request order, never arrival order, breaks
        # budget ties between tools and determines the latest preview mode.
        for member, name in enumerate(row.tools):
            if name not in eligible:
                continue
            order = (*row.request_order, member)
            previous = latest.get(name)
            if previous and previous[0][0] != row.assistant_index:
                reused.add(name)
            if not previous or order > previous[0]:
                latest[name] = (order, ensure_dict(row.arguments).get("mode") == "preview")
    previews = []
    recent = []
    for name in sorted(latest, key=latest.get, reverse=True):
        order, preview = latest[name]
        if order[0] >= start:
            if preview:
                previews.append(name)
            if name in reused or name in directory:
                recent.append(name)
    return reversed(in_flight), previews, [name for _, name in sorted(loaded, key=lambda item: item[0])], recent


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _observation(definitions):
    return native_runtime_observation(NATIVE_RUNTIME_CONTEXT_PREFIX + _json({"loadedToolDefinitions": definitions}))


def fit_tools(request, snapshot, candidates, remaining, added=(), pending=(), *, tools=None, catalog=None):
    if not candidates or remaining <= 0:
        return {}, None
    # Use the actual projected descriptions and parameter schemas, including
    # any delta supplied by the latest cross-leaf load.
    definitions = retained_tool_definitions(request["messages"])
    groups = {}
    kept = []
    remaining -= estimate_runtime_context_tokens(_json(_observation([])) + ",")
    directory = request.get("_diagnosticOrigin", {}).get("directoryToolNames", ())
    in_flight, previews, loaded, recent = _recent_in_turn(snapshot, candidates, directory, pending, tools, catalog)
    for name in dict.fromkeys([*in_flight, *previews, *added, *loaded, *recent]):
        if name not in definitions:
            continue
        block = candidates[name]
        # Observation and state fields are JSON strings inside the request.
        state_delta = "," + _json(name) + ("" if block in groups else "," + _json(block))
        cost = estimate_runtime_context_tokens(_json(_json(definitions[name]) + "," + state_delta))
        if cost <= remaining:
            remaining -= cost
            groups.setdefault(block, []).append(name)
            kept.append(definitions[name])
    return {block: sorted(names) for block, names in groups.items()}, _observation(kept) if kept else None


def project_inventory(request, state_message, state, dropped, groups):
    # Always derive both views from the original request. Never mutate the
    # live dispatch inventory until the replacement has been saved.
    if "loadedToolBlocks" in state:
        projected = {**state, "loadedToolBlocks": sorted({"core", *groups}),
                     "availableToolNames": [n for n in state["availableToolNames"] if n not in dropped]}
        state_message["content"] = NATIVE_RUNTIME_STATE_PREFIX + _json(projected)
    unavailable = dropped.difference(request.get("_diagnosticOrigin", {}).get("directoryToolNames", ()))
    if not unavailable:
        return request, unavailable
    metadata = request["_requestMetadata"]
    return copy_native_request(request, {"_requestMetadata": {
        **metadata, "toolMetadata": {k: v for k, v in metadata["toolMetadata"].items() if k not in unavailable}}}), unavailable


def inventory_snapshot(snapshot, excluded):
    comparison = dict(snapshot)
    comparison.pop("unloadedToolBlocks", None)
    if excluded:
        comparison["unloadedToolBlocks"] = list(excluded)
    return comparison


def fresh_inventory(request, state, tools, context, original, child):
    """Reconcile activated and newly selected definitions with the current scoped projection."""
    from backend.context.instructions import _merged_slot_context, _owned_runtime_context

    loaded = set(state.get("loadedToolBlocks", ())) - {"core"}
    selected = {tool.name: tool.block for tool in tools if tool.block in loaded and tool.name in state["availableToolNames"]}
    current = _merged_slot_context(request["messages"], "runtimeContextTurn")
    activated = [item for item in current.get("activatedToolDefinitions", ())
                 if not child or item["name"] not in selected]
    fresh = {key: current[key] for key in ("directoryChanges", "webResearch") if key in current}
    if activated:
        fresh["activatedToolDefinitions"] = activated
    for index, message in enumerate(context):
        payload = _owned_runtime_context(message)
        if "runtimeContextTurn" in payload:
            for key in ("activatedToolDefinitions", "directoryChanges", "webResearch"):
                payload.pop(key, None)
            payload.update(fresh)
            context[index] = native_runtime_observation(NATIVE_RUNTIME_CONTEXT_PREFIX + _json(payload))
            break
    else:
        if fresh:
            context.append(native_runtime_observation(NATIVE_RUNTIME_CONTEXT_PREFIX + _json(
                {"runtimeContextTurn": "", **fresh})))
    added = [name for name in state["availableToolNames"] if name in selected and not child
             and (selected[name] not in original or
                  original[selected[name]] is not None and name not in original[selected[name]])]
    return selected, added
