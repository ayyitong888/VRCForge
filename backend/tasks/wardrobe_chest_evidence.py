"""Combine scoped author, live renderer, and layer facts for a wardrobe close-up."""

import math
import os
from collections import defaultdict
from itertools import combinations

from backend.common.values import ensure_dict
from backend.context.engram_graph import regions_in
from backend.tasks.todo_regional_geometry import _layer_observations
from backend.tasks.todo_wardrobe_evidence import FX_SCAN, rows
from backend.tasks.wardrobe_author_defaults import read_author_chest_defaults, read_chest_curves
from backend.tools.contracts import AgentGatewayError

EVIDENCE_KIND = "wardrobe_chest_review"
WEIGHTS = "vrcforge_scan_blendshapes"
LAYERS = "vrcforge_inspect_skinned_mesh_deformation"


def chest_review_enabled():
    return os.environ.get("VRCFORGE_WARDROBE_CHEST_EVIDENCE", "1").strip().lower() not in {"0", "false", "off", "no"}


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _menu_choices(menu):
    values = defaultdict(set)
    for item in rows(menu, "items"):
        if item.get("source") != "menu_control" or item.get("controlType") != "Toggle":
            continue
        parameter, value = item.get("parameterName"), item.get("value")
        if parameter and _number(value):
            values[parameter].add(value)
            if item.get("valueType") == "Bool":
                values[parameter].update((0, 1))
    return values


def _choice_states(scan, menu):
    if menu.get("menuTraversalComplete") is not True or scan.get("hasMore") is True:
        return
    choices = _menu_choices(menu)
    for layer in rows(scan, "layers"):
        if layer.get("synced_layer_index") != -1 or layer.get("blending_mode") != "Override":
            continue
        states = {s.get("state_path"): s for s in rows(layer, "states")}
        selectors = defaultdict(dict)
        ambiguous = set()
        for transition in rows(layer, "transitions"):
            conditions = list(rows(transition, "conditions"))
            if transition.get("mute") or transition.get("is_exit") or len(conditions) != 1:
                continue
            condition = conditions[0]
            parameter, mode = condition.get("parameter"), condition.get("mode")
            value = {"If": 1, "IfNot": 0}.get(mode, condition.get("threshold"))
            if mode not in {"Equals", "If", "IfNot"} or value not in choices.get(parameter, ()):
                continue
            path = transition.get("to_state_path")
            previous = selectors[parameter].setdefault(value, path)
            if previous != path:
                ambiguous.add(parameter)
        for parameter, paths in selectors.items():
            if parameter not in ambiguous and len(paths) >= 2 and set(paths) == choices[parameter]:
                selected = {value: states.get(path, {}) for value, path in paths.items()}
                if all(s.get("motion_type") == "AnimationClip" and len(s.get("clip_paths", ())) == 1
                       for s in selected.values()):
                    yield layer, parameter, selected


def _selector_proofs(read, project, avatar, layers, names, scan, menu, prefab):
    if (not prefab or menu.get("avatarPath") != avatar
            or not menu.get("menuPath") or menu.get("prefabPath") != prefab.get("assetPath")):
        return []
    proofs = []
    for layer, parameter, states in _choice_states(scan, menu):
        clips = {s["clip_paths"][0]: s["motion_name"] for s in states.values()}
        if len(clips) != len(states):
            continue
        selected = {s["state_path"] for s in states.values()}
        if any(set(state.get("clip_paths", ())).intersection(clips)
               for other in rows(scan, "layers") for state in rows(other, "states")
               if other is not layer or state.get("state_path") not in selected):
            continue
        # Other motion clips can also drive the same bindings. Read them in
        # the same selection so a selector cannot claim exclusive ownership.
        all_clips = {c["asset_path"]: c["name"] for c in rows(scan, "animation_clips")
                     if c.get("asset_path") and c.get("name")}
        if not clips.keys() <= all_clips.keys():
            continue
        per_renderer = {}
        for renderer in layers:
            complete, curves = read_chest_curves(read, project, avatar, renderer,
                                                names if renderer == layers[0] else None, all_clips)
            if not complete:
                continue
            bindings = defaultdict(dict)
            for (path, _, _, name), (_, keys) in curves.items():
                bindings[name].setdefault(path, []).append(keys)
            choices = {}
            for value, state in states.items():
                path = state["clip_paths"][0]
                weights = {}
                for name, paths in bindings.items():
                    if not paths.keys() <= clips.keys():
                        continue
                    if path in paths:
                        runs = paths[path]
                        if len(runs) == 1 and runs[0] and len({key["value"] for key in runs[0]}) == 1:
                            weights[name] = runs[0][0]["value"]
                    elif renderer == layers[0] and state.get("write_default_values") is True:
                        weights[name] = prefab["weights"].get(name)
                choices[value] = weights
            per_renderer[renderer] = choices

        body = per_renderer.get(layers[0], {})
        proven_names = {name for name in names if body and all(_number(w.get(name)) for w in body.values())}
        active = {value: sorted(name for name in proven_names if weights[name] != 0)
                  for value, weights in body.items()}
        used = sorted({name for keys in active.values() for name in keys})
        if not used:
            continue
        pairs = [pair for pair in combinations(used, 2) if not any(set(pair) <= set(keys) for keys in active.values())]
        proofs.append({"layer": layer.get("name"), "parameter": parameter, "bodyKeys": used,
                       "exclusivePairs": pairs, "bodyActiveKeysByValue": active, "rendererWeightsByValue": per_renderer})
    return proofs


def _live_weights(payload, avatar, layers, names):
    observed = defaultdict(dict)
    matches = [row for row in rows(payload, "avatars") if row.get("avatarPath") == avatar]
    if len(matches) == 1:
        for renderer in rows(matches[0], "renderers"):
            path = renderer.get("rendererPath")
            if path in layers:
                observed[path].update({row["name"]: row["currentWeight"] for row in rows(renderer, "blendshapes")
                                       if row.get("name") and (path != layers[0] or row["name"] in names)
                                       and _number(row.get("currentWeight"))})
    return dict(observed)


def _match_outfit(proofs, layers, names, live, fit):
    body = layers[0]
    body_weights = live.get(body, {})
    if not set(names) <= body_weights.keys():
        return {"status": "insufficient_evidence", "reason": "body_weights_missing"}
    active = {name for name, weight in body_weights.items() if weight != 0}
    for proof in proofs:
        if overlap := sorted({name for pair in proof["exclusivePairs"] if set(pair) <= active for name in pair}):
            return {"status": "exclusive_stack", "activeKeys": overlap, "authorSelector": proof["parameter"]}
    declared = {row.get("path"): row.get("active") for row in rows(fit, "declaredLayers")}
    enabled = [renderer for renderer in layers[1:] if declared.get(renderer) is True]
    incomplete = not enabled or not fit.get("activeLayerPairs") or any(path not in declared for path in layers)
    for renderer in enabled:
        garment = live.get(renderer, {})
        documented = False
        for proof in proofs:
            keys = set(proof["bodyKeys"])
            value_matches = [value for value, expected in proof["bodyActiveKeysByValue"].items()
                             if set(expected) == active.intersection(keys)]
            if len(value_matches) != 1:
                continue
            states = proof["rendererWeightsByValue"].get(renderer, {})
            expected = states.get(value_matches[0], {})
            mapped = {name for name in expected if all(name in weights for weights in states.values())
                      and len({weights[name] != 0 for weights in states.values()}) > 1}
            if not mapped or not mapped <= garment.keys():
                continue
            documented = True
            if any((garment[name] != 0) != (expected[name] != 0) for name in mapped):
                return {"status": "level_mismatch", "rendererPath": renderer,
                        "expectedWeights": {name: expected[name] for name in sorted(mapped)},
                        "liveWeights": {name: garment[name] for name in sorted(mapped)}}
        incomplete |= not documented
    demonstrated_keys = {name for proof in proofs for name in proof["bodyKeys"]}
    if incomplete or not set(names) <= demonstrated_keys:
        return {"status": "insufficient_evidence", "reason": "author_selector_or_enabled_layers_unproven"}
    return {"status": "normal"}


def collect_chest_evidence(read, project, avatar, layers, names):
    """Execute at the approved close-up entry, before taking the picture."""
    context = {"projectPath": project, "avatarPath": avatar}
    renderer = layers[0]
    live = _live_weights(ensure_dict(read(WEIGHTS, context)), avatar, layers, names)
    body_names = [name for name in names if name in live.get(renderer, {})]
    unresolved_names = [name for name in names if not any(name in weights for weights in live.values())]
    scan = ensure_dict(read(FX_SCAN, {**context, "authorDefaultsRendererPath": renderer,
                                     "authorDefaultsBlendshapeNames": body_names})) if body_names else {}
    author = read_author_chest_defaults(read, project, avatar, renderer, body_names, fx_scan=scan)
    menu = ensure_dict(scan.get("author_menu"))
    proofs = _selector_proofs(read, project, avatar, layers, body_names, scan, menu, author.get("authorPrefabDefaults"))
    geometry = ensure_dict(read(LAYERS, {**context, "gameObjectPath": renderer, "boneRegion": "chest",
                                        "orderedLayerRendererPaths": layers[1:]})) if len(layers) > 1 else {}
    fit = ensure_dict(geometry.get("layerFit"))
    layer_findings = _layer_observations(geometry, set())
    layer_status = "protrusion" if any(found and kind == "layer_protrusion" for (kind, _), found in layer_findings.items()) else (
        "indeterminate" if not layer_findings or any(layer_findings.values()) else "clear_in_measured_scope"
    )
    prefab = ensure_dict(ensure_dict(author.get("authorPrefabDefaults")).get("weights"))
    outfit = (_match_outfit(proofs, layers, body_names, live, fit) if body_names else
              {"status": "insufficient_evidence", "reason": "body_weights_missing"})
    if unresolved_names and outfit["status"] == "normal":
        outfit = {"status": "insufficient_evidence", "reason": "requested_keys_missing"}
    shown = {path: {name: weight for name, weight in live[path].items()
                   if path == renderer or name in names or "chest" in regions_in(name)
                   or any(name in weights for proof in proofs
                          for weights in proof["rendererWeightsByValue"].get(path, {}).values())} for path in live}
    return {"avatarPath": avatar, "rendererPath": renderer, "blendshapeNames": body_names,
            "unresolvedRequestedKeys": unresolved_names,
            "liveWeights": shown, "authorDefaults": author, "authorSelectors": proofs,
            "authorMenuPath": menu.get("menuPath"),
            "matchesAuthorPrefabWeights": live.get(renderer) == prefab if prefab and renderer in live else None,
            "outfitFinding": outfit,
            "layerFit": fit or {"status": "indeterminate", "reason": geometry.get("error")
                                or ("layer_measurement_unavailable" if len(layers) > 1 else "no_ordered_garments")},
            "layerFinding": layer_status}


def make_chest_observation(facts, ref, visual):
    measured = facts["layerFinding"]
    outfit = facts["outfitFinding"]
    conflict = visual == "未见异常" and measured == "protrusion"
    return {"evidenceRef": ref, "visualFinding": visual, "outfitFinding": outfit,
            "layerFinding": measured, "layerFit": summarize_layer_fit(facts["layerFit"]), "visualConflict": conflict,
            "blocksCompletion": outfit["status"] != "normal" or measured != "clear_in_measured_scope"
                                or visual != "未见异常"}


def summarize_layer_fit(fit):
    counts = ("innerPath", "outerPath", "status", "candidateVertexCount", "confirmedClearCount",
              "confirmedProtrudingCount", "indeterminateCount")
    return {**{key: fit[key] for key in ("status", "reason", "declaredLayers", "unmeasuredDeclaredPairs") if key in fit},
            "activeLayerPairs": [{key: row[key] for key in counts if key in row} for row in rows(fit, "activeLayerPairs")]}


def submit_chest_observation(checks, submitted, receipts):
    if (not isinstance(submitted, dict) or set(submitted) != {"checkId", "evidenceRef", "visualFinding"}
            or not all(isinstance(value, str) and value for value in submitted.values())
            or submitted["visualFinding"] not in ("有异常", "未见异常", "看不清")):
        raise AgentGatewayError("checkObservation requires checkId, evidenceRef, and visualFinding (有异常 / 未见异常 / 看不清).",
                                status_code=400)
    check = next((row for row in checks if row["checkId"] == submitted["checkId"]
                  and row["requiredEvidenceKind"] == EVIDENCE_KIND and row["status"] == "open"), None)
    if not check or not chest_review_enabled():
        raise AgentGatewayError("No open wardrobe chest review for this observation.", status_code=409)
    for receipt in receipts(check):
        result = receipt["result"]
        facts = ensure_dict(result.get("wardrobeChestEvidence"))
        if (submitted["evidenceRef"] in receipt["refs"] and result.get("imagePath")
                and facts.get("avatarPath") == check["avatarPath"]
                and check.get("rendererPath", facts.get("rendererPath")) == facts.get("rendererPath")
                and set(check.get("blendshapeNames", ())) <= set(facts.get("blendshapeNames", ()))):
            observation = make_chest_observation(facts, receipt["id"], submitted["visualFinding"])
            return [{**row, "observation": observation} if row is check else row for row in checks]
    raise AgentGatewayError("Submit the picture receipt of the scoped wardrobe chest capture while the TODO is active.",
                            status_code=409)
