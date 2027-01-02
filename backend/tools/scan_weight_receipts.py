"""Bound the static weight evidence carried in the first public scan receipt."""

import json
from collections.abc import Mapping
import math

from planner_structured_tool_evidence import project_structured_tool_evidence
from backend.tools.avatar_arguments import observed_avatar_identity


INLINE_ACTIVE_SHAPE_LIMIT = 24
FX_DRIVER_CACHE_BYTES = 12_000


def _pick(row, keys):
    return {key: row[key] for key in keys if key in row}


def active_blendshape_projection(source, *, fx_clip_drivers=(), sanitize=None):
    rows = source.get("blendshapes", []) if isinstance(source, Mapping) else []
    if not isinstance(rows, list):
        return [], 0
    ranked = []
    total = 0
    for position, target in enumerate(rows):
        if not isinstance(target, Mapping):
            continue
        weight = target.get("currentWeight")
        if isinstance(weight, bool):
            continue
        try:
            weight = float(weight)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(weight) or weight <= 0:
            continue
        total += 1
        name = target.get("blendshapeName") or target.get("name")
        renderer = target.get("rendererPath") or source.get("rendererPath")
        if not name:
            continue
        row = {"rendererPath": renderer, "blendshapeName": name, "currentWeight": target.get("currentWeight")}
        if sanitize is not None:
            projected = project_structured_tool_evidence([row], sanitize_text=sanitize, mode="runtimecomplete")
            if projected["truncated"] or projected["redactedFields"] or projected["data"] != [row]:
                continue
        ranked.append((weight, position, row))
    ranked.sort(key=lambda item: (-item[0], item[1]))
    drivers = fx_clip_drivers if isinstance(fx_clip_drivers, list) else []
    for _, _, row in ranked[:INLINE_ACTIVE_SHAPE_LIMIT]:
        indices = sorted({driver.get("sourceIndex") for driver in drivers
            if isinstance(driver, Mapping)
            and driver.get("rendererPath") == row.get("rendererPath")
            and driver.get("blendshapeName") == row.get("blendshapeName")
            and type(driver.get("sourceIndex")) is int and driver["sourceIndex"] >= 0})
        if indices:
            row["fxClipSourceIndices"] = indices
    return [row for _, _, row in ranked[:INLINE_ACTIVE_SHAPE_LIMIT]], total


def active_blendshape_highlights(source, *, fx_clip_drivers=(), sanitize=None):
    return active_blendshape_projection(source, fx_clip_drivers=fx_clip_drivers, sanitize=sanitize)[0]


def compact_fx_driver_source(step, result):
    result_read = step.get("resultRead")
    result_read = result_read if isinstance(result_read, Mapping) else {}
    source = {"resultRef": result_read.get("resultRef"), "actionId": step.get("actionId"),
              "complete": result.get("driverScanComplete") is True, "drivers": []}
    size = len(json.dumps(source, ensure_ascii=False, separators=(",", ":")).encode())
    for driver in result.get("fxClipDrivers", ()):
        if not isinstance(driver, Mapping):
            continue
        row = _pick(driver, ("rendererPath", "blendshapeName", "sourceIndex"))
        row_size = len(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode()) + 1
        if size + row_size > FX_DRIVER_CACHE_BYTES:
            source["complete"] = False
            break
        source["drivers"].append(row)
        size += row_size
    return source


def retain_fx_driver_source(sources, source):
    kept = [*sources, source]
    def size(rows):
        return sum(len(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode()) for row in rows)
    while len(kept) > 1 and size(kept) > FX_DRIVER_CACHE_BYTES:
        kept.pop(0)
    return kept


def link_active_shapes_to_fx_sources(shapes, sources, avatar_path, emitted):
    linked = [dict(row) for row in shapes]
    result = []
    for row in linked:
        refs = []
        key = (row.get("rendererPath"), row.get("blendshapeName"))
        for source in sources:
            indices = sorted({driver["sourceIndex"] for driver in source.get("drivers", ())
                if isinstance(driver, Mapping) and (driver.get("rendererPath"), driver.get("blendshapeName")) == key
                and type(driver.get("sourceIndex")) is int and driver["sourceIndex"] >= 0})
            ref = source.get("resultRef") or source.get("actionId")
            pending = [index for index in indices if (avatar_path, *key, str(ref), index) not in emitted]
            if pending:
                emitted.update((avatar_path, *key, str(ref), index) for index in pending)
                refs.append({**({"resultRef": ref} if source.get("resultRef") else {"actionId": ref}),
                             "sourceIndices": pending, "complete": source.get("complete") is True})
        if refs:
            row.pop("fxClipSourceIndices", None)
            row["fxClipSourceRefs"] = refs
            result.append(row)
    return result


def scan_weight_fields(step, sanitize, budget):
    source = step["result"]
    if not isinstance(source, Mapping):
        return {}
    tool = step.get("tool")
    facts = {}
    if isinstance(step.get("activeBlendshapeFxIndex"), Mapping):
        facts["activeBlendshapeFxIndex"] = step["activeBlendshapeFxIndex"]

    def fits():
        return len(json.dumps(facts, ensure_ascii=False, separators=(",", ":"))) <= budget

    def public(row):
        projection = project_structured_tool_evidence([row], sanitize_text=sanitize, mode="runtimecomplete")
        return not projection["truncated"] and not projection["redactedFields"] and projection["data"] == [row]

    def append_rows(destination, key, rows, count_key):
        # Reserve the omission count before admitting any whole row.
        destination[key] = []
        destination[count_key] = len(rows)
        for row in rows:
            if not public(row):
                continue
            destination[key].append(row)
            if not fits():
                destination[key].pop()
                break
            destination[count_key] -= 1
        if not destination[count_key]:
            del destination[count_key]

    def append_highlights(shapes, *, with_ref=False):
        ranked, total = active_blendshape_projection(
            shapes, fx_clip_drivers=source.get("fxClipDrivers"), sanitize=sanitize)
        if not total:
            return
        ref = step.get("resultRead", {}).get("resultRef") if with_ref else None
        origin = {"resultRef": ref} if ref else {"actionId": step.get("actionId")}
        facts["activeBlendshapeHighlightTotalCount"] = total
        highlights = facts["activeBlendshapeHighlights"] = []
        omitted = "activeBlendshapeHighlightsOmittedCount"
        facts[omitted] = total
        for row in ranked:
            if with_ref and (ref or step.get("actionId")) and "fxClipSourceIndices" in row:
                row["fxClipSourceRefs"] = [{**origin, "sourceIndices": row.pop("fxClipSourceIndices"),
                                            "complete": source.get("driverScanComplete") is True}]
            highlights.append(row)
            if not fits():
                highlights.pop()
                break
            facts[omitted] -= 1
        if not facts[omitted]:
            del facts[omitted]

    if tool == "vrcforge_scan_blendshapes":
        weight_source = source.get("weightSource")
        if isinstance(weight_source, str) and public({"weightSource": weight_source}):
            facts["weightSource"] = weight_source
        avatar = source.get("selectedAvatar")
        if isinstance(avatar, Mapping) and (identity := observed_avatar_identity(avatar)) and public(identity):
            facts["selectedAvatar"] = identity
            if not fits():
                del facts["selectedAvatar"]
        targets = source.get("blendshapes", [])
        append_highlights(source)
        if not source.get("blendshapeNames"):
            return facts if fits() else {}
        groups = source.get("otherActiveBlendshapes", [])
        if not isinstance(targets, list) or not isinstance(groups, list):
            return facts if fits() else {}
        identity_fields = facts.copy()
        facts["unknownRendererCount"] = sum(isinstance(g, Mapping) and g.get("status") == "unknown" for g in groups)
        facts.update(otherActiveBlendshapes=[], omittedRendererCount=len(groups), blendshapes=[], omittedTargetCount=len(targets))
        names = source["blendshapeNames"]
        if isinstance(names, list):
            append_rows(facts, "blendshapeNames", names, "omittedQueryNameCount")
        if not fits():
            facts = identity_fields
        append_rows(facts, "blendshapes", [_pick(t, ("rendererPath", "blendshapeName", "currentWeight"))
                    for t in targets if isinstance(t, Mapping)], "omittedTargetCount")
        # Admit renderer identities and counts before spending space on siblings.
        admitted = []
        for group in groups:
            if not isinstance(group, Mapping):
                continue
            head = _pick(group, ("rendererPath", "status", "otherNonZeroCount", "omittedCount"))
            siblings = group.get("blendshapes")
            if isinstance(siblings, list):
                head.update(blendshapes=[], omittedCount=head.get("omittedCount", 0) + len(siblings))
            if not public(head):
                continue
            facts["otherActiveBlendshapes"].append(head)
            if not fits():
                facts["otherActiveBlendshapes"].pop()
                break
            facts["omittedRendererCount"] -= 1
            if isinstance(siblings, list):
                admitted.append((head, siblings))
        if not facts["omittedRendererCount"]:
            del facts["omittedRendererCount"]
        for head, siblings in admitted:
            for sibling in siblings:
                if not isinstance(sibling, Mapping):
                    continue
                row = _pick(sibling, ("name", "currentWeight"))
                if not public(row):
                    continue
                head["blendshapes"].append(row)
                if not fits():
                    head["blendshapes"].pop()
                    break
                head["omittedCount"] -= 1
    elif tool == "vrcforge_scan_blendshape_drivers":
        append_highlights({"blendshapes": source.get("staticNonZero")}, with_ref=True)
    elif tool == "vrcforge_scan_fx_animator":
        field = "author_prefab_blendshape_defaults"
        author = source.get(field)
        if not isinstance(author, Mapping):
            return {field: None} if field in source and author is None and budget >= len(field) + 10 else {}
        evidence = _pick(author, ("assetPath", "rendererPath"))
        facts[field] = evidence
        sizing = author.get("sourceSizing")
        if isinstance(sizing, Mapping):
            evidence["sourceSizing"] = _pick(sizing, ("status", "testedShapeCount"))
        if not public(evidence):
            return {}
        if isinstance(sizing, Mapping) and isinstance(sizing.get("keys"), list):
            evidence["sourceSizing"].update(keys=[], omittedKeyCount=len(sizing["keys"]))
        weights = author.get("weights")
        if isinstance(weights, list):
            append_rows(evidence, "weights", [_pick(w, ("name", "weight")) for w in weights if isinstance(w, Mapping)],
                        "omittedWeightCount")
        if isinstance(sizing, Mapping) and isinstance(sizing.get("keys"), list):
            append_rows(evidence["sourceSizing"], "keys", [_pick(k, ("name",)) for k in sizing["keys"]
                        if isinstance(k, Mapping)], "omittedKeyCount")
    return facts if fits() else {}
