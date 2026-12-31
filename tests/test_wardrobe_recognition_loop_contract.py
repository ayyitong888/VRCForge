from pathlib import Path

from backend.skills.catalog import parse_skill_markdown
from backend.skills.scope import tool_block_reason


ROOT = Path(__file__).resolve().parents[1] / "artifacts/skills/vrcforge-avatar-wardrobe"


def test_recognition_is_evidence_driven_and_not_a_serial_workflow():
    skill = parse_skill_markdown(ROOT / "SKILL.md")
    assert "候选" in skill["body"] and "无法证明" in skill["body"]
    assert all(path.startswith("references/") for path in skill["supportFiles"])
    for name in ("vrcforge_scan_wardrobe", "vrcforge_scan_avatar_controls", "query_engram", "call_batch"):
        assert not tool_block_reason(skill, name, is_write=False)
