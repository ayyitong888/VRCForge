from pathlib import Path

from backend.skills.catalog import parse_skill_markdown


SKILLS = Path(__file__).resolve().parents[1] / "artifacts/skills"


def test_animation_preserves_timing_and_explains_alternative_drivers():
    skill = parse_skill_markdown(SKILLS / "vrcforge-avatar-animation/SKILL.md")
    body = skill["body"]
    assert all(item in body for item in ("时间点", "插值", "恢复", "Write Defaults", "原生 FX"))
    assert "Merge Animator" in body and "VRCFury" in body
    assert "实际运行" in body and "双重驱动" in body


def test_menu_scope_includes_controls_and_shared_consumers():
    skill = parse_skill_markdown(SKILLS / "vrcforge-avatar-expression-menu/SKILL.md")
    body = skill["body"]
    assert "根菜单" in body and "其他分支" in body
    assert "共享" in body and "悬空引用" in body
    assert "Menu Installer" in body and "同步预算" in body
    assert "vrcforge_scan_avatar_controls" in skill["recommendedTools"]
