import pytest

from backend.tasks.progress import ProgressEvidence
from tests.test_todo_dual_gates_and_epoch import AVATAR, RENDERER, SCOPE, progress, step


def measurement(ref, *, kind="read", **overrides):
    result = {"gameObjectPath": RENDERER, "componentIndex": 0, "boneRegion": "forearm_left",
              "regionVertexCount": 65, "regionFiniteVertexCount": 65, "regionMeasuredVertexCount": 65,
              "bakedToRestScaleRatio": 1.0, "collapsedVertexRatio": 0.0}
    return {**step("vrcforge_inspect_skinned_mesh_deformation", ref, {**result, **overrides}), "kind": kind}


def layer_pair(inner, outer, *, protruding=0, indeterminate=0):
    return {"innerPath": inner, "outerPath": outer, "confirmedProtrudingCount": protruding,
            "indeterminateCount": indeterminate,
            "status": "protrusion" if protruding else "indeterminate" if indeterminate else "clear_in_measured_scope"}


def sleeve_read(ref, *, unknown=49, protruding=9, depth=7.015, garment="Sleeve", **overrides):
    sleeve = f"{AVATAR}/Outfit/{garment}"
    pair = {
        **layer_pair(RENDERER, sleeve, protruding=protruding, indeterminate=unknown),
        "candidateVertexCount": 253, "confirmedClearCount": 253 - unknown - protruding, "maximumConfirmedDepthMm": depth,
    }
    fit = {"status": pair["status"], "declaredLayers": [{"path": path, "active": True} for path in (RENDERER, sleeve)],
           "activeLayerPairs": [pair], "unmeasuredDeclaredPairs": [], "comparesEachOuterToInner": True}
    return measurement(ref, **{"regionOrphanedVertexCount": 0, "bakedToRestScaleRatio": 1.0586617,
                               "regionVertexCount": 253, "regionFiniteVertexCount": 253, "regionMeasuredVertexCount": 253,
                               "limbCoveringRendererPaths": [sleeve], "limbRestDiameterMm": 56, "layerFit": fit, **overrides})


def unmeasured_sleeve_read(case):
    receipt = sleeve_read(f"{case}-fit", unknown=0, protruding=0, depth=None)
    result = receipt["result"]
    missing = result["limbCoveringRendererPaths"][0]
    if case == "no_layer_fit":
        del result["layerFit"]
    elif case == "zero_candidates":
        result["layerFit"]["activeLayerPairs"][0].update(candidateVertexCount=0, confirmedClearCount=0)
    else:
        missing = f"{AVATAR}/Outfit/Lining"
        result["limbCoveringRendererPaths"].append(missing)
        result["layerFit"]["declaredLayers"].append({"path": missing, "active": True})
    return receipt, missing


@pytest.mark.parametrize("case", ["protrusion", "mostly_unreadable", "zero_candidates", "no_layer_fit",
                                  "missing_pair", "topology_loss", "collapsed", "bad_sole_height"])
def test_registered_measurement_returns_measured_facts_without_threshold_verdict(progress, case):
    domain, _, _ = progress
    args = {"boneRegion": "forearm_left"}
    tool = "vrcforge_inspect_skinned_mesh_deformation"
    domain.update("a", {**SCOPE, "completionChecks": [{"tool": tool, "arguments": args}]}, ProgressEvidence())
    if case in {"zero_candidates", "no_layer_fit", "missing_pair"}:
        receipt, _ = unmeasured_sleeve_read(case)
    else:
        receipt = sleeve_read(case, unknown=208 if case == "mostly_unreadable" else 49,
                              collapsedVertexRatio=0.95 if case == "collapsed" else 0,
                              geometryFindings=[{"code": case, "severity": "abnormal"}])
    facts = receipt["result"]
    domain.advance(SCOPE["sessionId"], SCOPE["projectRoot"], [
        {"tool": tool, "arguments": args, "id": case, "result": facts}])
    assert domain.find("a", SCOPE)["completionEvidence"] == {"0": case}
    assert facts["regionMeasuredVertexCount"] == 253
