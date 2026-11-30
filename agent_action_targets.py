"""Structured action targets shared by approval evidence and task obligations."""
from collections.abc import Mapping
from typing import Any

from execution_target import validate_execution_target


def property_assignment(tool: str, args: Mapping[str, Any]) -> dict[str, Any] | None:
    """Identify the same Unity component slot and desired value across write APIs."""
    if tool == "vrcforge_set_property":
        field = args.get("serializedPropertyPath") or args.get("propertyPath")
        component = args.get("componentType")
        if not field or not component or "value" not in args:
            return None
        value = args["value"]
    elif tool == "vrcforge_remap_skinned_mesh_bone" and args.get("preview") is not True:
        index = args.get("boneIndex")
        if type(index) is not int or index < 0 or not args.get("targetBonePath"):
            return None
        component = "UnityEngine.SkinnedMeshRenderer"
        field = f"m_Bones.Array.data[{index}]"
        value = args["targetBonePath"]
    else:
        return None
    if not args.get("gameObjectPath") or not args.get("projectPath"):
        return None
    return {**{key: args[key] for key in ("projectPath", "scenePath", "globalObjectId", "gameObjectPath")
               if args.get(key)}, "componentType": component, "componentIndex": args.get("componentIndex", 0),
            "propertyPath": field, "value": value}


def action_target(arguments: Any) -> dict[str, Any]:
    """Keep explicit selectors, without treating content or prose as a target."""
    if not isinstance(arguments, Mapping):
        return {}
    target: dict[str, Any] = {}
    for key, value in arguments.items():
        name = str(key)
        lower = name.casefold()
        if name == "executionTarget" and isinstance(value, Mapping):
            target[name] = dict(value)
        elif (lower.endswith(("path", "paths")) or lower in {
            "target", "projectroot", "objectid", "globalobjectid", "componentid", "guid",
        }):
            if isinstance(value, str) and value:
                target[name] = value.replace("\\", "/") if "path" in lower or lower == "projectroot" else value
            elif isinstance(value, list) and all(isinstance(item, str) for item in value):
                target[name] = [item.replace("\\", "/") for item in value]
    return target
