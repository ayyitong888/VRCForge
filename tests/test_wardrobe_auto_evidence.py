from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from backend.agent.todo_gate_hooks import check_pre_write_pointer_gate, make_author_tool_reader
from backend.agent.wardrobe_auto_checks import attach_wardrobe_auto_checks
from backend.common.values import utc_now_iso
from backend.tasks.progress import ProgressEvidence
from backend.tasks.todo_gates import project_lean_active_todo
from backend.tasks.todo_wardrobe_evidence import ANIMATION_BINDINGS, FX_SCAN
from backend.tools.contracts import AgentGatewayError
from tests.test_regional_geometry_settlement import layer_pair, measurement
from tests.test_todo_dual_gates_and_epoch import AVATAR, RENDERER, SCOPE, attempt, capture, check, progress, step

CHEST = "chest_author_default_then_closeup"
LIMB = "wardrobe_limb_geometry"
CLIP = "Assets/Author/Original.anim"


def attach(domain, kind, region, **extra):
    item = {**check(kind), "region": region, "observedAfter": utc_now_iso(), **extra}
    if item.get("rendererPath") is None:
        del item["rendererPath"]
    domain.update("a", SCOPE, ProgressEvidence(), harness={"harnessChecks": [item]})


def author_fx(*, avatar=AVATAR, default="Original", clip=CLIP):
    return step(FX_SCAN, "author-fx", {"avatar_path": avatar, "controller_path": "Assets/Author/FX.controller",
        "layers": [{
            "state_machines": [{"state_machine_path": "", "default_state_path": default}],
            "states": [{"state_path": "Original", "motion_type": "AnimationClip",
                        "clip_paths": [clip], "motion_name": "Original"}],
        }],
    })


def bindings(*, clip=CLIP, name="Original", relative="mesh", shape="ChestBig", truncated=False):
    return step(ANIMATION_BINDINGS, f"authored-binding-{shape}", {
        "selection": {"explicit": True, "view": "details", "matchStatus": "matched"},
        "clips": [{"asset_path": clip, "name": name, "local_id": 7400000}],
        "bindings": [{"clip_path": clip, "clip_local_id": 7400000, "path": relative,
                      "binding_kind": "float_curve", "type_name": "SkinnedMeshRenderer",
                      "property_name": f"blendShape.{shape}", "keys_truncated": truncated,
                      "keyframe_count": 1, "keys": [{"time": 0.0, "value": 0.0}]}],
    })


def chest_picture(ref="chest-close", **extra):
    return capture(ref, **{"framingKind": "region_closeup", "focusRegion": "chest", **extra})


@pytest.mark.parametrize("scoped", [True, False])
def test_author_default_clip_binding_precedes_chest_closeup(progress, scoped):
    domain, owner, _ = progress
    scope = {"blendshapeNames": ["ChestBig", "ChestVariant"]} if scoped else {"rendererPath": None}
    attach(domain, CHEST, "chest", **scope)
    fx, first = author_fx(), bindings()
    if scoped:
        with pytest.raises(AgentGatewayError, match=CHEST):
            attempt(domain, owner, [fx, first, chest_picture()])
    all_bindings = [first, bindings(shape="ChestVariant")] if scoped else [first]
    complete = attempt(domain, owner, [fx, *all_bindings, chest_picture()])
    assert complete["harnessChecks"][0]["evidenceRef"] == "chest-close"
    assert complete["harnessChecks"][0].get("blendshapeNames") == scope.get("blendshapeNames")


def test_todo_chest_capture_cannot_dispatch_before_author_reads(progress, monkeypatch):
    domain, _, _ = progress
    attach(domain, CHEST, "chest", blendshapeNames=["ChestBig", "ChestVariant"])
    monkeypatch.setenv("VRCFORGE_CHEST_STACK_AUTO_CHECK", "1")
    fx, big, variant = author_fx(), bindings(), bindings(shape="ChestVariant")

    def preflight(steps, *, avatar=AVATAR, region="chest"):
        return check_pre_write_pointer_gate(domain, None, SCOPE["sessionId"], SCOPE["projectRoot"], "write", None,
            tool="vrcforge_capture_screenshot", arguments={"avatarPath": avatar, "focusRegion": region}, steps=steps)

    first = preflight([])
    assert first["result"]["requiredReadTool"] == FX_SCAN and first["result"]["toolRoutingStarted"] is False
    assert first["result"]["requiredReadCall"] == {"tool": "unity_scan_fx_animator", "arguments": {"avatarPath": AVATAR}}
    assert first["result"]["chestCaptureCall"]["arguments"]["focusRegion"] == "chest"
    assert preflight([fx, big])["result"]["requiredReadTool"] == ANIMATION_BINDINGS
    assert preflight([fx, big, variant]) is None
    assert preflight([], avatar="Other") is None and preflight([], region="arm_right") is None
    monkeypatch.setenv("VRCFORGE_CHEST_STACK_AUTO_CHECK", "0")
    assert preflight([]) is None


def test_exact_complete_default_read_can_report_an_author_curve_absent(progress):
    domain, owner, _ = progress
    names = ["ChestBig", "ChestVariant"]
    attach(domain, CHEST, "chest", blendshapeNames=names)
    fx, read, photo = author_fx(), bindings(), chest_picture()
    read["harnessArguments"] = {"clipPaths": [CLIP]}
    read["result"]["selection"]["selectors"] = [
        {"path": "mesh", "componentType": "UnityEngine.SkinnedMeshRenderer", "propertyName": f"blendShape.{name}"}
        for name in names
    ]
    read["result"]["summary"] = {"scannedClipCount": 1}
    paging = {"allSelectedDetailsReturned": False, "clipOffset": 0, "bindingOffset": 0}
    read["result"]["paging"] = paging
    with pytest.raises(AgentGatewayError, match=CHEST):
        attempt(domain, owner, [fx, read, photo])
    paging["allSelectedDetailsReturned"] = True
    assert attempt(domain, owner, [fx, read, photo])["harnessChecks"][0]["evidenceRef"] == "chest-close"


def test_stack_attachment_prefetches_author_animation_and_leaves_only_capture_to_model(progress):
    domain, owner, _ = progress
    names = ["ChestBig", "ChestVariant"]
    fx = author_fx()["result"]
    fx["author_prefab_blendshape_defaults"] = {"assetPath": "Assets/Author/Base.prefab", "rendererPath": RENDERER,
        "weights": [{"name": "ChestBig", "weight": 50}, {"name": "ChestVariant", "weight": 0}]}
    curves = bindings()["result"]
    curves["selection"]["selectors"] = [
        {"path": "mesh", "componentType": "UnityEngine.SkinnedMeshRenderer", "propertyName": f"blendShape.{name}"}
        for name in names
    ]
    curves["type"] = "animation_bindings_selection"
    curves["summary"] = {"scannedClipCount": 1, "totalDiscoveredClips": 1}
    curves["paging"] = {"allSelectedDetailsReturned": True, "clipOffset": 0, "bindingOffset": 0}
    curves["bindings"][0]["keyOffset"] = 0
    reads = []

    def read(tool, arguments):
        reads.append((tool, arguments))
        return {FX_SCAN: fx, ANIMATION_BINDINGS: curves}[tool]

    receipt = {"kind": "read", "tool": "vrcforge_scan_blendshapes", "arguments": {"avatarPath": AVATAR}, "result": {
        "ok": True, "blendshapes": [{"rendererPath": RENDERER, "name": name, "currentWeight": 50} for name in names],
    }}
    attach_wardrobe_auto_checks(domain, SCOPE["sessionId"], SCOPE["projectRoot"], receipt, utc_now_iso(), read_author_tool=read)
    item = domain.find("a", SCOPE)
    check = project_lean_active_todo([item])[0]["harnessChecks"][0]
    assert [tool for tool, _ in reads] == [FX_SCAN, ANIMATION_BINDINGS]
    assert reads[0][1]["avatarPath"] == AVATAR and reads[1][1]["clipPaths"] == [CLIP]
    assert check["authorChestDefaults"]["status"] == "observed"
    assert check["authorChestDefaults"]["activeWeightsAtTrigger"] == dict.fromkeys(names, 50)
    assert check["authorChestDefaults"]["activeKeysWithNoDefaultCurve"] == ["ChestVariant"]
    assert check["authorChestDefaults"]["authorPrefabDefaults"]["weights"] == {"ChestBig": 50, "ChestVariant": 0}
    assert check["authorChestDefaults"]["activeKeysMatchAuthorPrefab"] is False
    assert check["authorChestDefaults"]["activeKeysOutsideAuthorPrefab"] == ["ChestVariant"]
    assert check["chestCaptureCall"]["arguments"]["focusRegion"] == "chest"
    photo = chest_picture(focusRendererPath=RENDERER)
    assert check_pre_write_pointer_gate(domain, None, SCOPE["sessionId"], SCOPE["projectRoot"], "write", None,
        tool="vrcforge_capture_screenshot", arguments={"avatarPath": AVATAR, "focusRegion": "chest"}) is None
    assert attempt(domain, owner, [photo])["harnessChecks"][0]["evidenceRef"] == "chest-close"


def test_author_read_adapter_pins_the_project_and_respects_active_skill_policy():
    calls = []

    def execute(tool, parameters, agent_name):
        calls.append((tool, parameters))
        return {"result": {"ok": True}}

    read = make_author_tool_reader(SimpleNamespace(execute=execute), "agent", SCOPE["projectRoot"], scope=nullcontext,
                                   allows=lambda _: True, policy_block=lambda tool: tool == ANIMATION_BINDINGS,
                                   cancelled=lambda: False)
    assert read(FX_SCAN, {"projectPath": "DifferentProject", "avatarPath": AVATAR}) == {"ok": True}
    assert read(ANIMATION_BINDINGS, {})["ok"] is False
    assert calls == [(FX_SCAN, {"projectPath": SCOPE["projectRoot"], "avatarPath": AVATAR})]


@pytest.mark.parametrize("problem", [
    "no-default-state", "wrong-avatar", "controller-only", "unrelated-clip", "unrelated-clip-subasset",
    "wrong-renderer", "wrong-shape", "incomplete-keys", "no-authored-keys", "photo-first", "full-body",
])
def test_author_default_cannot_use_inferred_or_unrelated_evidence(progress, problem):
    domain, owner, _ = progress
    attach(domain, CHEST, "chest", blendshapeNames=["ChestBig"])
    fx, read, photo = author_fx(), bindings(), chest_picture()
    if problem == "no-default-state":
        fx = author_fx(default="OtherState")
    elif problem in {"wrong-avatar", "controller-only"}:
        fx = author_fx(avatar="Other" if problem == "wrong-avatar" else "")
    elif problem == "unrelated-clip":
        read = bindings(clip="Assets/Other.anim")
    elif problem == "unrelated-clip-subasset":
        read = bindings(name="AnotherAssetInTheSameFile")
    elif problem == "wrong-renderer":
        read = bindings(relative="other-mesh")
    elif problem == "wrong-shape":
        read = bindings(shape="ChestOther")
    elif problem == "incomplete-keys":
        read = bindings(truncated=True)
    elif problem == "no-authored-keys":
        read["result"]["bindings"][0]["keys"] = []
    elif problem == "full-body":
        photo = chest_picture(framingKind="full_body")
    elif problem == "photo-first":
        photo, read = chest_picture(), bindings()
    history = [fx, photo, read] if problem == "photo-first" else [fx, read, photo]
    with pytest.raises(AgentGatewayError, match=CHEST):
        attempt(domain, owner, history)


def test_wardrobe_limb_requires_own_side_and_explicit_current_coverage_even_when_exposed(progress):
    domain, owner, _ = progress
    attach(domain, LIMB, "forearm_left")
    photo = capture("forearm-photo", framingKind="region_closeup", focusRegion="arm_left")
    unknown = measurement("unknown-cover")
    opposite = measurement("other-side", boneRegion="forearm_right", limbCoveringRendererPaths=[])
    with pytest.raises(AgentGatewayError, match=LIMB):
        attempt(domain, owner, [photo, unknown, opposite])
    covered = measurement("covered", limbCoveringRendererPaths=[f"{AVATAR}/Outfit/Sleeve"], collapsedVertexRatio=1.0)
    assert attempt(domain, owner, [photo, unknown, opposite, covered])["harnessChecks"][0]["evidenceRef"] == "covered"


def test_wardrobe_footwear_requires_verified_same_foot_shoe_surface_and_ground(progress):
    domain, owner, _ = progress
    attach(domain, LIMB, "foot_left")
    shoe = f"{AVATAR}/Shoe"
    covered = measurement("no-foot-evidence", boneRegion="foot_left", limbCoveringRendererPaths=None)
    shoe_fit = {"activeLayerPairs": [{**layer_pair(RENDERER, shoe), "candidateVertexCount": 10}]}
    surface_only = measurement("without-ground", boneRegion="foot_left", limbCoveringRendererPaths=None, layerFit=shoe_fit)
    foot = {"side": "left", "footwearRendererPaths": [shoe], "inactiveFootwearRendererPaths": [],
            "soleLowestPointRelation": "on_plane", "soleSampleCount": 50,
            "referencePlane": {"point": {"x": 0, "y": 0, "z": 0}, "normal": {"x": 0, "y": 1, "z": 0}}}
    ground_only = measurement("without-shoe-surface", boneRegion="foot_left", limbCoveringRendererPaths=None, footGeometry=foot)
    with pytest.raises(AgentGatewayError, match=LIMB):
        attempt(domain, owner, [covered, surface_only, ground_only])
    measured = measurement("verified-shoe", boneRegion="foot_left", limbCoveringRendererPaths=None,
                           footGeometry=foot, layerFit=shoe_fit)
    assert attempt(domain, owner, [measured])["harnessChecks"][0]["evidenceRef"] == "verified-shoe"


def test_wardrobe_bare_foot_requires_explicit_empty_footwear_result(progress):
    domain, owner, _ = progress
    attach(domain, LIMB, "foot_left")
    unknown = measurement("unknown-shoes", boneRegion="foot_left", limbCoveringRendererPaths=None, footGeometry=None)
    with pytest.raises(AgentGatewayError, match=LIMB):
        attempt(domain, owner, [unknown])
    barefoot = measurement("explicitly-barefoot", boneRegion="foot_left", limbCoveringRendererPaths=None,
                           footGeometry={"side": "left", "footwearRendererPaths": [], "inactiveFootwearRendererPaths": []})
    assert attempt(domain, owner, [barefoot])["harnessChecks"][0]["evidenceRef"] == "explicitly-barefoot"
