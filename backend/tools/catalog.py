"""Tool registration, visibility and descriptor projections."""
from __future__ import annotations

import json
from typing import Any

from backend.common.values import normalize_risk_level
from agent_memory_tool_contract import MEMORY_TOOL_NAMES
from backend.tools.contracts import (
    AgentTool, AgentWriteHandler, EXPOSURE_LAYER_EXECUTION, EXPOSURE_LAYER_PLANNING, normalize_exposure_layer,
)
from external_mcp_tool_blocks import EXTERNAL_MCP_TOOL_BLOCKS
from internal_tool_blocks import CONVERSATION_TOOL_NAMES
from mcp_tool_descriptor import standardize_tool_descriptor
from tool_effect import ToolEffect
from tool_usage_contract import tool_usage_description


def build_tool_payload_preview(tool: str, params: dict[str, Any]) -> str:
    return json.dumps({"tool": tool, "params": params}, ensure_ascii=False, indent=2)


EXTERNAL_AGENT_INTERNAL_TOOLS = {
    "vrcforge_agent_message",
    "vrcforge_browser",
    "vrcforge_apply_approved",
    "vrcforge_execute_approved_shell",
    "vrcforge_vision_audit_multi",
} | MEMORY_TOOL_NAMES | CONVERSATION_TOOL_NAMES


class ToolCatalog:
    def __init__(self, tools, write_handlers, block_overrides, registration_lock):
        self._tools = tools
        self._write_handlers = write_handlers
        self._external_mcp_tool_block_overrides = block_overrides
        self._registration_lock = registration_lock

    def register_external_mcp_unity_tool(self, name: str, block: str) -> None:
        """Explicitly share one already-registered Unity handler with external MCP."""

        normalized_name = str(name or "").strip()
        normalized_block = str(block or "").strip().lower()
        if normalized_block not in EXTERNAL_MCP_TOOL_BLOCKS:
            raise ValueError(f"Unknown external MCP tool block: {normalized_block or 'missing'}")
        with self._registration_lock:
            handler = self._write_handlers.get(normalized_name)
            has_write = handler is not None
            tool = self._tools.get(normalized_name)
            has_read = tool is not None and (handler is None or tool.effect is not None)
            if has_read == has_write:
                raise ValueError(
                    "External MCP sharing requires exactly one registered read tool or write handler."
                )
            self._external_mcp_tool_block_overrides[(normalized_name, has_write)] = normalized_block


def registry_tool_id(name: str) -> str:
    if name.startswith("vrcforge_"):
        name = name[len("vrcforge_") :]
    return "vrcforge." + name.replace("_", ".")


def registry_risk_for_tool(tool: AgentTool) -> str:
    if tool.advanced:
        return "advanced_write"
    if tool.write:
        return "write_request"
    if tool.category == "plan/preview":
        return "plan"
    return "read_only"


def registry_category(category: str, name: str) -> str:
    text = f"{category} {name}".lower()
    if "avatar_encryption" in text or "avatar-encryption" in text or "anti-rip" in text or "antirip" in text:
        return "avatar-encryption"
    if "optimization" in text or "optimizer" in text or "vram" in text:
        return "optimization"
    if "health" in text or "status" in text:
        return "health"
    if "project" in text or "package_manager" in text:
        return "project"
    if "unity" in text or "compile" in text or "roslyn" in text:
        return "unity"
    if "avatar" in text or "blendshape" in text or "face" in text:
        return "avatar"
    if "material" in text or "shader" in text:
        return "material"
    if "outfit" in text or "booth" in text or "unitypackage" in text:
        return "outfit"
    if "wardrobe" in text:
        return "wardrobe"
    if "modular_avatar" in text or " ma" in text:
        return "ma"
    if "vrcfury" in text:
        return "vrcfury"
    if "skill" in text:
        return "skill"
    if "checkpoint" in text or "backup" in text or "restore" in text:
        return "checkpoint"
    if "validation" in text:
        return "validation"
    if "agent" in text or "connector" in text:
        return "agent"
    if category == "plan/preview":
        return "plan"
    if category == "supervised-write":
        return "write"
    return "tool"


def registry_object_schema() -> dict[str, Any]:
    return {"type": "object", "additionalProperties": True}


def registry_fallbacks_for_tool(tool: AgentTool) -> list[str]:
    if tool.write:
        return ["vrcforge_request_apply"]
    if tool.category == "plan/preview":
        return ["manual-review"]
    return []

def serialize_tool(tool: AgentTool, input_schema: dict[str, Any], *, available: bool, model_invocable: bool) -> dict[str, Any]:
    return {
        "name": tool.name,
        "description": tool_usage_description(tool.name, tool.description, write=tool.write),
        "category": tool.category,
        "write": tool.write,
        "effect": tool.effective_effect.value,
        "effectDeclared": tool.effect is not None,
        "advanced": tool.advanced,
        "available": available,
        "requiresUserActivation": tool.requires_user_activation,
        "modelInvocable": model_invocable,
        "capabilities": list(tool.capabilities),
        "inputSchema": input_schema,
    }


def write_tool_input_schema(schema: dict[str, Any], handler: AgentWriteHandler | None) -> dict[str, Any]:
    if handler is not None and not handler.effect_declared:
        # Existing write approvals need an attested project for their checkpoint.
        schema.setdefault("properties", {}).setdefault("projectPath", {
            "type": "string", "description": "The exact Unity project root for this write.",
        })
    return schema


def tool_visibility(
    tool: AgentTool, exposure_layer: str, *, external: bool, roslyn_allowed: bool,
) -> bool | None:
    """None leaves the current browser or computer-use grant to the caller."""
    if external and tool.name in EXTERNAL_AGENT_INTERNAL_TOOLS:
        return False
    layer = normalize_exposure_layer(exposure_layer)
    if layer == EXPOSURE_LAYER_PLANNING and tool.effective_effect is ToolEffect.WRITE:
        return False
    if tool.name == "vrcforge_browser":
        return None
    if tool.name == "vrcforge_agent_desktop_action":
        return None if layer == EXPOSURE_LAYER_EXECUTION else False
    return not tool.advanced or roslyn_allowed


def write_handler_visibility(
    handler: AgentWriteHandler, tool: AgentTool | None, exposure_layer: str, *, roslyn_allowed: bool,
) -> bool | None:
    """None requires the current computer-use grant for a default write handler."""
    if normalize_exposure_layer(exposure_layer) == EXPOSURE_LAYER_PLANNING or (handler.advanced and not roslyn_allowed):
        return False
    if not handler.effect_declared and tool is not None and tool.requires_user_activation:
        return None
    return True


def serialize_write_descriptor(
    handler: AgentWriteHandler,
    block: str,
    input_schema: dict[str, Any],
    *,
    exposure_layer: str = EXPOSURE_LAYER_EXECUTION,
) -> dict[str, Any]:
    risk_level = normalize_risk_level(handler.risk_level)
    descriptor = standardize_tool_descriptor({
        "name": handler.name,
        "title": handler.name.replace("vrcforge_", "").replace("_", " ").title(),
        "description": tool_usage_description(
            handler.name,
            handler.description,
            write=True,
        ),
        "category": registry_category("supervised-write", handler.name),
        "write": True,
        "riskLevel": risk_level,
        "effectDeclared": handler.effect_declared,
        "requiresApproval": not handler.effect_declared,
        "inputSchema": input_schema,
        "outputSchema": {"type": "object", "additionalProperties": True},
        "_meta": {
            "permission": "Write",
            "toolBlock": block,
            "confirmationPolicy": "explicit" if not handler.effect_declared else "risk_based",
            "baseRiskLevel": risk_level,
            "checkpointPolicy": (
                "required_unless_user_explicitly_skips"
                if handler.pre_write_checkpoint_required
                else "handler_managed_atomic_receipt"
            ),
        },
    }, write=True, block=block, exposure_layer=exposure_layer)
    if not handler.effect_declared:
        descriptor["approval"]["mode"] = "explicit"
    fresh_readback = {
        "required": bool(handler.fresh_readback_required),
        "mustUseExactTarget": bool(handler.requires_approved_execution_context),
    }
    descriptor["freshReadback"] = fresh_readback
    metadata = dict(descriptor.get("_meta") or {})
    metadata["freshReadback"] = fresh_readback
    descriptor["_meta"] = metadata
    return descriptor
