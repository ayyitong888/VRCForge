import json
from pathlib import Path

from agent_gateway import parse_skill_markdown, render_skill_markdown


ROOT = Path(__file__).resolve().parents[1] / "artifacts/skills/vrcforge-avatar-wardrobe"


def test_authorized_body_fit_survives_runtime_skill_projection(tmp_path):
    skill = parse_skill_markdown(ROOT / "SKILL.md")
    projected = tmp_path / "SKILL.md"
    projected.write_text(render_skill_markdown({**skill, "instructions": skill["body"]}), encoding="utf-8")
    loaded = parse_skill_markdown(projected)
    assert {"vrcforge_preview_blendshape_apply", "vrcforge_apply_blendshapes"} <= set(loaded["allowedTools"])
    body = loaded["body"]
    assert "默认保留" in body and "用户最新明确允许" in body
    assert "references/workflow.md" in body
    guide = (ROOT / "references/workflow.md").read_text(encoding="utf-8")
    for text in (body, guide):
        assert "vrcforge_preview_blendshape_apply" in text and "vrcforge_apply_blendshapes" in text
        assert "单套" in text and "全局" in text and "基线" in text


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
