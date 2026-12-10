"""Read scoped close-ups, wardrobe activation, author clips, and limb receipts."""

import math
from collections.abc import Mapping

from backend.common.values import ensure_dict, ensure_list
from backend.context.engram_graph import regions_in
from backend.tasks.todo_regional_geometry import matches_focus

FX_SCAN = "vrcforge_scan_fx_animator"
ANIMATION_BINDINGS = "vrcforge_scan_animation_bindings"
PARAMETER_WRITE = "vrcforge_gesture_manager_set_parameter"
PARAMETER_READ = "vrcforge_gesture_manager_status"
_LIMB_PARTS = {"upper_arm", "forearm", "thigh", "calf", "foot"}


def rows(result, *fields):
    for field in fields:
        values = result.get(field)
        if isinstance(values, (list, tuple)):
            yield from (row for row in values if isinstance(row, Mapping))


def has_verified_capture(result):
    return result.get("readbackVerified") is True and any(
        isinstance(value, str) and value.strip()
        for row in (result, *rows(result, "captures"))
        for field in ("captureId", "captureEvidenceId", "imagePath", "imageUrl")
        if (value := row.get(field))
    )


def named_paths(source: Mapping, *fields: str) -> set[str]:
    return {value.strip("/") for key in fields if isinstance(value := source.get(key), str) and value.strip()}


def _camera_point(value):
    if isinstance(value, Mapping):
        value = tuple(value.get(axis) for axis in "xyz")
    return isinstance(value, (list, tuple)) and len(value) == 3 and all(
        type(axis) is int or type(axis) is float and math.isfinite(axis) for axis in value
    )


def matches_closeup_capture(result, check, avatar, targets, *, avatar_matches, receipt_paths, require_region_framing):
    for row in [result, *rows(result, "captures")]:
        capture = ensure_dict(row.get("capture"))
        camera = ensure_dict(row.get("cameraEvidence") or capture.get("cameraEvidence"))
        if not (avatar_matches or avatar and any(path == avatar or path.startswith(avatar + "/")
                                                  for path in named_paths(camera, "targetPath"))):
            continue
        focus = row.get("focusRegion") or capture.get("focusRegion")
        framing = row.get("framingKind") or capture.get("framingKind")
        if require_region_framing and framing != "region_closeup":
            continue
        scope = row.get("captureScope") or capture.get("captureScope")
        region = check.get("region")
        renderer_focus = named_paths(row, "focusRendererPath") | named_paths(capture, "focusRendererPath")
        focus_paths = renderer_focus | named_paths(row, "rendererPath") | named_paths(camera, "targetPath")
        if (target := check.get("targetPath")) and not any(
            path == target or path.startswith(target + "/") for path in focus_paths | receipt_paths
        ):
            continue
        mode = row.get("cameraMode") or capture.get("cameraMode")
        if framing == "region_closeup":
            if renderer_focus and (renderer := check.get("rendererPath")) and renderer not in renderer_focus:
                continue
            if (region and focus and matches_focus(region, focus)
                    or not region and (focus or renderer_focus and (not targets or renderer_focus.intersection(targets)))):
                return True
            continue
        if framing == "face_closeup" and region in {"face", "head_face"}:
            return True
        if framing or focus and region and focus != region:
            continue
        if scope == "avatar" and mode != "free" and not focus:
            continue
        if focus or set(targets).intersection(focus_paths - {avatar}):
            return True
        if (scope == "face" and region in (None, "", "face", "head_face")
                or region and scope == region):
            return True
        # Older Core reports captureScope=avatar for free camera even when
        # the actual verified camera pose frames a region.
        if mode == "free" and _camera_point(camera.get("position")) and _camera_point(camera.get("target")):
            return True
    return False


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


def wardrobe_roundtrip(receipts, avatar, rejected, check, *, avatar_path, compatible_avatar, capture_tools):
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


def _authored_chest_shapes(result, default_clips, relative_renderer, shape_names):
    selection = ensure_dict(result.get("selection"))
    if selection.get("explicit") is not True or selection.get("view") != "details" or selection.get("matchStatus") != "matched":
        return
    clip_ids = {(row.get("asset_path"), row["local_id"]) for row in rows(result, "clips")
                if (row.get("asset_path"), row.get("name")) in default_clips and type(row.get("local_id")) is int}
    for binding in rows(result, "bindings"):
        prop = binding.get("property_name")
        if (not isinstance(prop, str) or not prop.startswith("blendShape.")
                or (binding.get("clip_path"), binding.get("clip_local_id")) not in clip_ids
                or binding.get("binding_kind") != "float_curve" or binding.get("type_name") != "SkinnedMeshRenderer"
                or not isinstance(binding.get("path"), str)
                or relative_renderer is not None and relative_renderer != binding["path"]):
            continue
        shape = prop.removeprefix("blendShape.")
        if not (shape in shape_names if shape_names else "chest" in regions_in(shape)):
            continue
        keys = ensure_list(binding.get("keys"))
        if (binding.get("keys_truncated") is False and keys and binding.get("keyframe_count") == len(keys)
                and all(type(value) in (int, float) and math.isfinite(value)
                        for key in keys for value in (ensure_dict(key).get("time"), ensure_dict(key).get("value")))):
            yield shape


def _fully_scoped_default_selection(receipt, default_clips, renderer, names):
    if renderer is None or not names or not default_clips:
        return False
    arguments = receipt["arguments"]
    requested_clips = set(ensure_list(arguments.get("clipPaths") or arguments.get("clip_paths")))
    if requested_clips != {path for path, _ in default_clips}:
        return False
    result = receipt["result"]
    selection, paging = ensure_dict(result.get("selection")), ensure_dict(result.get("paging"))
    if (selection.get("explicit") is not True or selection.get("view") != "details"
            or selection.get("matchStatus") not in {"matched", "no_matches"}
            or paging.get("allSelectedDetailsReturned") is not True
            or paging.get("clipOffset") != 0 or paging.get("bindingOffset") != 0
            or ensure_dict(result.get("summary")).get("scannedClipCount") != len(requested_clips)):
        return False
    scoped = {row.get("propertyName") for row in rows(selection, "selectors") if row.get("path") == renderer
              and row.get("componentType") in {"SkinnedMeshRenderer", "UnityEngine.SkinnedMeshRenderer"}}
    return {f"blendShape.{name}" for name in names} <= scoped


def chest_default_then_closeup(receipts, avatar, check, *, avatar_path, closeup):
    renderer = check.get("rendererPath", "").strip("/")
    if renderer and renderer != avatar and not renderer.startswith(avatar + "/"):
        return FX_SCAN if closeup is None else None
    relative_renderer = renderer[len(avatar):].lstrip("/") if renderer else None
    names = set(check.get("blendshapeNames") or ())
    default_clips = set()
    inspected = set()
    for receipt in receipts:
        result = receipt["result"]
        if receipt["tool"] == FX_SCAN and receipt["kind"] in {"read", "skill"}:
            if result.get("avatar_path") == avatar:
                default_clips = _default_fx_clips(result)
                inspected.clear()
        elif receipt["tool"] == ANIMATION_BINDINGS and receipt["kind"] in {"read", "skill"}:
            if not avatar_path(receipt) or avatar_path(receipt) == avatar:
                inspected.update(_authored_chest_shapes(result, default_clips, relative_renderer, names))
                if _fully_scoped_default_selection(receipt, default_clips, relative_renderer, names):
                    # A missing binding is an inspected absence. It supplies no weight value.
                    inspected.update(names)
        elif closeup is not None and inspected and names <= inspected and closeup(receipt):
            return receipt["id"]
    if closeup is None and (not inspected or not names <= inspected):
        return ANIMATION_BINDINGS if default_clips else FX_SCAN
    return None


def scoped_limb_read_is_complete(result, region, avatar):
    part, _, side = region.rpartition("_") if isinstance(region, str) else ("", "", "")
    if part not in _LIMB_PARTS or side not in {"left", "right"} or result.get("boneRegion") != region:
        return False
    body = result.get("gameObjectPath")
    if part != "foot":
        covers = result.get("limbCoveringRendererPaths")
        return isinstance(covers, list) and all(
            isinstance(path, str) and path.startswith(avatar + "/") and path != body for path in covers
        )
    foot = ensure_dict(result.get("footGeometry"))
    shoes, inactive = foot.get("footwearRendererPaths"), foot.get("inactiveFootwearRendererPaths")
    if foot.get("side") != side or not isinstance(shoes, list) or inactive != []:
        return False
    if not shoes:
        return True
    plane = ensure_dict(foot.get("referencePlane"))
    values = [ensure_dict(plane.get(vector)).get(axis) for vector in ("point", "normal") for axis in "xyz"]
    if (not all(type(value) in (int, float) and math.isfinite(value) for value in values)
            or not any(values[3:]) or type(foot.get("soleSampleCount")) is not int or foot["soleSampleCount"] <= 0
            or foot.get("soleLowestPointRelation") != "on_plane"):
        return False
    pairs = [pair for pair in rows(ensure_dict(result.get("layerFit")), "activeLayerPairs")
             if pair.get("innerPath") == body and type(pair.get("candidateVertexCount")) is int
             and pair["candidateVertexCount"] > 0]
    return all(isinstance(shoe, str) and shoe.startswith(avatar + "/")
               and any(pair.get("outerPath") == shoe for pair in pairs) for shoe in shoes)
