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


def _fixture(names, active, garment_active, *, author_choices=True, author_allows_stack=False):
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
    live = {"avatars": [{"avatarPath": AVATAR, "renderers": [
        {"rendererPath": path, "blendshapes": [{"name": name, "currentWeight": value} for name, value in zip(shape_names, weights)]}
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
                             for clip in clips for i, name in enumerate(shape_names)]}

    return review.collect_chest_evidence(read, "project", AVATAR, [BODY, GARMENT], list(names))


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
    assert evidence["outfitFinding"]["status"] == "insufficient_evidence"


def test_authored_coactive_keys_are_a_valid_option():
    evidence = _fixture(BASE_SHAPES, (30, 30), (30, 30), author_allows_stack=True)
    assert evidence["authorSelectors"][0]["exclusivePairs"] == []
    assert evidence["outfitFinding"]["status"] == "normal"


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
