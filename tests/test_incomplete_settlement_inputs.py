"""Malformed runtime receipts must not settle an open TODO or authorize Core calls."""

import pytest

from backend.common.values import utc_now_iso
from backend.tasks.progress import ProgressEvidence
from backend.tools.contracts import AgentGatewayError
from tests.test_blendshape_impact_and_drivers import DRIVERS, IMPACT, driver_scan, impact
from tests.test_regional_geometry_settlement import measurement
from tests.test_todo_dual_gates_and_epoch import (
    AVATAR, RENDERER, SCOPE, apply, attempt, capture, check, progress, read, step,
)
from tests.test_wardrobe_auto_evidence import CHEST, EVIDENCE_KIND, LIMB, author_fx, bindings, chest_picture
from unity_mcp_tool_contract import (
    CORE_CONTRACT_UNKNOWN_CAUSE, CORE_CONTRACT_UNKNOWN_MESSAGE, core_tool_contract_blocker,
)


def _damage(receipt, field, invalid, variant):
    if variant == "empty":
        receipt["result"] = {}
    elif variant == "missing":
        del receipt["result"][field]
    else:
        receipt["result"][field] = invalid
    return receipt


def _switch(ref, before, after):
    return step("vrcforge_gesture_manager_set_parameter", ref, {
        "parameterName": "Outfit",
        "managerPath": "Manager",
        "beforeValue": before,
        "afterValue": after,
        "readbackVerified": True,
    }, write=True)


@pytest.mark.parametrize("variant", ["empty", "missing", "malformed"])
@pytest.mark.parametrize(("kind", "history", "field", "invalid"), [
    pytest.param("post_write_readback", lambda: [apply(), read()], "blendshapes",
                 [{"rendererPath": RENDERER, "blendshapeName": "Fit", "currentWeight": "37.5"}],
                 id="write-readback"),
    pytest.param("sibling_and_driver_check", lambda: [apply(), read(otherActiveBlendshapes=[])],
                 "otherActiveBlendshapes", "not-a-list", id="legacy-siblings"),
    pytest.param("sibling_and_driver_check", lambda: [apply(), step(DRIVERS, "drivers", driver_scan())],
                 "maShapeChangers", [None], id="driver-scan"),
    pytest.param("sibling_and_driver_check", lambda: [apply(), step(IMPACT, "impact", impact())],
                 "rendererCoverage", [{"rendererPath": RENDERER, "activeSiblingsComplete": "true"}],
                 id="geometry-siblings"),
    pytest.param("region_closeup_capture", lambda: [apply(), capture(scope="face")],
                 "captureScope", "unknown-scope", id="capture-scope"),
    pytest.param("region_closeup_capture",
                 lambda: [apply(), capture(cameraMode="free", cameraEvidence={"position": [1, 2, 3], "target": [0, 2, 3]})],
                 "cameraEvidence", {"position": "unknown", "target": True}, id="free-camera"),
    pytest.param("wardrobe_roundtrip_readback",
                 lambda: [apply(), _switch("away", 2, 3), capture("after-away"),
                          _switch("back", 3, 2), capture("after-back")],
                 "captureId", True, id="wardrobe-roundtrip"),
    pytest.param(CHEST, lambda: [author_fx(), bindings(), chest_picture()],
                 "focusRegion", "unknown-focus", id="author-chest-closeup"),
    pytest.param(LIMB, lambda: [measurement("limb", limbCoveringRendererPaths=[])],
                 "limbCoveringRendererPaths", [True], id="measured-limb"),
])
def test_incomplete_receipt_leaves_harness_check_open(progress, kind, history, field, invalid, variant):
    domain, owner, _ = progress
    rule = check(kind)
    if kind == CHEST:
        rule.update(region="chest", blendshapeNames=["ChestBig"])
    if kind == LIMB:
        rule.update(region="forearm_left")
    if kind in {CHEST, LIMB}:
        rule["observedAfter"] = utc_now_iso()
    domain.update("a", SCOPE, ProgressEvidence(), harness={"harnessChecks": [rule]})
    before = domain.find("a", SCOPE)
    steps = history()
    _damage(steps[-1], field, invalid, variant)

    with pytest.raises(AgentGatewayError, match=kind):
        attempt(domain, owner, steps)

    assert domain.find("a", SCOPE) == before


def test_roundtrip_cannot_verify_nonnumeric_parameter_values(progress):
    domain, owner, _ = progress
    domain.update("a", SCOPE, ProgressEvidence(),
                  harness={"harnessChecks": [check("wardrobe_roundtrip_readback")]})
    steps = [apply(), _switch("away", "first", "second"), capture("after-away"),
             _switch("back", "second", "first"), capture("after-back")]
    with pytest.raises(AgentGatewayError, match="wardrobe_roundtrip_readback"):
        attempt(domain, owner, steps)
    assert domain.find("a", SCOPE)["status"] == "in_progress"


@pytest.mark.parametrize("variant", ["empty", "missing", "malformed"])
def test_incomplete_chest_capture_cannot_record_a_passing_observation(progress, monkeypatch, variant):
    monkeypatch.setenv("VRCFORGE_WARDROBE_CHEST_EVIDENCE", "1")
    domain, owner, _ = progress
    rule = {**check(EVIDENCE_KIND), "region": "chest", "observedAfter": utc_now_iso()}
    domain.update("a", SCOPE, ProgressEvidence(), harness={"harnessChecks": [rule]})
    before = domain.find("a", SCOPE)
    facts = {"avatarPath": AVATAR, "rendererPath": RENDERER, "blendshapeNames": [],
             "outfitFinding": {"status": "normal"}, "layerFinding": "clear_in_measured_scope", "layerFit": {}}
    photo = chest_picture(imagePath="capture.png", wardrobeChestEvidence=facts)
    if variant == "empty":
        photo["result"]["wardrobeChestEvidence"] = {}
    elif variant == "missing":
        del facts["outfitFinding"]
    else:
        facts["outfitFinding"] = "normal"
    observation = {"checkId": EVIDENCE_KIND, "evidenceRef": "chest-close", "visualFinding": "未见异常"}

    with pytest.raises(AgentGatewayError, match="scoped wardrobe chest capture"):
        domain.update("a", {**SCOPE, "checkObservation": observation},
                      ProgressEvidence(harness=lambda: ([photo], 0)))
    with pytest.raises(AgentGatewayError, match=EVIDENCE_KIND):
        attempt(domain, owner, [photo])
    assert domain.find("a", SCOPE) == before


@pytest.mark.parametrize("version", [None, "", "   ", "bad", "199.0", False, True, {}, [], 199.0, -1])
def test_invalid_core_contract_always_blocks_normal_calls(version):
    assert core_tool_contract_blocker(version) == (CORE_CONTRACT_UNKNOWN_CAUSE, CORE_CONTRACT_UNKNOWN_MESSAGE)
