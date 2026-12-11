"""Review direct visibility-off operations before they can hide a fitting problem."""
from __future__ import annotations

from animation_curve_input import expand_animation_curve_sets
from backend.common.values import ensure_dict, ensure_list


def _visibility(component, name):
    kind = str(component or "").split(",")[0].rsplit(".", 1)[-1]
    return (kind == "GameObject" and name in ("m_IsActive", "active", "activeSelf")
            or kind.endswith("Renderer") and name in ("m_Enabled", "enabled"))


def _off(value):
    return value is False or type(value) in (int, float) and value < 0.5


def _disabled_path(tool, args):
    path = (args.get("gameObjectPath") or args.get("game_object_path") or args.get("objectPath")
            or args.get("object_path") or args.get("globalObjectId") or args.get("global_object_id") or "(target)")
    if tool in ("vrcforge_set_gameobject_active", "vrcforge_toggle_scene_object"):
        if _off(args.get("active", args.get("isActive"))):
            return path
    elif tool == "vrcforge_set_property":
        name = (args.get("propertyPath") or args.get("serializedPropertyPath")
                or args.get("property_path") or args.get("serialized_property_path"))
        if _visibility(args.get("componentType") or args.get("component_type"), name) and _off(args.get("value")):
            return path
    elif tool == "vrcforge_write_animation_curve":
        expanded = expand_animation_curve_sets(args)
        for clip in ensure_list(expanded.get("clips")) or [expanded]:
            for row in ensure_list(ensure_dict(clip).get("curves")) or [clip]:
                curve = ensure_dict(row)
                if curve.get("action", expanded.get("action")) == "delete_curve":
                    continue
                if not _visibility(curve.get("componentType"), curve.get("propertyName")):
                    continue
                keys = map(ensure_dict, ensure_list(curve.get("keys")))
                if _off(curve.get("constantFloat")) or any(_off(key.get("curveValue", key.get("value"))) for key in keys):
                    return curve.get("bindingPath") or curve.get("objectPath") or expanded.get("animatorRootPath") or "(root)"
    return ""


def visibility_confirmation(tool, arguments):
    if not arguments or arguments.get("preview") is True:
        return ""
    path = _disabled_path(tool, arguments)
    if not path:
        return ""
    return (f"Explicit approval is required to hide or disable {path}. For clipping, inspect the affected "
            "mesh and matching body and clothing blendshapes first. Confirm only if the user wants this part hidden.")
