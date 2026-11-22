"""Shared tool effects, independent of the approval route for a known tool."""
from enum import Enum
from typing import Any, Mapping


class ToolEffect(str, Enum):
    READ = "read"
    SESSION = "session"
    WRITE = "write"


def declared_tool_effect(effect: ToolEffect | str | None, write: bool | None) -> ToolEffect | None:
    if write is not None and not isinstance(write, bool):
        raise ValueError("A write declaration must be a boolean.")
    if effect is None:
        if write is None:
            return None
        return ToolEffect.WRITE if write else ToolEffect.READ
    effect = ToolEffect(effect)
    if write is True and effect is not ToolEffect.WRITE:
        raise ValueError("An approved write route must declare a write effect.")
    return effect


def descriptor_tool_effect(tool: Mapping[str, Any]) -> ToolEffect:
    """Use explicit descriptor metadata only, with write as the fallback."""
    metadata = tool.get("_meta")
    metadata = metadata if isinstance(metadata, Mapping) else {}
    permissions = {
        str(tool.get("permission") or "").strip().casefold(),
        str(metadata.get("permission") or "").strip().casefold(),
    }
    if tool.get("effectDeclared") is False or metadata.get("effectDeclared") is False:
        return ToolEffect.WRITE
    if tool.get("write") is True or tool.get("requiresApproval") is True or permissions & {"write", "requiresapproval"}:
        return ToolEffect.WRITE
    declared_effects = [source["effect"] for source in (tool, metadata) if "effect" in source]
    if declared_effects:
        try:
            effects = {ToolEffect(value) for value in declared_effects}
        except (TypeError, ValueError):
            return ToolEffect.WRITE
        return effects.pop() if len(effects) == 1 else ToolEffect.WRITE
    if "session" in permissions:
        return ToolEffect.SESSION
    if tool.get("write") is False or "readonly" in permissions:
        return ToolEffect.READ
    return ToolEffect.WRITE
