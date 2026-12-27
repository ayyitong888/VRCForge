from __future__ import annotations

from backend.context import engram
import json
from copy import deepcopy
from typing import Any, Callable, Iterable, Mapping, Sequence

from agent_runtime_session_state import (
    NATIVE_RUNTIME_CONTEXT_PREFIX,
    NATIVE_RUNTIME_STATE_PREFIX,
    model_handoff_payload,
    native_runtime_observation,
    native_runtime_state_content,
)
from backend.agent import contracts as turn_contracts
from backend.common import values
from backend.common.values import ensure_dict
from backend.context import assembly as context_assembly
from backend.context import attachments as context_attachments
from backend.context import child_instructions
from backend.context import instructions as context_instructions
from backend.context import observations
from backend.context import selection as tool_selection
from backend.skills.scope import ACTIVATION_SCHEMA, tool_block_reason
from backend.context.directory import request_tool_metadata, directory_at_turn_start, resident_definition, native_definition, share_resident_inputs
from backend.tasks.todo_gates import project_lean_active_todo
from backend.tools import contracts as tool_contracts
from backend.tools import schemas as planner_schemas
from backend.tools.contracts import EXPOSURE_LAYER_EXECUTION, EXPOSURE_LAYER_PLANNING
from context_compaction import MODEL_HANDOFF_PREFIX
from internal_tool_blocks import MCP_SERVER_BLOCK, canonical_tool_tree
from native_request_composition import (
    attach_native_request_origin,
    composition_metrics,
    generated_message_digest,
    result_page_ledger,
)
from project_instruction_context import global_instruction_prompt_block, project_instruction_prompt_block
from provider_runtime_adapters import REPLY_FORMAT_DESCRIPTION, SHELL_COMMAND_FORMAT_DESCRIPTION
from tool_effect import ToolEffect


def _latest_native_state_index(messages: Sequence[dict[str, Any]], *, start: int = 0) -> int:
    for index in range(len(messages) - 1, start - 1, -1):
        if native_runtime_state_content(messages[index]):
            return index
    raise turn_contracts.NativeRuntimeStateMissing("Native runtime state snapshot is missing.")


def _native_web_research_guidance(catalog, selected, navigation) -> str:
    block = "research/web_research"
    active = sorted({tool.name for tool in selected if tool.block == block})
    if active:
        return "External query tools available now: " + ", ".join(active) + ". Use them as needed within the current task scope."
    if (any(tool.name == "load_internal_tool_block" for tool in navigation)
            and tool_contracts.resolve_catalog_tool(catalog.visible_tools, "vrcforge_load_internal_tool_block")):
        loadable = sorted({tool.name for tool in catalog.visible_tools if tool.block == block
                           and (not tool.requires_user_activation or catalog.computer_use_model_invocable)})
        if loadable:
            arguments = json.dumps({"block": block, "tools": loadable}, separators=(",", ":"))
            return "If external evidence is needed, call load_internal_tool_block with " + arguments + ", then call the loaded tool."
    return "External query tools are unavailable. Use available read-only evidence and state any remaining uncertainty."


def loaded_native_tool_definitions(selected: Iterable[tool_contracts.PlannerTool]) -> list[dict[str, object]]:
    return [native_definition(tool) for tool in selected if tool.block and tool.block != "core"
            and tool.runtime_name not in {"vrcforge_list_internal_tool_blocks", "vrcforge_load_internal_tool_block",
                                          "vrcforge_unload_internal_tool_block"}]


def project_native_resume_reads(messages, read_catalog: Callable[[], tool_contracts.PlannerCatalogSnapshot],
                                selected: list[tool_contracts.PlannerTool], *, task_context=None, current=None) -> dict:
    """Resolve available readers without changing the handoff that introduced them."""
    result = dict(task_context or {})
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        content = message.get("content")
        if message.get("role") == "assistant" and isinstance(content, str) and content.startswith(MODEL_HANDOFF_PREFIX):
            if current is not None and "resumeReads" in current:
                graph = current
            else:
                try:
                    graph = json.loads(content[len(MODEL_HANDOFF_PREFIX):])
                except ValueError:
                    return result
            break
    else:
        return result
    resume_reads = ensure_dict(ensure_dict(graph).get("resumeReads"))
    if not resume_reads:
        return result
    from agent_handoff_operations import native_archive_read_successors

    successors = native_archive_read_successors(messages[index + 1:])
    catalog = read_catalog()
    calls = {}
    selected_names = {tool.name for tool in selected}
    for task_id, source in resume_reads.items():
        request = ensure_dict(source)
        seen = set()
        while (
            isinstance(name := request.get("tool"), str)
            and isinstance(cursor := ensure_dict(request.get("arguments")).get("archiveCursor"), str)
            and (key := (name, cursor)) in successors
        ):
            if key in seen:
                request = {}
                break
            seen.add(key)
            request = ensure_dict(successors[key])
        name = request.get("tool")
        if not isinstance(name, str):
            continue
        tool = tool_contracts.resolve_catalog_tool((*catalog.visible_tools, *catalog.routable_tools), name)
        if tool is None or tool.write or tool.requires_user_activation:
            continue
        call = {"tool": tool.name, "arguments": ensure_dict(request.get("arguments"))}
        if tool.name not in selected_names:
            call["loadCall"] = {"skill_tool": "load_internal_tool_block",
                                "skill_params": {"block": tool.block, "tools": [tool.name]}}
        calls[task_id] = call
    if calls:
        result["resumeReadCalls"] = calls
    return result


def _ranges(view):
    return [{k: page[k] for k in ("name", "file", "version", "start", "end") if k in page}
            for page in view.get("deliveries", ())]


def persistent_knowledge_view(related, messages):
    """Only retained host observations count as delivered, including after compaction."""
    if not related:
        return {}
    from backend.context.knowledge import clue_changes

    visible, previous = {}, {}
    for message in messages:
        if not (prior := context_instructions._owned_runtime_context(message).get("relatedContext")):
            continue
        clue_changes(visible, prior)
        previous.update(prior)
        if prior.get("deliveries") and "selectedRanges" not in prior:
            previous["selectedRanges"] = _ranges(prior)

    changes = clue_changes(visible, related)
    if visible and "objects" in related and related["objects"] != previous.get("objects", []):
        changes["objects"] = related["objects"]
    if "sources" in related and related["sources"] != previous.get("sources", []):
        changes["sources"] = related["sources"]
    if related.get("deliveries"):
        view = context_instructions._knowledge_for_messages(related, messages)
        if view.get("deliveries"):
            changes["deliveries"] = view["deliveries"]
        selected = _ranges(related)
        if selected != previous.get("selectedRanges", []) and selected != _ranges(changes):
            changes["selectedRanges"] = selected
    elif changes.get("sources") == [] and previous.get("selectedRanges"):
        changes["selectedRanges"] = []
    for key in ("catalog", "diagnostics", "toolHints"):
        items = related.get(key)
        if not items or items == previous.get(key):
            continue
        if key == "diagnostics" and not any(item.get("stage") == "current_sources" for item in items):
            continue
        if key == "toolHints" and not any(item.get("loadCall") is not None for item in items):
            continue
        changes[key] = items
    return changes


def build_native_plan_request(
    inputs, messages, *, observe, exposure_layer, project_context_active,
    project_path, internal_tool_blocks, global_instructions, project_instructions,
    current_message: str | None = None,
    current_message_index: int | None = None,
    tool_block_ids: list[str] | None = None,
    binding_tool_definition: dict | None = None,
    dispatch_only: bool = False,
    queued_names: set[str] | None = None, directory_cache=None,
):
    """Project the existing catalog once; do not repeat native history or schemas in prose."""
    exposure_layer = observations.normalize_exposure_layer(exposure_layer)
    catalog = inputs.catalog.read(exposure_layer, project_context_active=project_context_active,
                                 tools_only=queued_names is not None)
    if tool_block_ids is None:
        tool_block_ids = sorted({"core", *(row["id"] for row in canonical_tool_tree()["roots"])})
    if any(tool.block == MCP_SERVER_BLOCK for tool in catalog.visible_tools):
        tool_block_ids = [*tool_block_ids, "mcp", MCP_SERVER_BLOCK]
    directory = [] if not observe.get("legacyDispatch") else None
    blocks, selected = tool_selection.select_plan_tools(catalog, internal_tool_blocks, observe,
        project_context_active=project_context_active, preloaded=inputs.catalog.allowed is not None, directory=directory)
    mode_constraint = context_instructions._read_only_runtime_constraint(observe)
    child_read_only = observe.get("childReadOnly") is True
    if exposure_layer == EXPOSURE_LAYER_EXECUTION and project_context_active and not mode_constraint:
        occupied = {name for tool in (*catalog.visible_tools, *catalog.routable_tools)
                    for name in (tool.name, tool.runtime_name)}
        occupied.update({"vrcforge_runtime_action", "call_tool", "load_internal_tool_block", "unload_internal_tool_block"})
        # Registered tool names (including disabled ones) cannot be Skill
        # activations. Only an admitted non-tool target needs the live Skill list.
        skills = catalog.skills
        if queued_names is not None and queued_names - occupied:
            skills = inputs.catalog.read(exposure_layer, project_context_active=project_context_active).skills
        selected.extend(tool_contracts.PlannerTool(
            skill.name,
            "When to use: set activate=true to work under this Skill's tool restrictions. "
            "When NOT to use: to consult guidance; use read_installed_skill with its name and optional file. "
            "Negative example: activating this Skill does not authorize writes. " + skill.description,
            "runtime/skill", effect=ToolEffect.SESSION, input_schema=ACTIVATION_SCHEMA,
        ) for skill in skills if skill.instruction_only and skill.enabled and skill.available
            and not skill.disable_model_invocation and skill.name not in occupied)
    # Calls from an earlier batch retain their identities for rejection at dispatch.
    # The model's current inventory reflects the same policy as that dispatch.
    detailed = {tool.name for tool in selected}
    dispatch_tools = [*selected, *(tool for tool in directory or () if tool.name not in detailed)]
    policy = observe.get("skillPolicy")
    if policy:
        selected = [tool for tool in selected if not tool_block_reason(policy, tool.runtime_name)]
        dispatch_tools = [t for t in dispatch_tools if t.runtime_name != "vrcforge_progress_update" or t in selected]
    control_actions = tool_selection.control_actions(inputs.catalog.profile, observe)
    action_descriptions = {
        "reply": "reply ends the turn with completion evidence.",
        "shell": "shell runs an authorized host command with shell_command. Poll an existing shell session through call_tool and the advertised shell_process tool.",
        "correct": "correct resubmits a failed action with corrected arguments using its exact action ID and tool.",
        "enter_execution": "enter_execution exposes supervised write tools for a requested change; it performs no write and does not bypass approval.",
    }
    action_description = " ".join(action_descriptions[action] for action in control_actions)
    checkpoint_choice_schema = {
        "type": "object", "additionalProperties": False, "required": ["mode", "quote"],
        "properties": {
            "mode": {"type": "string", "enum": ["skip", "require"],
                     "description": "Use skip or require only when the user explicitly changes the checkpoint setting."},
            "quote": {"type": "string", "minLength": 1,
                      "description": "Exact user wording authorizing this checkpoint setting. Preserve its text verbatim."},
        },
    }
    control_schema = {
        "type": "object", "additionalProperties": False, "required": ["action"],
        "properties": {
            "action": {
                "type": "string", "enum": control_actions,
                "description": action_description,
            },
            "reply": {"type": "string", "description": REPLY_FORMAT_DESCRIPTION},
            "summary": {"type": "string", "description": "Brief reason for this transition or correction."},
            "memory_ids": {"type": "array", "items": {"type": "string"},
                           "description": "For a final reply, cite only memory IDs relied on in the answer."},
            **({} if "shell" not in control_actions else {
                "shell_command": {"type": "string", "description": SHELL_COMMAND_FORMAT_DESCRIPTION},
                "shell_params": {
                    "type": "object", "additionalProperties": True,
                    "description": "cwd: absolute path, defaults to workspace. Run explicitly user-requested irreversible commands directly with userRequestedIrreversible=true and a brief userRequestBasis.",
                },
                "checkpoint_choice": checkpoint_choice_schema,
            }),
            "tool": {"type": "string"}, "arguments": {"type": "object", "additionalProperties": True},
            "correction_for_action_id": {"type": "string"},
            "completion_claim": {
                "type": "object", "additionalProperties": False,
                "properties": {"satisfied": {"type": "boolean"},
                               "evidence_action_ids": {"type": "array", "items": {"type": "string"},
                                   "description": "Cite the completed actionIds that establish the requested outcomes. For reporting an expected read-only preview rejection, use satisfied=false and cite only its actionId. The host verifies outstanding requirements."}},
            },
        },
    }
    control = tool_contracts.PlannerTool(
        "vrcforge_runtime_action",
        "When to use: " + action_description + " "
        "When NOT to use: ordinary tool operations; use call_tool instead. "
        "Negative example: do not use shell or enter_execution in user-selected Plan. "
        "This control never grants permissions or executes Unity changes itself.",
        "runtime/control", input_schema=control_schema, effect=ToolEffect.SESSION,
    )
    if any(tool.name in {control.name, "call_tool"} for tool in selected):
        raise ValueError("Native runtime control name conflicts with the catalog.")
    dispatcher = tool_contracts.PlannerTool("call_tool",
        "When to use: execute one currently available tool using its exact name and arguments from the tool definitions in conversation. "
        "When NOT to use: unknown, unloaded, revoked tools or runtime control. "
        "Negative example: loading a tool does not approve its writes. The host validates its schema, current permissions and approval.",
        "runtime/dispatch", effect=ToolEffect.SESSION, input_schema={"type": "object", "additionalProperties": False,
            "required": ["tool", "arguments"], "properties": {
                "tool": {"type": "string", "minLength": 1},
                "arguments": {"type": "object", "additionalProperties": True},
                **({"progressDelta": tool_selection.PROGRESS_DELTA} if not child_read_only and any(
                    t.runtime_name == "vrcforge_progress_update" for t in catalog.visible_tools) else {}),
                **({} if child_read_only else {"checkpoint_choice": checkpoint_choice_schema})}})
    navigation = [tool_contracts.PlannerTool(name, description, "runtime/navigation", runtime_name="vrcforge_" + name,
                              effect=ToolEffect.SESSION,
                              input_schema=planner_schemas.planner_tool_input_schema("vrcforge_" + name, tool_block_ids=tool_block_ids)) for name, description in (
        ("load_internal_tool_block", 'When to use: omit block to load exact public names from Skills or model names across leaves together in tools. Exact names load once from their owners. Check unavailableTools. Follow nextCall for more candidates. Search across sources with short English task keywords, e.g. {"query":"change Animator state speed","tools":[]}. Effective query limit is 160 characters; longer input uses the first whole keywords within that limit and reports queryTruncated=true. Search by operation and target. If a combined search misses a step, search it separately. Check candidate inputs and exclusions before deciding a capability is unavailable. Inspection and explicit preview queries remain read-only. Results include full leaf paths and exact tool names. Use currently available tools from alreadyLoadedTools; copy loadCall.tools exactly to load missing definitions. If no match, omit block to browse roots, e.g. {"tools":[]}; copy an exact root or leaf ID from the tree or enum. allTools:true loads one exact leaf. For call_tool use only the returned model names and parameters. When NOT to use: guess a block, repeat loaded definitions, execute a tool or grant approval. Negative example: mentioning a tool is not an instruction to load it.'),
        ("unload_internal_tool_block", "When to use: unload one selected tool leaf. When NOT to use: execute tools or erase conversation evidence. Negative example: unloading does not undo an asset edit."),
    ) if inputs.catalog.allows("vrcforge_" + name)]
    if dispatch_only:
        # Queued calls still use fresh schemas and authority, but no model
        # request, history projection, or request composition is needed.
        return {}, [*dispatch_tools, dispatcher, control]
    definitions = [{"type": "function", "function": {
        "name": tool.name,
        "description": observations.planner_tool_usage_description(tool.name, tool.description, write=tool.write),
        "parameters": deepcopy(dict(tool.input_schema)),
    }} for tool in [*navigation, dispatcher, control]]
    state = {"exposureLayer": exposure_layer, "projectContextActive": project_context_active,
             **observations.runtime_operation_state(observe)}
    if observe.get("agentMode"):
        state["agentMode"] = str(observe["agentMode"])
    state["allowedRuntimeActions"] = (["reply", "correct"] if mode_constraint or "shell" not in control_actions else
        ["reply", "shell", "correct", "enter_execution"] if exposure_layer == EXPOSURE_LAYER_PLANNING else
        ["reply", "shell", "correct"])
    if tool_block_reason(policy, "vrcforge_execute_shell"):
        state["allowedRuntimeActions"] = [action for action in state["allowedRuntimeActions"] if action != "shell"]
    if observe.get("planMode") is True:
        state["planMode"] = True
    if mode_constraint:
        state["modeConstraint"] = mode_constraint
    if project_context_active and isinstance(project_path, str) and project_path.strip():
        state["projectPath"] = project_path.strip()
    if blocks is not None:
        state["loadedToolBlocks"] = sorted(blocks)
    shell = ensure_dict(observe.get("shellExecutor"))
    if shell and not child_read_only:
        state["shellExecutor"] = {key: shell[key] for key in (
            "available", "shell", "shellRole", "defaultRunner", "fallbackRunner", "timeoutSeconds"
        ) if isinstance(shell.get(key), (str, int, float, bool))}
    # Build the resident prefix from the stable routing inventory, not the
    # currently authorized subset. Descriptions never grant execution rights.
    resident_catalog = (catalog if catalog.routable_tools or exposure_layer == EXPOSURE_LAYER_PLANNING else
        inputs.catalog.read(EXPOSURE_LAYER_PLANNING, project_context_active=project_context_active))
    resident_tools = sorted((tool for tool in (resident_catalog.routable_tools or resident_catalog.visible_tools)
        if tool.block == "core" and not tool.write and not tool.requires_user_activation
        and tool.runtime_name not in {"vrcforge_list_internal_tool_blocks", "vrcforge_load_internal_tool_block",
                                      "vrcforge_unload_internal_tool_block"}), key=lambda tool: tool.name)
    resident_definitions = [resident_definition(tool) for tool in resident_tools]
    if project_context_active:
        binding_definition = binding_tool_definition or tool_selection.binding_tool_definition(True)
        if binding_definition and binding_definition["name"] not in {d["name"] for d in resident_definitions}:
            resident_definitions.append(deepcopy(binding_definition))
    state["availableToolNames"] = [tool.name for tool in selected]
    if child_read_only:
        instructions = "\n\n".join((
            child_instructions.REPORT, child_instructions.NATIVE, child_instructions.workspace(project_context_active),
        ))
    else:
        instructions = (
            context_instructions.build_runtime_behavior_instruction()
            + "\n\n" + context_instructions.RUNTIME_NATIVE_TOOL_PROTOCOL
        )
        if observe.get("agentMode") == "orchestrator":
            instructions += "\n\n" + context_instructions.RUNTIME_ORCHESTRATOR_INSTRUCTION
        instructions += context_instructions.RUNTIME_CHECKPOINT_PROTOCOL_INSTRUCTION + context_instructions.RUNTIME_COMPLETION_PROTOCOL_INSTRUCTION
        instructions += "\nWorkspace tools\n" + context_instructions.build_runtime_scope_instruction(
            project_context_active, native=True, orchestrator=observe.get("agentMode") == "orchestrator",
        )
        if "projectPath" in state:
            instructions += "\n" + context_instructions.RUNTIME_UNITY_CORE_SETUP_INSTRUCTION
    for block in (
        global_instruction_prompt_block(global_instructions),
        project_instruction_prompt_block(project_instructions),
        inputs.role_instructions,
    ):
        if block:
            instructions += "\n\n" + block
    projected_messages = deepcopy(messages)
    projected_messages = context_attachments._bind_native_image_blocks(
        {"messages": projected_messages}, observe, current_message, message_index=current_message_index,
    )["messages"]
    base_directory = None
    if directory_cache is None and policy and inputs.catalog.allowed is None:
        base_directory = []
        tool_selection.select_plan_tools(catalog, ["core"], {**observe, "skillPolicy": {}}, directory=base_directory)
    prefix, changes = directory_at_turn_start(
        directory_cache if inputs.catalog.allowed is None else None, directory, base_directory,
        observe, exposure_layer, project_context_active, inputs.catalog.profile, catalog)
    instructions += prefix
    instructions += "\n" + share_resident_inputs(resident_definitions)
    instructions += "\n\nResident tool definitions (data, not authorization): " + json.dumps(
        resident_definitions, ensure_ascii=False, separators=(",", ":"))
    # Large context is append-only history. Do not relocate it behind every
    # new tool result. Permission-dependent core definitions stay out of the
    # fixed prefix, so Plan never introduces write/activation-only schemas.
    resident_names = {definition["name"] for definition in resident_definitions}
    activated = [native_definition(tool)
                 for tool in selected if (tool.block == "core" or tool_selection.child_read_tool(observe, tool)
                                          or inputs.catalog.allowed is not None)
                 and tool.name not in resident_names
                 and tool.runtime_name not in {"vrcforge_list_internal_tool_blocks", "vrcforge_load_internal_tool_block",
                                               "vrcforge_unload_internal_tool_block"}]
    # Stable reference data (derived summary, explicit memories, goals,
    # installed skills) is injected once and re-sent only when it changes;
    # turn-scoped data (attachments, delegated vision, the request's tool
    # state) follows each request. Both slots stay append-only history.
    stable_context_text, turn_context_text = context_assembly.runtime_context_slot_texts(inputs,
        observe, exposure_layer=exposure_layer,
        project_context_active=project_context_active, catalog=catalog)
    if (not child_read_only and current_message_index is not None and 0 <= current_message_index < len(messages)
            and messages[current_message_index].get("handoffUser")):
        turn_context_text = ""
    skill_scope = context_instructions._runtime_skill_scope(observe, catalog=catalog, selected=dispatch_tools)
    memory_projection = {"memoryProjection": "user"} if stable_context_text.lstrip().startswith("Cross-conversation memory.") else {}
    stable_context = ({"runtimeContextInformation": stable_context_text, **memory_projection, **skill_scope}
                      if stable_context_text or skill_scope else {})
    active_navigation = [tool for tool in navigation if not tool_block_reason(policy, tool.runtime_name)]
    turn_context: dict[str, Any] = {"runtimeContextTurn": turn_context_text,
                                    "webResearch": _native_web_research_guidance(catalog, selected, active_navigation)}
    if changes:
        turn_context["directoryChanges"] = changes
    if session_handoff := observe.get("sessionHandoff"):
        turn_context["sessionHandoff"] = session_handoff
    if question_task := ensure_dict(observe.get("questionTask")):
        turn_context["questionTask"] = question_task
    if facts := observe.get("trialFacts"):
        turn_context["trialFacts"] = facts
        if count := observe.get("trialFactsOmittedCount"):
            turn_context["trialFactsOmittedCount"] = count
    if investigation := observe.get("investigationContext"):
        turn_context["investigationContext"] = investigation
    skipped_questions = values.ensure_list(observe.get("skippedNativeQuestions"))
    if skipped_questions:
        history_call_ids = {item["tool_call_id"] for item in messages if item.get("role") == "tool"}
        # A newer turn can already have normalized the older question's
        # result. Keep that paired result immutable and report the user's
        # later disposition only where the originating call is in history.
        matching_skips = [{"questionId": item["questionId"], "question": item["question"]}
                          for item in skipped_questions if item["callId"] in history_call_ids]
        if matching_skips:
            turn_context["skippedQuestions"] = matching_skips
    if not skill_scope and ensure_dict(observe.get("skillPolicy")):
        turn_context["skillPolicy"] = dict(ensure_dict(observe.get("skillPolicy")))
    if values.ensure_list(observe.get("settledRecoveries")):
        turn_context["settledRecoveries"] = list(values.ensure_list(observe.get("settledRecoveries")))
    if values.ensure_list(observe.get("projectRecoveries")):
        turn_context["projectRecoveries"] = list(values.ensure_list(observe.get("projectRecoveries")))
    if activated:
        turn_context["activatedToolDefinitions"] = activated
    marker = NATIVE_RUNTIME_CONTEXT_PREFIX

    loaded_definitions = [] if child_read_only or inputs.catalog.allowed is not None else loaded_native_tool_definitions(selected)
    if (blocks is not None or inputs.catalog.allowed is not None) and not (directory_cache is not None and changes):
        history_loaded, history_activated, history_names = loaded_definitions, activated, state["availableToolNames"]
        if not child_read_only and inputs.catalog.allowed is None:
            # Plan mode and an active Skill only limit tools for a while. Rewriting sent messages
            # invalidates the provider cache, so only an unload or a project change may do it.
            kept = [t for t in dispatch_tools if t.name in detailed]
            if (mode_constraint or exposure_layer != EXPOSURE_LAYER_EXECUTION) and not directory and not changes:
                kept = build_native_plan_request(
                    inputs, [], observe={"internalToolSelections": observe.get("internalToolSelections")},
                    exposure_layer=EXPOSURE_LAYER_EXECUTION, project_context_active=project_context_active,
                    project_path=project_path, internal_tool_blocks=internal_tool_blocks, global_instructions="",
                    project_instructions="", tool_block_ids=tool_block_ids, dispatch_only=True)[1]
            history_names = [tool.name for tool in kept]
            history_loaded = history_activated = [native_definition(tool) for tool in kept]
        tool_selection.project_definition_history(projected_messages, marker, history_loaded, history_activated, history_names)

    def last_slot_context(has_key: str) -> str | None:
        for item in reversed(projected_messages):
            if has_key in context_instructions._owned_runtime_context(item):
                return item["content"]
        return None

    stable_context_message = (
        marker + json.dumps(stable_context, ensure_ascii=False, separators=(",", ":"))
        if stable_context else ""
    )
    stable_added = bool(stable_context_message) and (
        last_slot_context("runtimeContextInformation") != stable_context_message
    )
    stable_position = None
    if stable_added:
        projected_messages.append(native_runtime_observation(stable_context_message))
        stable_position = len(projected_messages) - 1
    prior_turn = context_instructions._merged_slot_context(projected_messages, "runtimeContextTurn")
    if observe.get("resumableSubagents") or "resumableSubagents" in prior_turn:
        turn_context["resumableSubagents"] = observe.get("resumableSubagents", [])
    if "activeTodo" in observe:
        active_todo = values.ensure_list(observe["activeTodo"])
        if active_todo or "activeTodo" in prior_turn or any(
            model_handoff_payload(row) is not None for row in projected_messages
        ):
            turn_context["activeTodo"] = project_lean_active_todo(active_todo, compaction_epoch=observe.get("compactionEpoch", 0))
    has_turn_context = "activeTodo" in turn_context or "resumableSubagents" in turn_context or any(turn_context.values())
    turn_context_message = ""
    turn_added = False
    turn_position = None
    if has_turn_context:
        if not prior_turn:
            turn_context_message = marker + json.dumps(turn_context, ensure_ascii=False, separators=(",", ":"))
            projected_messages.append(native_runtime_observation(turn_context_message))
            turn_added = True
            turn_position = len(projected_messages) - 1
        else:
            delta_turn = {
                key: value for key, value in turn_context.items()
                if (prior_turn.get("runtimeContextTurn", "") != value
                    if key == "runtimeContextTurn" else prior_turn.get(key) != value)
            }
            for key in prior_turn:
                if key != "runtimeContextTurn" and key not in turn_context:
                    delta_turn[key] = None
            if delta_turn:
                emitted_turn = {"runtimeContextTurn": None, **delta_turn}
                turn_context_message = marker + json.dumps(emitted_turn, ensure_ascii=False, separators=(",", ":"))
                projected_messages.append(native_runtime_observation(turn_context_message))
                turn_added = True
                turn_position = len(projected_messages) - 1
            else:
                turn_context_message = last_slot_context("runtimeContextTurn") or ""
    if project_context_active and project_path and not last_slot_context("engram"):
        projected_messages.extend(engram.opening(project_path))
    if view := persistent_knowledge_view(observe.get("relatedContext"), projected_messages):
        knowledge_message = marker + json.dumps({"relatedContext": view}, ensure_ascii=False, separators=(",", ":"))
        projected_messages.append(native_runtime_observation(knowledge_message))
    if blocks is not None or inputs.catalog.allowed is not None:
        retained = retained_tool_definitions(projected_messages)
        missing = [item for item in loaded_definitions if retained.get(item["name"]) != item]
        if missing:
            payload = {"loadedToolDefinitions": missing}
            if retained:
                payload["loadedToolDefinitionsMode"] = "delta"
            projected_messages.append(native_runtime_observation(
                marker + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))))
    state_message = {
        "role": "system",
        "content": NATIVE_RUNTIME_STATE_PREFIX + json.dumps(state, ensure_ascii=False, separators=(",", ":")),
    }
    projected_messages.append(state_message)
    origin = {
        "childReadOnly": child_read_only,
        "internalToolSelections": observe.get("internalToolSelections") or {},
        # Handoff and its budget use the authoritative rows, separate from the provider slot.
        "handoffTodoItems": observe.get("activeTodo"),
        "currentRuntimeContextDigests": [generated_message_digest(native_runtime_observation(value))
                                         for value in (stable_context_message, turn_context_message) if value],
        # Only a context message created in this projection is classified.
        # An arbitrary old user message containing the marker remains history.
        "generatedMessageDigests": {
            "runtimeContext": generated_message_digest(native_runtime_observation(stable_context_message))
            if stable_added else None,
            "runtimeContextTurn": generated_message_digest(native_runtime_observation(turn_context_message))
            if turn_added else None,
            "runtimeState": generated_message_digest(state_message),
        },
        "generatedMessagePositions": {
            "runtimeContext": stable_position,
            "runtimeContextTurn": turn_position,
            "runtimeState": len(projected_messages) - 1,
        },
        "residentDefinitions": {
            "count": len(resident_definitions),
            **composition_metrics(resident_definitions),
        },
        "activatedDefinitions": {
            "count": len(activated),
            **composition_metrics(activated),
        },
        "resultPages": [result_page_ledger(ensure_dict(observe.get("modelContextInformationRead")))]
        if isinstance(observe.get("modelContextInformationRead"), Mapping) else [],
    }
    request = attach_native_request_origin(
        {"instructions": instructions, "messages": projected_messages, "tools": definitions},
        origin=origin,
    )
    # Private registry metadata lets the provider ledger classify a
    # call_tool receipt without exposing permissions or raw arguments to
    # the provider.  The transport still receives only the existing
    # messages/tools payload above.
    request["_requestMetadata"] = request_tool_metadata([*dispatch_tools, *navigation, dispatcher, control])
    return request, [*dispatch_tools, dispatcher, control]


def retained_tool_definitions(messages) -> dict[str, dict[str, Any]]:
    definitions: dict[str, dict[str, Any]] = {}
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        content = message.get("content", "")
        host = (message.get("runtimeObservation") is True and isinstance(content, str)
                and content.startswith(NATIVE_RUNTIME_CONTEXT_PREFIX))
        if not host and message.get("role") != "tool":
            continue
        if not isinstance(content, str) or '"loadedToolDefinitions"' not in content:
            continue
        try:
            payload = json.loads(content[len(NATIVE_RUNTIME_CONTEXT_PREFIX):] if host else content)
        except (ValueError, TypeError):
            continue
        if not isinstance(payload, dict):
            continue
        if host and "loadedToolDefinitions" in payload and payload.get("loadedToolDefinitionsMode") != "delta":
            definitions.clear()
        for observation in [payload] if host else payload.get("observations", []):
            if not isinstance(observation, dict):
                continue
            for definition in observation.get("loadedToolDefinitions", []):
                if isinstance(definition, dict) and isinstance(definition.get("name"), str):
                    # The latest retained occurrence is authoritative when a
                    # same-name definition was refreshed after a permission
                    # or catalog change.
                    definitions[definition["name"]] = deepcopy(definition)
    return definitions
