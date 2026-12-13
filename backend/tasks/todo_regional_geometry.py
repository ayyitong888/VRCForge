"""Read measured regional points and clothing layer metrics from Core receipts."""

from typing import get_args

from backend.common.values import ensure_dict, ensure_list
from unity_shared_input_schemas import BoneRegion

_BONE_REGIONS = get_args(BoneRegion)
_CLOTHING_FIT_REGIONS = {"upper_arm", "forearm", "thigh", "calf"}


def _region_parts(region):
    if not isinstance(region, str):
        return "", ""
    stem, _, side = region.rpartition("_")
    return (stem, side) if side in {"left", "right"} else (region, "")


def regional_measurement_count(result):
    measured = result.get("regionMeasuredVertexCount")
    if result.get("boneRegion") not in _BONE_REGIONS or type(measured) is not int or measured <= 0:
        return 0
    for key in ("regionVertexCount", "regionFiniteVertexCount"):
        if key in result and (type(result[key]) is not int or result[key] < measured):
            return 0
    return measured


def _covered_limb_paths(result):
    part, side = _region_parts(result.get("boneRegion"))
    if not side or part not in _CLOTHING_FIT_REGIONS:
        return set()
    avatar, body = result.get("avatarPath"), result.get("gameObjectPath")
    paths = ensure_list(result.get("limbCoveringRendererPaths"))
    if not paths or not isinstance(avatar, str) or not avatar.strip("/") or not isinstance(body, str):
        return set()
    prefix = avatar.strip("/") + "/"
    if not all(isinstance(path, str) and path.strip("/").startswith(prefix) and path.strip("/") != body.strip("/")
               for path in paths):
        return set()
    return {path.strip("/") for path in paths}


def _active_layer_pairs(fit):
    for value in ensure_list(fit.get("activeLayerPairs")):
        row = ensure_dict(value)
        paths = (row.get("innerPath"), row.get("outerPath"))
        if all(isinstance(path, str) and path.strip("/") for path in paths):
            yield tuple(path.strip("/") for path in paths), row


def covered_limb_fit_readback(result):
    """Report the available measurements for each verified clothing layer."""
    covers = _covered_limb_paths(result)
    if not covers:
        return []
    body = result["gameObjectPath"].strip("/")
    fit = ensure_dict(result.get("layerFit"))
    active = {layer.get("path", "").strip("/") for layer in map(ensure_dict, ensure_list(fit.get("declaredLayers")))
              if layer.get("active") is True and isinstance(layer.get("path"), str)}
    reports = []
    for paths, pair in _active_layer_pairs(fit):
        if paths[0] != body or body not in active or paths[1] not in covers or paths[1] not in active:
            continue
        report = {"innerPath": paths[0], "outerPath": paths[1]}
        for key in ("candidateVertexCount", "confirmedClearCount", "confirmedProtrudingCount",
                    "indeterminateCount", "maximumConfirmedDepthMm"):
            if key in pair:
                report[key] = pair[key]
        candidate, unknown = pair.get("candidateVertexCount"), pair.get("indeterminateCount")
        if type(candidate) is int and type(unknown) is int and candidate > 0 and 0 <= unknown <= candidate:
            report["indeterminateRatio"] = unknown / candidate
        reports.append(report)
    for outer in sorted(covers - {report["outerPath"] for report in reports}):
        reports.append({"innerPath": body, "outerPath": outer})
    return reports


def deformation_allows_completion(receipt):
    result = receipt["result"]
    requested = receipt["arguments"].get("boneRegion")
    return requested is None or (
        requested == result.get("boneRegion") and regional_measurement_count(result) > 0
    )
