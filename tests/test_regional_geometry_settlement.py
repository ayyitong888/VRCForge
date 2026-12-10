import pytest

from backend.common.values import utc_now_iso
from backend.tasks.progress import ProgressEvidence
from backend.tasks.todo_regional_geometry import covered_limb_fit_readback, geometry_allows_acceptance
from backend.tools.contracts import AgentGatewayError
from tests.test_todo_dual_gates_and_epoch import AVATAR, RENDERER, SCOPE, apply, attempt, capture, check, progress, step


def attach_local_check(domain, region):
    evidence_check = {**check("region_closeup_capture"), "region": region, "observedAfter": utc_now_iso()}
    domain.update("a", SCOPE, ProgressEvidence(), harness={"harnessChecks": [evidence_check]})


def measurement(ref, *, kind="read", **overrides):
    result = {"gameObjectPath": RENDERER, "componentIndex": 0, "boneRegion": "forearm_left",
              "regionVertexCount": 65, "regionFiniteVertexCount": 65, "regionMeasuredVertexCount": 65,
              "bakedToRestScaleRatio": 1.0, "collapsedVertexRatio": 0.0}
    return {**step("vrcforge_inspect_skinned_mesh_deformation", ref, {**result, **overrides}), "kind": kind}


def topology(ref, removed, *, baseline="Neutral/Body", status="comparable"):
    return measurement(ref, referenceGeometry={"referenceGameObjectPath": baseline, "comparisonStatus": status,
                      "removedTriangleCount": removed}, geometryFindings=(
                          [{"code": "regional_triangles_removed", "severity": "abnormal"}] if removed else []))


@pytest.mark.parametrize("replace", [False, True])
@pytest.mark.parametrize("kind", ["read", "skill"])
def test_legacy_collapse_blocks_completion_despite_old_healthy_read_and_later_photo(progress, replace, kind):
    domain, owner, _ = progress
    attach_local_check(domain, "forearm_left")
    before = domain.find("a", SCOPE)
    earlier = measurement("old-healthy", kind=kind)
    collapsed = measurement("collapsed", kind=kind, collapsedVertexRatio=54 / 65, bakedToRestScaleRatio=0.4332)
    photo = capture("new-photo", framingKind="region_closeup", focusRegion="arm_left")
    with pytest.raises(AgentGatewayError, match="collapsed"):
        attempt(domain, owner, [earlier, collapsed, photo], replace=replace)
    assert domain.find("a", SCOPE) == before

    fixed = measurement("fixed", kind=kind, bakedToRestScaleRatio=0.88,
                        referenceGeometry={"comparisonStatus": "comparable", "displacement": {"p95Meters": 0.03}})
    completed = attempt(domain, owner, [earlier, collapsed, photo, fixed], replace=replace)
    assert completed["harnessChecks"][0]["evidenceRef"] == "fixed"


def test_topology_loss_requires_same_reference_comparable_remeasurement(progress):
    domain, owner, _ = progress
    attach_local_check(domain, "forearm_left")
    removed = topology("removed-faces", 939)
    attempts = [removed, measurement("no-reference"), topology("different-reference", 0, baseline="Other/Body"),
                topology("not-comparable", None, status="incompatible_vertex_mapping")]
    with pytest.raises(AgentGatewayError, match="removed-faces"):
        attempt(domain, owner, attempts)
    completed = attempt(domain, owner, [*attempts, topology("restored-faces", 0)])
    assert completed["harnessChecks"][0]["evidenceRef"] == "restored-faces"


def test_broad_arm_check_cannot_use_healthy_other_side_or_component_to_hide_collapse(progress):
    domain, owner, _ = progress
    attach_local_check(domain, "arm")
    collapsed = measurement("left-finding", geometryFindings=[{"code": "regional_vertices_collapsed", "severity": "abnormal"}])
    opposite = measurement("right-healthy", boneRegion="forearm_right")
    other_component = measurement("second-component", componentIndex=1)
    with pytest.raises(AgentGatewayError, match="left-finding"):
        attempt(domain, owner, [collapsed, opposite, other_component])


def test_side_renderer_and_avatar_exclude_unrelated_findings(progress):
    domain, owner, _ = progress
    attach_local_check(domain, "forearm_left")
    healthy = measurement("left-healthy")
    opposite = measurement("right-collapsed", boneRegion="forearm_right", collapsedVertexRatio=0.8)
    other_renderer = measurement("other-renderer-collapsed", gameObjectPath=f"{AVATAR}/Other", collapsedVertexRatio=0.8)
    other_avatar = measurement("other-avatar-collapsed", avatarPath="Other", collapsedVertexRatio=0.8)
    completed = attempt(domain, owner, [healthy, opposite, other_renderer, other_avatar])
    assert completed["harnessChecks"][0]["evidenceRef"] == "left-healthy"


def test_chest_abnormality_blocks_closeup_even_though_healthy_geometry_cannot_replace_it(progress):
    domain, owner, _ = progress
    attach_local_check(domain, "chest")
    photo = capture("chest-photo", framingKind="region_closeup", focusRegion="chest")
    bad = measurement("bad-chest", boneRegion="chest", collapsedVertexRatio=0.4)
    with pytest.raises(AgentGatewayError, match="bad-chest"):
        attempt(domain, owner, [bad, photo])
    healthy = measurement("healthy-chest", boneRegion="chest")
    with pytest.raises(AgentGatewayError, match="Missing TODO evidence"):
        attempt(domain, owner, [bad, healthy])
    assert attempt(domain, owner, [bad, healthy, photo])["harnessChecks"][0]["evidenceRef"] == "chest-photo"


def test_a_write_and_photo_do_not_prove_that_an_earlier_abnormality_was_fixed(progress):
    domain, owner, _ = progress
    attach_local_check(domain, "forearm_left")
    collapsed = measurement("before-write-collapse", collapsedVertexRatio=0.8)
    correction = apply("write")
    photo = capture("photo-after-write", framingKind="region_closeup", focusRegion="arm_left")
    with pytest.raises(AgentGatewayError, match="before-write-collapse"):
        attempt(domain, owner, [collapsed, correction, photo])
    recovered = measurement("measured-after-write")
    assert attempt(domain, owner, [collapsed, correction, photo, recovered])["harnessChecks"][0]["evidenceRef"] == "measured-after-write"


@pytest.mark.parametrize("unsettled_write", [False, True])
def test_latest_anomaly_blocks_even_if_reopened_todo_has_a_previously_verified_check(progress, unsettled_write):
    domain, owner, _ = progress
    prior_check = {**check("region_closeup_capture"), "region": "forearm_left", "observedAfter": utc_now_iso(),
                   "status": "verified", "evidenceRef": "earlier-verified-image"}
    domain.update("a", SCOPE, ProgressEvidence(), harness={"harnessChecks": [prior_check]})
    collapsed = measurement("later-collapse", collapsedVertexRatio=0.8)
    steps = [collapsed]
    if unsettled_write:
        changed = apply("unsettled-change")
        changed["result"].update(ok=False, mutationStarted=True)
        steps.append(changed)
    with pytest.raises(AgentGatewayError, match="later-collapse"):
        attempt(domain, owner, steps)


def test_orphaned_vertices_require_same_baseline_coverage_to_recover(progress):
    domain, owner, _ = progress
    attach_local_check(domain, "forearm_left")
    def orphan_read(ref, count, baseline="Neutral/Body"):
        return measurement(ref, referenceGeometry={"comparisonStatus": "comparable",
            "referenceGameObjectPath": baseline, "newlyOrphanedVertexCount": count},
            geometryFindings=[{"code": "regional_vertices_orphaned", "severity": "abnormal"}] if count else [])

    orphaned = orphan_read("orphaned-vertices", 5)
    other_reference = orphan_read("other-reference", 0, baseline="Other/Body")
    with pytest.raises(AgentGatewayError, match="regional_vertices_orphaned"):
        attempt(domain, owner, [orphaned, other_reference, measurement("ordinary-scan")])
    fixed = orphan_read("reattached-vertices", 0)
    assert attempt(domain, owner, [orphaned, other_reference, fixed])["harnessChecks"][0]["evidenceRef"] == "reattached-vertices"


def test_unmeasurable_surface_needs_real_measurement_even_when_a_later_picture_is_available(progress):
    domain, owner, _ = progress
    attach_local_check(domain, "forearm_left")
    empty = measurement("no-covered-skin", regionMeasuredVertexCount=0,
                        geometryFindings=[{"code": "regional_surface_unmeasurable", "severity": "indeterminate"}])
    opposite = measurement("other-arm-visible", boneRegion="forearm_right")
    photo = capture("new-frame", framingKind="region_closeup", focusRegion="arm_left")
    with pytest.raises(AgentGatewayError, match="regional_surface_unmeasurable"):
        attempt(domain, owner, [empty, opposite, photo])
    accepted = attempt(domain, owner, [empty, opposite, photo, measurement("restored-regional-surface")])
    assert accepted["harnessChecks"][0]["evidenceRef"] == "restored-regional-surface"


def test_incompatible_reference_needs_the_same_reference_comparable_result(progress):
    domain, owner, _ = progress
    attach_local_check(domain, "forearm_left")
    reference = {"referenceGameObjectPath": "Neutral/Body", "referenceScenePath": "Neutral.unity"}
    incompatible = measurement("reindexed-after-build", referenceGeometry={**reference, "comparisonStatus": "incompatible_vertex_mapping"},
                               geometryFindings=[{"code": "regional_reference_incompatible", "severity": "indeterminate"}])
    wrong_scene = measurement("other-scene", referenceGeometry={**reference, "referenceScenePath": "Other.unity", "comparisonStatus": "comparable"})
    photo = capture("new-frame", framingKind="region_closeup", focusRegion="arm_left")
    with pytest.raises(AgentGatewayError, match="regional_reference_incompatible"):
        attempt(domain, owner, [incompatible, wrong_scene, photo, measurement("ordinary-scan")])
    comparable = measurement("comparable-reference", referenceGeometry={**reference, "comparisonStatus": "comparable"})
    assert attempt(domain, owner, [incompatible, wrong_scene, photo, comparable])["harnessChecks"][0]["evidenceRef"] == "comparable-reference"


def layer_pair(inner, outer, *, protruding=0, indeterminate=0):
    return {"innerPath": inner, "outerPath": outer, "confirmedProtrudingCount": protruding,
            "indeterminateCount": indeterminate,
            "status": "protrusion" if protruding else "indeterminate" if indeterminate else "clear_in_measured_scope"}


def layer_read(ref, *pairs):
    return measurement(ref, boneRegion="chest", layerFit={"activeLayerPairs": list(pairs)})


@pytest.mark.parametrize(("protruding", "indeterminate", "reason"), [
    (2, 0, "layer_protrusion"), (0, 7, "layer_indeterminate"),
])
def test_layer_findings_keep_visual_acceptance_open_until_exact_pair_remeasured(progress, protruding, indeterminate, reason):
    domain, owner, _ = progress
    attach_local_check(domain, "chest")
    dress, apron = f"{AVATAR}/Dress", f"{AVATAR}/Apron"
    fit = layer_read("measured-bad-layer", layer_pair(dress, apron, protruding=protruding, indeterminate=indeterminate))
    other_layer = layer_read("measured-unrelated-layer", layer_pair(dress, f"{AVATAR}/Coat"))
    photo = capture("fresh-closeup", framingKind="region_closeup", focusRegion="chest")
    with pytest.raises(AgentGatewayError, match=reason):
        attempt(domain, owner, [fit, other_layer, photo], replace=True)
    current = domain.find("a", SCOPE)
    assert current["status"] == "in_progress"
    assert current["harnessChecks"][0]["status"] == "open"

    fixed = layer_read("same-layer-verified", layer_pair(dress, apron))
    assert attempt(domain, owner, [fit, fixed, photo])["harnessChecks"][0]["evidenceRef"] == "fresh-closeup"


def test_layer_findings_use_the_scoped_garment_even_from_body_measurement(progress):
    domain, owner, _ = progress
    dress, apron = f"{AVATAR}/Dress", f"{AVATAR}/Apron"
    evidence_check = {**check("region_closeup_capture"), "region": "chest", "rendererPath": dress,
                      "observedAfter": utc_now_iso()}
    domain.update("a", SCOPE, ProgressEvidence(), harness={"harnessChecks": [evidence_check]})
    fit = layer_read("dress-over-apron", layer_pair(dress, apron, protruding=2))
    photo = capture("dress-closeup", framingKind="region_closeup", focusRegion="chest", focusRendererPath=dress)
    with pytest.raises(AgentGatewayError, match="dress-over-apron"):
        attempt(domain, owner, [fit, photo])


def chest_weights(ref, weights, group=("Shape A", "Shape B"), **extras):
    return measurement(ref, boneRegion="chest", chestGeometry={
        "exclusiveBlendshapeNames": list(group),
        "blendshapeWeights": [{"name": name, "weight": weight} for name, weight in weights.items()],
        **extras,
    })


def test_declared_exclusivity_requires_finite_positive_readback_on_exact_same_group(progress):
    domain, owner, _ = progress
    attach_local_check(domain, "chest")
    stacked = chest_weights("stacked", {"Shape A": 87.5, "Shape B": 15}, coActive=False)
    unrelated = chest_weights("other-group", {"Shape A": 20, "Shape C": 0}, ("Shape A", "Shape C"))
    no_result = chest_weights("unresolved", {"Shape A": 20})
    photo = capture("closeup", framingKind="region_closeup", focusRegion="chest")
    with pytest.raises(AgentGatewayError, match="mutually_exclusive_blendshapes_active"):
        attempt(domain, owner, [stacked, unrelated, photo])
    with pytest.raises(AgentGatewayError, match="exclusive_blendshape_weights_unmeasured"):
        attempt(domain, owner, [stacked, no_result, photo])

    resolved = chest_weights("exclusive-readback", {"Shape A": 20, "Shape B": -12}, ("Shape B", "Shape A"),
                             coActive=True, upperFullnessMm=150)
    assert attempt(domain, owner, [stacked, no_result, resolved, photo])["harnessChecks"][0]["evidenceRef"] == "closeup"


def test_unspecified_exclusive_family_is_not_inferred_from_geometry_or_weights(progress):
    domain, owner, _ = progress
    attach_local_check(domain, "chest")
    observed = chest_weights("intentional-shape-combination", {"Shape A": 87.5, "Shape B": 15}, (),
                             coActive=True, bustMinusUnderbustMm=130)
    photo = capture("closeup", framingKind="region_closeup", focusRegion="chest")
    assert attempt(domain, owner, [observed, photo])["harnessChecks"][0]["evidenceRef"] == "closeup"


@pytest.mark.parametrize("issue", ["protrusion", "indeterminate", "inactive-declared-layer"])
def test_abnormal_read_is_not_eligible_for_generic_todo_completion(progress, issue):
    domain, owner, _ = progress
    dress, apron = f"{AVATAR}/Dress", f"{AVATAR}/Apron"
    tool = "vrcforge_inspect_skinned_mesh_deformation"
    domain.update("a", {**SCOPE, "completionChecks": [{"tool": tool, "result": {"ok": True}}]}, ProgressEvidence())
    bad_pair = layer_pair(dress, apron, protruding=int(issue == "protrusion"), indeterminate=int(issue == "indeterminate"))
    bad = layer_read("bad-read", bad_pair)["result"] if issue != "inactive-declared-layer" else measurement(
        "bad-read", boneRegion="chest", layerFit={"unmeasuredDeclaredPairs": [{"innerPath": dress, "outerPath": apron}]}
    )["result"]
    domain.advance(SCOPE["sessionId"], SCOPE["projectRoot"], [{"tool": tool, "id": "bad-read", "arguments": {}, "result": bad}])
    assert domain.find("a", SCOPE)["status"] == "in_progress"
    assert not domain.find("a", SCOPE)["completionEvidence"]
    for replace in (False, True):
        with pytest.raises(AgentGatewayError, match="accepted regional geometry measurement"):
            attempt(domain, owner, [], replace=replace)

    healthy = layer_read("clean-read", layer_pair(dress, apron))["result"]
    domain.advance(SCOPE["sessionId"], SCOPE["projectRoot"], [{"tool": tool, "id": "clean-read", "arguments": {}, "result": healthy}])
    assert domain.find("a", SCOPE)["completionEvidence"] == {"0": "clean-read"}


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


def test_local_sleeve_residual_allows_core_forearm_completion_and_keeps_raw_evidence(progress):
    domain, owner, _ = progress
    attach_local_check(domain, "forearm_left")
    receipt = sleeve_read("qualified-local-sleeve")
    assert geometry_allows_acceptance(receipt["result"])
    completed = attempt(domain, owner, [receipt])
    assert completed["harnessChecks"][0]["evidenceRef"] == "qualified-local-sleeve"
    pair = receipt["result"]["layerFit"]["activeLayerPairs"][0]
    assert (pair["status"], pair["confirmedProtrudingCount"], pair["indeterminateCount"]) == ("protrusion", 9, 49)
    report, = covered_limb_fit_readback(receipt["result"])
    assert report["status"] == "advisory"
    assert report["maximumConfirmedDepthMm"] == 7.015
    assert report["indeterminateRatio"] == pytest.approx(49 / 253)
    assert report["message"] == "确认穿出 9 点，最深 7.01 mm，19.4% 的点看不清。"


def test_majority_unreadable_is_reported_and_cannot_clear_the_fit(progress):
    domain, owner, _ = progress
    attach_local_check(domain, "forearm_left")
    measurement = sleeve_read("mostly-obscured", unknown=208)
    result = measurement["result"]
    report, = covered_limb_fit_readback(result)
    assert report["status"] == "indeterminate" and report["visibility"] == "看不清"
    assert report["confirmedProtrudingCount"] == 9 and report["maximumConfirmedDepthMm"] == 7.015
    assert report["indeterminateRatio"] == pytest.approx(208 / 253)
    assert not geometry_allows_acceptance(result)
    with pytest.raises(AgentGatewayError, match="mostly-obscured.*layer_indeterminate"):
        attempt(domain, owner, [measurement])


@pytest.mark.parametrize(("diameter", "status"), [(40, "extreme_depth"), (44, "advisory"), (80, "advisory")])
def test_depth_limit_scales_with_limb_thickness_and_requires_exceeding_it(diameter, status):
    result = sleeve_read("relative-depth", depth=11, protruding=160, limbRestDiameterMm=diameter)["result"]
    report, = covered_limb_fit_readback(result)
    assert report["confirmedProtrudingCount"] == 160
    assert report["extremeDepthLimitMm"] == diameter / 4
    assert report["status"] == status
    assert geometry_allows_acceptance(result) == (status == "advisory")


def test_generic_core_todo_can_bind_the_local_sleeve_receipt(progress):
    domain, _, _ = progress
    receipt = sleeve_read("local-sleeve-core")
    domain.update("a", {**SCOPE, "completionChecks": [
        {"tool": receipt["tool"], "result": {"ok": True}}
    ]}, ProgressEvidence())
    domain.advance(SCOPE["sessionId"], SCOPE["projectRoot"], [{
        "tool": receipt["tool"], "id": receipt["actionId"], "arguments": {}, "result": receipt["result"],
    }])
    assert domain.find("a", SCOPE)["completionEvidence"] == {"0": "local-sleeve-core"}


@pytest.mark.parametrize("case", ["zero_candidates", "no_layer_fit", "second_cover_unmeasured"])
def test_generic_completion_requires_fit_samples_on_each_verified_cover(progress, case):
    domain, owner, _ = progress
    receipt, missing = unmeasured_sleeve_read(case)
    tool = receipt["tool"]
    domain.update("a", {**SCOPE, "completionChecks": [{"tool": tool, "result": {"ok": True}}]}, ProgressEvidence())
    domain.advance(SCOPE["sessionId"], SCOPE["projectRoot"], [{
        "tool": tool, "id": receipt["actionId"], "arguments": {}, "result": receipt["result"],
    }])
    assert domain.find("a", SCOPE)["status"] == "in_progress"
    assert not domain.find("a", SCOPE)["completionEvidence"]
    with pytest.raises(AgentGatewayError, match="accepted regional geometry measurement"):
        attempt(domain, owner, [])
    report, = [row for row in covered_limb_fit_readback(receipt["result"]) if row["outerPath"] == missing]
    assert report["status"] == "indeterminate" and report["visibility"] == "看不清"
    assert report["candidateVertexCount"] == 0
    assert report["message"] == "没量到穿模样本，当前看不清。"


def test_local_sleeve_residual_does_not_verify_an_explicit_outer_garment_check(progress):
    domain, owner, _ = progress
    sleeve = f"{AVATAR}/Outfit/Sleeve"
    evidence_check = {**check("region_closeup_capture"), "region": "forearm_left",
                      "rendererPath": sleeve, "observedAfter": utc_now_iso()}
    domain.update("a", SCOPE, ProgressEvidence(), harness={"harnessChecks": [evidence_check]})
    photo = capture("photo", framingKind="region_closeup", focusRegion="arm_left", focusRendererPath=sleeve)
    with pytest.raises(AgentGatewayError, match="layer_protrusion"):
        attempt(domain, owner, [sleeve_read("qualified-but-garment-check"), photo])


def test_advisory_does_not_clear_previous_unqualified_layer_evidence(progress):
    domain, owner, _ = progress
    attach_local_check(domain, "forearm_left")
    earlier = sleeve_read("unqualified-crossing")
    del earlier["result"]["layerFit"]["activeLayerPairs"][0]["candidateVertexCount"]
    with pytest.raises(AgentGatewayError, match="unqualified-crossing"):
        attempt(domain, owner, [earlier, sleeve_read("later-local-advisory")])


@pytest.mark.parametrize("overrides", [
    {"boneRegion": None},
    {"boneRegion": "forearm"},
    {"boneRegion": "foot_left"},
    {"boneRegion": "chest"},
    {"regionMeasuredVertexCount": 0},
    {"regionFiniteVertexCount": 64},
    {"regionOrphanedVertexCount": 1},
    {"collapsedVertexRatio": 1 / 65, "limbCoveringRendererPaths": []},
    {"geometryFindings": [{"code": "regional_triangles_removed", "severity": "abnormal"}]},
    {"geometryFindings": [{"code": "regional_reference_incompatible", "severity": "indeterminate"}]},
])
def test_local_residual_does_not_override_wrong_scope_or_unhealthy_core(overrides):
    assert not geometry_allows_acceptance(sleeve_read("still-blocked", **overrides)["result"])


@pytest.mark.parametrize("case", ["no_coverage", "unaccounted_vertices", "unmeasured_pair", "additional_crossing",
                                  "wrong_inner", "no_active_declaration", "missing_diameter", "missing_depth"])
def test_local_residual_requires_qualified_partial_coverage(case):
    result = sleeve_read(f"unqualified-{case}")["result"]
    fit = result["layerFit"]
    pair = fit["activeLayerPairs"][0]
    if case == "no_coverage":
        pair.update(confirmedProtrudingCount=0, confirmedClearCount=0, indeterminateCount=253, status="indeterminate")
    elif case == "unaccounted_vertices":
        pair["candidateVertexCount"] += 1
    elif case == "unmeasured_pair":
        fit["unmeasuredDeclaredPairs"].append({"innerPath": RENDERER, "outerPath": f"{AVATAR}/Cuff"})
    elif case == "additional_crossing":
        fit["activeLayerPairs"].append(layer_pair(RENDERER, f"{AVATAR}/Lining", protruding=1))
    elif case == "wrong_inner":
        pair["innerPath"] = f"{AVATAR}/OtherBody"
    elif case == "no_active_declaration":
        fit["declaredLayers"][-1]["active"] = False
    elif case == "missing_diameter":
        del result["limbRestDiameterMm"]
    else:
        del pair["maximumConfirmedDepthMm"]
    assert not geometry_allows_acceptance(result)


def test_indeterminate_layer_summary_without_pairs_does_not_count_as_coverage():
    result = sleeve_read("unknown-fit")["result"]
    result["layerFit"] = {"status": "indeterminate", "activeLayerPairs": []}
    assert not geometry_allows_acceptance(result)


def foot_plane_read(ref, relation, *, point_y=0, shoe="Shoe"):
    return measurement(ref, boneRegion="foot_left", footGeometry={
        "referencePlane": {"point": {"x": 0, "y": point_y, "z": 0}, "normal": {"x": 0, "y": 1, "z": 0}},
        "footwearRendererPaths": [f"{AVATAR}/{shoe}"],
        "soleSampleCount": 0 if relation == "unavailable" else 120,
        "soleLowestPointRelation": relation,
    })


@pytest.mark.parametrize("relation", ["below_plane", "above_plane", "unavailable"])
def test_typed_sole_relation_blocks_until_same_plane_and_shoe_are_verified(progress, relation):
    domain, owner, _ = progress
    attach_local_check(domain, "foot_left")
    abnormal = foot_plane_read("bad-sole", relation)
    assert not geometry_allows_acceptance(abnormal["result"])
    other_plane = foot_plane_read("other-plane", "on_plane", point_y=0.2)
    other_shoe = foot_plane_read("other-shoe", "on_plane", shoe="Boot")
    photo = capture("photo", framingKind="region_closeup", focusRegion="foot_left")
    with pytest.raises(AgentGatewayError, match="bad-sole"):
        attempt(domain, owner, [abnormal, other_plane, other_shoe, photo])
    fixed = foot_plane_read("same-sole", "on_plane")
    assert geometry_allows_acceptance(fixed["result"])
    assert attempt(domain, owner, [abnormal, other_plane, other_shoe, photo, fixed])["harnessChecks"][0]["evidenceRef"] == "same-sole"


def test_explicit_shoe_check_cannot_use_clear_shoe_surface_to_hide_bad_sole_height(progress):
    domain, owner, _ = progress
    shoe = f"{AVATAR}/Shoe"
    evidence_check = {**check("region_closeup_capture"), "region": "foot_left", "rendererPath": shoe,
                      "observedAfter": utc_now_iso()}
    domain.update("a", SCOPE, ProgressEvidence(), harness={"harnessChecks": [evidence_check]})
    bad = foot_plane_read("shoe-below-plane", "below_plane")
    bad["result"]["layerFit"] = {"activeLayerPairs": [layer_pair(RENDERER, shoe)]}
    photo = capture("shoe-photo", framingKind="region_closeup", focusRegion="foot_left", focusRendererPath=shoe)
    with pytest.raises(AgentGatewayError, match="footwear_sole_reference_plane_clearance"):
        attempt(domain, owner, [bad, photo])


def authored_shrink_read(ref, **overrides):
    return measurement(ref, **{
        "collapsedVertexRatio": 1.0,
        "bakedToRestScaleRatio": 0.08,
        "regionOrphanedVertexCount": 0,
        "geometryFindings": [{"code": "regional_vertices_collapsed", "severity": "abnormal"}],
        **overrides,
    })


@pytest.mark.parametrize("region, garment", [("forearm_left", "Sleeve"), ("calf_right", "TrouserLeg")])
def test_measured_author_shrink_passes_with_same_limb_currently_covered(progress, region, garment):
    domain, owner, _ = progress
    attach_local_check(domain, region)
    covered = sleeve_read("author-default-covered", boneRegion=region, garment=garment,
                          unknown=0, protruding=0, depth=None, collapsedVertexRatio=1.0,
                          bakedToRestScaleRatio=0.08, geometryFindings=[
                              {"code": "regional_vertices_collapsed", "severity": "abnormal"}
                          ])
    assert geometry_allows_acceptance(covered["result"])
    assert attempt(domain, owner, [covered])["harnessChecks"][0]["evidenceRef"] == "author-default-covered"
    assert covered["result"]["collapsedVertexRatio"] == 1.0


@pytest.mark.parametrize("coverage", [{}, {"limbCoveringRendererPaths": []},
                                      {"limbCoveringRendererPaths": [RENDERER]}])
def test_full_author_shrink_blocks_without_exact_current_clothing_coverage(progress, coverage):
    domain, owner, _ = progress
    attach_local_check(domain, "forearm_left")
    unavailable = authored_shrink_read("author-shrink-limb-exposed", **coverage)
    opposite = authored_shrink_read("only-other-forearm-covered", boneRegion="forearm_right",
                                   limbCoveringRendererPaths=[f"{AVATAR}/OtherSleeve"])
    photo = capture("arm-photo", framingKind="region_closeup", focusRegion="arm_left")
    assert not geometry_allows_acceptance(unavailable["result"])
    with pytest.raises(AgentGatewayError, match="author-shrink-limb-exposed.*regional_vertices_collapsed"):
        attempt(domain, owner, [unavailable, opposite, photo])


@pytest.mark.parametrize("issue, overrides", [
    ("regional_triangles_removed", {"referenceGeometry": {"comparisonStatus": "comparable", "referenceGameObjectPath": "Neutral/Body",
                                                           "removedTriangleCount": 16}}),
    ("regional_vertices_orphaned", {"regionOrphanedVertexCount": 4}),
    ("regional_surface_unmeasurable", {"regionMeasuredVertexCount": 0, "geometryFindings": [
        {"code": "regional_surface_unmeasurable", "severity": "indeterminate"}
    ]}),
    ("layer_protrusion", {"layerFit": {"activeLayerPairs": [layer_pair(RENDERER, f"{AVATAR}/Outfit/Sleeve", protruding=2)]}}),
])
def test_covered_author_shrink_never_waives_topology_surface_or_fit(progress, issue, overrides):
    domain, owner, _ = progress
    attach_local_check(domain, "forearm_left")
    covered = authored_shrink_read("covered-but-blocked", limbCoveringRendererPaths=[f"{AVATAR}/Outfit/Sleeve"], **overrides)
    assert not geometry_allows_acceptance(covered["result"])
    with pytest.raises(AgentGatewayError, match=issue):
        attempt(domain, owner, [covered])


def test_current_outfit_coverage_does_not_clear_previously_exposed_collapse(progress):
    domain, owner, _ = progress
    attach_local_check(domain, "forearm_left")
    exposed = authored_shrink_read("previous-exposed-limb", limbCoveringRendererPaths=[])
    covered = sleeve_read("now-covered", unknown=0, protruding=0, depth=None, collapsedVertexRatio=1.0)
    with pytest.raises(AgentGatewayError, match="previous-exposed-limb"):
        attempt(domain, owner, [exposed, covered])
