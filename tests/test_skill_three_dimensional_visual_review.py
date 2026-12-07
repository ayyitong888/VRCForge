from pathlib import Path

import pytest

from backend.skills.catalog import parse_skill_markdown, render_skill_markdown


ROOT = Path(__file__).parents[1]
SOURCES = (
    "artifacts/skills/vrcforge-avatar-wardrobe",
    "examples/skill-packages/vrcforge-avatar-head-transplant",
    "examples/skill-packages/vrcforge-avatar-part-transplant",
)


@pytest.mark.parametrize("relative", SOURCES)
def test_adaptive_3d_observation_survives_skill_projection(relative, tmp_path):
    source = ROOT / relative
    skill = parse_skill_markdown(source / "SKILL.md")
    projected = tmp_path / "SKILL.md"
    projected.write_text(render_skill_markdown({**skill, "instructions": skill["body"]}), encoding="utf-8")
    body = parse_skill_markdown(projected)["body"]
    assert "references/workflow.md" in body
    assert "遮挡" in body and "references/common-avatar-rules.md#观察验收与提问时机" in body
    common = (ROOT / "artifacts/skills/_shared/common-avatar-rules.md").read_text(encoding="utf-8")
    assert all(word in common for word in ("vrcforge_call_user", "阻塞", "授权缺口", "不可逆取舍"))
    guide = (source / "references/workflow.md").read_text(encoding="utf-8")
    assert "近景" in guide or "视角" in guide
