import json
from pathlib import Path

from backend.skills.catalog import parse_skill_markdown, render_skill_markdown


ROOT = Path(__file__).resolve().parents[1] / "artifacts/skills/vrcforge-avatar-wardrobe"


def test_authorized_body_fit_survives_runtime_skill_projection(tmp_path):
    skill = parse_skill_markdown(ROOT / "SKILL.md")
    projected = tmp_path / "SKILL.md"
    projected.write_text(render_skill_markdown({**skill, "instructions": skill["body"]}), encoding="utf-8")
    loaded = parse_skill_markdown(projected)
    assert {"vrcforge_preview_blendshape_apply", "vrcforge_apply_blendshapes"} <= set(loaded["allowedTools"])
    body = loaded["body"]
    assert "默认保留全局体型" in body and "可恢复试调" in body
    assert "references/workflow.md" in body
    guide = (ROOT / "references/workflow.md").read_text(encoding="utf-8")
    assert "vrcforge_preview_blendshape_apply" in guide and "vrcforge_apply_blendshapes" in guide
    for text in (body, guide):
        assert "全局" in text and "基线" in text


def test_body_fit_workflow_requires_authority_and_preserves_baseline():
    workflow = json.loads((ROOT / "workflows/wardrobe-authoring.json").read_text(encoding="utf-8"))
    fit = workflow["communityWardrobeContract"]["bodyShapeFitting"]
    assert fit["defaultPreserveBody"] is True
    assert fit["requiresExplicitBodySizeAuthorization"] is True
    assert fit["existingScannedShapesOnly"] is True
    assert fit["preserveUnrelatedBodyFacePhysicsAndManualEdits"] is True
    assert fit["outfitSpecificFitRequiresBaselineRestore"] is True
    assert fit["globalChangeOnlyWhenExplicitlyRequested"] is True
    step = next(s for s in workflow["steps"] if s["name"] == "apply_authorized_existing_body_shapes")
    assert step["tool"] == "vrcforge_preview_blendshape_apply"
    assert "vrcforge_apply_blendshapes" in step["tools"]
    assert step["optional"] and step["runtimeApprovalRequired"] and step["runtimePermissionGateRequired"]
    assert workflow["checkpoint"]["required"]


def test_wardrobe_acceptance_preserves_core_checks_and_reports_minor_garment_fit():
    workflow = json.loads((ROOT / "workflows/wardrobe-authoring.json").read_text(encoding="utf-8"))
    acceptance = workflow["communityWardrobeContract"]["bodyShapeFitting"]["acceptance"]
    assert acceptance["feet"] == "inside_footwear_without_visible_protrusion_ground_penetration_or_suspension"
    assert acceptance["minorLocalGarmentFit"] == "report_without_blocking_core_acceptance_after_core_verified_and_existing_fit_controls_exhausted"
    assert acceptance["preserveAuthorMesh"] and acceptance["explicitScopeStillApplies"]


def test_wardrobe_limbs_preserve_author_shrink_only_on_verified_covered_surface():
    workflow = json.loads((ROOT / "workflows/wardrobe-authoring.json").read_text(encoding="utf-8"))
    limbs = workflow["communityWardrobeContract"]["bodyShapeFitting"]["acceptance"]["armsAndLegs"]
    assert limbs["regions"] == [
        "upper_arm_left", "upper_arm_right", "forearm_left", "forearm_right",
        "thigh_left", "thigh_right", "calf_left", "calf_right",
    ]
    assert set(limbs["coverageEvidence"]) == {
        "active_garment_renderer", "garment_skin_weights_on_exact_region", "actual_coverage_of_affected_surface",
    }
    assert limbs["accessoriesCountAsCoverage"] is False
    assert limbs["unverifiedCoverage"] == "indeterminate"
    assert limbs["exposedSurface"] == "must_be_intact_without_collapse_or_missing_faces"
    assert limbs["coveredSurface"] == "preserve_existing_author_shrink"
    assert limbs["permanentBuildTimeDeletion"] == (
        "retain_only_when_every_reachable_outfit_including_original_is_verified_to_cover_affected_surface"
    )
    for text in (parse_skill_markdown(ROOT / "SKILL.md")["body"], (ROOT / "references/workflow.md").read_text(encoding="utf-8")):
        assert "上臂、前臂、大腿" in text and "小腿" in text
        assert "蒙皮权重" in text and "饰品" in text
        assert "所有可达套装" in text and "受影响表面" in text


def test_wardrobe_chest_uses_author_default_motion_and_keeps_confirmed_stacks():
    workflow = json.loads((ROOT / "workflows/wardrobe-authoring.json").read_text(encoding="utf-8"))
    chest = workflow["communityWardrobeContract"]["bodyShapeFitting"]["acceptance"]["chest"]
    assert chest["reference"] == "author_default_motion_and_evidenced_coexistence"
    assert chest["compare"] == "body_and_enabled_garments_each_against_their_author_shape_mapping_and_weights"
    assert chest["coexistence"] == "keep_author_confirmed_stacks_flag_only_evidenced_exclusion_or_mismatch"
    assert chest["unverifiedEvidence"] == "indeterminate"
    for text in (parse_skill_markdown(ROOT / "SKILL.md")["body"], (ROOT / "references/workflow.md").read_text(encoding="utf-8")):
        assert "作者默认动画" in text and "共存" in text
        assert "素体" in text and "启用衣物" in text


def test_fit_tradeoff_requires_current_user_choice_in_projected_skill(tmp_path):
    skill = parse_skill_markdown(ROOT / "SKILL.md")
    projected = tmp_path / "SKILL.md"
    projected.write_text(render_skill_markdown({**skill, "instructions": skill["body"]}), encoding="utf-8")
    body = parse_skill_markdown(projected)["body"]
    for text in (body, (ROOT / "references/workflow.md").read_text(encoding="utf-8")):
        assert "取舍" in text and "旧偏好" in text and "当前" in text
        assert "删" in text and "专属引用" in text
    workflow = json.loads((ROOT / "workflows/wardrobe-authoring.json").read_text(encoding="utf-8"))
    choice = workflow["communityWardrobeContract"]["bodyShapeFitting"]["fitTradeoff"]
    assert choice["askUserBeforeChoosing"] is True
    assert choice["priorPreferencesAreContextNotDecision"] is True
    assert choice["reuseExplicitCurrentChoice"] is True
    assert choice["deleteSourceAssetsByDefault"] is False
