"""Bound the static weight evidence carried in the first public scan receipt."""

import json
from collections.abc import Mapping

from planner_structured_tool_evidence import project_structured_tool_evidence
from backend.tools.avatar_arguments import observed_avatar_identity


def _pick(row, keys):
    return {key: row[key] for key in keys if key in row}


def scan_weight_fields(step, sanitize, budget):
    source = step["result"]
    if not isinstance(source, Mapping):
        return {}
    tool = step.get("tool")
    facts = {}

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

    if tool == "vrcforge_scan_blendshapes":
        weight_source = source.get("weightSource")
        if isinstance(weight_source, str) and public({"weightSource": weight_source}):
            facts["weightSource"] = weight_source
        avatar = source.get("selectedAvatar")
        if isinstance(avatar, Mapping) and (identity := observed_avatar_identity(avatar)) and public(identity):
            facts["selectedAvatar"] = identity
            if not fits():
                del facts["selectedAvatar"]
        if not source.get("blendshapeNames"):
            return facts if fits() else {}
        targets = source.get("blendshapes", [])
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
            return facts if fits() else {}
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
