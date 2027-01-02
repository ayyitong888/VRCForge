"""Bind action inputs and project Skill observations for one tool dispatch."""
from __future__ import annotations

from typing import Any

from backend.common.values import ensure_dict, summarize_text
from backend.tools.contracts import resolve_catalog_tool


def bind_shell_arguments(command, shell_step):
    """Keep executed location and options distinct from the checkpoint request."""
    action_arguments = {
        "command": command,
        "cwd": shell_step.cwd,
        "workspaceRoot": shell_step.workspace_root,
        "options": shell_step.options,
    }
    return action_arguments, {"command": command, **shell_step.options}


def bind_write_arguments(step_tool, execution_arguments, general_write_roots):
    action_arguments = dict(execution_arguments)
    argument_checkpoint_choice = None if step_tool.startswith("mcp__") else action_arguments.pop("checkpointChoice", None)
    if step_tool in {
        "vrcforge_edit_file",
        "vrcforge_write_file",
        "vrcforge_delete_path",
        "vrcforge_move_path",
        "vrcforge_apply_patch",
    }:
        action_arguments["_generalAllowedRoots"] = list(general_write_roots)
    return action_arguments, argument_checkpoint_choice


def skill_observation(dispatch, step_tool, step_payload, planned_definition, *, questions, requested_selection):
    answered_question = dispatch.reconcile_question_result(
        step_tool, step_payload, planned_definition, questions=questions, requested_selection=requested_selection,
    )
    loop_step = {
        "tool": step_tool,
        "kind": "skill",
        "status": step_payload.get("status"),
        "result": step_payload.get("result"),
        "outcome": step_payload.get("outcome"),
    }
    if answered_question or step_payload.get("pendingInteraction"):
        loop_step["ownsInteraction"] = True
    return loop_step


def activate_skill(task_loop, loop_step, step_payload, *, turn_id, steps, native_binding, result_reader_tool):
    """Keep the full Skill body for its receipt and only the projection in loop history."""
    loaded_skill = ensure_dict(step_payload.get("result"))
    name = str(loaded_skill.get("name") or loop_step["tool"])
    activation_instructions = str(loaded_skill.get("instructions") or "")
    activation_receipt_id = f"skill-activation:{turn_id}:{len(steps)}"
    source: dict[str, Any] = {"name": name, "version": loaded_skill.get("version")}
    if native_binding:
        source["receipt"] = {"tool": result_reader_tool, "arguments": {"receiptId": activation_receipt_id}}
    if loaded_skill.get("skillType") == "package" and (
        loaded_skill.get("source") == "user" or loaded_skill.get("distribution") == "bundled"
    ):
        source["file"] = "SKILL.md"
        source["read"] = {"tool": "vrcforge_read_installed_skill", "arguments": {"name": name}}
    task_loop.activate_skill_policy(
        name=name,
        scope=loaded_skill.get("description") or step_payload.get("summary"),
        allowed_tools=loaded_skill.get("allowedTools"),
        recommended_tools=loaded_skill.get("recommendedTools") or loaded_skill.get("allowedTools"),
        permission_mode=loaded_skill.get("permissionMode"),
        disallowed_tools=loaded_skill.get("disallowedTools"),
        source=source,
    )
    loop_step["skillContext"] = task_loop.planner_projection()["skillContext"]
    loop_step["result"] = {key: value for key, value in loaded_skill.items()
                           if key not in {"instructions", "supportFiles"}}
    return activation_receipt_id, activation_instructions


def record_desktop_vision(loop_step, steps, desktop_vision):
    if desktop_vision is not None:
        loop_step["desktopVision"] = desktop_vision
        steps.append(
            {
                "index": len(steps),
                "kind": "vision",
                "tool": "desktop_vision_analysis",
                "summary": summarize_text(str(desktop_vision.get("text") or desktop_vision.get("notice") or desktop_vision.get("error") or ""), 240),
                "status": desktop_vision.get("status") or "",
                "provider": desktop_vision.get("provider") or "",
                "providerLabel": desktop_vision.get("providerLabel") or "",
                "model": desktop_vision.get("model") or "",
                "source": desktop_vision.get("source") or "",
                "usage": ensure_dict(desktop_vision.get("usage")),
                "imageCount": desktop_vision.get("imageCount") or 0,
            }
        )


def knowledge_step(step, payload, arguments, progress_delta, catalog):
    """Capture the actual dispatch receipt before paging, including applied progress changes."""
    event = {**step, "result": payload.get("result"), "arguments": arguments}
    if progress_delta and ensure_dict(step.get("progressDelta")).get("applied"):
        event["progressDelta"] = {**step["progressDelta"], "progressId": progress_delta["progressId"]}
    result = ensure_dict(event["result"])
    if step["tool"] == "vrcforge_load_internal_tool_block" and result.get("ok") and result.get("selectedTools"):
        available = catalog()
        selected, definitions = [], []
        for name in result["selectedTools"]:
            tool = resolve_catalog_tool(available, name)
            selected.append(tool.runtime_name if tool and tool.runtime_name else name)
            if tool:
                selected.extend(t.runtime_name for t in tool.mode_targets)
                definitions.append(tool.description)
        event["result"] = {**result, "selectedTools": selected, "loadedDescriptions": definitions}
    if payload.get("entrypointTool"):
        event["tool"] = payload["entrypointTool"]
    return event
