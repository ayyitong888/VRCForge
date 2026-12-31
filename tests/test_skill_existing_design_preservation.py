from pathlib import Path

import pytest

from backend.skills.catalog import parse_skill_markdown


SKILLS = Path(__file__).resolve().parents[1] / "artifacts/skills"


@pytest.mark.parametrize("domain", ["hairstyle", "accessory-switch"])
def test_preserve_native_design_while_supporting_modular_extensions(domain):
    skill = parse_skill_markdown(SKILLS / f"vrcforge-avatar-{domain}/SKILL.md")
    body = skill["body"]
    assert all(term in body for term in ("原生 FX", "Bone Proxy", "VRCFury Toggle", "互斥", "恢复"))
    if domain == "hairstyle":
        assert "默认发型" in body and "叠戴" in body
        assert "Write Defaults" in body
    else:
        assert "共享" in body or "同一参数" in body
        assert "独立显隐" in body
