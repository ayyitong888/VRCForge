from pathlib import Path

from backend.host import composition
from backend.tools.contracts import ToolEffect
from backend.skills.catalog import parse_skill_markdown
from backend.skills.scope import tool_block_reason


ROOT = Path(__file__).resolve().parents[1] / "artifacts/skills/vrcforge-avatar-wardrobe"


def test_runtime_tools_remain_reachable_with_real_host_effects():
    skill = parse_skill_markdown(ROOT / "SKILL.md")
    assert {"vrcforge_start_runtime_observation", "vrcforge_get_runtime_observation"} <= set(skill["recommendedTools"])
    for name in (
        "vrcforge_gesture_manager_enter_play_mode", "vrcforge_gesture_manager_set_parameter",
        "vrcforge_start_runtime_observation", "vrcforge_get_runtime_observation",
        "vrcforge_set_play_mode", "vrcforge_capture_multi_screenshot",
    ):
        effect = composition.AGENT_GATEWAY.tool_effect(name)
        assert effect is not None
        assert not tool_block_reason(skill, name, is_write=effect is ToolEffect.WRITE)
    assert "集中观测" in skill["body"] and "恢复" in skill["body"]
