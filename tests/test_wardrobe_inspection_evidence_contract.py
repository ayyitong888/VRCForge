"""Wardrobe evidence must identify actual controls and distinguish sampled data."""
from pathlib import Path

from backend.skills.catalog import parse_skill_markdown


ROOT = Path(__file__).resolve().parents[1] / "artifacts/skills/vrcforge-avatar-wardrobe"


def test_inventory_keeps_missing_bindings_distinct_from_disabled_values():
    guide = (ROOT / "references/workflow.md").read_text(encoding="utf-8")
    assert all(term in guide for term in ("多个菜单入口", "写入 1", "写入 0", "未绑定", "分页", "未知分支"))


def test_default_outfit_uses_confirmed_pre_inspection_worn_state():
    skill = parse_skill_markdown(ROOT / "SKILL.md")
    body = skill["body"]
    assert "默认穿搭" in body and "试调前" in body
    assert "activeSelf" in body and "证据不足" in body
    assert "vrcforge_scan_avatar_controls" in skill["recommendedTools"]
