"""Skill content and the host's independent write boundary."""
from pathlib import Path

import pytest

from backend.skills.catalog import parse_skill_markdown
from backend.skills.scope import tool_block_reason


ROOT = Path(__file__).parents[1] / "artifacts/skills"


@pytest.mark.parametrize("slug", ["wardrobe", "accessory-switch"])
def test_prefab_authoring_is_not_locked_to_an_unpack_entrypoint(slug):
    skill = parse_skill_markdown(ROOT / f"vrcforge-avatar-{slug}/SKILL.md")
    assert "Prefab" in skill["body"] and "MA" in skill["body"]
    assert skill["entrypointTool"] == "vrcforge_list_avatars"
    assert not tool_block_reason(skill, "vrcforge_add_modular_avatar_component", is_write=True)
    assert not tool_block_reason(skill, "vrcforge_preview_unpack_prefab", is_write=False)


@pytest.mark.parametrize("slug", ["breast-physics-audit", "audit"])
def test_audit_remains_read_only_even_for_an_unlisted_tool(slug):
    skill = parse_skill_markdown(ROOT / f"vrcforge-avatar-{slug}/SKILL.md")
    assert skill["permissionMode"] == "read_only"
    assert not tool_block_reason(skill, "future_read", is_write=False)
    assert tool_block_reason(skill, "vrcforge_set_property", is_write=True) == "skill_read_only"
    assert not tool_block_reason(skill, "vrcforge_exit_skill")
