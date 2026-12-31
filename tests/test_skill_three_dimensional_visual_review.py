from pathlib import Path

from backend.skills.catalog import parse_skill_markdown


ROOT = Path(__file__).resolve().parents[1]


def test_shared_visual_evidence_is_adaptive_and_not_a_question_policy():
    common = (ROOT / "artifacts/skills/_shared/common-avatar-rules.md").read_text(encoding="utf-8")
    assert all(term in common for term in ("斜视", "近景", "遮挡", "多个状态", "静态配置", "实际观察"))
    assert "call_user" not in common
    for relative in (
        "artifacts/skills/vrcforge-avatar-wardrobe",
        "examples/skill-packages/vrcforge-avatar-head-transplant",
        "examples/skill-packages/vrcforge-avatar-part-transplant",
    ):
        skill = parse_skill_markdown(ROOT / relative / "SKILL.md")
        assert "遮挡" in skill["body"]
        assert "references/workflow.md" in skill["supportFiles"]
