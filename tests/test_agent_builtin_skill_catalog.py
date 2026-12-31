"""Builtin metadata must remain shared and independently importable."""
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).parents[1]


def test_catalog_import_does_not_initialize_the_gateway():
    result = subprocess.run([
        sys.executable, "-c",
        "import sys; import agent_builtin_skill_catalog; "
        "assert 'backend.host.gateway' not in sys.modules; "
        "assert 'agent_skill_registry' not in sys.modules",
    ], cwd=ROOT, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def test_gateway_and_registry_share_the_catalog_objects():
    import agent_builtin_skill_catalog as catalog
    from backend.host.composition import AGENT_GATEWAY
    import agent_skill_registry as registry

    assert registry.BUILTIN_SKILL_GROUPS is catalog.BUILTIN_SKILL_GROUPS
    assert registry.BUILTIN_SKILL_OVERRIDES is catalog.BUILTIN_SKILL_OVERRIDES
    tools, _ = AGENT_GATEWAY.external_catalog.registered_definitions()
    encryption_tools = {tool.name for tool in tools if tool.name.startswith("vrcforge_avatar_encryption_")}
    assert encryption_tools == {spec["name"] for spec in catalog.AVATAR_ENCRYPTION_TOOL_SPECS}
    assert encryption_tools == set(catalog.AVATAR_ENCRYPTION_TOOL_NAMES)
    assert encryption_tools == set().union(
        catalog.AVATAR_ENCRYPTION_READ_TOOL_NAMES,
        catalog.AVATAR_ENCRYPTION_PLAN_TOOL_NAMES,
        catalog.AVATAR_ENCRYPTION_STATUS_TOOL_NAMES,
        catalog.AVATAR_ENCRYPTION_APPLY_REQUEST_TOOL_NAMES,
        catalog.AVATAR_ENCRYPTION_REMOVE_REQUEST_TOOL_NAMES,
    )
    assert encryption_tools.isdisjoint(catalog.AVATAR_ENCRYPTION_DISALLOWED_WRITE_TOOLS)


def test_avatar_visual_feedback_and_author_material_guidance_are_scoped():
    import agent_builtin_skill_catalog as catalog

    by_name = {item["name"]: item for item in catalog.BUILTIN_SKILL_GROUPS}
    face = by_name["face-tuning-workflow"]
    assert "vrcforge_call_user" in face["recommendedTools"]
    assert "kind=visual_checkpoint" in face["instructions"]
    assert "Only explicit user approval passes" in face["instructions"]
    assert "awaiting GM confirmation" in face["instructions"]

    material = by_name["shader-material-workflow"]
    assert {
        "vrcforge_list_directory", "vrcforge_find_files", "vrcforge_read_text_file"
    } <= set(material["recommendedTools"])
    assert "body or clothing" in material["instructions"]
    assert "simple color or" in material["instructions"]


def test_author_material_workflow_can_read_product_instructions_and_source_pixels():
    from agent_builtin_skill_catalog import BUILTIN_SKILL_GROUPS

    material = next(item for item in BUILTIN_SKILL_GROUPS if item['name'] == 'shader-material-workflow')
    assert {'vrcforge_web_search', 'vrcforge_web_fetch', 'vrcforge_read_local_image'} <= set(material['recommendedTools'])
    assert 'BOOTH' in material['instructions']
    assert 'not evidence of having read' in material['instructions']
    assert 'base, overlay, decal, alpha, or mask' in material['instructions']


def test_author_material_guidance_starts_local_and_researches_only_when_needed():
    from agent_builtin_skill_catalog import BUILTIN_SKILL_GROUPS

    material = next(item for item in BUILTIN_SKILL_GROUPS if item['name'] == 'shader-material-workflow')
    text = material['instructions']
    assert text.index('read the local README') < text.index('locate its BOOTH product page')
    assert 'If those local materials are insufficient' in text
    assert 'stop only that dependent write' in text
