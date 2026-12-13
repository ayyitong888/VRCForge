"""Combine scoped author, live renderer, and layer facts for a wardrobe close-up."""

import math
import os
from collections import defaultdict

from backend.common.values import ensure_dict
from backend.context.engram_graph import regions_in
from backend.tasks.todo_wardrobe_evidence import FX_SCAN, rows
from backend.tasks.wardrobe_author_defaults import read_author_chest_defaults, read_chest_curves
from backend.tools.schemas import source_chest_size_enabled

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


def _choice_states(scan, menu, *, permit_fx_only=False):
    menu_complete = menu.get("menuTraversalComplete") is True and bool(menu.get("menuPath"))
    if scan.get("hasMore") is True or not (menu_complete or permit_fx_only):
        return
    choices = _menu_choices(menu) if menu_complete else {}
    for layer in rows(scan, "layers"):
        if layer.get("synced_layer_index") != -1 or layer.get("blending_mode") != "Override":
            continue
        states = {s.get("state_path"): s for s in rows(layer, "states")}
        selectors = defaultdict(dict)
        immediate_choices = defaultdict(dict)
        ambiguous = set()
        transitions = list(rows(layer, "transitions"))
        for transition in transitions:
            conditions = list(rows(transition, "conditions"))
            if transition.get("mute") or transition.get("is_exit") or len(conditions) != 1:
                continue
            condition = conditions[0]
            parameter, mode = condition.get("parameter"), condition.get("mode")
            value = {"If": 1, "IfNot": 0}.get(mode, condition.get("threshold"))
            if mode not in {"Equals", "If", "IfNot"} or not parameter or not _number(value):
                continue
            path = transition.get("to_state_path")
            immediate = (permit_fx_only and transition.get("transition_kind") == "any_state"
                         and transition.get("from_state_machine_path") == "" and transition.get("duration") == 0)
            if not immediate and value not in choices.get(parameter, ()):
                continue
            if immediate:
                immediate_choices[parameter][value] = path
            previous = selectors[parameter].setdefault(value, path)
            if previous != path:
                ambiguous.add(parameter)
        for parameter, paths in selectors.items():
            # Without a menu, the complete layer must consist of explicitly
            # selected, immediate alternatives. Unmapped states cannot prove a pair.
            from_fx = (paths == immediate_choices.get(parameter) and set(paths.values()) == states.keys()
                       and all(row.get("mute") or row.get("duration") == 0 for row in transitions))
            if parameter not in ambiguous and len(paths) >= 2 and (set(paths) == choices.get(parameter) or from_fx):
                selected = {value: states.get(path, {}) for value, path in paths.items()}
                if all(s.get("motion_type") == "AnimationClip" and len(s.get("clip_paths", ())) == 1
                       for s in selected.values()):
                    yield layer, parameter, selected


def _selector_weights(read, project, avatar, layers, names, scan, menu, prefab, *, permit_fx_only=False):
    if (not prefab or menu.get("avatarPath") != avatar
            or menu.get("prefabPath") != prefab.get("assetPath")):
        return []
    selectors = []
    for layer, parameter, states in _choice_states(scan, menu, permit_fx_only=permit_fx_only):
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

        selectors.append({"layer": layer.get("name"), "parameter": parameter, "rendererWeightsByValue": per_renderer})
    return selectors


def _live_weights(payload, avatar, layers, names):
    observed = defaultdict(dict)
    matches = [row for row in rows(payload, "avatars") if row.get("avatarPath") == avatar]
    if len(matches) == 1:
        for renderer in rows(matches[0], "renderers"):
            path = renderer.get("rendererPath")
            if path in layers:
                observed[path].update({row["name"]: row["currentWeight"] for row in rows(renderer, "blendshapes")
                                       if row.get("name") and (path != layers[0] or names is None or row["name"] in names)
                                       and _number(row.get("currentWeight"))})
    return dict(observed)


def collect_chest_evidence(read, project, avatar, layers, names):
    """Execute at the approved close-up entry, before taking the picture."""
    context = {"projectPath": project, "avatarPath": avatar}
    renderer = layers[0]
    measure_source = source_chest_size_enabled()
    live = _live_weights(ensure_dict(read(WEIGHTS, context)), avatar, layers, None if measure_source else names)
    live_body = live.get(renderer, {})
    if measure_source:
        scan = ensure_dict(read(FX_SCAN, {**context, "authorDefaultsRendererPath": renderer,
                                         "measureSourceChestSizeKeys": True}))
        source = ensure_dict(scan.get("author_prefab_blendshape_defaults"))
        sizing = ensure_dict(source.get("sourceSizing")) if source.get("rendererPath") == renderer else {}
        body_names = [row["name"] for row in rows(sizing, "keys") if isinstance(row.get("name"), str)]
    else:
        body_names = [name for name in names if name in live_body]
        scan = ensure_dict(read(FX_SCAN, {**context, "authorDefaultsRendererPath": renderer,
                                         "authorDefaultsBlendshapeNames": body_names})) if body_names else {}
    unresolved_names = [name for name in names if not any(name in weights for weights in live.values())]
    author = read_author_chest_defaults(read, project, avatar, renderer, body_names, fx_scan=scan)
    menu = ensure_dict(scan.get("author_menu"))
    selectors = _selector_weights(read, project, avatar, layers, body_names, scan, menu,
                              author.get("authorPrefabDefaults"), permit_fx_only=measure_source)
    geometry = ensure_dict(read(LAYERS, {**context, "gameObjectPath": renderer, "boneRegion": "chest",
                                        "orderedLayerRendererPaths": layers[1:]})) if len(layers) > 1 else {}
    fit = ensure_dict(geometry.get("layerFit"))
    prefab = ensure_dict(ensure_dict(author.get("authorPrefabDefaults")).get("weights"))
    requested_body = [name for name in names if name in live_body]
    shown = {path: {name: weight for name, weight in live[path].items()
                   if (path == renderer and (name in body_names or name in names))
                   or (path != renderer and (name in names or "chest" in regions_in(name)))
                   or any(name in weights for selector in selectors
                          for weights in selector["rendererWeightsByValue"].get(path, {}).values())} for path in live}
    return {"avatarPath": avatar, "rendererPath": renderer, "blendshapeNames": requested_body,
            **({"sourceChestSizing": {**sizing, "sourcePrefab": source.get("assetPath")},
                "chestSizeKeys": body_names} if measure_source else {}),
            "unresolvedRequestedKeys": unresolved_names,
            "liveWeights": shown, "authorDefaults": author, "authorSelectors": selectors,
            "authorMenuPath": menu.get("menuPath"),
            "matchesAuthorPrefabWeights": (all(live_body.get(name) == weight for name, weight in prefab.items())
                                           if prefab and prefab.keys() <= live_body.keys() else None),
            "missingBodyWeights": [name for name in body_names if name not in live_body],
            "layerFit": fit or {"status": "indeterminate", "reason": geometry.get("error")
                                or ("layer_measurement_unavailable" if len(layers) > 1 else "no_ordered_garments")}}


def summarize_layer_fit(fit):
    counts = ("innerPath", "outerPath", "status", "candidateVertexCount", "confirmedClearCount",
              "confirmedProtrudingCount", "indeterminateCount")
    return {**{key: fit[key] for key in ("status", "reason", "declaredLayers", "unmeasuredDeclaredPairs") if key in fit},
            "activeLayerPairs": [{key: row[key] for key in counts if key in row} for row in rows(fit, "activeLayerPairs")]}
