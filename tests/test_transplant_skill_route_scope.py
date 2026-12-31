"""Outcome requirements shipped with the separately installable transplant guides."""
from pathlib import Path

import pytest

from backend.skills.catalog import parse_skill_markdown


PACKAGES = Path(__file__).resolve().parents[1] / "examples/skill-packages"


@pytest.mark.parametrize("part", ["head", "part"])
def test_transplant_coverage_depends_on_visible_motion_and_restoration(part):
    source = PACKAGES / f"vrcforge-avatar-{part}-transplant"
    skill = parse_skill_markdown(source / "SKILL.md")
    criteria = skill["body"].split("## 验收标准")[1].split("## 按需参考")[0]
    assert all(term in criteria for term in ("静息", "真实", "遮挡", "斜下", "集中观测", "开缝", "重复跟随", "复位", "静态照"))
    assert "下沿" in criteria
    if part == "head":
        assert "后颈" in criteria and "手势回退" in criteria
    else:
        assert "刚性件" in criteria and "独立链" in criteria and "蒙皮件" in criteria
    assert "斜角只作辅助" not in criteria


def test_descriptor_evidence_depends_on_the_lipsync_mode():
    reference = PACKAGES / "vrcforge-avatar-head-transplant/references/workflow.md"
    guide = reference.read_text(encoding="utf-8")
    for mode in ("Viseme Blend Shape", "Jaw Flap Blend Shape", "Jaw Flap Bone", "Viseme Parameter Only"):
        assert mode in guide
    assert "Default" in guide and "未解析" in guide


def test_install_only_does_not_claim_face_tracking_motion():
    skill = parse_skill_markdown(PACKAGES / "vrcforge-face-tracking-installation/SKILL.md")
    body = skill["body"]
    assert all(item in body for item in ("补丁", "Scene", "Variant", "FX", "菜单", "口型", "活动 Renderer", "同步预算"))
    assert "运行效果未验证" in body and "完整换头" in body
    assert all(item in body for item in ("动态表情", "手势回退", "身体驱动", "恢复"))
