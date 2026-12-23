from PIL import Image
import pytest

from unity_yaml_inspection import inspect_unity_yaml


def _query(root, *paths):
    return inspect_unity_yaml({"projectPath": str(root), "assetPaths": list(paths)}, str)


def test_batch_texture_and_menu_guid_resolution_are_read_only(tmp_path):
    assets = tmp_path / "Assets"
    assets.mkdir()
    Image.new("RGB", (17, 9)).save(assets / "input.png")
    (assets / "input.png.meta").write_text(
        "guid: 00001234567890123456789012345678\nTextureImporter:\n  maxTextureSize: 1024\n"
        "  platformSettings:\n  - buildTarget: Standalone\n    textureFormat: 10\n"
    )
    (assets / "parent.asset").write_text(
        "--- !u!114 &12\nMonoBehaviour:\n  controls:\n  - name: child\n"
        "    subMenu: {fileID: 11400000, guid: 00112233445566778899aabbccddeeff, type: 2}\n"
    )
    (assets / "child.asset").write_text("--- !u!114 &11400000\nMonoBehaviour:\n  controls: []\n")
    (assets / "child.asset.meta").write_text("guid: 00112233445566778899aabbccddeeff\n")
    before = {p: p.read_bytes() for p in assets.iterdir()}
    result = _query(tmp_path, "Assets/input.png", "Assets/parent.asset", "Assets/child.asset")
    assert result["ok"] and not result["mutationStarted"]
    image, menu, child = result["assets"]
    assert (image["width"], image["height"]) == (17, 9)
    assert image["guid"] == "00001234567890123456789012345678"
    assert image["importer"]["platformSettings"][0]["textureFormat"] == "10"
    assert menu["menus"][0]["controls"][0]["subMenu"]["guid"] == child["guid"]
    assert result["pathsByGuid"][child["guid"]] == ["Assets/child.asset"]
    assert {p: p.read_bytes() for p in assets.iterdir()} == before


def test_prefab_component_and_collider_links_use_local_file_ids(tmp_path):
    (tmp_path / "Assets").mkdir()
    (tmp_path / "Assets/test.prefab").write_text("""--- !u!1 &1
GameObject:
  m_Name: Body
--- !u!4 &2
Transform:
  m_GameObject: {fileID: 1}
  m_Father: {fileID: 0}
--- !u!1 &3
GameObject:
  m_Name: Ear
--- !u!4 &4
Transform:
  m_GameObject: {fileID: 3}
  m_Father: {fileID: 2}
--- !u!114 &-5
MonoBehaviour:
  m_GameObject: {fileID: 3}
  pull: 0.2
  spring: 0.1
  rootTransform: {fileID: 2}
  colliders:
  - {fileID: 6}
  - {fileID: 0}
--- !u!114 &6
MonoBehaviour:
  m_GameObject: {fileID: 1}
  shapeType: 1
  radius: 0.4
--- !u!114 &7
MonoBehaviour:
  m_GameObject: {fileID: 1}
  shapeType: 0
  radius: 0.1
  collisionTags: [Finger]
""")
    result = _query(tmp_path, "Assets/test.prefab", "Assets/missing.prefab")
    assert not result["ok"] and result["failedCount"] == 1
    prefab, missing = result["assets"]
    assert missing["error"]
    assert prefab["colliderSlots"] == 2
    assert prefab["colliderCandidateCount"] == 1
    assert prefab["colliderCandidates"][0]["path"] == "Body"
    bone, = prefab["physBoneCandidates"]
    assert bone["path"] == "Body/Ear"
    assert bone["rootPath"] == "Body" and bone["descendantCount"] == 1
    assert bone["colliders"] == [{"fileID": "6", "path": "Body"}, {"fileID": "0"}]


def test_batch_scope_rejects_parent_traversal(tmp_path):
    with pytest.raises(ValueError, match="inside the selected project"):
        _query(tmp_path, "Assets/../outside.asset")


def test_registered_batch_reports_controller_state_and_clip_path_without_checkpoint(tmp_path):
    from backend.host.gateway import AgentGateway
    from backend.tools.argument_validation import tool_argument_validator
    from unity_tool_schema_projection import canonical_unity_read_tool_input_schema
    from unity_yaml_inspection import TOOL_NAME, register_yaml_inspection

    project = tmp_path / "Project"
    assets = project / "Assets"
    assets.mkdir(parents=True)
    (assets / "FX.controller").write_text(
        "--- !u!1102 &2\nAnimatorState:\n  m_Name: Switch\n"
        "  m_Motion: {fileID: 7400000, guid: 00001111222233334444555566667777, type: 2}\n"
    )
    (assets / "Show.anim").write_text(
        "--- !u!74 &7400000\nAnimationClip:\n  m_FloatCurves:\n"
        "  - path: Root/Light\n    attribute: m_IsActive\n"
    )
    (assets / "Show.anim.meta").write_text("guid: 00001111222233334444555566667777\n")
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    register_yaml_inspection(gateway, str)
    args = {"projectPath": str(project), "assetPaths": ["Assets/FX.controller", "Assets/Show.anim"]}
    tool_argument_validator(canonical_unity_read_tool_input_schema(TOOL_NAME)).validate(args)
    tool = gateway._tools[TOOL_NAME]
    assert tool.write is False
    result = tool.handler(args)
    assert not gateway.checkpoint_recovery.checkpoint_log_path.exists()
    state_file, clip_file = result["assets"]
    assert state_file["states"][0]["motion"]["guid"] == clip_file["guid"]
    assert clip_file["clips"][0]["bindings"][0]["path"] == "Root/Light"
