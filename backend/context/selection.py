from __future__ import annotations

import json
from typing import Mapping

from agent_task_loop import CONVERSATION_HANDOFF_TOOLS, SUB_AGENT_TASK_TOOLS
from backend.common.values import _unique_model_json_object, ensure_dict
from backend.context import instructions as context_instructions
from backend.tools import contracts as tool_contracts
from backend.tools import schemas as planner_schemas
from internal_tool_blocks import MCP_SERVER_BLOCK
from provider_runtime_adapters import shell_poll_arguments
from responses_native_protocol import public_assistant_messages
from tool_effect import ToolEffect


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


def select_plan_tools(catalog, internal_tool_blocks, observe, *, project_context_active=False, preloaded=False):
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
    for tool in catalog.visible_tools:
        if tool.runtime_name == "vrcforge_list_internal_tool_blocks" and any(
            candidate.runtime_name == "vrcforge_load_internal_tool_block" for candidate in catalog.visible_tools
        ):
            continue
        if read_only and (tool.effective_effect is ToolEffect.WRITE or tool.runtime_name in CONVERSATION_HANDOFF_TOOLS):
            continue
        if observe.get("childReadOnly") is True and tool.runtime_name in SUB_AGENT_TASK_TOOLS:
            continue
        if selected_blocks is not None and tool.block not in selected_blocks:
            continue
        selection = selections.get(tool.block)
        # Even allTools records an exact list. Never include newly connected
        # servers implicitly, including in unrestricted child reads.
        if tool.block == MCP_SERVER_BLOCK and not preloaded and not isinstance(selection, list):
            continue
        if tool.block != "core" and isinstance(selection, list) and tool.name not in selection:
            continue
        if tool.requires_user_activation and not catalog.computer_use_model_invocable:
            continue
        selected.append(tool)
    return selected_blocks, selected


def binding_tool_definition(project_context_active: bool) -> dict | None:
    del project_context_active
    return None


def model_tool_payload(name, raw, tools, *, catalog=None, receipt=None):
    receipt = receipt or {}
    exact_matches = [tool for tool in tools if tool.name == name]
    tool = exact_matches[0] if len(exact_matches) == 1 else None
    kind = "control" if name == "vrcforge_runtime_action" else "write" if tool and tool.write else "skill"
    checkpoint_choice = None
    try:
        arguments = (raw.copy() if isinstance(raw, dict) and not receipt else
                     json.loads(raw, object_pairs_hook=_unique_model_json_object) if isinstance(raw, str) else None)
    except (ValueError, RecursionError):
        arguments = None

    def reject(code, summary):
        return None, {"kind": kind, "tool": name, "arguments": raw, "summary": summary,
                      "issues": [{"path": "arguments", "code": code}]}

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
            return None, {**validation, "kind": "skill", "tool": name, "arguments": envelope}
        raw_choice = envelope.get("checkpoint_choice")
        if (isinstance(raw_choice, dict) and raw_choice.get("mode") in {"skip", "require"}
                and isinstance(raw_choice.get("quote"), str) and raw_choice["quote"].strip()):
            checkpoint_choice = {"mode": raw_choice["mode"], "quote": raw_choice["quote"]}
        name = envelope["tool"]
        arguments = envelope["arguments"]
        matches = [item for item in tools if item.name == name and item.name not in {"call_tool", "vrcforge_runtime_action"}]
        tool = matches[0] if len(matches) == 1 else None
        kind = "write" if tool and tool.write else "skill"
    elif name in {"load_internal_tool_block", "unload_internal_tool_block"}:
        # Fixed navigation names resolve only to their exact authorized owner.
        matches = [item for item in tools if item.runtime_name == "vrcforge_" + name]
        tool = matches[0] if len(matches) == 1 else None
        if tool is not None:
            name = tool.name
    if tool is None:
        # Recovery is advice only. Never execute aliases or load a block
        # without a subsequent, exactly advertised native call.
        available = list(tools) if catalog is None else [
            item for item in catalog.visible_tools
            if not item.requires_user_activation or catalog.computer_use_model_invocable
        ]
        known = tool_contracts.resolve_catalog_tool(available, name)
        if known and sum(item.name == known.name for item in available) != 1:
            known = None
        def advertised_owner(runtime_name):
            matches = [item for item in tools if item.runtime_name == runtime_name]
            return matches[0] if len(matches) == 1 else None
        directory = advertised_owner("vrcforge_list_internal_tool_blocks")
        loader = advertised_owner("vrcforge_load_internal_tool_block")
        summary = "This exact tool name is not advertised; no tool was executed."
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
        return reject("invalid_json", "Tool arguments must be a valid JSON object; no tool was executed.")
    if not isinstance(arguments, dict):
        return reject("type", "Tool arguments must be an object.")
    if name == "vrcforge_runtime_action":
        validation = planner_schemas.validate_planner_tool_arguments(tool.input_schema, arguments)
        if not validation.get("ok"):
            return None, {**validation, "kind": "control", "tool": name, "arguments": arguments}
        if (arguments.get("action") == "shell" and not str(arguments.get("shell_command") or "").strip()
                and (poll_args := shell_poll_arguments(arguments.get("shell_params")))):
            guidance = shell_poll_correction(
                poll_args, tools, catalog.visible_tools if catalog is not None else (), native=True,
            )
            return None, {**guidance, "kind": "control", "tool": name, "arguments": arguments}
        if (arguments.get("action") != "reply" and not arguments.get("reply")
                and not public_assistant_messages(receipt) and receipt.get("content")):
            arguments["reply"] = receipt["content"]
        if arguments.get("action") == "correct":
            targets = [item for item in tools
                       if item.name == arguments.get("tool") and item.name not in {name, "call_tool"}]
            if len(targets) != 1 or not arguments.get("correction_for_action_id"):
                return reject("invalid_correction", "Correction requires a currently visible tool and the exact failed action ID.")
            target = targets[0]
            kind = "write" if target.write else "skill"
            return {"action": kind, f"{kind}_tool": target.name,
                    f"{kind}_params": arguments.get("arguments"),
                    "correction_for_action_id": arguments["correction_for_action_id"],
                    **({"reply": arguments["reply"]} if arguments.get("reply") else {})}, None
        return arguments, None
    validation = planner_schemas.validate_planner_tool_arguments(tool.input_schema, arguments, tool_name=tool.runtime_name)
    if not validation.get("ok"):
        if tool.runtime_name == "vrcforge_load_internal_tool_block" and any(
            issue.get("path") == "block" and issue.get("code") == "enum" for issue in validation.get("issues", [])
        ):
            validation["legalBlocks"] = list(tool.input_schema["then"]["properties"]["block"]["enum"])
            validation["summary"] = "Unknown block. Use one of legalBlocks, or omit block with tools:[] to browse roots."
        return None, {**validation, "kind": kind, "tool": name, "arguments": arguments}
    return {"action": kind, f"{kind}_tool": name, f"{kind}_params": arguments,
            **({"checkpointChoice": checkpoint_choice} if kind == "write" and checkpoint_choice else {}),
            "reply": "" if public_assistant_messages(receipt) else receipt.get("content") or ""}, None


def control_actions(profile, observe: Mapping[str, object]) -> list[str]:
    if profile == "orchestrator" or observe.get("agentMode") == "orchestrator" or observe.get("childReadOnly") is True:
        return ["reply", "correct"]
    return ["reply", "shell", "correct", "enter_execution"]


def shell_poll_correction(arguments, visible_tools, catalog_tools, *, native):
    runtime_name = "vrcforge_shell_process"
    target = tool_contracts.resolve_catalog_tool(visible_tools, runtime_name)
    example = None
    if target is not None:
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
        if target is not None and loader is not None:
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
