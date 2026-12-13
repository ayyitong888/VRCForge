"""Read wardrobe activation, author clips, and round-trip effects."""

import math
from collections.abc import Mapping
from typing import Any, TypedDict

from backend.common.values import ensure_dict, ensure_list
from backend.tools.avatar_arguments import avatar_path_argument

FX_SCAN = "vrcforge_scan_fx_animator"
ANIMATION_BINDINGS = "vrcforge_scan_animation_bindings"
PARAMETER_WRITE = "vrcforge_gesture_manager_set_parameter"
PARAMETER_READ = "vrcforge_gesture_manager_status"
BLENDSHAPE_READ = "vrcforge_scan_blendshapes"
GAMEOBJECT_READ = "vrcforge_get_gameobject"


class WardrobeCheckFields(TypedDict, total=False):
    wardrobeParameter: str
    wardrobeDefault: int | float
    wardrobeEffects: list[dict[str, Any]]
    wardrobeClipPath: str


def rows(result, *fields):
    for field in fields:
        values = result.get(field)
        if isinstance(values, (list, tuple)):
            yield from (row for row in values if isinstance(row, Mapping))


def receipt_avatar_path(receipt: Mapping[str, Any]) -> str:
    result, args = receipt["result"], receipt["arguments"]
    selected = result.get("selectedAvatar")
    return (avatar_path_argument(result) or
            (selected.strip().strip("/") if isinstance(selected, str) else avatar_path_argument(ensure_dict(selected)))
            or avatar_path_argument(args)
            or str(result.get("animatorRootPath") or args.get("animatorRootPath") or "").strip("/"))


def valid_wardrobe_effect_fields(check):
    if "wardrobeClipPath" in check and (not isinstance(check["wardrobeClipPath"], str) or not check["wardrobeClipPath"].strip()):
        return False
    if "wardrobeEffects" not in check:
        return True
    effects = check["wardrobeEffects"]
    return (isinstance(effects, list) and bool(effects) and all(
        isinstance(row, dict) and set(row) == {"key", "value"}
        and isinstance(key := row.get("key"), list) and len(key) == 3
        and all(isinstance(part, str) and part.strip() for part in key)
        and ((key[0] == "active" and type(row.get("value")) is bool)
             or (key[0] == "blendshape" and type(row.get("value")) in (int, float) and math.isfinite(row["value"])))
        for row in effects
    ))


def has_verified_capture(result):
    return result.get("readbackVerified") is True and any(
        isinstance(value, str) and value.strip()
        for row in (result, *rows(result, "captures"))
        for field in ("captureId", "captureEvidenceId", "imagePath", "imageUrl")
        if (value := row.get(field))
    )


def named_paths(source: Mapping, *fields: str) -> set[str]:
    return {value.strip("/") for key in fields if isinstance(value := source.get(key), str) and value.strip()}


def _parameter_number(value):
    return type(value) is int or type(value) is float and math.isfinite(value)


def _parameter_value(receipt, avatar, parameter, manager):
    for row in rows(receipt["result"], "managers"):
        if (row.get("avatarPath") or "").strip("/") != avatar or row.get("managerPath") != manager:
            continue
        for param in rows(row, "parameters"):
            if (param.get("name") or param.get("parameterName")) == parameter:
                return param.get("value")
    return None


def _curve_value(curve):
    keys = list(rows(curve, "keys"))
    values = [k.get("curveValue", k.get("value")) for k in keys] or [curve.get("constantFloat")]
    if all(_parameter_number(value) and value == values[0] for value in values):
        return values[0]
    return None


def wardrobe_effect_groups(receipt, avatar):
    """Keep different clips separate, including when a shared template was expanded."""
    result, arguments = receipt["result"], receipt["arguments"]
    if receipt["tool"] == "vrcforge_apply_blendshapes":
        effects = {}
        for row in rows(result, "appliedAdjustments"):
            path, name = row.get("rendererPath"), row.get("blendshapeName") or row.get("name")
            value = row.get("targetWeight")
            if isinstance(path, str) and path and isinstance(name, str) and name and _parameter_number(value):
                effects["blendshape", path.strip("/"), name] = value
        yield "", effects
        return
    if receipt["tool"] != "vrcforge_write_animation_curve" or not (
            result.get("verified") is True and result.get("persistedReadback") is True):
        return
    readback = ensure_dict(result.get("readback"))
    if isinstance(readback.get("curve"), Mapping):
        clips = [{"clipPath": result.get("clipPath") or arguments.get("clipPath"),
                  "curves": [{**result, "curve": readback["curve"]}]}]
    elif readback.get("clips"):
        clips = list(rows(readback, "clips"))
    elif readback.get("curves"):
        clips = [{**readback, "clipPath": result.get("clipPath") or arguments.get("clipPath")}]
    else:
        from animation_curve_input import expand_animation_curve_sets
        expanded = expand_animation_curve_sets(arguments)
        clips = list(rows(expanded, "clips")) or [expanded]
    for clip in clips:
        effects = {}
        for binding in list(rows(clip, "curves")) or [clip]:
            path = binding.get("bindingPath", binding.get("objectPath"))
            prop = binding.get("propertyName")
            component = str(binding.get("componentType") or "").rsplit(".", 1)[-1]
            value = _curve_value(ensure_dict(binding.get("curve")) or binding)
            if not isinstance(path, str) or not isinstance(prop, str) or value is None:
                continue
            target = "/".join(part for part in (avatar.strip("/"), path.strip("/")) if part)
            if prop == "m_IsActive" and component == "GameObject":
                effects["active", target, "activeSelf"] = value >= 0.5
            elif prop.startswith("blendShape.") and component == "SkinnedMeshRenderer":
                effects["blendshape", target, prop.removeprefix("blendShape.")] = value
        if effects:
            yield clip.get("clipPath") or "", effects


def merge_wardrobe_effects(old, check):
    # Additional writes can change one key without cancelling earlier verification obligations.
    combined = {tuple(row["key"]): row for source in (old or {}, check) for row in source.get("wardrobeEffects", ())}
    return {**check, "wardrobeEffects": list(combined.values())}


def _snapshot(window, avatar, effects, avatar_path):
    values, visibility = {}, {}
    last = None
    paths = {key[1] for key in effects}
    for receipt in window:
        origin = avatar_path(receipt)
        if origin and origin != avatar:
            continue
        result = receipt["result"]
        if receipt["tool"] == GAMEOBJECT_READ:
            path, state = result.get("gameObjectPath"), result.get("activeSelf")
            if path in paths and type(state) is bool:
                values["active", path, "activeSelf"] = state
                visibility[path] = result.get("activeInHierarchy", state)
                last = receipt["id"]
        elif receipt["tool"] == BLENDSHAPE_READ and origin == avatar:
            for row in rows(result, "blendshapes"):
                key = ("blendshape", row.get("rendererPath"), row.get("blendshapeName") or row.get("name"))
                if key in effects and _parameter_number(row.get("currentWeight")) and row.get("avatarPath", avatar) == avatar:
                    values[key] = row["currentWeight"]
                    last = receipt["id"]
    return values, visibility, last


def _activation(avatar, path, outfit):
    relative = path.removeprefix(avatar + "/")
    matches = [(len(root), state) for field, state in (("onObjects", True), ("offObjects", False))
               for raw in ensure_list(outfit.get(field)) if isinstance(raw, str)
               and (root := raw.strip("/").removeprefix(avatar + "/"))
               and (relative == root or relative.startswith(root + "/"))]
    return max(matches)[1] if matches else None


def _wardrobe_effect_roundtrip(receipts, avatar, rejected, check, avatar_path):
    effects = {tuple(row["key"]): row["value"] for row in check.get("wardrobeEffects", ())}
    if not effects:
        return None
    expected = check.get("wardrobeParameter")
    valid = [r for r in receipts if rejected.isdisjoint(r["refs"]) and not r.get("unsettled")]
    scans = [r for r in valid if r["tool"] == "vrcforge_scan_wardrobe" and avatar_path(r) == avatar]
    if not scans:
        return None
    changes = []
    for index, receipt in enumerate(valid):
        if receipt["tool"] != PARAMETER_WRITE or avatar_path(receipt) != avatar:
            continue
        row = receipt["result"]
        parameter, manager = row.get("parameterName"), row.get("managerPath")
        if not parameter or expected and parameter != expected:
            continue
        before, after = row.get("beforeValue"), row.get("afterValue")
        if (not manager or row.get("readbackVerified") is not True or not _parameter_number(before)
                or not _parameter_number(after) or before == after):
            changes.clear()
            continue
        changes.append((index, parameter, manager, before, after))
    if len(changes) < 3:
        return None
    first, away, back = changes[-3:]
    if (first[1:3] != away[1:3] or first[1:3] != back[1:3] or first[4] != away[3]
            or away[4] != back[3] or back[4] != first[4]):
        return None
    menus = [w for w in rows(scans[-1]["result"], "wardrobes") if w.get("parameterName") == first[1]]
    if len(menus) != 1 or menus[0].get("parameterDefault", menus[0].get("wardrobeDefaultValue")) != first[3]:
        return None
    outfits = list(rows(menus[0], "outfits"))
    targets = [o for o in outfits if o.get("value") == first[4]]
    others = [o for o in outfits if o.get("value") == away[4]]
    if len(targets) != 1 or len(others) != 1:
        return None
    target, other = targets[0], others[0]
    if check.get("wardrobeClipPath") and target.get("clipPath") != check["wardrobeClipPath"]:
        return None
    enter_values, entered, _ = _snapshot(valid[first[0]+1:away[0]], avatar, effects, avatar_path)
    _, left, _ = _snapshot(valid[away[0]+1:back[0]], avatar, effects, avatar_path)
    back_values, returned, evidence = _snapshot(valid[back[0]+1:], avatar, effects, avatar_path)
    for key, value in effects.items():
        path = key[1]
        if enter_values.get(key) != value or back_values.get(key) != value:
            return None
        target_state, away_state = _activation(avatar, path, target), _activation(avatar, path, other)
        if key[0] == "active":
            target_state = value
        elif target_state is None:
            # A persistent body renderer may carry a wardrobe shape without being switched off.
            if any(_activation(avatar, path, outfit) is not None for outfit in outfits):
                return None
            target_state = True
        if (entered.get(path) is not target_state or returned.get(path) is not target_state
                or type(left.get(path)) is not bool or away_state is not None and left[path] != away_state):
            return None
    return evidence


def wardrobe_roundtrip(receipts, avatar, rejected, check, *, avatar_path, compatible_avatar, capture_tools):
    if check.get("wardrobeEffects"):
        return _wardrobe_effect_roundtrip(receipts, avatar, rejected, check, avatar_path)
    expected_parameter, default = check.get("wardrobeParameter"), check.get("wardrobeDefault")
    for start in range(len(receipts) - 1, -1, -1):
        change = receipts[start]
        if change["tool"] != PARAMETER_WRITE or avatar_path(change) != avatar:
            continue
        result = change["result"]
        parameter, manager = result.get("parameterName"), result.get("managerPath")
        initial, away = result.get("beforeValue"), result.get("afterValue")
        if (not parameter or expected_parameter and parameter != expected_parameter
                or not manager or not _parameter_number(initial) or not _parameter_number(away) or initial == away
                or result.get("readbackVerified") is not True):
            continue
        away_observed = restored = False
        saw_default = default is None or initial == default
        for receipt in receipts[start + 1:]:
            if (other := avatar_path(receipt)) and other != avatar:
                continue
            if receipt["tool"] == PARAMETER_WRITE:
                row = receipt["result"]
                if row.get("parameterName") == parameter and row.get("managerPath") == manager:
                    if (restored or not _parameter_number(row.get("beforeValue")) or row["beforeValue"] != away
                            or not _parameter_number(row.get("afterValue")) or row.get("readbackVerified") is not True):
                        break
                    away = row.get("afterValue")
                    restored = away == initial
                    if restored and not away_observed:
                        break
            elif not rejected.intersection(receipt["refs"]):
                if receipt["tool"] == PARAMETER_READ:
                    value = _parameter_value(receipt, avatar, parameter, manager)
                    if not _parameter_number(value):
                        continue
                    if restored and value == initial and saw_default:
                        return receipt["id"]
                    if not restored and value == away:
                        away_observed = True
                        saw_default |= value == default
                elif (receipt["tool"] in capture_tools and compatible_avatar(avatar, receipt)
                      and has_verified_capture(receipt["result"])):
                    if restored and saw_default:
                        return receipt["id"]
                    if not restored:
                        away_observed = True
                        saw_default |= away == default
    return None


def _default_fx_clips(result):
    clips = set()
    for layer in rows(result, "layers"):
        roots = [row for row in rows(layer, "state_machines") if row.get("state_machine_path") == ""]
        if len(roots) != 1 or not (default_path := roots[0].get("default_state_path")):
            continue
        states = [state for state in rows(layer, "states") if state.get("state_path") == default_path]
        if len(states) != 1 or states[0].get("motion_type") != "AnimationClip":
            continue
        paths, name = ensure_list(states[0].get("clip_paths")), states[0].get("motion_name")
        if len(paths) == 1 and isinstance(paths[0], str) and paths[0] and isinstance(name, str) and name:
            clips.add((paths[0], name))
    return clips
