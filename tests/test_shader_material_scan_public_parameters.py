from types import SimpleNamespace

from backend.unity import shaders as unity_shaders
import dashboard_server  # Bind the Unity services used by the scan.
from dashboard_api_models import ShaderMaterialScanRequest


def test_shader_material_scan_request_preserves_public_scan_parameters(monkeypatch):
    request = ShaderMaterialScanRequest(
        avatarPath="Avatar",
        materialIds=["mat-a"],
        includeTextures=False,
        categoryOverrides={"mat-a": "hair"},
    )
    seen = {}

    monkeypatch.setattr(unity_shaders, "load_dashboard_settings", lambda _: SimpleNamespace(unity_mcp_timeout_seconds=30))
    monkeypatch.setattr(unity_shaders, "emit_log", lambda *_args, **_kwargs: None)

    def scan(_settings, _avatar, *, material_ids=None, include_textures=True):
        seen.update(material_ids=material_ids, include_textures=include_textures)
        return {"materials": [{"material_id": "mat-a", "category": "unknown"}], "summary": {}}

    monkeypatch.setattr(unity_shaders, "scan_shader_materials_direct", scan)
    monkeypatch.setattr(unity_shaders, "find_ambiguous_shader_material_ids", lambda _: set())
    result = unity_shaders.scan_shader_materials_sync(request)

    assert seen == {"material_ids": ["mat-a"], "include_textures": False}
    assert result["materials"][0]["category"] == "hair"


def test_shader_material_scan_request_accepts_snake_case_aliases():
    request = ShaderMaterialScanRequest(
        avatar_path="Avatar",
        material_ids=["mat-a"],
        include_textures=False,
        category_overrides={"mat-a": "hair"},
    )
    assert request.material_ids == ["mat-a"]
    assert request.include_textures is False
