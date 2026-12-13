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


@pytest.mark.parametrize("active, garment, choices, stack, fx_only", [
    ((0, 30), (0, 30), True, False, False),
    ((0, 30), (30, 0), True, False, False),
    ((30, 60), (30, 0), True, False, True),
    ((30, 30), (30, 30), True, True, False),
    ((30, 30), (0, 30), False, False, False),
])
def test_author_choices_and_live_weights_are_observations(active, garment, choices, stack, fx_only):
    facts = _fixture(BASE_SHAPES, active, garment, author_choices=choices, author_allows_stack=stack,
                     fx_only=fx_only, requested_names=[*BASE_SHAPES, *GARMENT_SHAPES])
    assert facts["liveWeights"] == {BODY: dict(zip(BASE_SHAPES, active)), GARMENT: dict(zip(GARMENT_SHAPES, garment))}
    assert facts["authorDefaults"]["status"] == "observed"
    assert facts["matchesAuthorPrefabWeights"] is False
    assert facts["unresolvedRequestedKeys"] == facts["missingBodyWeights"] == []
    if choices:
        selector, = facts["authorSelectors"]
        assert selector["parameter"] == PARAMETER
        assert selector["rendererWeightsByValue"][BODY][1] == {BASE_SHAPES[0]: 30 if stack else 0, BASE_SHAPES[1]: 30}
        assert "exclusivePairs" not in selector
    else:
        assert facts["authorSelectors"] == []
    assert {"layerFinding", "outfitFinding", "blocksCompletion"}.isdisjoint(facts)


def test_external_dictionary_is_never_opened(tmp_path, monkeypatch):
    rules = tmp_path / "avatar-rules.json"
    rules.write_text('{"chestSizeExclusivity":{"Assets/Avatar.prefab":[["Contour x","Contour y"]]}}')
    monkeypatch.setenv("VRCFORGE_AVATAR_ALIAS_PATH", str(rules))
    open_file = type(rules).open

    def open_other_files(path, *args, **kwargs):
        assert path != rules
        return open_file(path, *args, **kwargs)

    monkeypatch.setattr(type(rules), "open", open_other_files)
    facts = _fixture(BASE_SHAPES, (30, 60), (30, 0), author_choices=False, requested_names=[])
    assert facts["liveWeights"][BODY] == dict(zip(BASE_SHAPES, (30, 60)))
    assert "outfitFinding" not in facts


def test_measured_and_requested_keys_remain_distinct():
    physical = ("surface-a", "surface-b", "active-lift", "active-shrink")
    found = _fixture(physical, (60, 0, 75, 75), (30, 0), author_choices=False,
                     source_names=physical[:2], requested_names=physical[2:])
    assert found["chestSizeKeys"] == list(physical[:2])
    assert found["blendshapeNames"] == list(physical[2:])
    assert found["liveWeights"][BODY] == dict(zip(physical, (60, 0, 75, 75)))


def test_missing_live_body_key_is_named_even_when_it_was_not_requested():
    names = (*BASE_SHAPES, "Missing size")
    found = _fixture(names, (30, 30, 0), (30, 0), missing_live_names=("Missing size",),
                     requested_names=["Unseen"])
    assert found["missingBodyWeights"] == ["Missing size"]
    assert found["unresolvedRequestedKeys"] == ["Unseen"]
    assert "Missing size" not in found["liveWeights"][BODY]


def test_empty_measurement_and_missing_geometry_remain_distinct(monkeypatch):
    empty = _fixture(BASE_SHAPES, (30, 0), (30, 0), source_names=[])
    missing = _fixture(BASE_SHAPES, (30, 30), (30, 0), has_geometry=False)
    assert empty["chestSizeKeys"] == missing["chestSizeKeys"] == []
    assert empty["sourceChestSizing"]["status"] == "measured"
    assert "status" not in missing["sourceChestSizing"]
    monkeypatch.setenv("VRCFORGE_WARDROBE_CHEST_SOURCE_GEOMETRY", "0")
    legacy = _fixture(BASE_SHAPES, (30, 30), (30, 0), author_choices=False, has_geometry=False)
    assert "chestSizeKeys" not in legacy
    assert legacy["liveWeights"][BODY] == dict(zip(BASE_SHAPES, (30, 30)))


def test_capture_receipt_exposes_weights_and_layer_counts_to_model(monkeypatch):
    facts = _fixture(BASE_SHAPES, (30, 30), (0, 30))
    facts["layerFit"]["activeLayerPairs"][0]["confirmedProtrudingCount"] = 4
    monkeypatch.setattr(wardrobe_chest_capture, "collect_chest_evidence", lambda *_: facts)
    request = wardrobe_chest_capture.ToolCaptureRequest(
        projectPath="project", avatarPath=AVATAR, captureScope="avatar", focusRegion="chest",
        wardrobeChest={"orderedLayerRendererPaths": [BODY, GARMENT], "blendshapeNames": list(BASE_SHAPES)})
    receipt = {"ok": True, "committed": True, "commitState": "complete", "readbackVerified": True,
               **wardrobe_chest_capture.read_wardrobe_chest(request, SimpleNamespace(unity_project_path="project"))}
    outcome = normalize_agent_tool_result(receipt, write=True, tool_name="vrcforge_capture_screenshot")
    readback = native_success_receipt({"kind": "write", "result": receipt, "outcome": outcome})["readback"]
    assert {"outfitFindingCode", "measuredLayerFinding", "blocksCompletion"}.isdisjoint(readback)
    assert readback["liveWeights"] == facts["liveWeights"]
    assert readback["layerCounts"][0]["confirmedProtrudingCount"] == 4
