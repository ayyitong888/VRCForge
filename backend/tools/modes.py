"""Model projection of explicitly paired, independently authorized operations."""
from __future__ import annotations

from dataclasses import replace

from backend.tools.contracts import PlannerTool


def mode_schema(preview, writer, *, shared_checkpoint=False):
    source = dict(preview.input_schema)
    properties = dict(source.get("properties", {}))
    modes = ["preview"]
    if writer:
        modes.append("apply")
        target = dict(writer.input_schema)
        fields = target.get("properties", {})
        extra = fields.keys() - properties.keys()
        if shared_checkpoint:
            extra.discard("checkpointChoice")
        # Identity fields required only for execution must never become
        # preview inputs. Keep shared constraints (including anyOf) intact.
        properties.update({k: v for k, v in fields.items() if k in extra})
        if extra or source.get("required") != target.get("required"):
            branches = [
                {"properties": {"mode": {"const": "preview"}, **{k: False for k in sorted(extra)}},
                 "required": source.pop("required", [])},
                {"properties": {"mode": {"const": "apply"}}, "required": target.get("required", [])},
            ]
            source["allOf"] = [*source.get("allOf", []), {"oneOf": branches}]
    source["properties"] = {"mode": {"type": "string", "enum": modes}, **properties}
    source["required"] = ["mode", *source.get("required", [])]
    return source


def model_operations(tools):
    """Combine only endpoints present in the caller's current authority."""
    previews = {t.preview_for: t for t in tools if t.preview_for}
    writers = {t.name: t for t in tools if t.write and t.name in previews}
    for tool in tools:
        if tool.name in writers:
            continue
        if not tool.preview_for:
            yield tool
            continue
        writer = writers.get(tool.preview_for)
        description = "mode=preview (read only). " + tool.description
        if writer:
            description += " mode=apply (requires approval). " + writer.description
        yield replace(writer or tool, name=tool.preview_for, description=description,
                      mode_targets=(tool, writer) if writer else (tool,),
                      input_schema=mode_schema(tool, writer))


def operation_target(tool: PlannerTool, arguments):
    if tool.preview_parameter and arguments.get(tool.preview_parameter) is True:
        return replace(tool, write=False, effect="read", batch_independent=False), arguments
    if not tool.mode_targets:
        return tool, arguments
    values = dict(arguments)
    mode = values.pop("mode", None)
    for target in tool.mode_targets:
        if mode == ("apply" if target.write else "preview"):
            return target, values
    return None, values
