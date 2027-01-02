from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Mapping

from agent_task_loop import CONVERSATION_HANDOFF_TOOLS, SUB_AGENT_TASK_TOOLS
from backend.common.values import _unique_model_json_object, ensure_dict
from backend.context import instructions as context_instructions
from backend.tools import contracts as tool_contracts
from backend.tools.modes import model_operations, operation_target
from backend.skills.scope import tool_block_reason
from backend.tools import schemas as planner_schemas
from backend.unity.transaction_contract import NAME as TRANSACTION
from internal_tool_blocks import CANONICAL_TOOL_LEAVES, MCP_SERVER_BLOCK
from provider_runtime_adapters import shell_poll_arguments
from responses_native_protocol import public_assistant_messages
from tool_effect import ToolEffect


PROGRESS_DELTA = {
    "type": "object", "additionalProperties": False, "required": ["progressId", "status"],
    "description": "Optional top-level status change for one existing TODO by exact ID, only on confirmed success of the whole call. "
                   "No completion on preview, pending approval or partial results. Use separate session calls for other changes.",
    "properties": {"progressId": {"type": "string", "minLength": 1},
                   "status": {"type": "string", "enum": ["in_progress", "completed"]}},
}

RUNTIME_DISPATCH_NAMES = frozenset(("call_tool", "call_batch", "vrcforge_runtime_action"))


def single_dispatcher(tools, child_read_only, checkpoint_choice_schema):
    return tool_contracts.PlannerTool("call_tool",
        "When to use: one operation from the current directory or availableToolNames. "
        "Use separate top-level call_tool calls for session controls. "
        "When NOT to use: prefer call_batch for multiple eligible operations. Never call unknown, unloaded or revoked tools. "
        "Negative example: loading a tool does not approve its writes. The host validates its schema, current permissions and approval.",
        "runtime/dispatch", effect=ToolEffect.SESSION, input_schema={"type": "object", "additionalProperties": False,
            "required": ["tool", "arguments"], "properties": {
                "tool": {"type": "string", "minLength": 1},
                "arguments": {"type": "object", "additionalProperties": True},
                **({"progressDelta": PROGRESS_DELTA} if not child_read_only and any(
                    t.runtime_name == "vrcforge_progress_update" for t in tools) else {}),
                **({} if child_read_only else {"checkpoint_choice": checkpoint_choice_schema})}})


def batch_dispatcher(single, *, preview_refs=True):
    fields = single.input_schema["properties"]
    key = {"type": "string", "minLength": 1}
    progress = fields.get("progressDelta")
    if progress:
        progress = {**progress, "description": progress["description"] +
                    " Optionally use stepId for one independent TODO, settled on just that step's confirmed receipt.",
                    "properties": {**progress["properties"], "stepId": key}}
    step = {"type": "object", "additionalProperties": False,
            "properties": {"id": key, "atomicityGroup": key, "planRef": key,
                           "tool": fields["tool"], "arguments": fields["arguments"]},
            "oneOf": [{"required": ["tool", "arguments"], "not": {"required": ["planRef"]}},
                      {"required": ["planRef"], "not": {"anyOf": [{"required": ["tool"]}, {"required": ["arguments"]}]}}]}
    preview_hint = " or {id,planRef} from a verified preview without overrides" if preview_refs else ""
    if not preview_refs:
        del step["properties"]["planRef"]
        del step["oneOf"]
        step["required"] = ["tool", "arguments"]
    return tool_contracts.PlannerTool(
        "call_batch",
        "When to use: two or more decided operations. Independent read-only operations may overlap. "
        "Use visible names and flat steps {id,tool,arguments}" + preview_hint + ". "
        "Reads (including advertised mode=preview) may follow or separate writes. Follow each writer's batchMode. "
        "Adjacent group writes share a checkpoint. Keep transaction_only together apart from group writes. "
        "Isolate each independent write for separate approval and recovery. Use separate_only outside batches. "
        "Use different atomicityGroup values for separate commits. Each named group must be contiguous and share recovery. "
        'Use {"$from":"earlier-id","pointer":"/field"} for a verified public value, never for a new decision. '
        "A following read can use a published /nextOffset or /nextTextOffset even on a partial page. "
        "When NOT to use: one action, a new decision, unsafely reversible high-level composite writes or nested dispatch. "
        "Negative example: never put session controls or separate_only writers in steps. Use separate top-level calls.",
        "runtime/dispatch", effect=ToolEffect.SESSION,
        input_schema={"type": "object", "additionalProperties": False, "required": ["steps"],
                      "properties": {"steps": {"type": "array", "minItems": 1, "items": step},
                                     **({"progressDelta": progress} if progress else {})}},
    )


def native_call_name(function):
    """Resolve the actual dispatch target, including corrections, without guessing aliases."""
    name = function.get("name")
    if name in ("call_tool", "vrcforge_runtime_action"):
        try:
            envelope = json.loads(function.get("arguments", ""))
        except (TypeError, ValueError, RecursionError):
            return None
        if not isinstance(envelope, dict):
            return None
        if name == "call_tool" or envelope.get("action") == "correct":
            name = envelope.get("tool")
    return name if isinstance(name, str) else None


def child_read_tool(observe, tool):
    return observe.get("childReadOnly") is True and tool.effective_effect is ToolEffect.READ


@dataclass(frozen=True, slots=True)
class ToolRecoveryScope:
    """Keep the full catalog for alias resolution and the current Skill limits for advice."""
    catalog: tool_contracts.PlannerCatalogSnapshot
    skill_policy: Mapping[str, object]


def select_plan_tools(catalog, internal_tool_blocks, observe, *, project_context_active=False, preloaded=False, directory=None):
    selected_blocks = None
    if (internal_tool_blocks is not None or observe.get("childReadOnly")) and not preloaded:
        raw_blocks = (
            [internal_tool_blocks] if isinstance(internal_tool_blocks, str)
            else list(internal_tool_blocks)
            if isinstance(internal_tool_blocks, (list, tuple, set, frozenset)) else []
        )
        selected_blocks = {str(item or "").strip() for item in raw_blocks if str(item or "").strip()}
        selected_blocks.add("core")
    selections = {} if preloaded else ensure_dict(observe.get("internalToolSelections"))
    selected = []
    read_only = bool(context_instructions._read_only_runtime_constraint(observe))
    policy = observe.get("skillPolicy") if directory is not None or observe.get("legacyDispatch") else None
    visible = [t for t in catalog.visible_tools if not (read_only and t.write)
               and not (policy and t.block != "core" and tool_block_reason(policy, t))]
    for tool in model_operations(visible):
        if tool.runtime_name == "vrcforge_list_internal_tool_blocks" and any(
            candidate.runtime_name == "vrcforge_load_internal_tool_block" for candidate in catalog.visible_tools
        ):
            continue
        if read_only and (tool.effective_effect is ToolEffect.WRITE or tool.runtime_name in CONVERSATION_HANDOFF_TOOLS):
            continue
        if observe.get("childReadOnly") is True and tool.runtime_name in SUB_AGENT_TASK_TOOLS | {"vrcforge_read_subagent"}:
            continue
        if tool.requires_user_activation and not catalog.computer_use_model_invocable:
            continue
        if tool.block in observe.get("unloadedToolBlocks", ()):
            continue
        if directory is not None and tool.block in CANONICAL_TOOL_LEAVES and not tool.server_id and not preloaded:
            directory.append(tool)
        if selected_blocks is not None and tool.block not in selected_blocks:
            continue
        selection = selections.get(tool.block)
        # Even allTools records an exact list. Never include newly connected
        # servers implicitly, including in unrestricted child reads.
        if tool.block == MCP_SERVER_BLOCK and not preloaded and not isinstance(selection, list):
            continue
        if (tool.block != "core" and isinstance(selection, list) and tool.name not in selection
                and not any(t.name in selection or t.runtime_name in selection for t in tool.mode_targets)):
            continue
        selected.append(tool)
    return selected_blocks, selected


def binding_tool_definition(project_context_active: bool) -> dict | None:
    del project_context_active
    return None


def current_authority(admitted, catalog, excluded):
    """Keep admitted identities only. A preview cannot grant its writer."""
    live = {(t.name, t.runtime_name, t.block): t for t in catalog.visible_tools
            if t.block not in excluded and (not t.requires_user_activation or catalog.computer_use_model_invocable)}
    for operation in admitted:
        if operation.category in ("runtime/control", "runtime/dispatch", "runtime/skill"):
            yield operation
            continue
        endpoints = [live[key] for t in operation.mode_targets or (operation,)
                     if (key := (t.name, t.runtime_name, t.block)) in live]
        if operation.mode_targets:
            if endpoints and endpoints[0].preview_for:
                yield from model_operations(endpoints)
        elif endpoints:
            yield endpoints[0]


def legacy_operation(payload, tools, catalog, *, runtime_aliases, skill_policy):
    action = payload["action"]
    name = payload.get(action + "_tool") or payload.get(action + "Tool")
    arguments = payload.get(action + "_params", payload.get(action + "Params", {}))
    # Leave malformed planner envelopes intact for parameter_object_validation.
    if not isinstance(arguments, dict):
        return payload, None
    # Match the planner's skill name before deciding this is an instruction package.
    skill_name = name.strip() if action == "skill" and isinstance(name, str) else None
    target = next((item for item in tools if item.name == skill_name), None)
    if skill_name is not None and not (target and target.mode_targets):
        name = skill_name
        original = target or tool_contracts.resolve_catalog_tool(catalog.routable_tools, name)
        if original and original.write:
            # Preserve the planner's wrong_action_kind correction. Never turn
            # an ordinary legacy read into a supervised write.
            return {k: v for k, v in payload.items() if k != "progressDelta"}, None
        if not target and name in runtime_aliases:
            # Only the legacy prompt advertises aliases. Resolve its owner in
            # the current scope before using the ordinary exact-name decoder.
            declared = runtime_aliases[name]
            current = tool_contracts.resolve_catalog_tool(catalog.visible_tools, name)
            if (current and current.runtime_name == name and current in tools
                    and (current.name, current.block) == (declared.name, declared.block)
                    and declared.effective_effect is not ToolEffect.WRITE and current.effective_effect is not ToolEffect.WRITE
                    and not tool_block_reason(skill_policy, current)):
                name = current.name
        elif (not target and "progressDelta" not in payload
              and not tool_contracts.resolve_catalog_tool((*catalog.visible_tools, *catalog.routable_tools), name)):
            # Legacy instruction packages keep their own activation contract.
            return payload, None
    envelope = {"tool": name, "arguments": arguments}
    if "progressDelta" in payload:
        envelope["progressDelta"] = payload["progressDelta"]
    decoded, error = model_tool_payload("call_tool", envelope, tools)
    if error:
        return None, error
    supplied = {k: v for k, v in payload.items() if k not in {
        "skill_tool", "skillTool", "skill_params", "skillParams", "write_tool", "writeTool", "write_params", "writeParams"}}
    return {**supplied, **decoded, "reply": payload.get("reply", "")}, None


def model_operation(name, arguments, tools, *, catalog=None):
    """Resolve a current model name or a unique registered alias of the same endpoint."""
    if name in RUNTIME_DISPATCH_NAMES:
        return None
    matches = [item for item in tools if item.name == name]
    if matches or catalog is None:
        return matches[0] if len(matches) == 1 else None
    # An endpoint alias cannot select its sibling by supplying the opposite mode.
    if isinstance(catalog, ToolRecoveryScope):
        catalog = catalog.catalog
    owners = [t for t in catalog.visible_tools if name in (t.name, t.runtime_name)]
    if len(owners) != 1 or owners[0].server_id:
        return None
    owner = owners[0]
    if owner.requires_user_activation and not catalog.computer_use_model_invocable:
        return None
    routes = [t for t in tools if t.name == (owner.preview_for or owner.name)]
    if len(routes) != 1:
        return None
    target, _ = operation_target(routes[0], arguments)
    if target == owner:
        return routes[0]
    return None


def model_tool_payload(name, raw, tools, *, catalog=None, receipt=None):
    scope = catalog
    skill_policy = None
    if isinstance(catalog, ToolRecoveryScope):
        skill_policy, catalog = catalog.skill_policy, catalog.catalog
    receipt = receipt or {}
    exact_matches = [tool for tool in tools if tool.name == name]
    tool = exact_matches[0] if len(exact_matches) == 1 else None
    kind = "control" if name == "vrcforge_runtime_action" else "write" if tool and tool.write else "skill"
    checkpoint_choice = delta = None
    wrapped = name == "call_tool"
    try:
        arguments = (raw.copy() if isinstance(raw, dict) and not receipt else
                     json.loads(raw, object_pairs_hook=_unique_model_json_object) if isinstance(raw, str) else None)
    except (ValueError, RecursionError):
        arguments = None

    def reject(code, summary, *, schema=None, path="arguments"):
        return None, {"kind": kind, "tool": name, "arguments": raw, "summary": summary,
                      **({"inputSchema": dict(schema)} if schema is not None else {}),
                       "issues": [{"path": path, "code": code}]}

    if name == "call_batch":
        return reject("nested_batch", "Use call_batch only as a top-level native function.")
    if name == "call_tool" and tool is not None:
        envelope = arguments
        if not isinstance(envelope, dict):
            return reject("invalid_json", "call_tool arguments must be a valid JSON object.")
        if "parameters" in envelope:
            if "arguments" in envelope:
                return reject("ambiguous_arguments", "Supply a single call_tool arguments object.")
            envelope["arguments"] = envelope.pop("parameters")
        validation = planner_schemas.validate_planner_tool_arguments(tool.input_schema, envelope)
        if not validation.get("ok"):
            return None, {**validation, "kind": "skill", "tool": name, "arguments": envelope, "inputSchema": dict(tool.input_schema)}
        delta = envelope.get("progressDelta")
        raw_choice = envelope.get("checkpoint_choice")
        if (isinstance(raw_choice, dict) and raw_choice.get("mode") in {"skip", "require"}
                and isinstance(raw_choice.get("quote"), str) and raw_choice["quote"].strip()):
            checkpoint_choice = {"mode": raw_choice["mode"], "quote": raw_choice["quote"]}
        name = envelope["tool"]
        arguments = envelope["arguments"]
        if name in RUNTIME_DISPATCH_NAMES:
            return reject("tool_not_visible", "Runtime dispatch and control functions require a top-level call.")
        tool = model_operation(name, arguments, tools, catalog=catalog)
        if tool is not None:
            name = tool.name
        kind = "write" if tool and tool.write else "skill"
    elif name in {"load_internal_tool_block", "unload_internal_tool_block"}:
        # Fixed navigation names resolve only to their exact authorized owner.
        matches = [item for item in tools if item.runtime_name == "vrcforge_" + name]
        tool = matches[0] if len(matches) == 1 else None
        if tool is not None:
            name = tool.name
    if tool is None:
        # Recovery is advice only. Do not load a missing route or guess a name.
        available = list(tools) if catalog is None else list(model_operations([
            item for item in catalog.visible_tools
            if not item.requires_user_activation or catalog.computer_use_model_invocable
        ]))
        known = tool_contracts.resolve_catalog_tool(available, name)
        ambiguous = (sum(item.name == known.name for item in available) != 1 if known else
                     any(item.runtime_name == name or any(name in (t.name, t.runtime_name) for t in item.mode_targets)
                         for item in available))
        if ambiguous:
            known = None
        def advertised_owner(runtime_name):
            matches = [item for item in tools if item.runtime_name == runtime_name]
            return matches[0] if len(matches) == 1 else None
        directory = advertised_owner("vrcforge_list_internal_tool_blocks")
        loader = advertised_owner("vrcforge_load_internal_tool_block")
        summary = "This exact tool name is not advertised; no tool was executed."
        if known and skill_policy:
            # Paired operations share a name, but preview and apply have independent scopes.
            endpoint = (operation_target(known, arguments)[0] if name == known.name and isinstance(arguments, dict)
                        else tool_contracts.resolve_catalog_tool(known.mode_targets, name))
            if tool_block_reason(skill_policy, endpoint or known):
                return reject("tool_not_visible", summary)
        if ambiguous:
            summary += " The name is ambiguous. Choose the intended exact model name."
        recipe = None
        if known and any(item.name == known.name for item in tools):
            summary += " Use call_tool with tool=" + known.name + " and its current input schema."
        elif known and loader:
            recipe = {"name": "load_internal_tool_block", "arguments": {"block": known.block, "tools": [known.name]}}
        elif loader or directory:
            recipe = ({"name": "load_internal_tool_block", "arguments": {"tools": []}} if loader else
                      {"name": "call_tool", "arguments": {"tool": directory.name, "arguments": {}}})
        if recipe:
            suffix = " Next call: " + json.dumps(recipe, ensure_ascii=False, separators=(",", ":"))
            if len(summary + suffix) <= 600:
                summary += suffix
        return reject("tool_not_visible", summary)
    if arguments is None:
        return reject("invalid_json", "Tool arguments must be a valid JSON object; no tool was executed.", schema=tool.input_schema)
    if not isinstance(arguments, dict):
        return reject("type", "Tool arguments must be an object.", schema=tool.input_schema)
    if name == "vrcforge_runtime_action":
        validation = planner_schemas.validate_planner_tool_arguments(tool.input_schema, arguments)
        if not validation.get("ok"):
            return None, {**validation, "kind": "control", "tool": name, "arguments": arguments}
        if (arguments.get("action") == "shell" and not str(arguments.get("shell_command") or "").strip()
                and (poll_args := shell_poll_arguments(arguments.get("shell_params")))):
            guidance = shell_poll_correction(
                poll_args, tools, catalog.visible_tools if catalog is not None else (), native=True, skill_policy=skill_policy,
            )
            return None, {**guidance, "kind": "control", "tool": name, "arguments": arguments}
        if (arguments.get("action") != "reply" and not arguments.get("reply")
                and not public_assistant_messages(receipt) and receipt.get("content")):
            arguments["reply"] = receipt["content"]
        if arguments.get("action") == "correct":
            targets = [item for item in tools
                       if item.name == arguments.get("tool") and item.name not in RUNTIME_DISPATCH_NAMES]
            if len(targets) != 1 or not arguments.get("correction_for_action_id"):
                return reject("invalid_correction", "Correction requires a currently visible tool and the exact failed action ID.")
            values = arguments.get("arguments")
            if not isinstance(values, dict):
                return reject("type", "Correction arguments must be an object.")
            decoded, error = model_tool_payload("call_tool", {"tool": targets[0].name, "arguments": values}, tools, catalog=scope)
            if error:
                return None, error
            return {**decoded, "correction_for_action_id": arguments["correction_for_action_id"],
                    **({"reply": arguments["reply"]} if arguments.get("reply") else {})}, None
        return arguments, None
    if (not tool.server_id and "progressDelta" in arguments
            and "progressDelta" not in tool.input_schema.get("properties", {})):
        dispatcher = next((item for item in tools if item.name == "call_tool"), None)
        if (wrapped or delta is not None or not dispatcher or "progressDelta" not in dispatcher.input_schema["properties"]
                or not planner_schemas.validate_planner_tool_arguments(PROGRESS_DELTA, arguments["progressDelta"]).get("ok")):
            return reject("progressDelta", "Use one authorized progressDelta with an existing TODO ID and status.")
        delta = arguments.pop("progressDelta")
    if delta and not any(t.runtime_name == "vrcforge_progress_update" for t in tools):
        return reject("progressDelta", "Progress changes are unavailable in the current scope.")
    advertised = tool
    if tool.mode_targets or tool.preview_parameter:
        tool, arguments = operation_target(tool, arguments)
        if tool is None:
            return reject("mode", "Choose an advertised operation mode.", schema=advertised.input_schema)
        name = tool.name
        kind = "write" if tool.write else "skill"
    validation = planner_schemas.validate_planner_tool_arguments(tool.input_schema, arguments, tool_name=tool.runtime_name)
    if not validation.get("ok"):
        if tool.runtime_name == "vrcforge_load_internal_tool_block" and any(
            issue.get("path") == "block" and issue.get("code") == "enum" for issue in validation.get("issues", [])
        ):
            validation["legalBlocks"] = list(tool.input_schema["then"]["properties"]["block"]["enum"])
            validation["summary"] = "Unknown block. Use one of legalBlocks, or omit block with tools:[] to browse roots."
        schema = dict(tool.input_schema)
        if advertised.mode_targets:
            schema["properties"] = {"mode": {"const": "apply" if tool.write else "preview"}, **schema.get("properties", {})}
            schema["required"] = ["mode", *schema.get("required", [])]
        return None, {**validation, "kind": kind, "tool": advertised.name,
                      "inputSchema": schema, "arguments": arguments}
    # Queue classification has no catalog and sees the session operation itself.
    if advertised.category == "runtime/skill" and catalog is not None:
        requested = str(arguments.get("name") or "").strip()
        matches = [skill for skill in catalog.skills
                   if skill.name == requested and skill.instruction_only and skill.enabled and skill.available
                   and not skill.disable_model_invocation]
        if len(matches) != 1 or tool_contracts.resolve_catalog_tool((*catalog.visible_tools, *catalog.routable_tools), requested):
            return reject("skill_not_available", "Choose one available Skill by its exact listed name.", path="name")
        if tool_block_reason(skill_policy, matches[0], is_write=False):
            return reject("tool_not_visible", "The active Skill policy does not allow this activation.", path="name")
        name = matches[0].name
        arguments = {"activate": True, "arguments": arguments.get("arguments") or {}}
    if tool.runtime_name == TRANSACTION:
        from backend.unity.transaction_contract import OPERATIONS

        writers = {target.runtime_name for item in tools for target in item.mode_targets or (item,) if target.write}
        for index, step in enumerate(arguments["steps"]):
            writer = OPERATIONS[step["op"]][0]
            if writer not in writers:
                return reject("tool_not_visible", f"Transaction requires the currently unavailable writer {writer}.",
                              path=f"steps[{index}].op")
    return {"action": kind, f"{kind}_tool": name, f"{kind}_params": arguments,
            **({"progressDelta": delta} if delta else {}),
            **({"checkpointChoice": checkpoint_choice} if kind == "write" and checkpoint_choice else {}),
            "reply": "" if public_assistant_messages(receipt) else receipt.get("content") or ""}, None


def control_actions(profile, observe: Mapping[str, object]) -> list[str]:
    if profile == "orchestrator" or observe.get("agentMode") == "orchestrator" or observe.get("childReadOnly") is True:
        return ["reply", "correct"]
    return ["reply", "shell", "correct", "enter_execution"]


def shell_poll_correction(arguments, visible_tools, catalog_tools, *, native, skill_policy=None):
    runtime_name = "vrcforge_shell_process"
    target = tool_contracts.resolve_catalog_tool(visible_tools, runtime_name)
    example = None
    if target is not None and not tool_block_reason(skill_policy, target):
        poll = {"action": "poll", "sessionId": arguments["sessionId"]}
        if native:
            example = {"name": "call_tool", "arguments": {"tool": target.name, "arguments": poll}}
        else:
            kind = "write" if target.write else "skill"
            example = {"action": kind, f"{kind}_tool": target.name, f"{kind}_params": poll}
        summary = "Poll the existing shell session with the advertised process tool."
    else:
        target = tool_contracts.resolve_catalog_tool(catalog_tools, runtime_name)
        loader = tool_contracts.resolve_catalog_tool(visible_tools, "vrcforge_load_internal_tool_block")
        summary = "Polling an existing shell session requires the advertised process tool."
        if (target is not None and loader is not None and not tool_block_reason(skill_policy, target)
                and not tool_block_reason(skill_policy, loader)):
            load_args = {"block": target.block, "tools": [target.name]}
            example = ({"name": "load_internal_tool_block", "arguments": load_args} if native
                       else {"action": "skill", "skill_tool": loader.name, "skill_params": load_args})
            summary = "Load the process tool first, then poll the existing shell session using the same sessionId."
    if example is not None:
        summary += " Next call: " + json.dumps(example, ensure_ascii=False, separators=(",", ":"))
    return {"summary": summary, "issues": [{
        "path": "shell_params", "code": "shell_poll_requires_process_tool",
    }]}


def project_definition_history(messages, marker, loaded, activated, available):
    """Trim host-owned fields on the request copy only. Keep tool calls and evidence paired."""
    from agent_runtime_session_state import NATIVE_RUNTIME_STATE_PREFIX, native_runtime_state_content

    available = set(available)
    current = {
        "loadedToolDefinitions": {item["name"]: item for item in loaded},
        "activatedToolDefinitions": {item["name"]: item for item in activated},
    }
    for message in messages:
        content = message.get("content")
        if not isinstance(content, str):
            continue
        if native_runtime_state_content(message):
            try:
                state = json.loads(content[len(NATIVE_RUNTIME_STATE_PREFIX):])
            except ValueError:
                continue
            names = ensure_dict(state).get("availableToolNames")
            if isinstance(names, list):
                keep = [name for name in names if isinstance(name, str) and name in available]
                if keep != names:
                    state["availableToolNames"] = keep
                    message["content"] = NATIVE_RUNTIME_STATE_PREFIX + json.dumps(state, ensure_ascii=False, separators=(",", ":"))
            continue
        host = message.get("runtimeObservation") is True and content.startswith(marker)
        if not host and message.get("role") != "tool":
            continue
        if not any(key in content for key in (*current, "sameLeafToolNames")):
            continue
        prefix = marker if host else ""
        try:
            payload = json.loads(content[len(prefix):])
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        rows = [payload] if host else payload.get("observations")
        if not isinstance(rows, list):
            continue
        changed = False
        for row in rows:
            if not isinstance(row, dict):
                continue
            for key, desired in current.items():
                definitions = row.get(key)
                if isinstance(definitions, list):
                    keep = [d for d in definitions if isinstance(d, dict) and isinstance(d.get("name"), str)
                            and desired.get(d["name"]) == d]
                    if keep != definitions:
                        row[key] = keep
                        changed = True
            matches = ensure_dict(row.get("toolSearch")).get("matches")
            for match in matches if isinstance(matches, list) else ():
                if isinstance(match, dict) and "sameLeafToolNames" in match:
                    del match["sameLeafToolNames"]
                    changed = True
        if changed:
            message["content"] = prefix + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
