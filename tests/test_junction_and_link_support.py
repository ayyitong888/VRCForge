from __future__ import annotations

from backend.approval.snapshot_store import SnapshotArchive
import hashlib
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import pytest

from backend.host.gateway import AgentGateway
from asset_text_resources import publish_asset_text
from backend.unity.footprint import validate_asset_footprint
from checkpoint_unity_evidence import capture_project_disk_snapshot
from execution_target import ExecutionTargetError, _under_root
from mcp_resource_registry import McpResourceRegistry
from unity_yaml_inspection import inspect_unity_yaml


REPO_ROOT = Path(__file__).resolve().parents[1]

WINDOWS_ONLY = pytest.mark.skipif(os.name != "nt", reason="Windows NTFS junctions and mklink /J require Windows")


@contextmanager
def _ntfs_junction(link: Path, target: Path) -> Iterator[Path]:
    link.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        check=True,
        capture_output=True,
        text=True,
    )
    try:
        yield link
    finally:
        # Remove only the reparse entry itself; never recursively delete into target.
        if link.exists() or os.path.lexists(link):
            os.rmdir(link)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@WINDOWS_ONLY
def test_local_upm_junction_allows_package_reads_while_rejecting_parent_traversal(tmp_path: Path) -> None:
    project_root = tmp_path / "UnityProject"
    (project_root / "Assets").mkdir(parents=True)
    (project_root / "Packages").mkdir(parents=True)

    external_pkg = tmp_path / "ExternalPackages" / "com.example.localupm"
    (external_pkg / "Shader").mkdir(parents=True)
    (external_pkg / "package.json").write_text(
        json.dumps({"name": "com.example.localupm", "version": "1.2.3"}),
        encoding="utf-8",
    )
    shader_path = external_pkg / "Shader" / "LinkedShader.hlsl"
    shader_text = "float4 frag() : SV_Target { return float4(1, 0, 1, 1); }\n"
    shader_path.write_text(shader_text, encoding="utf-8", newline="\n")

    secret_outside = tmp_path / "ExternalPackages" / "secret.hlsl"
    secret_outside.write_text("// secret\n", encoding="utf-8")

    prefab_yaml = "--- !u!1 &1\nGameObject:\n  m_Component: []\n"
    (external_pkg / "Sample.prefab").write_text(prefab_yaml, encoding="utf-8")
    (tmp_path / "UnityProject" / "Assets" / "inside_by_dotdot.prefab").write_text(prefab_yaml, encoding="utf-8")

    registry = McpResourceRegistry(tmp_path / "resources")
    asset_rel = "Packages/com.example.localupm/Shader/LinkedShader.hlsl"

    with _ntfs_junction(project_root / "Packages" / "com.example.localupm", external_pkg):
        published = publish_asset_text(
            registry,
            {"projectPath": str(project_root), "assetPath": asset_rel},
            {
                "assetPath": asset_rel,
                "guid": "a" * 32,
                "assetType": "UnityEditor.ShaderInclude",
                "dependencyHash": "b" * 32,
            },
        )
        assert published["text"] == shader_text
        assert published["complete"] is True
        assert published["sha256"] == _sha256_bytes(shader_text.encode("utf-8"))

        inspected = inspect_unity_yaml(
            {"projectPath": str(project_root), "assetPath": "Packages/com.example.localupm/Sample.prefab"},
            str,
        )
        assert inspected["objectCount"] == 1

        with pytest.raises(ValueError, match="remain inside the selected project"):
            inspect_unity_yaml(
                {"projectPath": str(project_root), "assetPath": "Packages/com.example.localupm/../secret.hlsl"},
                str,
            )

        with pytest.raises(ValueError, match="remain inside the selected project"):
            inspect_unity_yaml(
                {
                    "projectPath": str(project_root),
                    "assetPath": "Packages/com.example.localupm/../../UnityProject/Assets/inside_by_dotdot.prefab",
                },
                str,
            )

        accepted = _under_root(
            str(project_root / "Packages" / "com.example.localupm" / "Shader" / "LinkedShader.hlsl"),
            str(project_root),
            "assetPath",
        )
        assert accepted.endswith("LinkedShader.hlsl")

        with pytest.raises(ExecutionTargetError):
            _under_root(
                str(
                    project_root
                    / "Packages"
                    / "com.example.localupm"
                    / ".."
                    / ".."
                    / ".."
                    / "ExternalPackages"
                    / "secret.hlsl"
                ),
                str(project_root),
                "assetPath",
            )


def test_hardlinked_assets_and_meta_work_across_reads_and_checkpoints(tmp_path: Path) -> None:
    backing = tmp_path / "AssetLibrary"
    backing.mkdir(parents=True)
    source_hlsl = backing / "SharedShader.hlsl"
    source_meta = backing / "SharedShader.hlsl.meta"
    hlsl_text = "float sharedVal = 0.5;\n"
    guid = "d" * 32
    meta_text = f"fileFormatVersion: 2\nguid: {guid}\n"
    source_hlsl.write_text(hlsl_text, encoding="utf-8", newline="\n")
    source_meta.write_text(meta_text, encoding="utf-8", newline="\n")

    project_root = tmp_path / "UnityProject"
    linked_dir = project_root / "Assets" / "LinkedShaders"
    linked_dir.mkdir(parents=True)
    hardlink_hlsl = linked_dir / "SharedShader.hlsl"
    hardlink_meta = linked_dir / "SharedShader.hlsl.meta"
    try:
        os.link(source_hlsl, hardlink_hlsl)
        os.link(source_meta, hardlink_meta)
    except OSError as exc:
        pytest.skip(f"Hardlinks unavailable in test directory: {exc}")

    assert hardlink_hlsl.stat().st_nlink >= 2
    assert hardlink_meta.stat().st_nlink >= 2

    registry = McpResourceRegistry(tmp_path / "resources")
    published = publish_asset_text(
        registry,
        {
            "projectPath": str(project_root),
            "assetPath": "Assets/LinkedShaders/SharedShader.hlsl",
            "includeMetaText": True,
        },
        {
            "assetPath": "Assets/LinkedShaders/SharedShader.hlsl",
            "guid": guid,
            "assetType": "UnityEditor.ShaderInclude",
            "dependencyHash": "e" * 32,
        },
    )
    assert published["text"] == hlsl_text
    assert published["meta"]["text"] == meta_text

    footprint = validate_asset_footprint(
        project_root,
        {
            "assetFootprint": {"schema": "vrcforge.asset_checkpoint_footprint.v1"},
            "archiveFiles": ["Assets/LinkedShaders/SharedShader.hlsl"],
            "archiveAbsentFiles": ["Assets/LinkedShaders/CreatedLater.hlsl"],
            "archiveAbsentDirectories": [],
        },
        preparing=True,
    )
    assert footprint["archiveFiles"] == ["Assets/LinkedShaders/SharedShader.hlsl"]

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    record = gateway.checkpoint_recovery._create_archive_checkpoint(  # noqa: SLF001
        project_root,
        {
            "id": "cp-hardlink-1",
            "createdAt": "2026-11-23T00:00:00Z",
            "targetTool": "vrc_test",
            "projectRoot": str(project_root),
        },
        exact_files=[
            "Assets/LinkedShaders/SharedShader.hlsl",
            "Assets/LinkedShaders/SharedShader.hlsl.meta",
        ],
    )
    with SnapshotArchive(record["archivePath"], "r") as archive:
        names = set(archive.namelist())
    assert "Assets/LinkedShaders/SharedShader.hlsl" in names
    assert "Assets/LinkedShaders/SharedShader.hlsl.meta" in names


@WINDOWS_ONLY
def test_cyclic_junction_and_junctioned_assets_snapshot_and_archive_cleanly(tmp_path: Path) -> None:
    project_root = tmp_path / "UnityProject"
    assets_dir = project_root / "Assets"
    assets_dir.mkdir(parents=True)

    external_assets = tmp_path / "ExternalAssets"
    (external_assets / "Nested").mkdir(parents=True)
    linked_mat = external_assets / "Nested" / "Dress.mat"
    linked_mat.write_text("Material: Dress\n", encoding="utf-8")

    # Also test a junction inside ExternalAssets pointing back to Assets to verify cycle guards.
    with _ntfs_junction(assets_dir / "LinkedFolder", external_assets):
        with _ntfs_junction(external_assets / "LoopBack", assets_dir):
            snapshot = capture_project_disk_snapshot(project_root)
            assert snapshot["valid"] is True
            assert any(
                entry["path"] == "Assets/LinkedFolder/Nested/Dress.mat" and entry["exists"]
                for entry in snapshot["roots"]
            )

            gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
            record = gateway.checkpoint_recovery._create_archive_checkpoint(  # noqa: SLF001
                project_root,
                {
                    "id": "cp-junction-cycle-1",
                    "createdAt": "2026-11-23T00:00:00Z",
                    "targetTool": "vrc_test",
                    "projectRoot": str(project_root),
                },
            )
            with SnapshotArchive(record["archivePath"], "r") as archive:
                names = set(archive.namelist())
            assert "Assets/LinkedFolder/Nested/Dress.mat" in names


def test_csharp_core_removed_hardlink_and_reparse_blocks_while_preserving_migration_safety() -> None:
    from test_curve_fx_authoring_runtime_contract import method

    editor_root = REPO_ROOT / "Assets" / "VRCForge" / "Editor"
    cleaned_files = [
        "SceneObjectCopyCore.cs",
        "ComponentFeatureWriteCore.cs",
        "Avatar/VrchatConstraintConversionTool.cs",
        "SceneAssetDuplicateTool.cs",
        "MaterialShaderTool.cs",
        "TextureImportSettingsTool.cs",
        "RendererMaterialSlotTool.cs",
        "TexturePatchTool.cs",
        "OutfitPackageImporter.cs",
        "RuntimeObservationTool.cs",
        "Generic/DuplicateProjectAssetTool.cs",
        "Generic/RelocateGeneratedAssetsTool.cs",
        "Generic/UnityProjectAssetCopyBatch.cs",
    ]
    for rel in cleaned_files:
        text = (editor_root / rel).read_text(encoding="utf-8")
        if rel == "SceneObjectCopyCore.cs":
            recovery_check = method(text, "internal static void ValidateRecoveryDiskPath(")
            assert "FileAttributes.ReparsePoint" in recovery_check
            text = text.replace(recovery_check, "")
        assert "NumberOfLinks != 1" not in text, f"{rel} still blocks NumberOfLinks != 1"
        assert "LinkCount != 1" not in text, f"{rel} still blocks LinkCount != 1"
        assert "FileAttributes.ReparsePoint" not in text, f"{rel} still blocks FileAttributes.ReparsePoint"
        assert "FileFlagOpenReparsePoint" not in text, f"{rel} still sets FileFlagOpenReparsePoint"
        assert "RejectReparsePointIfPresent" not in text, f"{rel} still calls RejectReparsePointIfPresent"

    migration_text = (editor_root / "MCP" / "VRCForgeMcpSourceMigration.cs").read_text(encoding="utf-8")
    assert "ReparsePoint" in migration_text
