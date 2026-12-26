"""Bounded measurement and capture facts for one tool receipt."""

import json

from backend.common.values import ensure_dict
from credential_redaction import redact_credential_text


_DEFORMATION = "vrcforge_inspect_skinned_mesh_deformation"
_CAPTURES = {"vrcforge_capture_screenshot", "vrcforge_capture_multi_screenshot"}
_REGION = ("gameObjectPath", "componentIndex", "boneRegion")
_FRAME = ("angle", "captureScope", "focusRegion", "focusRendererPath")


def _fields(source, keys):
    row = {}
    for key in keys:
        value = source.get(key)
        if isinstance(value, str) and value:
            if len(value) <= 256:
                row[key] = redact_credential_text(value)
            else:
                row.setdefault("omittedFields", []).append(key)
        elif type(value) in (int, bool) or (key in source and value is None):
            row[key] = value
    return row


def _rows(scope, name, items, project):
    if isinstance(items, list):
        rows = []
        used = 0
        for item in items[:4]:
            row = project(ensure_dict(item))
            used += len(json.dumps(row, ensure_ascii=False))
            if used > 1600:
                break
            rows.append(row)
        scope[name] = rows
        if len(items) > len(rows):
            scope[name + "OmittedCount"] = len(items) - len(rows)


def _frame(frame):
    view = _fields(frame, _FRAME)
    view.update(_fields(ensure_dict(frame.get("cameraEvidence")), ("targetPath",)))
    view.update(_fields(ensure_dict(frame.get("preview")), ("captureId",)))
    view["status"] = "capturedOnly" if frame.get("imagePath") or frame.get("imageUrl") or view.get("captureId") else "unconfirmed"
    return view


def inspection_request(tool, args):
    if tool == _DEFORMATION:
        return _fields(args, _REGION)
    if tool not in _CAPTURES:
        return {}
    requested = _fields(args, ("avatarPath", *_FRAME))
    angles = args.get("angles")
    if isinstance(angles, list):
        requested["views"] = [_fields({"angle": angle}, ("angle",)) for angle in angles[:4]]
        if len(angles) > 4:
            requested["viewsOmittedCount"] = len(angles) - 4
    return requested


def attach_inspection_request(step, tool, arguments):
    if requested := inspection_request(tool, arguments):
        step["inspectionRequest"] = requested


def inspection_scope(step):
    tool = step.get("tool")
    if tool != _DEFORMATION and tool not in _CAPTURES:
        return None
    requested = step.get("inspectionRequest") or inspection_request(tool, ensure_dict(step.get("arguments")))
    raw = ensure_dict(step.get("result"))
    data = ensure_dict(raw.get("result")) or raw
    if tool in _CAPTURES:
        scope = {"kind": "capture", "requested": requested,
                 **_fields(data, ("completedCount", "failedCount"))}
        frames = data.get("captures")
        if not isinstance(frames, list):
            frames = [data] if data.get("readbackVerified") is True and data.get("ok") is not False else []
        _rows(scope, "views", frames, _frame)
        if not frames:
            scope["status"] = "unconfirmed"
        return scope

    observed = _fields(data, ("avatarPath", *_REGION))
    counts = _fields(data, ("regionVertexCount", "regionMeasuredVertexCount", "regionFiniteVertexCount",
                            "regionTopologyVertexCount", "regionOrphanedVertexCount", "regionReferencedFiniteVertexCount"))
    scope = {"kind": "geometry", "requested": requested, "observed": observed,
             "counts": counts, "status": "unconfirmed"}
    if requested.get("boneRegion"):
        scope["requestedBoneObserved"] = observed.get("boneRegion") == requested["boneRegion"]
    count = counts.get("regionMeasuredVertexCount")
    if not data.get("boneRegion"):
        for name in ("rest", "play", "world"):
            if isinstance(data.get(name), dict):
                counts[name] = _fields(data[name], ("vertexCount", "finiteVertexCount"))
        count = counts.get("play", {}).get("finiteVertexCount")
    if (raw.get("ok") is not False and data.get("ok", raw.get("ok")) is True and observed.get("gameObjectPath")
            and type(count) is int and count > 0 and (not data.get("boneRegion") or observed.get("boneRegion"))):
        scope["status"] = "measured"
    fit = ensure_dict(data.get("layerFit"))
    pair_keys = ("innerPath", "outerPath", "status")
    _rows(scope, "reportedLayerPairs", fit.get("activeLayerPairs"), lambda pair: _fields(
        pair, (*pair_keys, "candidateVertexCount", "confirmedClearCount", "confirmedProtrudingCount",
               "confirmedUpperProtrusionCount", "confirmedLowerProtrusionCount", "confirmedLateralProtrusionCount",
               "indeterminateCount", "indeterminateSamplesTruncated", "witnessesTruncated")))
    _rows(scope, "explicitlyUnmeasuredPairs", fit.get("unmeasuredDeclaredPairs"), lambda pair: _fields(pair, pair_keys))
    return scope
