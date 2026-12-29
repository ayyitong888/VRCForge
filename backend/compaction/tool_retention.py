"""Keep recently reused, still selected native tools within the fitted handoff budget."""

from __future__ import annotations

import json

from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX, NATIVE_RUNTIME_STATE_PREFIX, native_runtime_observation
from backend.common.values import ensure_dict, ensure_list
from backend.context.budget import estimate_runtime_context_tokens
from backend.context.native import retained_tool_definitions
from backend.context.selection import native_call_name
from native_request_composition import copy_native_request


def _not_executed(content):
    if not isinstance(content, str) or "not_executed" not in content:
        return False
    try:
        result = ensure_dict(json.loads(content))
    except (ValueError, RecursionError):
        return False
    return result.get("status") == "not_executed" or any(
        ensure_dict(ensure_dict(row).get("outcome")).get("status") == "not_executed"
        for row in ensure_list(result.get("observations")))


def _just_loaded(snapshot, eligible):
    # A settled load deserves one opportunity in the immediately following
    # request. A handoff snapshot or an older batch is not a new load.
    receipts = {}
    for message in reversed(snapshot["messages"][snapshot["activeTurnStart"]:]):
        if message["role"] == "tool":
            receipts[message["tool_call_id"]] = message.get("content")
        elif message["role"] == "assistant":
            for call in message.get("tool_calls") or ():
                if native_call_name(call["function"]) != "load_internal_tool_block":
                    continue
                try:
                    payload = json.loads(receipts.get(call["id"]))
                except (TypeError, ValueError, RecursionError):
                    continue
                for row in ensure_list(ensure_dict(payload).get("observations")):
                    for definition in ensure_list(ensure_dict(row).get("loadedToolDefinitions")):
                        name = ensure_dict(definition).get("name")
                        if isinstance(name, str) and name in eligible:
                            yield name
            break


def _recent_in_turn(snapshot, eligible, directory, pending):
    # Count separate settled assistant batches. Parallel calls in a single
    # batch do not imply that another request needs the schema.
    settled = set()
    recent = {}
    reused = set()
    in_flight = []
    previews = []
    for index in range(len(snapshot["messages"]) - 1, -1, -1):
        message = snapshot["messages"][index]
        if message["role"] == "tool" and not _not_executed(message.get("content")):
            settled.add(message["tool_call_id"])
        if message["role"] != "assistant":
            continue
        batch = {}
        for call in reversed(message.get("tool_calls") or []):
            name = native_call_name(call["function"])
            if name not in eligible:
                continue
            if call["id"] in pending:
                in_flight.append(name)
            elif call["id"] in settled:
                batch.setdefault(name, call["function"])
        for name in batch:
            if name in recent:
                reused.add(name)
            elif index >= snapshot["activeTurnStart"]:
                recent[name] = None
                function = batch[name]
                try:
                    args = ensure_dict(json.loads(function.get("arguments", "")))
                except (TypeError, ValueError, RecursionError):
                    continue
                if function["name"] in ("call_tool", "vrcforge_runtime_action"):
                    args = ensure_dict(args.get("arguments"))
                if args.get("mode") == "preview":
                    previews.append(name)
    return in_flight, previews, [name for name in recent if name in reused or name in directory]


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _observation(definitions):
    return native_runtime_observation(NATIVE_RUNTIME_CONTEXT_PREFIX + _json({"loadedToolDefinitions": definitions}))


def fit_tools(request, snapshot, candidates, remaining, added=(), pending=()):
    if not candidates or remaining <= 0:
        return {}, None
    # Use the actual projected descriptions and parameter schemas, including
    # any delta supplied by the latest cross-leaf load.
    definitions = retained_tool_definitions(request["messages"])
    groups = {}
    kept = []
    remaining -= estimate_runtime_context_tokens(_json(_observation([])) + ",")
    directory = request.get("_diagnosticOrigin", {}).get("directoryToolNames", ())
    in_flight, previews, recent = _recent_in_turn(snapshot, candidates, directory, pending)
    for name in dict.fromkeys([*in_flight, *previews, *added, *_just_loaded(snapshot, candidates), *recent]):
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
