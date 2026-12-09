"""Interpret scoped regional measurements as TODO evidence."""

import math
from collections.abc import Mapping

from backend.common.values import ensure_dict, ensure_list

_ARM_REGIONS = {"arm", "upper_arm", "forearm", "hand"}
_LEG_REGIONS = {"leg", "thigh", "calf", "foot"}
_COLLAPSED = "regional_vertices_collapsed"
_TRIANGLES_REMOVED = "regional_triangles_removed"
_ORPHANED = "regional_vertices_orphaned"
_UNMEASURABLE_SURFACE = "regional_surface_unmeasurable"
_INCOMPATIBLE_REFERENCE = "regional_reference_incompatible"
_EXCLUSIVE = "mutually_exclusive_blendshapes_active"
_UNKNOWN_WEIGHTS = "exclusive_blendshape_weights_unmeasured"
_SOLE_PLANE_CLEARANCE = "footwear_sole_reference_plane_clearance"
_SLEEVE_REGIONS = {"upper_arm_left", "upper_arm_right", "forearm_left", "forearm_right"}


def _region_parts(region):
    if not isinstance(region, str):
        return "", ""
    stem, _, side = region.rpartition("_")
    return (stem, side) if side in {"left", "right"} else (region, "")


def matches_focus(region, focus):
    if region == focus:
        return True
    part, side = _region_parts(region)
    focus_part, focus_side = _region_parts(focus)
    return (focus == "waist_hip" and part in {"waist", "hips"}
            or focus == "foot" and part == "foot"
            or (not side or side == focus_side) and (focus_part == "arm" and part in _ARM_REGIONS
                or focus_part == "leg" and part in _LEG_REGIONS))


def matches_geometry_region(region, measured):
    part, side = _region_parts(region)
    measured_part, measured_side = _region_parts(measured)
    if not part or not measured_part or side and side != measured_side:
        return False
    return (measured_part == part
            or part == "arm" and measured_part in _ARM_REGIONS
            or part == "leg" and measured_part in _LEG_REGIONS
            or part in {"waist", "hips"} and measured_part == "waist_hip")


def _usable_sample(result):
    count = result.get("regionVertexCount")
    measured = result.get("regionMeasuredVertexCount")
    collapse, scale = result.get("collapsedVertexRatio"), result.get("bakedToRestScaleRatio")
    return (type(count) is int and type(measured) is int and 0 < measured <= count
            and result.get("regionFiniteVertexCount") == count
            and type(collapse) in (int, float) and 0 <= collapse <= 1
            and type(scale) in (int, float) and math.isfinite(scale) and scale >= 0)


def _has_measured_limb_cover(result):
    part, side = _region_parts(result.get("boneRegion"))
    if not side or part not in _ARM_REGIONS | _LEG_REGIONS or part in {"arm", "leg"}:
        return False
    avatar, body = result.get("avatarPath"), result.get("gameObjectPath")
    paths = ensure_list(result.get("limbCoveringRendererPaths"))
    if not paths or not isinstance(avatar, str) or not avatar.strip("/") or not isinstance(body, str):
        return False
    prefix = avatar.strip("/") + "/"
    return all(isinstance(path, str) and path.strip("/").startswith(prefix) and path.strip("/") != body.strip("/")
               for path in paths)


def _topology_findings(result):
    reference = ensure_dict(result.get("referenceGeometry"))
    baseline = (reference.get("referenceScenePath"), reference.get("referenceGameObjectPath"))
    comparable = reference.get("comparisonStatus") == "comparable" and bool(baseline[1])
    triangle_count = reference.get("removedTriangleCount")
    paired_orphans = reference.get("newlyOrphanedVertexCount")
    paired = comparable and type(paired_orphans) is int
    return {
        _TRIANGLES_REMOVED: (baseline, triangle_count if comparable else None),
        _ORPHANED: (baseline if paired else None, paired_orphans if paired else result.get("regionOrphanedVertexCount")),
        _INCOMPATIBLE_REFERENCE: (baseline, 0 if comparable else None),
    }


def _chest_weight_observations(result):
    chest = ensure_dict(result.get("chestGeometry"))
    # Coactivation matters only inside a caller-declared exclusive group.
    names = ensure_list(chest.get("exclusiveBlendshapeNames"))
    group = tuple(sorted({name for name in names if isinstance(name, str) and name.strip()}))
    if len(group) < 2:
        return {}
    weights = {}
    for value in ensure_list(chest.get("blendshapeWeights")):
        row = ensure_dict(value)
        name, weight = row.get("name"), row.get("weight")
        if name in group and type(weight) in (int, float) and math.isfinite(weight):
            if name in weights and weights[name] != weight:
                return {(_UNKNOWN_WEIGHTS, group): True}
            weights[name] = weight
    if sum(weight > 0 for weight in weights.values()) >= 2:
        return {(_EXCLUSIVE, group): True}
    if len(weights) < len(group):
        return {(_UNKNOWN_WEIGHTS, group): True}
    return {(_EXCLUSIVE, group): False, (_UNKNOWN_WEIGHTS, group): False}


def _footwear_plane_observations(result, target_layers=()):
    if _region_parts(result.get("boneRegion"))[0] != "foot":
        return {}
    foot = ensure_dict(result.get("footGeometry"))
    inactive = ensure_list(foot.get("inactiveFootwearRendererPaths"))
    paths = tuple(sorted({path.strip("/") for path in ensure_list(foot.get("footwearRendererPaths")) + inactive
                          if isinstance(path, str) and path.strip("/")}))
    plane = ensure_dict(foot.get("referencePlane"))
    point = ensure_dict(plane.get("point"))
    normal = ensure_dict(plane.get("normal"))
    coordinates = tuple(vector.get(axis) for vector in (point, normal) for axis in "xyz")
    if (not paths or any(target not in paths for target in target_layers)
            or not all(type(value) in (int, float) and math.isfinite(value) for value in coordinates)
            or not any(coordinates[3:])):
        return {}
    samples = foot.get("soleSampleCount")
    # A raised heel is diagnostic. Only the lowest point of the supplied shoe
    # is expected to meet its reference plane.
    return {(_SOLE_PLANE_CLEARANCE, (paths, coordinates)):
            bool(inactive) or type(samples) is not int or samples <= 0 or foot.get("soleLowestPointRelation") != "on_plane"}


def _body_observations(result):
    topology = _topology_findings(result)
    observed = _chest_weight_observations(result)
    observed.update(_footwear_plane_observations(result))
    observed.update({(code, baseline): count > 0 for code, (baseline, count) in topology.items()
                     if type(count) is int and count >= 0})
    # Older Core emits a ratio without a structured finding.
    collapse = result.get("collapsedVertexRatio")
    measurable = _usable_sample(result)
    if measurable:
        observed[_UNMEASURABLE_SURFACE, None] = False
    if type(collapse) in (int, float) and 0 < collapse <= 1:
        observed[_COLLAPSED, None] = True
    elif measurable and collapse == 0:
        observed[_COLLAPSED, None] = False
    for finding in ensure_list(result.get("geometryFindings")):
        row = ensure_dict(finding)
        code = row.get("code")
        if (row.get("severity") in {"abnormal", "indeterminate"} and isinstance(code, str)
                and code and code not in {_EXCLUSIVE, _UNKNOWN_WEIGHTS}):
            observed[code, topology.get(code, (None, None))[0]] = True
    # Verified clothing makes shrink acceptable for this sample. An earlier
    # exposed limb still requires evidence from an exposed pose.
    if measurable and observed.get((_COLLAPSED, None)) is True and _has_measured_limb_cover(result):
        observed.pop((_COLLAPSED, None))
    return observed


def _layer_pairs(result, key):
    fit = ensure_dict(result.get("layerFit"))
    for value in ensure_list(fit.get(key)):
        row = ensure_dict(value)
        paths = (row.get("innerPath"), row.get("outerPath"))
        if all(isinstance(path, str) and path.strip("/") for path in paths):
            yield tuple(path.strip("/") for path in paths), row


def measured_layer_paths(result):
    return {path for key in ("activeLayerPairs", "unmeasuredDeclaredPairs")
            for paths, _ in _layer_pairs(result, key) for path in paths}


def _has_local_sleeve_advisory(result, fit, pairs):
    region = result.get("boneRegion")
    path = result.get("gameObjectPath")
    if (not isinstance(region, str) or region not in _SLEEVE_REGIONS or not isinstance(path, str)
            or not _usable_sample(result) or result["collapsedVertexRatio"] != 0
            or result["bakedToRestScaleRatio"] <= 0 or type(result.get("regionOrphanedVertexCount")) is not int
            or result["regionOrphanedVertexCount"] != 0 or fit.get("status") != "protrusion"
            or fit.get("comparesEachOuterToInner") is not False or fit.get("unmeasuredDeclaredPairs") != []
            or len(pairs) != 1 or len(ensure_list(fit.get("activeLayerPairs"))) != 1):
        return False
    paths, pair = pairs[0]
    if paths[0] != path.strip("/") or paths[0] == paths[1] or pair.get("status") != "protrusion":
        return False
    declared = [ensure_dict(layer) for layer in ensure_list(fit.get("declaredLayers"))]
    if tuple(layer.get("path") for layer in declared) != paths or any(layer.get("active") is not True for layer in declared):
        return False
    candidate, clear, protruding, unknown = (pair.get(name) for name in (
        "candidateVertexCount", "confirmedClearCount", "confirmedProtrudingCount", "indeterminateCount"))
    return (all(type(count) is int and count >= 0 for count in (candidate, clear, protruding, unknown))
            and 0 < protruding < clear and candidate == clear + protruding + unknown)


def _layer_observations(result, target_layers, *, allow_local_sleeve_advisory=False):
    fit = ensure_dict(result.get("layerFit"))
    active_pairs = list(_layer_pairs(result, "activeLayerPairs"))
    if allow_local_sleeve_advisory and _has_local_sleeve_advisory(result, fit, active_pairs):
        # Keep the raw crossing and unknown points on the evidence receipt.
        # An advisory does not clear a prior blocking layer observation.
        return {}
    observed = {}
    for paths, pair in active_pairs:
        if not target_layers.issubset(paths):
            continue
        status = pair.get("status")
        protruding = pair.get("confirmedProtrudingCount")
        indeterminate = pair.get("indeterminateCount")
        if status == "protrusion" or type(protruding) is int and protruding > 0:
            observed["layer_protrusion", paths] = True
        elif type(protruding) is int and protruding == 0 and status == "clear_in_measured_scope":
            observed["layer_protrusion", paths] = False
        if (status not in {"protrusion", "clear_in_measured_scope"}
                or type(protruding) is not int or protruding < 0
                or type(indeterminate) is not int or indeterminate != 0):
            observed["layer_indeterminate", paths] = True
        else:
            observed["layer_indeterminate", paths] = False
    for paths, _ in _layer_pairs(result, "unmeasuredDeclaredPairs"):
        if target_layers.issubset(paths):
            observed["layer_indeterminate", paths] = True
    if not target_layers and not any(observed.values()):
        if fit.get("status") in {"protrusion", "indeterminate"}:
            observed["layer_indeterminate", ()] = True
        elif fit.get("status") == "clear_in_measured_scope" and active_pairs:
            observed["layer_indeterminate", ()] = False
    return observed


def geometry_allows_acceptance(result):
    return not (any(_body_observations(result).values())
                or any(_layer_observations(result, set(), allow_local_sleeve_advisory=True).values()))


def regional_geometry_evidence(newest_first, region, targets=()):
    """Find unresolved abnormalities and usable limb reads in the current scope."""
    corrected = set()
    ready = set()
    limb_check = _region_parts(region)[0] in _ARM_REGIONS | _LEG_REGIONS
    for receipt in newest_first:
        result = receipt["result"]
        path = result["gameObjectPath"].strip("/")
        target = (path, result.get("componentIndex", 0), result["boneRegion"])
        target_layers = set(targets) - {path}
        observed = _body_observations(result) if not target_layers else _footwear_plane_observations(result, target_layers)
        observed.update(_layer_observations(
            result, target_layers, allow_local_sleeve_advisory=not target_layers and not any(observed.values())
        ))
        remaining = sorted({code for (code, scope), abnormal in observed.items()
                            if abnormal and (target, code, scope) not in corrected})
        if remaining:
            return ready, (receipt["id"], remaining)
        corrected.update((target, code, scope) for (code, scope), abnormal in observed.items() if not abnormal)
        if (limb_check and observed.get((_UNMEASURABLE_SURFACE, None)) is False
                and observed.get((_COLLAPSED, None)) is not True):
            ready.add(receipt["id"])
    return ready, None
