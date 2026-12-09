"""Read exact author FX default blendshape curves for a wardrobe chest check."""

import math

from backend.common.values import ensure_dict
from backend.tasks.todo_wardrobe_evidence import ANIMATION_BINDINGS, FX_SCAN, _default_fx_clips, rows

_BINDING_LIMIT = 64
_PAGE_LIMIT = 16


def read_author_chest_defaults(read, project_root, avatar, renderer, names, *, fx_scan=None):
    """Return authored keyframes, with no inferred values for missing curves."""
    names = list(dict.fromkeys(names or ()))
    result = {
        "status": "incomplete",
        "avatarPath": avatar,
        "rendererPath": renderer,
        "controllerPath": None,
        "blendshapes": [{"name": name, "status": "incomplete", "curves": []} for name in names],
        "defaultAssignments": [],
        "comparison": {"coactiveAtTimeZero": [], "oneActiveOtherExplicitlyZero": []},
    }
    if (not project_root or not avatar or not renderer or not names or len(names) > 32
            or renderer != avatar and not renderer.startswith(avatar + "/")):
        return {**result, "reason": "缺少同一角色、准确渲染器或具体形态键范围。"}
    scan = fx_scan if fx_scan is not None else ensure_dict(read(FX_SCAN, {
        "projectPath": project_root, "avatarPath": avatar, "authorDefaultsRendererPath": renderer,
        "authorDefaultsBlendshapeNames": names,
    }))
    controller = scan.get("controller_path")
    if (scan.get("ok") is not True or scan.get("avatar_path") != avatar or not controller
            or scan.get("hasMore") is True):
        return {**result, "reason": "未能完整读取该角色的 FX 默认状态。"}
    result["controllerPath"] = controller
    if prefab := _prefab_defaults(scan, renderer, names):
        result["authorPrefabDefaults"] = prefab
    defaults = _default_fx_clips(scan)
    clip_names = dict(defaults)
    result["defaultClipPaths"] = sorted(clip_names)
    if not defaults or len(clip_names) != len(defaults):
        return {**result, "reason": "该角色的根默认状态没有可精确读取的动画片段。"}

    complete, curves = read_chest_curves(read, project_root, avatar, renderer, names, clip_names)
    _add_facts(result, curves, complete)
    if not complete:
        result["reason"] = "未能完整读取所选作者默认曲线。"
    return result


def read_chest_curves(read, project_root, avatar, renderer, names, clips):
    relative_renderer = renderer[len(avatar):].lstrip("/")
    selectors = [
        {"path": relative_renderer, "componentType": "UnityEngine.SkinnedMeshRenderer",
         "propertyName": f"blendShape.{name}"}
        for name in names or ()
    ] or [{"path": relative_renderer, "componentType": "UnityEngine.SkinnedMeshRenderer"}]
    arguments = {
        "projectPath": project_root, "clipPaths": sorted(clips),
        "bindingView": "details", "bindingSelectors": selectors, "bindingLimit": _BINDING_LIMIT,
    }
    return _read_curves(read, arguments, clips, relative_renderer, names)


def _prefab_defaults(scan, renderer, names):
    source = ensure_dict(scan.get("author_prefab_blendshape_defaults"))
    if source.get("rendererPath") != renderer or not source.get("assetPath"):
        return None
    weights = {row.get("name"): row.get("weight") for row in rows(source, "weights")}
    if set(weights) != set(names) or not all(type(weight) in (int, float) and math.isfinite(weight) for weight in weights.values()):
        return None
    return {"assetPath": source["assetPath"], "weights": weights}


def _read_curves(read, arguments, clip_names, renderer, names):
    properties = {f"blendShape.{name}": name for name in names} if names is not None else None
    curves = {}
    offsets = (0, 0, 0)
    request = arguments
    for _ in range(_PAGE_LIMIT):
        page = ensure_dict(read(ANIMATION_BINDINGS, request))
        selection = ensure_dict(page.get("selection"))
        summary, paging = ensure_dict(page.get("summary")), ensure_dict(page.get("paging"))
        if (page.get("ok") is not True or page.get("type") != "animation_bindings_selection"
                or selection.get("explicit") is not True or selection.get("view") != "details"
                or selection.get("selectors") != arguments["bindingSelectors"]
                or selection.get("matchStatus") not in {"matched", "no_matches"}
                or summary.get("totalDiscoveredClips") != len(clip_names)
                or (paging.get("clipOffset"), paging.get("bindingOffset")) != offsets[:2]):
            break
        clip_ids = {
            (clip.get("asset_path"), clip["local_id"]): clip.get("name")
            for clip in rows(page, "clips") if type(clip.get("local_id")) is int
        }
        if not all(_collect_curve(binding, clip_ids, clip_names, renderer, properties, offsets[2], curves)
                   for binding in rows(page, "bindings")):
            break
        next_request = ensure_dict(page.get("nextRequest"))
        if not next_request:
            if (paging.get("nextBindingOffset") is None and paging.get("nextClipOffset") is None
                    and page.get("hasMore") is not True
                    and (offsets != (0, 0, 0) or paging.get("allSelectedDetailsReturned") is True)
                    and all(len(keys) == count for count, keys in curves.values())):
                return True, curves
            break
        cursor = ensure_dict(next_request.get("arguments"))
        next_offsets = tuple(cursor.get(field, 0) for field in ("clipOffset", "bindingOffset", "keyOffset"))
        if (next_request.get("tool") != ANIMATION_BINDINGS
                or not all(type(offset) is int and offset >= 0 for offset in next_offsets)
                or next_offsets <= offsets):
            break
        offsets = next_offsets
        request = {**arguments, "clipOffset": offsets[0], "bindingOffset": offsets[1],
                   "keyOffset": offsets[2], "bindingLimit": 1 if offsets[2] else _BINDING_LIMIT}
    return False, curves


def _collect_curve(binding, ids, clip_names, renderer, properties, key_offset, curves):
    path, local_id = binding.get("clip_path"), binding.get("clip_local_id")
    property_name = binding.get("property_name") or ""
    if properties is None and not property_name.startswith("blendShape."):
        return True
    name = property_name.removeprefix("blendShape.") if properties is None else properties.get(property_name)
    clip = ids.get((path, local_id))
    if (not name or clip is None or clip != clip_names.get(path) or binding.get("path") != renderer
            or binding.get("type_name") != "SkinnedMeshRenderer" or binding.get("binding_kind") != "float_curve"):
        return False
    raw_keys, count = binding.get("keys"), binding.get("keyframe_count")
    if (type(count) is not int or not isinstance(raw_keys, list) or binding.get("keyOffset") != key_offset
            or key_offset + len(raw_keys) > count):
        return False
    key = (path, clip, local_id, name)
    total, keys = curves.get(key, (count, []))
    if total != count or len(keys) < key_offset:
        return False
    values = [{"time": ensure_dict(row).get("time"), "value": ensure_dict(row).get("value")} for row in raw_keys]
    if not all(type(value) in (int, float) and math.isfinite(value)
               for row in values for value in row.values()):
        return False
    overlap = min(len(keys) - key_offset, len(values))
    if keys[key_offset:key_offset + overlap] != values[:overlap]:
        return False
    curves[key] = (count, keys + values[overlap:])
    return True


def _add_facts(result, curves, complete):
    result["status"] = "observed" if complete else "incomplete"
    shape_rows = {row["name"]: row for row in result["blendshapes"]}
    assignments = {}
    for (path, clip, local_id, name), (count, keys) in curves.items():
        if len(keys) != count:
            continue
        identity = {"clipPath": path, "clipName": clip, "clipLocalId": local_id}
        shape_rows[name]["curves"].append({**identity, "keys": keys})
        assignment = assignments.setdefault((path, clip, local_id), {
            **identity, "explicitTimeZeroWeights": {}, "explicitLastKeyWeights": {},
        })
        if keys:
            assignment["explicitLastKeyWeights"][name] = keys[-1]["value"]
        if (zero := next((key for key in keys if key["time"] == 0), None)) is not None:
            assignment["explicitTimeZeroWeights"][name] = zero["value"]

    if complete:
        found = []
        for row in shape_rows.values():
            if row["curves"]:
                row["status"] = "observed"
                found.append(row["name"])
            else:
                row.update(status="not_found", note="在已完整读取的作者默认片段中没找到该键的曲线。")
        result["explicitlyDrivenBlendshapeNames"] = found
    result["defaultAssignments"] = list(assignments.values())
    comparison = result["comparison"]
    for assignment in result["defaultAssignments"]:
        weights = assignment["explicitTimeZeroWeights"]
        active = [name for name, value in weights.items() if value != 0]
        zero = [name for name, value in weights.items() if value == 0]
        if len(active) > 1:
            comparison["coactiveAtTimeZero"].append(assignment)
        if active and zero:
            comparison["oneActiveOtherExplicitlyZero"].append(assignment)
