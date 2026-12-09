import json
from types import SimpleNamespace

import pytest

from agent_tool_result_contract import native_success_receipt, normalize_agent_tool_result
from backend.tasks import wardrobe_chest_evidence as review
from backend.tasks.todo_wardrobe_evidence import ANIMATION_BINDINGS, FX_SCAN
from backend.unity import wardrobe_chest_capture


AVATAR = "Avatar"
BODY = f"{AVATAR}/Body"
GARMENT = f"{AVATAR}/Garment"
PARAMETER = "Size selector"
BASE_SHAPES = ("Contour x", "Contour y")
GARMENT_SHAPES = ("Cloth profile 1", "Cloth profile 2")
MOTIONS = ("Assets/Left.anim", "Assets/Right.anim")


def _fixture(names, active, garment_active, *, author_choices=True, author_allows_stack=False,
             source_names=None, requested_names=None, has_geometry=True, fx_only=False, missing_live_names=()):
    detected = list(names if source_names is None else source_names)
    states = [{"state_path": str(i), "clip_paths": [clip], "motion_type": "AnimationClip",
               "motion_name": clip, "write_default_values": False} for i, clip in enumerate(MOTIONS)]
    scan = {"ok": True, "avatar_path": AVATAR, "controller_path": "Assets/FX.controller",
            "author_prefab_blendshape_defaults": {"assetPath": "Assets/Avatar.prefab", "rendererPath": BODY,
                "weights": [{"name": name, "weight": 30 if i == 0 else 0} for i, name in enumerate(names)]},
            "layers": [{"name": "Author choices", "blending_mode": "Override", "synced_layer_index": -1,
                "state_machines": [{"state_machine_path": "", "default_state_path": "0"}], "states": states,
                "transitions": [{"to_state_path": str(i), "conditions": [{"parameter": PARAMETER, "mode": "Equals",
                                                                          "threshold": i}]} for i in range(2)]}],
            "animation_clips": [{"asset_path": clip, "name": clip} for clip in MOTIONS]}
    scan["author_menu"] = {"avatarPath": AVATAR, "menuTraversalComplete": True,
            "prefabPath": "Assets/Avatar.prefab", "menuPath": "Assets/Menu.asset",
            "items": [{"source": "menu_control", "controlType": "Toggle", "parameterName": PARAMETER,
                       "value": i, "valueType": "Int"} for i in range(2)] if author_choices else []}
    if fx_only:
        scan["author_menu"].update(menuPath=None, items=[])
        for transition in scan["layers"][0]["transitions"]:
            transition.update(transition_kind="any_state", from_state_machine_path="", duration=0)
    live = {"avatars": [{"avatarPath": AVATAR, "renderers": [
        {"rendererPath": path, "blendshapes": [{"name": name, "currentWeight": value} for name, value in zip(shape_names, weights)
                                               if path != BODY or name not in missing_live_names]}
        for path, shape_names, weights in ((BODY, names, active), (GARMENT, GARMENT_SHAPES, garment_active))
    ]}]}
    fit = {"layerFit": {"status": "clear_in_measured_scope", "declaredLayers": [
        {"path": path, "active": True} for path in (BODY, GARMENT)],
        "activeLayerPairs": [{"innerPath": BODY, "outerPath": GARMENT, "status": "clear_in_measured_scope",
                              "confirmedProtrudingCount": 0, "indeterminateCount": 0}]}}

    def read(tool, args):
        if tool == review.LAYERS:
            assert args["gameObjectPath"] == BODY
            assert args["orderedLayerRendererPaths"] == [GARMENT]
        if tool == FX_SCAN and args.get("measureSourceChestSizeKeys") and has_geometry:
            defaults = scan["author_prefab_blendshape_defaults"]
            defaults["sourceSizing"] = {"status": "measured", "keys": [{"name": name} for name in detected]}
            defaults["weights"] = [row for row in defaults["weights"] if row["name"] in detected]
        if tool != ANIMATION_BINDINGS:
            return {FX_SCAN: scan, review.WEIGHTS: live, review.LAYERS: fit}[tool]
        selectors = args["bindingSelectors"]
        renderer = selectors[0]["path"]
        shape_names = names if renderer == "Body" else GARMENT_SHAPES
        clips = args["clipPaths"]
        return {"ok": True, "type": "animation_bindings_selection",
                "selection": {"explicit": True, "view": "details", "selectors": selectors, "matchStatus": "matched"},
                "summary": {"totalDiscoveredClips": len(clips)},
                "paging": {"clipOffset": 0, "bindingOffset": 0, "allSelectedDetailsReturned": True},
                "clips": [{"asset_path": clip, "local_id": 40, "name": clip} for clip in clips],
                "bindings": [{"clip_path": clip, "clip_local_id": 40, "path": renderer, "type_name": "SkinnedMeshRenderer",
                              "property_name": f"blendShape.{name}", "binding_kind": "float_curve", "keyOffset": 0,
                              "keyframe_count": 1, "keys": [{"time": 0, "value": 30 if MOTIONS.index(clip) == i
                                                            or author_allows_stack and clip == MOTIONS[1] else 0}]}
                             for clip in clips for i, name in enumerate(shape_names)
                             if not selectors[0].get("propertyName")
                             or {"path": renderer, "componentType": "UnityEngine.SkinnedMeshRenderer",
                                 "propertyName": f"blendShape.{name}"} in selectors]}

    return review.collect_chest_evidence(read, "project", AVATAR, [BODY, GARMENT],
                                        list(names if requested_names is None else requested_names))


@pytest.mark.parametrize("names", [BASE_SHAPES, ("Alternative ridge", "Alternative smooth")])
def test_proven_alternate_pairs_detect_stacking_without_avatar_dictionary(names):
    evidence = _fixture(names, (30, 30), (0, 30))
    assert evidence["outfitFinding"] == {"status": "exclusive_stack", "activeKeys": sorted(names),
                                         "authorSelector": PARAMETER}


def test_author_default_is_informational_and_clothing_keys_need_not_share_names():
    evidence = _fixture(BASE_SHAPES, (0, 30), (0, 30))
    assert evidence["matchesAuthorPrefabWeights"] is False
    assert evidence["outfitFinding"] == {"status": "normal"}
    assert evidence["layerFinding"] == "clear_in_measured_scope"
    assert _fixture(BASE_SHAPES, (0, 30), (30, 0))["outfitFinding"]["status"] == "level_mismatch"


def test_default_prefab_and_single_active_curve_do_not_prove_exclusivity():
    evidence = _fixture(BASE_SHAPES, (30, 30), (0, 30), author_choices=False)
    assert evidence["authorDefaults"]["status"] == "observed"
    assert evidence["authorSelectors"] == []
    assert evidence["outfitFinding"] == {
        "status": "possible_stack", "activeWeights": {name: 30 for name in BASE_SHAPES},
        "message": "可能叠开，也可能是作者的叠加式设计，请确认",
    }
    assert not review.make_chest_observation(evidence, "capture-1", "未见异常")["blocksCompletion"]


def test_authored_coactive_keys_are_a_valid_option():
    evidence = _fixture(BASE_SHAPES, (30, 30), (30, 30), author_allows_stack=True)
    assert evidence["authorSelectors"][0]["exclusivePairs"] == []
    assert evidence["outfitFinding"]["status"] == "possible_stack"
    assert not review.make_chest_observation(evidence, "capture-1", "未见异常")["blocksCompletion"]


def test_complete_immediate_author_fx_proves_alternatives_without_menu(monkeypatch):
    evidence = _fixture(BASE_SHAPES, (30, 60), (0, 30), fx_only=True)
    assert evidence["outfitFinding"] == {"status": "exclusive_stack", "activeKeys": sorted(BASE_SHAPES),
                                         "authorSelector": PARAMETER}
    monkeypatch.setenv("VRCFORGE_WARDROBE_CHEST_SOURCE_GEOMETRY", "0")
    legacy = _fixture(BASE_SHAPES, (30, 60), (0, 30), fx_only=True)
    assert legacy["outfitFinding"]["status"] == "insufficient_evidence"


def test_dictionary_only_proves_exact_pairs_from_the_source_prefab(tmp_path, monkeypatch):
    rules = tmp_path / "avatar-rules.json"
    rules.write_text(json.dumps({"avatars": {"avatar": ["alias"]}, "chestSizeExclusivity": {
        "Assets/Avatar.prefab": [list(BASE_SHAPES)],
        "Assets/Other.prefab": [["Fold", "Surface"]],
    }}), encoding="utf-8")
    monkeypatch.setenv("VRCFORGE_AVATAR_ALIAS_PATH", str(rules))
    found = _fixture(BASE_SHAPES, (30, 60), (30, 0), author_choices=False, requested_names=[])
    assert found["outfitFinding"] == {"status": "exclusive_stack", "activeKeys": sorted(BASE_SHAPES),
                                     "source": "avatar_dictionary"}
    assert review.make_chest_observation(found, "capture-1", "未见异常")["blocksCompletion"]
    assert _fixture(("Fold", "Surface"), (30, 60), (30, 0), author_choices=False)["outfitFinding"]["status"] == "possible_stack"
    monkeypatch.setenv("VRCFORGE_WARDROBE_CHEST_DICTIONARY", "0")
    assert _fixture(BASE_SHAPES, (30, 60), (30, 0), author_choices=False)["outfitFinding"]["status"] == "possible_stack"


def test_only_measured_size_keys_take_part_and_intermediate_weight_is_allowed():
    physical = ("surface-a", "surface-b", "active-lift", "active-shrink")
    found = _fixture(physical, (60, 0, 75, 75), (30, 0), author_choices=False,
                     source_names=physical[:2], requested_names=physical[2:])
    assert found["chestSizeKeys"] == list(physical[:2])
    assert found["blendshapeNames"] == list(physical[2:])
    assert found["outfitFinding"]["status"] == "normal"
    assert found["liveWeights"][BODY]["surface-a"] == 60


def test_proven_clothing_mismatch_takes_priority_over_unproven_stacking():
    names = (*BASE_SHAPES, "Other size")
    found = _fixture(names, (0, 30, 70), (30, 0))
    assert found["outfitFinding"]["status"] == "level_mismatch"
    assert review.make_chest_observation(found, "capture-1", "未见异常")["blocksCompletion"]


def test_measured_mesh_with_zero_size_keys_has_insufficient_evidence():
    found = _fixture(BASE_SHAPES, (30, 0), (30, 0), source_names=[])
    assert found["outfitFinding"] == {"status": "insufficient_evidence", "reason": "no_source_chest_size_keys"}


def test_partial_live_weights_have_insufficient_evidence_even_with_an_active_pair():
    names = (*BASE_SHAPES, "Missing size")
    found = _fixture(names, (30, 30, 0), (30, 0), missing_live_names=("Missing size",))
    assert found["outfitFinding"] == {
        "status": "insufficient_evidence", "reason": "body_weights_missing", "missingKeys": ["Missing size"],
    }


def test_missing_source_geometry_is_not_replaced_by_named_candidates(monkeypatch):
    found = _fixture(BASE_SHAPES, (30, 30), (30, 0), has_geometry=False)
    assert found["chestSizeKeys"] == [] and found["outfitFinding"] == {
        "status": "insufficient_evidence", "reason": "source_chest_geometry_unavailable",
    }
    monkeypatch.setenv("VRCFORGE_WARDROBE_CHEST_SOURCE_GEOMETRY", "0")
    legacy = _fixture(BASE_SHAPES, (30, 30), (30, 0), author_choices=False, has_geometry=False)
    assert "chestSizeKeys" not in legacy and legacy["outfitFinding"]["status"] == "insufficient_evidence"


def test_capture_receipt_exposes_measured_verdict_and_layer_counts_to_model(monkeypatch):
    facts = _fixture(BASE_SHAPES, (30, 30), (0, 30))
    facts["layerFinding"] = "protrusion"
    facts["layerFit"]["activeLayerPairs"][0]["confirmedProtrudingCount"] = 4
    monkeypatch.setattr(wardrobe_chest_capture, "collect_chest_evidence", lambda *_: facts)
    request = wardrobe_chest_capture.ToolCaptureRequest(
        projectPath="project", avatarPath=AVATAR, captureScope="avatar", focusRegion="chest",
        wardrobeChest={"orderedLayerRendererPaths": [BODY, GARMENT], "blendshapeNames": list(BASE_SHAPES)})
    receipt = {"ok": True, "committed": True, "commitState": "complete", "readbackVerified": True,
               **wardrobe_chest_capture.read_wardrobe_chest(request, SimpleNamespace(unity_project_path="project"))}
    outcome = normalize_agent_tool_result(receipt, write=True, tool_name="vrcforge_capture_screenshot")
    readback = native_success_receipt({"kind": "write", "result": receipt, "outcome": outcome})["readback"]
    assert readback["outfitFindingCode"] == "exclusive_stack"
    assert readback["measuredLayerFinding"] == "protrusion"
    assert readback["layerCounts"][0]["confirmedProtrudingCount"] == 4
