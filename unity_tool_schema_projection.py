"""Shared model-facing schema projection, including the exact execution identity contract."""
from __future__ import annotations

from copy import deepcopy
from typing import Any, Mapping

from backend.tools import schemas as planner_schemas
from mcp_tool_descriptor import (
    read_runtime_identity_required, write_runtime_identity_required, with_execution_target_scope_guidance,
)
from outfit_import_receipt import OUTFIT_IMPORT_PLAN_TOOL, OUTFIT_IMPORT_TOOL
from unity_read_input_schemas import UNITY_READ_TOOL_INPUT_SCHEMAS
from unity_write_input_schemas import EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS


_DESKTOP_ACTION_SCHEMA = {
    "type": "object",
    "description": (
        "The outer action selects the desktop bridge (usually computer_use); "
        "params.operation selects the bounded desktop operation."
    ),
    "required": ["action"],
    "properties": {
        "action": {
            "type": "string",
            "enum": ["computer_use", "screenshot", "annotation", "browser", "desktop_rescue"],
            "description": "Desktop bridge action. Use computer_use for params.operation calls, including real browser interaction. The browser action has no executor and returns an explicit failure.",
        },
        "params": {
            "type": "object",
            "description": (
                "For UI, list_windows first; choose inspect_window for controls/native-menu facts or window_state for an image. "
                "Use the observed screenshotId and pixel x/y in the returned visionWidth x visionHeight image space "
                "(the executor maps them back to capture pixels); xRatio/yRatio are scale-invariant alternatives. "
                "For custom-drawn Unity panels/IMGUI use ocr_screenshot. "
                "For an explicitly started Desktop Rescue task outside Unity, list_apps discovers apps."
            ),
            "properties": {
                "operation": {
                    "type": "string",
                    "enum": [
                        "list_apps", "launch_app", "list_windows", "get_window", "window_state",
                        "get_window_state", "inspect_window", "read_snapshot", "cursor_position", "screenshot", "ocr_screenshot", "ocr",
                        "focus_window", "activate_window", "move_pointer", "move", "click", "drag",
                        "drag_pointer", "scroll", "type_text", "type", "key_press", "press_key",
                        "press", "focus_element", "invoke_element", "invoke", "set_value",
                        "set_element_value", "secondary_action", "perform_secondary_action", "wait",
                        "sleep", "sequence",
                    ],
                    "description": "Foreground desktop operation within the user-authorized application.",
                },
                "windowHandle": {"type": "integer", "description": "Exact currently observed window, including popup windows."},
                "screenshotId": {"type": "string", "description": "Fresh screenshot from the same window; pixel x/y use its visionWidth x visionHeight image space."},
                "includeScreenshot": {"type": "boolean", "description": "window_state default true; images trigger vision. inspect_window default false; true permits (not guarantees) owned-popup image/OCR."},
                "includeText": {"type": "boolean", "description": "window_state accessibility text; no image + no text = metadata only."},
                "includeOcr": {"type": "boolean", "description": "window_state OCR anchors; independent of vision. No image means skipped/reported."},
            },
            "additionalProperties": True,
        },
        "prompt": {"type": "string", "description": "For Unity input, explain the exact control, intended effect and any known other effects for the approval card."},
    },
    "additionalProperties": True,
}


def _read_uses_runtime_identity(name: str) -> bool:
    """Consume descriptor policy without wrapping identity bootstrap calls."""

    return read_runtime_identity_required(name)


def _with_execution_target_schema(schema: Mapping[str, Any], *, required: bool = False, name: str = "", write: bool = False) -> dict[str, Any]:
    del required  # 一·6: external and internal callers address Unity targets directly via paths/ids without bind handles.
    projected = deepcopy(dict(schema))
    required_fields = [field for field in (projected.get("required") or []) if field != "executionTarget"]
    if "required" in projected or required_fields:
        projected["required"] = required_fields
    return with_execution_target_scope_guidance(projected, name=name, write=write)


def canonical_unity_read_tool_input_schema(tool_name: str) -> dict[str, Any]:
    """Return the one model-facing schema shared by internal and external Agents."""

    name = str(tool_name or "").strip()
    if name == "vrcforge_agent_desktop_action":
        return deepcopy(_DESKTOP_ACTION_SCHEMA)
    if name == "vrcforge_browser":
        return {
            "type": "object",
            "properties": {
                "operation": {"type": "string", "enum": ["open", "read", "click", "disconnect"]},
                "url": {"type": "string", "description": "HTTP(S) page to open. Required for open."},
                "browser": {"type": "string", "enum": ["edge", "chrome"], "description": "Optional browser for a new window."},
                "offset": {"type": "integer", "minimum": 0, "description": "For read, use nextOffset from the previous page. Omit to capture the current tab again."},
                "target": {"type": "string", "description": "Exact control ref from the current browser snapshot. Required for click."},
            },
            "required": ["operation"],
            "additionalProperties": False,
        }
    registered = UNITY_READ_TOOL_INPUT_SCHEMAS.get(name)
    if isinstance(registered, Mapping):
        # A retained checkpoint supplies its own project/restore scope, including
        # local-state recovery when no Editor is running.
        if name == "vrcforge_preview_restore_checkpoint":
            return with_execution_target_scope_guidance(registered, name=name, write=False)
        return (
            _with_execution_target_schema(registered, required=True, name=name)
            if name in {"vrcforge_get_property"} or name.startswith("vrcforge_preview_")
            else _with_execution_target_schema(registered, required=False, name=name)
            if _read_uses_runtime_identity(name) or name == OUTFIT_IMPORT_PLAN_TOOL
            else with_execution_target_scope_guidance(registered, name=name, write=False)
        )
    if name.startswith("vrcforge_preview_"):
        write_name = (
            {
                "vrcforge_preview_scene_object_prefab": "vrcforge_save_scene_object_as_prefab",
                "vrcforge_preview_component_feature": "vrcforge_create_component_feature",
                "vrcforge_preview_constraint_sources": "vrcforge_set_constraint_sources",
            }.get(name, "vrcforge_" + name.removeprefix("vrcforge_preview_"))
        )
        paired = EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS.get(write_name)
        if isinstance(paired, Mapping):
            return _with_execution_target_schema(paired, required=True, name=write_name)
    hinted = planner_schemas.planner_tool_input_schema(name)
    if hinted:
        return (
            _with_execution_target_schema(hinted, required=True, name=name)
            if name in {"vrcforge_get_property"}
            else _with_execution_target_schema(hinted, required=False, name=name)
            if _read_uses_runtime_identity(name)
            else with_execution_target_scope_guidance(hinted, name=name, write=False)
        )
    return {
        "type": "object",
        "properties": {},
        "required": [],
        "additionalProperties": True,
    }

def canonical_unity_write_tool_input_schema(tool_name: str) -> dict[str, Any]:
    """Return the one write schema shared by the internal loop and external MCP."""

    name = str(tool_name or "").strip()
    registered = EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS.get(name)
    if isinstance(registered, Mapping):
        schema = deepcopy(dict(registered))
    else:
        hinted = planner_schemas.planner_tool_input_schema(name)
        schema = deepcopy(dict(hinted)) if hinted else {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": True,
        }

    if name == "vrcforge_create_project_checkpoint":
        # This call is itself the explicit checkpoint action; automatic
        # checkpointChoice and Unity execution identity do not apply.
        return with_execution_target_scope_guidance(schema, name=name, write=True)

    properties = dict(schema.get("properties") or {})
    if name == "vrcforge_capture_screenshot" and not planner_schemas.source_chest_size_enabled():
        chest = properties["wardrobeChest"]
        chest["required"].append("blendshapeNames")
        chest["properties"]["blendshapeNames"]["description"] = "Exact chest shape names to review."
    properties["checkpointChoice"] = {
        "type": "object",
        "description": (
            "Session checkpoint switch: mode=skip disables checkpoints until the user explicitly re-enables them with mode=require. "
            "Change only on explicit user instruction and copy it into quote. Omit to retain the current session setting; new sessions default to checkpoints enabled."
        ),
        "required": ["mode", "quote"],
        "properties": {
            "mode": {"type": "string", "enum": ["skip", "require"]},
            "quote": {"type": "string", "minLength": 1},
        },
        "additionalProperties": False,
    }
    schema["properties"] = properties

    # This is part of the canonical write schema, not an external-MCP-only
    # decoration. Internal and external Agents must reason over the exact same
    # namespace lock contract even though their visible Tool projections differ.
    return _with_execution_target_schema(
        schema, required=write_runtime_identity_required(name) and name != OUTFIT_IMPORT_TOOL,
        name=name, write=True,
    )
