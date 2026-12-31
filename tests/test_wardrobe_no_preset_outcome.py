"""The guide explains selection mechanisms without choosing a result for the user."""
from pathlib import Path

from backend.skills.catalog import parse_skill_markdown


ROOT = Path(__file__).resolve().parents[1] / "artifacts/skills/vrcforge-avatar-wardrobe"


def test_wardrobe_supports_existing_selectors_and_layered_outfits():
    body = parse_skill_markdown(ROOT / "SKILL.md")["body"]
    assert all(term in body for term in ("原生 FX", "Bool", "Int", "Float", "Blend Tree"))
    assert all(term in body for term in ("互斥", "叠穿", "单件开关", "跨套混搭"))
    assert "加入衣柜不等于设为默认" in body
