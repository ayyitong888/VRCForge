from pathlib import Path

from backend.skills.catalog import parse_skill_markdown


ROOT = Path(__file__).resolve().parents[1] / "artifacts/skills/vrcforge-avatar-wardrobe"


def test_wardrobe_distinguishes_local_results_from_upload_budget():
    skill = parse_skill_markdown(ROOT / "SKILL.md")
    assert "vrcforge_list_execution_targets" in skill["recommendedTools"]
    assert "同步预算" in skill["body"] and "本地制作结果" in skill["body"]
    guide = (ROOT / "references/workflow.md").read_text(encoding="utf-8")
    assert "globalObjectId" in guide
    assert "共享参数" in guide and "时间线" in guide
