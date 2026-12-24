from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from backend.unity import shaders as unity_shaders
from backend.common import values as backend_values
import dashboard_server
import backend.unity.results as unity_results


def test_direct_material_scan_can_bound_response_to_exact_ids(monkeypatch, tmp_path) -> None:
    seen: dict[str, object] = {}
    settings = SimpleNamespace(unity_mcp_timeout_seconds=30)

    monkeypatch.setattr(
        unity_results,
        "build_dashboard_artifact_path",
        lambda *_args: tmp_path / "inventory.json",
    )

    def invoke(_settings, tool_name, arguments):
        seen.update({"tool": tool_name, "arguments": arguments})
        return {"ok": True, "payload": {"materials": []}}

    monkeypatch.setattr(unity_shaders, "invoke_unity_mcp", invoke)
    monkeypatch.setattr(
        backend_values,
        "extract_tool_result_payload",
        lambda result: result["payload"],
    )
    monkeypatch.setattr(unity_results, "write_dashboard_json_artifact", lambda *_args: None)

    result = unity_shaders.scan_shader_materials_direct(
        settings,
        "Scene/Avatar",
        material_ids=["mat_skin"],
        include_textures=False,
    )

    assert result == {"materials": []}
    assert seen == {
        "tool": "vrc_scan_avatar_materials",
        "arguments": {
            "avatarPath": "Scene/Avatar",
            "outputPath": "",
            "refreshAssets": False,
            "materialIds": ["mat_skin"],
            "includeTextures": False,
        },
    }
    assert settings.unity_mcp_timeout_seconds == 30


def test_unity_scanner_filters_before_serializing_heavy_dependencies() -> None:
    source = (
        Path(__file__).resolve().parents[1]
        / "Assets"
        / "VRCForge"
        / "Editor"
        / "ShaderMaterialScanner.cs"
    ).read_text(encoding="utf-8")

    filter_index = source.index("selectedMaterialIds.Contains(materialId)")
    texture_index = source.index("ReadTextureDependencies(material)", filter_index)
    assert filter_index < texture_index
    assert "parameters.includeTextures ?? true" in source


def test_material_scan_and_apply_share_exact_subtree_scope_contract() -> None:
    root = Path(__file__).resolve().parents[1]
    scanner = (root / "Assets" / "VRCForge" / "Editor" / "ShaderMaterialScanner.cs").read_text(
        encoding="utf-8"
    )
    applier = (root / "Assets" / "VRCForge" / "Editor" / "MaterialTuningApplier.cs").read_text(
        encoding="utf-8"
    )

    assert "var scopeIsAvatarRoot = ReferenceEquals(FindAvatarRoot(avatarRoot), avatarRoot);" in scanner
    assert "!scopeIsAvatarRoot || ReferenceEquals(FindAvatarRoot(renderer.transform), avatarRoot)" in scanner
    assert "NormalizePath(GetTransformPath(transform))" in scanner
    assert "var exactScopes = ResolveExactScopes(normalizedAvatarPath);" in applier
    assert "renderer.transform.IsChildOf(scope)" in applier


def test_material_inventory_includes_scene_lightmaps_and_skybox_textures() -> None:
    scanner = (Path(__file__).resolve().parents[1] / "Assets/VRCForge/Editor/ShaderMaterialScanner.cs").read_text(
        encoding="utf-8"
    )

    assert "sceneTextures = includeTextures && string.IsNullOrEmpty(normalizedAvatarPath) && selectedMaterialIds == null" in scanner
    assert "? ReadSceneTextures()" in scanner
    assert "LightmapSettings.lightmaps" in scanner
    assert "lightmap.lightmapColor" in scanner
    assert "lightmap.lightmapDir" in scanner
    assert "lightmap.shadowMask" in scanner
    assert "RenderSettings.skybox" in scanner
    assert "skybox.GetTexturePropertyNames()" in scanner
