from pathlib import Path

from backend.skills.catalog import parse_skill_markdown, render_skill_markdown


ROOT = Path(__file__).resolve().parents[1] / "artifacts/skills/vrcforge-avatar-wardrobe"


def test_body_fit_remains_outfit_specific_after_render_and_load(tmp_path):
    skill = parse_skill_markdown(ROOT / "SKILL.md")
    projected = tmp_path / "SKILL.md"
    projected.write_text(render_skill_markdown({**skill, "instructions": skill["body"]}), encoding="utf-8")
    loaded = parse_skill_markdown(projected)
    assert loaded["recommendedTools"] == skill["recommendedTools"]
    body = loaded["body"]
    assert "保留全局体型" in body and "单套补偿" in body and "恢复" in body
    assert "取舍" in body and "当前" in body and "授权" in body
    assert "脚在鞋内" in body and "露肤区" in body


def test_clothing_coverage_and_shape_stacks_need_evaluated_evidence():
    guide = (ROOT / "references/workflow.md").read_text(encoding="utf-8")
    assert all(term in guide for term in ("蒙皮权重", "实际覆盖面", "饰品", "所有可达穿搭", "原装"))
    assert all(term in guide for term in ("作者默认动画", "素体", "启用衣物", "共存", "求值后"))
