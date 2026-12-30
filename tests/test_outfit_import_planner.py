from __future__ import annotations

import json
import tarfile
import zipfile
from pathlib import Path

import pytest

import outfit_import_planner as planner
from backend.unity import package_inventory
from outfit_import_planner import (
    build_outfit_import_plan,
    build_post_import_outfit_validation,
    detect_magenta_materials,
)


def write_tar_member(archive: tarfile.TarFile, name: str, data: bytes) -> None:
    import io

    info = tarfile.TarInfo(name)
    info.size = len(data)
    archive.addfile(info, fileobj=io.BytesIO(data))


def make_unitypackage(path: Path) -> None:
    with tarfile.open(path, mode="w:gz") as archive:
        write_tar_member(archive, "0001/pathname", b"Assets/Outfits/Dress.prefab")
        write_tar_member(archive, "0001/asset", b"SECRET_PREFAB_PAYLOAD")
        write_tar_member(archive, "0002/pathname", b"Assets/Outfits/Textures/body.png")
        write_tar_member(archive, "0002/asset", b"SECRET_TEXTURE_PAYLOAD")


def unitypackage_bytes(*path_payloads: tuple[str, bytes]) -> bytes:
    import io

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for index, (asset_path, payload) in enumerate(path_payloads, start=1):
            prefix = f"{index:04d}"
            write_tar_member(archive, f"{prefix}/pathname", asset_path.encode("utf-8"))
            write_tar_member(archive, f"{prefix}/asset", payload)
    return buffer.getvalue()


def material_fixture_package(asset_path: str, guid: str, payload: bytes) -> bytes:
    import io
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        write_tar_member(archive, f"{guid}/asset", payload)
        write_tar_member(archive, f"{guid}/pathname", asset_path.encode())
        write_tar_member(archive, f"{guid}/asset.meta", f"guid: {guid}\n".encode())
    return buffer.getvalue()


def prefab_fixture_package(asset_path: str, material_guid: str) -> bytes:
    prefab = ("%YAML 1.1\nMeshRenderer:\n  m_Materials:\n"
              f"  - {{fileID: 2100000, guid: {material_guid}, type: 2}}\n").encode()
    return material_fixture_package(asset_path, "c" * 32, prefab)


def make_liltoon_hint_unitypackage(path: Path) -> None:
    with tarfile.open(path, mode="w:gz") as archive:
        write_tar_member(archive, "0001/pathname", b"Assets/Outfits/lilToon_Dress.prefab")
        write_tar_member(archive, "0001/asset", b"SECRET_PREFAB_PAYLOAD")
        write_tar_member(archive, "0002/pathname", b"Assets/Outfits/Materials/lilToon_Dress.mat")
        write_tar_member(archive, "0002/asset", b"SECRET_MATERIAL_PAYLOAD")


def make_dual_shader_variant_unitypackage(path: Path) -> None:
    with tarfile.open(path, mode="w:gz") as archive:
        write_tar_member(archive, "0001/pathname", b"Assets/MANUKA/Prefab/MANUKA_lilToon.prefab")
        write_tar_member(archive, "0001/asset", b"SECRET_LILTOON_PREFAB")
        write_tar_member(archive, "0002/pathname", b"Assets/MANUKA/Prefab/MANUKA_Poiyomi.prefab")
        write_tar_member(archive, "0002/asset", b"SECRET_POIYOMI_PREFAB")
        write_tar_member(archive, "0003/pathname", b"Assets/MANUKA/Materials/lilToon/Body.mat")
        write_tar_member(archive, "0003/asset", b"SECRET_LILTOON_MATERIAL")
        write_tar_member(archive, "0004/pathname", b"Assets/MANUKA/Materials/Poiyomi/Body.mat")
        write_tar_member(archive, "0004/asset", b"SECRET_POIYOMI_MATERIAL")


def make_zip_with_unitypackages(path: Path) -> None:
    with zipfile.ZipFile(path, mode="w") as archive:
        archive.writestr(
            "Product/MaterialPack.unitypackage",
            unitypackage_bytes(("Assets/Outfits/Materials/Dress.mat", b"SECRET_MATERIAL_PACKAGE")),
        )
        archive.writestr(
            "Product/Dress_Milltina.unitypackage",
            unitypackage_bytes(("Assets/Outfits/Dress.prefab", b"SECRET_DRESS_PACKAGE")),
        )


def make_project(root: Path, dependencies: dict[str, str] | None = None) -> None:
    (root / "Assets").mkdir(parents=True)
    (root / "Packages").mkdir()
    (root / "ProjectSettings").mkdir()
    (root / "Packages" / "manifest.json").write_text(json.dumps({"dependencies": dependencies or {}}), encoding="utf-8")
    (root / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 2022.3.22f1", encoding="utf-8")


def test_nested_package_plan_never_treats_outer_loose_assets_as_package_destinations(tmp_path: Path) -> None:
    from prepared_outfit_import_workflow_service import PreparedOutfitImportPreparer
    project = tmp_path / "Project"
    make_project(project)
    source = tmp_path / "Dress_Milltina.zip"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("Product/Dress_Milltina.unitypackage", b"package bytes")
        archive.writestr("Product/FBX/Dress.fbx", b"standalone model")
        archive.writestr("Product/Preview.prefab", b"standalone prefab")
    result = build_outfit_import_plan(
        source, project_path=project, base_avatar_name="Milltina",
        selected_unitypackage="Product/Dress_Milltina.unitypackage",
    )
    plan = result["plan"]
    assert plan["readyToApply"] is False
    assert plan["expectedAssetPaths"] == []
    assert plan["selectedPrefab"] == ""
    assert plan["expectedAssetPathsComplete"] is False
    assert plan["riskFacts"]["pathnameEvidenceComplete"] is False
    assert PreparedOutfitImportPreparer._expected_asset_paths(plan) == []
    assert any("every queued UnityPackage needs" in warning for warning in plan["warnings"])


def test_nested_package_plan_reports_size_above_one_gib_without_fixed_limit(tmp_path: Path) -> None:
    import struct

    project = tmp_path / "Project"
    make_project(project)
    source = tmp_path / "MaterialPack.zip"
    entry = "Product/MaterialPack.unitypackage"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr(entry, b"package bytes")
        info = archive.getinfo(entry)
        local_header = info.header_offset
        central_directory = archive.start_dir
        declared_size = 1024 * 1024 * 1024 + 1
    contents = bytearray(source.read_bytes())
    struct.pack_into("<I", contents, local_header + 22, declared_size)
    central_header = contents.find(b"PK\x01\x02", central_directory)
    assert central_header >= 0
    struct.pack_into("<I", contents, central_header + 24, declared_size)
    source.write_bytes(contents)

    result = build_outfit_import_plan(
        source,
        project_path=project,
        base_avatar_name="Milltina",
        selected_unitypackage=entry,
        dependency_mode="selected_only",
    )
    plan = result["plan"]

    assert result["ok"] is True
    assert plan["source"]["selectedUnityPackageSizeBytes"] == declared_size
    assert plan["source"]["nestedUnityPackageImportSizeBytes"] == declared_size
    assert "maxNestedUnityPackageBytes" not in plan["source"]
    assert plan["readyToApply"] is False
    assert plan["writeTarget"] == ""


def test_nested_package_plan_reports_cumulative_import_queue_size(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    make_project(project)
    source = tmp_path / "Bundle.zip"
    selected = "Product/Dress.unitypackage"
    material = unitypackage_bytes(("Assets/Dress.mat", b"material"))
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("Product/MaterialPack.unitypackage", material)
        archive.writestr(selected, b"456")
    result = build_outfit_import_plan(
        source,
        project_path=project,
        selected_unitypackage=selected,
    )
    plan = result["plan"]

    assert [item["path"] for item in plan["source"]["importQueue"]] == [
        "Product/MaterialPack.unitypackage",
        selected,
    ]
    assert plan["source"]["nestedUnityPackageImportSizeBytes"] == len(material) + 3
    assert "maxNestedUnityPackageBytes" not in plan["source"]
    assert plan["readyToApply"] is False
    assert plan["writeTarget"] == ""


def test_direct_unitypackage_plan_is_supervised_and_payload_safe(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    make_project(project)
    package = tmp_path / "Dress.unitypackage"
    make_unitypackage(package)

    result = build_outfit_import_plan(package, project_path=project, base_avatar_name="Manuka")
    rendered = json.dumps(result, ensure_ascii=False)
    plan = result["plan"]

    assert result["ok"] is True
    assert result["schema"] == "vrcforge.outfit_import_plan.v1"
    assert plan["kind"] == "unitypackage_import"
    assert plan["readyToApply"] is True
    assert plan["requiresApproval"] is True
    assert plan["requiresCheckpoint"] is True
    assert plan["validationAfterApply"] is True
    assert plan["rollbackProofRequired"] is True
    assert plan["writeTarget"] == "vrcforge_import_outfit_package"
    assert "Assets/Outfits/Dress.prefab" in plan["expectedAssetPaths"]
    assert plan["riskFacts"]["recommendedRiskLevel"] == "medium"
    assert plan["riskFacts"]["mediumEligible"] is True
    assert "SECRET_PREFAB_PAYLOAD" not in rendered
    assert "SECRET_TEXTURE_PAYLOAD" not in rendered


def test_plan_uses_full_inventory_when_display_path_sample_is_truncated(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    make_project(project)
    package = tmp_path / "ManyAssets.unitypackage"
    with tarfile.open(package, mode="w:gz") as archive:
        for index in range(1251):
            write_tar_member(
                archive,
                f"{index:04d}/pathname",
                f"Assets/Outfits/Item{index:04d}.prefab".encode(),
            )
            write_tar_member(archive, f"{index:04d}/asset", b"")

    result = build_outfit_import_plan(
        package, project_path=project, dependency_mode="selected_only"
    )
    plan = result["plan"]

    assert result["inspection"]["unityPackages"][0]["pathnamesReturnedTruncated"] is True
    assert plan["readyToApply"] is True
    assert plan["expectedAssetPathsComplete"] is True
    assert len(plan["expectedAssetPaths"]) == 1251
    assert len(plan["source"]["importQueue"][0]["expectedAssetPaths"]) == 1251
    assert plan["expectedAssetPaths"][0] == "Assets/Outfits/Item0000.prefab"
    assert plan["expectedAssetPaths"][-1] == "Assets/Outfits/Item1250.prefab"


def test_unitypackage_plan_approves_folder_targets_separately_from_file_inventory(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    make_project(project)
    package = tmp_path / "FolderAndTexture.unitypackage"
    with tarfile.open(package, mode="w:gz") as archive:
        write_tar_member(archive, "folder-guid/pathname", b"Assets/Foo")
        write_tar_member(archive, "folder-guid/asset.meta", b"fileFormatVersion: 2\nfolderAsset: yes\n")
        write_tar_member(archive, "texture-guid/pathname", b"Assets/Foo/Test.png")
        write_tar_member(archive, "texture-guid/asset", b"png payload")
        write_tar_member(archive, "texture-guid/asset.meta", b"fileFormatVersion: 2\n")

    result = build_outfit_import_plan(
        package, project_path=project, dependency_mode="selected_only"
    )
    plan = result["plan"]

    receipt = result["inspection"]["unityPackages"][0]
    assert receipt["folderPathnameCount"] == 1
    assert [item["path"] for item in receipt["pathnamesEvidence"]] == ["Assets/Foo/Test.png"]
    assert receipt["missingAssetPayloadCount"] == 0
    assert plan["readyToApply"] is True
    assert plan["expectedAssetPathsComplete"] is True
    assert plan["expectedAssetPaths"] == ["Assets/Foo", "Assets/Foo/Test.png"]
    assert plan["source"]["importQueue"][0]["expectedAssetPaths"] == [
        "Assets/Foo",
        "Assets/Foo/Test.png"
    ]


def test_unitypackage_missing_asset_payload_without_folder_marker_blocks_plan(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    make_project(project)
    package = tmp_path / "Broken.unitypackage"
    with tarfile.open(package, mode="w:gz") as archive:
        write_tar_member(archive, "file-guid/pathname", b"Assets/Foo/Test.png")
        write_tar_member(archive, "file-guid/asset.meta", b"fileFormatVersion: 2\n")

    plan = build_outfit_import_plan(
        package, project_path=project, dependency_mode="selected_only"
    )["plan"]

    assert plan["readyToApply"] is False
    assert plan["writeTarget"] == ""
    assert plan["expectedAssetPathsComplete"] is False
    assert any("without an asset payload or folder marker" in item for item in plan["warnings"])


def test_script_payload_is_reported_but_does_not_imply_execution(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    make_project(project)
    package = tmp_path / "Scripted.unitypackage"
    with tarfile.open(package, mode="w:gz") as archive:
        write_tar_member(archive, "0001/pathname", b"Assets/Outfits/Dress.prefab")
        write_tar_member(archive, "0001/asset", b"prefab")
        write_tar_member(archive, "0002/pathname", b"Assets/Outfits/Editor/Setup.cs")
        write_tar_member(archive, "0002/asset", b"script")
        write_tar_member(archive, "0003/pathname", b"Assets/Outfits/Editor/Setup.asmdef")
        write_tar_member(archive, "0003/asset", b"asmdef")
        write_tar_member(archive, "0004/pathname", b"Assets/Outfits/Editor/Setup.asmref")
        write_tar_member(archive, "0004/asset", b"asmref")
        write_tar_member(archive, "0005/pathname", b"Assets/Outfits/Editor/Setup.dll")
        write_tar_member(archive, "0005/asset", b"dll")
        write_tar_member(archive, "0006/pathname", b"Assets/Outfits/Editor/csc.rsp")
        write_tar_member(archive, "0006/asset", b"rsp")

    facts = build_outfit_import_plan(package, project_path=project)["plan"]["riskFacts"]

    assert facts["codePayloadCount"] == 5
    assert facts["codeBearingPackage"] is True
    assert facts["fullProjectCheckpointRequired"] is True
    assert facts["checkpointScope"] == "full_project"
    assert facts["automaticCodeExecutionPlanned"] is False
    assert facts["mediumEligible"] is False
    assert facts["recommendedRiskLevel"] == "high"
    assert "code_bearing_package_requires_full_project_checkpoint" in facts["reasonCodes"]


def test_non_code_package_keeps_exact_asset_checkpoint_scope(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    make_project(project)
    package = tmp_path / "Plain.unitypackage"
    make_unitypackage(package)

    facts = build_outfit_import_plan(package, project_path=project)["plan"]["riskFacts"]

    assert facts["codePayloadCount"] == 0
    assert facts["codeBearingPackage"] is False
    assert facts["fullProjectCheckpointRequired"] is False
    assert facts["checkpointScope"] == "exact_assets"
    assert facts["mediumEligible"] is True
    assert facts["recommendedRiskLevel"] == "medium"


def test_existing_import_target_is_concrete_high_risk_overwrite(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    make_project(project)
    existing = project / "Assets" / "Outfits" / "Dress.prefab"
    existing.parent.mkdir(parents=True)
    existing.write_text("user asset", encoding="utf-8")
    package = tmp_path / "Dress.unitypackage"
    make_unitypackage(package)

    facts = build_outfit_import_plan(package, project_path=project)["plan"]["riskFacts"]

    assert facts["existingTargetPathCount"] == 1
    assert facts["existingTargetPaths"] == ["Assets/Outfits/Dress.prefab"]
    assert facts["mediumEligible"] is False
    assert facts["recommendedRiskLevel"] == "high"
    assert "existing_asset_overwrite" in facts["reasonCodes"]


def test_unitypackage_plan_keeps_complete_expected_asset_receipt(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    make_project(project)
    package = tmp_path / "Large.unitypackage"
    with tarfile.open(package, mode="w:gz") as archive:
        for index in range(1251):
            write_tar_member(
                archive,
                f"{index:04d}/pathname",
                f"Assets/Outfits/Item{index:04d}.prefab".encode(),
            )
            write_tar_member(archive, f"{index:04d}/asset", b"")

    result = build_outfit_import_plan(package, project_path=project, base_avatar_name="Manuka")
    plan = result["plan"]

    assert len(plan["expectedAssetPaths"]) == 1251
    assert plan["expectedAssetPathCount"] == 1251
    assert plan["expectedAssetPathsComplete"] is True
    assert plan["expectedAssetPaths"][-1] == "Assets/Outfits/Item1250.prefab"


def test_unitypackage_plan_blocks_apply_when_expected_asset_evidence_is_truncated(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    make_project(project)
    package = tmp_path / "Truncated.unitypackage"
    make_unitypackage(package)

    result = build_outfit_import_plan(
        package,
        project_path=project,
        base_avatar_name="Manuka",
        max_entries=1,
    )
    plan = result["plan"]

    assert plan["expectedAssetPathsComplete"] is False
    assert plan["readyToApply"] is False
    assert plan["writeTarget"] == ""
    assert any("evidence was truncated" in warning for warning in plan["warnings"])


def test_loose_prefab_plan_blocks_copy_when_inspection_is_truncated(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    make_project(project)
    outfit = tmp_path / "LooseOutfit"
    outfit.mkdir()
    (outfit / "A_Dress.prefab").write_text("prefab", encoding="utf-8")
    (outfit / "Z_Body.mat").write_text("material", encoding="utf-8")

    result = build_outfit_import_plan(
        outfit,
        project_path=project,
        base_avatar_name="Manuka",
        max_entries=1,
    )
    plan = result["plan"]

    assert plan["expectedAssetPathsComplete"] is False
    assert plan["readyToApply"] is False
    assert plan["writeTarget"] == ""
    assert any("evidence was truncated" in warning for warning in plan["warnings"])


def test_dependency_preflight_blocks_missing_shader_before_import(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    make_project(project)
    package = tmp_path / "lilToonDress.unitypackage"
    make_liltoon_hint_unitypackage(package)

    result = build_outfit_import_plan(package, project_path=project)
    rendered = json.dumps(result, ensure_ascii=False)
    preflight = result["dependencyPreflight"]
    liltoon = next(entry for entry in preflight["entries"] if entry["id"] == "liltoon")

    assert result["ok"] is True
    assert result["plan"]["readyToApply"] is False
    assert result["plan"]["writeTarget"] == ""
    assert preflight["readyForImport"] is False
    assert preflight["blockingMissingCount"] == 1
    assert liltoon["status"] == "missing"
    assert any(step["id"] == "dependency_repair" and step["enabled"] is True for step in result["plan"]["steps"])
    assert any("lilToon" in warning for warning in result["warnings"])
    assert "SECRET_MATERIAL_PAYLOAD" not in rendered


def test_dependency_preflight_allows_installed_shader_before_import(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    make_project(project, dependencies={"jp.lilxyzw.liltoon": "1.8.0"})
    package = tmp_path / "lilToonDress.unitypackage"
    make_liltoon_hint_unitypackage(package)

    result = build_outfit_import_plan(package, project_path=project)
    preflight = result["dependencyPreflight"]
    liltoon = next(entry for entry in preflight["entries"] if entry["id"] == "liltoon")

    assert result["plan"]["readyToApply"] is True
    assert result["plan"]["writeTarget"] == "vrcforge_import_outfit_package"
    assert preflight["readyForImport"] is True
    assert liltoon["status"] == "installed"


def test_selected_shader_prefab_does_not_require_unselected_shader_variant(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    make_project(project, dependencies={"jp.lilxyzw.liltoon": "1.8.0"})
    package = tmp_path / "MANUKA.unitypackage"
    make_dual_shader_variant_unitypackage(package)

    result = build_outfit_import_plan(
        package,
        project_path=project,
        selected_prefab="Assets/MANUKA/Prefab/MANUKA_lilToon.prefab",
        base_avatar_name="MANUKA",
    )
    preflight = result["dependencyPreflight"]
    poiyomi = next(entry for entry in preflight["entries"] if entry["id"] == "poiyomi")

    assert result["plan"]["selectedPrefab"] == "Assets/MANUKA/Prefab/MANUKA_lilToon.prefab"
    assert result["plan"]["readyToApply"] is True
    assert result["plan"]["writeTarget"] == "vrcforge_import_outfit_package"
    assert preflight["readyForImport"] is True
    assert preflight["blockingMissingCount"] == 0
    assert poiyomi["status"] == "missing"
    assert poiyomi["blockingBeforeImport"] is False
    assert "unselected prefab variant" in poiyomi["message"]

    conservative = build_outfit_import_plan(package, project_path=project, base_avatar_name="MANUKA")
    assert conservative["plan"]["readyToApply"] is False


def test_explicit_poiyomi_prefab_still_requires_poiyomi(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    make_project(project, dependencies={"jp.lilxyzw.liltoon": "1.8.0"})
    package = tmp_path / "MANUKA.unitypackage"
    make_dual_shader_variant_unitypackage(package)

    result = build_outfit_import_plan(
        package,
        project_path=project,
        selected_prefab="Assets/MANUKA/Prefab/MANUKA_Poiyomi.prefab",
        base_avatar_name="MANUKA",
    )
    poiyomi = next(entry for entry in result["dependencyPreflight"]["entries"] if entry["id"] == "poiyomi")

    assert result["plan"]["selectedPrefab"] == "Assets/MANUKA/Prefab/MANUKA_Poiyomi.prefab"
    assert result["plan"]["readyToApply"] is False
    assert poiyomi["blockingBeforeImport"] is True


def test_zip_container_builds_ordered_import_queue_without_manual_extract(tmp_path: Path) -> None:
    project = tmp_path / "milltina"
    make_project(project)
    package = tmp_path / "DressBundle.zip"
    make_zip_with_unitypackages(package)

    result = build_outfit_import_plan(package, project_path=project, base_avatar_name="Milltina")
    rendered = json.dumps(result, ensure_ascii=False)
    plan = result["plan"]
    queue = plan["source"]["importQueue"]

    assert result["ok"] is True
    assert plan["kind"] == "unitypackage_import_sequence"
    assert plan["readyToApply"] is True
    assert plan["writeTarget"] == "vrcforge_import_outfit_package"
    assert [item["role"] for item in queue] == ["support", "target"]
    assert queue[0]["path"] == "Product/MaterialPack.unitypackage"
    assert queue[1]["path"] == "Product/Dress_Milltina.unitypackage"
    assert plan["expectedAssetPathsComplete"] is True
    assert plan["expectedAssetPaths"] == [
        "Assets/Outfits/Dress.prefab",
        "Assets/Outfits/Materials/Dress.mat",
    ]
    assert queue[0]["expectedAssetPaths"] == ["Assets/Outfits/Materials/Dress.mat"]
    assert queue[0]["expectedAssetPathsComplete"] is True
    assert queue[1]["expectedAssetPaths"] == ["Assets/Outfits/Dress.prefab"]
    assert queue[1]["expectedAssetPathsComplete"] is True
    assert "SECRET_MATERIAL_PACKAGE" not in rendered
    assert "SECRET_DRESS_PACKAGE" not in rendered


def test_zip_container_queues_sibling_material_zip_first(tmp_path: Path) -> None:
    project = tmp_path / "milltina"
    make_project(project)
    package = tmp_path / "Dress_Milltina.zip"
    material_zip = tmp_path / "Extras.zip"
    material_guid = "a" * 32
    with zipfile.ZipFile(package, mode="w") as archive:
        archive.writestr("Dress_Milltina.unitypackage", prefab_fixture_package("Assets/Dress.prefab", material_guid))
    with zipfile.ZipFile(material_zip, mode="w") as archive:
        archive.writestr("Dress_MaterialPack.unitypackage", material_fixture_package("Assets/Materials/Dress.mat", material_guid, b"SECRET_MATERIAL_PACKAGE"))

    result = build_outfit_import_plan(package, project_path=project, base_avatar_name="Milltina")
    queue = result["plan"]["source"]["importQueue"]

    assert result["plan"]["kind"] == "unitypackage_import_sequence"
    assert [item["role"] for item in queue] == ["support", "target"]
    assert queue[0]["containerPath"].endswith("Extras.zip")
    assert queue[0]["path"] == "Dress_MaterialPack.unitypackage"
    assert queue[0]["expectedAssetPaths"] == ["Assets/Materials/Dress.mat"]
    assert queue[0]["expectedAssetPathsComplete"] is True
    assert queue[1]["path"] == "Dress_Milltina.unitypackage"
    assert queue[1]["expectedAssetPaths"] == ["Assets/Dress.prefab"]
    assert queue[1]["expectedAssetPathsComplete"] is True


def test_shader_unitypackage_inside_support_zip_is_support_role(tmp_path: Path) -> None:
    project = tmp_path / "milltina"
    make_project(project)
    package = tmp_path / "Dress_Milltina.zip"
    with zipfile.ZipFile(package, mode="w") as archive:
        archive.writestr("Dress_Milltina.unitypackage", unitypackage_bytes(("Assets/Dress.prefab", b"SECRET_DRESS_PACKAGE")))
        archive.writestr("lilToon_1.7.3.unitypackage", unitypackage_bytes(("Assets/lilToon/Shader.shader", b"SECRET_SHADER_PACKAGE")))
        archive.writestr("Dress_Textures.unitypackage", unitypackage_bytes(("Assets/Materials/Body.mat", b"SECRET_MATERIAL_PACKAGE")))

    result = build_outfit_import_plan(package, project_path=project, base_avatar_name="Milltina")
    queue = result["plan"]["source"]["importQueue"]

    assert [item["role"] for item in queue] == ["support", "support", "target"]
    assert {item["path"] for item in queue[:2]} == {"Dress_Textures.unitypackage", "lilToon_1.7.3.unitypackage"}


def test_installed_shader_dependency_support_package_is_skipped_from_zip_queue(tmp_path: Path) -> None:
    project = tmp_path / "milltina"
    make_project(project)
    (project / "Packages" / "jp.lilxyzw.liltoon").mkdir()
    package = tmp_path / "Milltina_Slingshot_Swimsuit.zip"
    with zipfile.ZipFile(package, mode="w") as archive:
        archive.writestr("Milltina Slingshot Swimsuit.unitypackage", unitypackage_bytes(("Assets/Dress.prefab", b"SECRET_DRESS_PACKAGE")))
        archive.writestr("Slingshot textures.unitypackage", unitypackage_bytes(("Assets/Textures/Body.png", b"SECRET_MATERIAL_PACKAGE")))
        archive.writestr("lilToon_1.7.3.unitypackage", unitypackage_bytes(("Assets/lilToon/Shader.shader", b"SECRET_SHADER_PACKAGE")))

    result = build_outfit_import_plan(package, project_path=project, base_avatar_name="Milltina")
    package_order = result["dependencyPreflight"]["packageOrder"]
    queue = result["plan"]["source"]["importQueue"]
    skipped = package_order["skippedInstalledSupportPackages"]

    assert result["plan"]["kind"] == "unitypackage_import_sequence"
    assert result["plan"]["readyToApply"] is True
    assert [item["path"] for item in queue] == ["Slingshot textures.unitypackage", "Milltina Slingshot Swimsuit.unitypackage"]
    assert [item["expectedAssetPaths"] for item in queue] == [
        ["Assets/Textures/Body.png"],
        ["Assets/Dress.prefab"],
    ]
    assert skipped[0]["path"] == "lilToon_1.7.3.unitypackage"
    assert skipped[0]["skipReason"] == "already_installed_dependency"
    assert skipped[0]["dependencyId"] == "liltoon"


def test_unselected_zip_package_does_not_count_as_bundled_dependency(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    make_project(project)
    package = tmp_path / "Bundle.zip"
    with zipfile.ZipFile(package, mode="w") as archive:
        archive.writestr("Dress.unitypackage", unitypackage_bytes(("Assets/Dress.prefab", b"PREFAB")))
        archive.writestr("Poiyomi Support.unitypackage", unitypackage_bytes(("Assets/Poiyomi/Shader.shader", b"SHADER")))

    result = build_outfit_import_plan(
        package, project_path=project, selected_unitypackage="Dress.unitypackage", dependency_mode="selected_only"
    )
    poiyomi = next(item for item in result["dependencyPreflight"]["entries"] if item["id"] == "poiyomi")

    assert [item["path"] for item in result["plan"]["source"]["importQueue"]] == ["Dress.unitypackage"]
    assert poiyomi["status"] == "not_detected"
    assert poiyomi["blockingBeforeImport"] is False


def test_dependency_found_only_in_unselected_zip_entry_does_not_block_target(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    make_project(project)
    package = tmp_path / "Bundle.zip"
    with zipfile.ZipFile(package, mode="w") as archive:
        archive.writestr("Dress.unitypackage", unitypackage_bytes(("Assets/Dress.prefab", b"PREFAB")))
        archive.writestr("Poiyomi support pack.unitypackage", unitypackage_bytes(("Assets/Textures/cloth.png", b"TEX")))

    result = build_outfit_import_plan(
        package, project_path=project, selected_unitypackage="Dress.unitypackage", dependency_mode="selected_only"
    )
    poiyomi = next(item for item in result["dependencyPreflight"]["entries"] if item["id"] == "poiyomi")

    assert result["plan"]["readyToApply"] is True
    assert poiyomi["status"] == "not_detected"
    assert poiyomi["blockingBeforeImport"] is False


def test_unselected_shader_package_cannot_satisfy_selected_dependency(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    make_project(project)
    package = tmp_path / "Bundle.zip"
    with zipfile.ZipFile(package, mode="w") as archive:
        archive.writestr("Dress_lilToon.unitypackage", unitypackage_bytes(("Assets/Dress.prefab", b"PREFAB")))
        archive.writestr("lilToon Support.unitypackage", unitypackage_bytes(("Assets/lilToon/Shader.shader", b"SHADER")))

    result = build_outfit_import_plan(
        package, project_path=project, selected_unitypackage="Dress_lilToon.unitypackage", dependency_mode="selected_only"
    )
    liltoon = next(item for item in result["dependencyPreflight"]["entries"] if item["id"] == "liltoon")

    assert liltoon["status"] == "missing"
    assert liltoon["blockingBeforeImport"] is True


def test_incomplete_installed_shader_support_manifest_is_not_skipped(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    make_project(project, {"jp.lilxyzw.liltoon": "1.8.0"})
    package = tmp_path / "Bundle.zip"
    import io

    incomplete = io.BytesIO()
    with tarfile.open(fileobj=incomplete, mode="w:gz") as nested:
        write_tar_member(nested, "0001/pathname", b"Assets/lilToon/Shader.shader")
        write_tar_member(nested, "0001/asset", b"SHADER")
        write_tar_member(nested, "0002/pathname", b"Assets/lilToon/Editor/Installer.cs")
    with zipfile.ZipFile(package, mode="w") as archive:
        archive.writestr("Dress.unitypackage", unitypackage_bytes(("Assets/Dress.prefab", b"PREFAB")))
        archive.writestr("lilToon_1.7.3.unitypackage", incomplete.getvalue())

    result = build_outfit_import_plan(package, project_path=project)
    package_order = result["dependencyPreflight"]["packageOrder"]
    assert any(item["path"] == "lilToon_1.7.3.unitypackage" for item in result["plan"]["source"]["importQueue"])
    assert package_order["skippedInstalledSupportPackages"] == []


@pytest.mark.parametrize("extra", ["Assets/Dress/Body.png", "Assets/lilToon/Custom.png", "Assets/Other/Custom.shader"])
def test_an_installed_shader_does_not_cover_unrelated_assets_in_the_same_package(tmp_path, extra):
    project = tmp_path / "Project"
    make_project(project, {"jp.lilxyzw.liltoon": "1.8.0"})
    package = tmp_path / "Bundle.zip"
    with zipfile.ZipFile(package, mode="w") as archive:
        archive.writestr("Dress.unitypackage", unitypackage_bytes(("Assets/Dress.prefab", b"PREFAB")))
        archive.writestr("lilToon.unitypackage", unitypackage_bytes(
            ("Assets/lilToon/Shader.shader", b"SHADER"), (extra, b"OTHER")))
    result = build_outfit_import_plan(package, project_path=project)
    assert not result["dependencyPreflight"]["packageOrder"]["skippedInstalledSupportPackages"]
    assert extra in result["plan"]["expectedAssetPaths"]


def test_unselected_package_cannot_supply_the_selected_prefab_or_claim_support_by_name(tmp_path):
    project = tmp_path / "Project"
    make_project(project)
    package = tmp_path / "Bundle.zip"
    with zipfile.ZipFile(package, mode="w") as archive:
        archive.writestr("00_MaterialPack.unitypackage", unitypackage_bytes(("Assets/Other.prefab", b"PREFAB")))
        archive.writestr("Dress.unitypackage", unitypackage_bytes(("Assets/Dress.prefab", b"PREFAB")))
    result = build_outfit_import_plan(package, project_path=project, selected_unitypackage="Dress.unitypackage")
    assert [row["path"] for row in result["plan"]["source"]["importQueue"]] == ["Dress.unitypackage"]
    assert result["plan"]["selectedPrefab"] == "Assets/Dress.prefab"


def test_installed_shader_support_requires_every_material_guid_in_the_package(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    make_project(project, {"jp.lilxyzw.liltoon": "1.8.0"})
    installed_guid = "a" * 32
    missing_guid = "b" * 32
    existing_material = project / "Assets" / "Existing.mat"
    existing_material.write_bytes(b"material")
    existing_material.with_suffix(".mat.meta").write_text(f"fileFormatVersion: 2\nguid: {installed_guid}\n", encoding="utf-8")

    import io
    support = io.BytesIO()
    with tarfile.open(fileobj=support, mode="w:gz") as nested:
        for guid, path in (
            ("c" * 32, "Assets/lilToon/Shader.shader"),
            (installed_guid, "Assets/lilToon/Materials/Installed.mat"),
            (missing_guid, "Assets/lilToon/Materials/Missing.mat"),
        ):
            write_tar_member(nested, f"{guid}/pathname", path.encode())
            write_tar_member(nested, f"{guid}/asset", b"asset")
            if path.endswith(".mat"):
                write_tar_member(nested, f"{guid}/asset.meta", f"fileFormatVersion: 2\nguid: {guid}\n".encode())

    package = tmp_path / "Bundle.zip"
    with zipfile.ZipFile(package, mode="w") as archive:
        archive.writestr("Dress.unitypackage", unitypackage_bytes(("Assets/Dress.prefab", b"PREFAB")))
        archive.writestr("lilToon.unitypackage", support.getvalue())

    result = build_outfit_import_plan(package, project_path=project)
    queue = result["dependencyPreflight"]["packageOrder"]["importQueue"]
    skipped = result["dependencyPreflight"]["packageOrder"]["skippedInstalledSupportPackages"]

    assert any(item["path"] == "lilToon.unitypackage" for item in queue)
    assert skipped == []


def test_complete_shader_package_with_installer_script_is_not_skipped(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    make_project(project, {"jp.lilxyzw.liltoon": "1.8.0"})
    installed_guid = "a" * 32
    existing_material = project / "Assets" / "Existing.mat"
    existing_material.write_bytes(b"material")
    existing_material.with_suffix(".mat.meta").write_text(f"fileFormatVersion: 2\nguid: {installed_guid}\n", encoding="utf-8")
    package_path = tmp_path / "lilToon.unitypackage"
    with tarfile.open(package_path, mode="w:gz") as nested:
        for guid, path in (
            ("c" * 32, "Assets/lilToon/Shader.shader"),
            (installed_guid, "Assets/lilToon/Materials/Installed.mat"),
            ("d" * 32, "Assets/lilToon/Editor/Installer.cs"),
        ):
            write_tar_member(nested, f"{guid}/pathname", path.encode())
            write_tar_member(nested, f"{guid}/asset", b"asset")
            if path.endswith(".mat"):
                write_tar_member(nested, f"{guid}/asset.meta", f"fileFormatVersion: 2\nguid: {guid}\n".encode())

    inspection = planner.inspect_outfit_package(package_path)
    dependency = planner.installed_dependency_rule_for_queue_item(
        {"role": "support"}, project,
        {"jp.lilxyzw.liltoon": "1.8.0"},
        package=inspection["unityPackages"][0],
    )

    assert inspection["unityPackages"][0]["pathnamesEvidenceComplete"] is True
    assert dependency is None


def test_installed_shader_support_with_unverified_material_guid_is_not_skipped(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    make_project(project, {"jp.lilxyzw.liltoon": "1.8.0"})
    package = tmp_path / "Bundle.zip"
    with zipfile.ZipFile(package, mode="w") as archive:
        archive.writestr("Dress.unitypackage", unitypackage_bytes(("Assets/Dress.prefab", b"PREFAB")))
        archive.writestr("lilToon_1.7.3.unitypackage", unitypackage_bytes(
            ("Assets/lilToon/Shader.shader", b"SHADER"),
            ("Assets/lilToon/Materials/Toon.mat", b"MATERIAL"),
        ))

    result = build_outfit_import_plan(package, project_path=project)
    queue = result["plan"]["source"]["importQueue"]
    assert any(item["path"] == "lilToon_1.7.3.unitypackage" for item in queue)
    assert result["dependencyPreflight"]["packageOrder"]["skippedInstalledSupportPackages"] == []


def test_sibling_material_package_is_queued_before_direct_outfit(tmp_path: Path) -> None:
    project = tmp_path / "milltina"
    make_project(project)
    package = tmp_path / "Dress_Milltina.unitypackage"
    material_package = tmp_path / "Dress_Materials.unitypackage"
    material_guid = "a" * 32
    package.write_bytes(prefab_fixture_package("Assets/Outfits/Dress.prefab", material_guid))
    material_package.write_bytes(material_fixture_package("Assets/Outfits/Dress.mat", material_guid, b"material"))

    result = build_outfit_import_plan(package, project_path=project, base_avatar_name="Milltina")
    queue = result["plan"]["source"]["importQueue"]

    assert result["plan"]["kind"] == "unitypackage_import_sequence"
    assert result["plan"]["readyToApply"] is True
    assert [Path(item.get("actualPackagePath", "")).name for item in queue] == ["Dress_Materials.unitypackage", "Dress_Milltina.unitypackage"]
    assert [item["expectedAssetPaths"] for item in queue] == [
        ["Assets/Outfits/Dress.mat"],
        ["Assets/Outfits/Dress.prefab"],
    ]
    assert result["dependencyPreflight"]["materialAppearance"]["queuedMaterialCount"] == 1


def test_selected_only_direct_package_excludes_filename_heuristic_sibling(tmp_path: Path) -> None:
    project = tmp_path / "milltina"
    make_project(project)
    package = tmp_path / "Dress_Milltina.unitypackage"
    support = tmp_path / "Dress_Materials.unitypackage"
    make_unitypackage(package)
    make_unitypackage(support)

    result = build_outfit_import_plan(
        package,
        project_path=project,
        base_avatar_name="Milltina",
        dependency_mode="selected_only",
    )

    queue = result["plan"]["source"]["importQueue"]
    assert [Path(item["actualPackagePath"]).name for item in queue] == ["Dress_Milltina.unitypackage"]
    assert result["dependencyPreflight"]["packageOrder"]["supportPackageCount"] == 0


def test_material_references_keep_appearance_separate_from_import_eligibility(tmp_path: Path) -> None:
    project = tmp_path / "Milltina"
    make_project(project)
    main = tmp_path / "Dress_Milltina.unitypackage"
    support = tmp_path / "Unrelated_Materials.unitypackage"
    material_guid = "a" * 32
    unrelated_guid = "b" * 32
    main.write_bytes(prefab_fixture_package("Assets/Dress.prefab", material_guid))
    support.write_bytes(material_fixture_package("Assets/Unrelated.mat", unrelated_guid, b"material"))

    result = build_outfit_import_plan(main, project_path=project)
    assert result["plan"]["readyToApply"] is True
    assert [item["path"] for item in result["plan"]["source"]["importQueue"]] == [main.name]
    appearance = result["dependencyPreflight"]["materialAppearance"]
    assert appearance["status"] == "unresolved"
    assert appearance["unresolvedMaterialGuids"] == [material_guid]

    (project / "Assets" / "Dress.mat").write_bytes(b"material")
    (project / "Assets" / "Dress.mat.meta").write_text(f"guid: {material_guid}\n")
    result = build_outfit_import_plan(main, project_path=project)
    assert result["plan"]["readyToApply"] is True
    appearance = result["dependencyPreflight"]["materialAppearance"]
    assert appearance["status"] == "resolved"
    assert appearance["installedMaterialCount"] == 1


def test_selected_only_folder_requires_explicit_or_unique_package(tmp_path: Path) -> None:
    project = tmp_path / "milltina"
    make_project(project)
    folder = tmp_path / "Bundle"
    folder.mkdir()
    make_unitypackage(folder / "Dress_Milltina.unitypackage")
    make_unitypackage(folder / "Dress_Materials.unitypackage")

    result = build_outfit_import_plan(
        folder,
        project_path=project,
        base_avatar_name="Milltina",
        dependency_mode="selected_only",
    )

    assert result["plan"]["writeTarget"] == ""
    assert any("selected_only" in warning for warning in result["plan"]["warnings"])


@pytest.mark.parametrize("selection", [None, "Missing.unitypackage"])
def test_folder_package_selection_cannot_expand_the_write(tmp_path: Path, selection: str | None) -> None:
    from outfit_import_receipt import package_preview_receipt

    folder = tmp_path / "Bundle"
    folder.mkdir()
    (folder / "Loose.prefab").write_text("loose file")
    targets = ["Avatar.unitypackage", "Avatar_Flat.unitypackage"]
    for name in targets:
        make_unitypackage(folder / name)
    result = build_outfit_import_plan(folder, selected_unitypackage=selection)
    receipt = package_preview_receipt(result)
    assert result["ok"] is (selection is None)
    assert not result["plan"]["readyToApply"]
    assert not result["plan"]["writeTarget"]
    assert sorted(receipt["packageChoices"]) == targets
    assert receipt["nextTool"] == "vrcforge_plan_outfit_import"
    selected = build_outfit_import_plan(folder, selected_unitypackage=targets[0])
    assert selected["plan"]["readyToApply"]
    assert [item["path"] for item in selected["plan"]["source"]["importQueue"]] == targets[:1]


def test_automatic_multi_package_preview_keeps_choices_without_authorized_queue(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    make_project(project)
    package = tmp_path / "Bundle.zip"
    with zipfile.ZipFile(package, mode="w") as archive:
        archive.writestr("Avatar.unitypackage", unitypackage_bytes(("Assets/Avatar.prefab", b"PREFAB")))
        archive.writestr("AlternateAvatar.unitypackage", unitypackage_bytes(("Assets/Alternate.prefab", b"PREFAB")))
        archive.writestr(
            "PoiyomiCandidate.unitypackage",
            unitypackage_bytes(("Assets/Poiyomi/Poiyomi.shader", b"SHADER")),
        )

    result = build_outfit_import_plan(package, project_path=project)
    package_order = result["dependencyPreflight"]["packageOrder"]
    dependency_entries = result["dependencyPreflight"]["entries"]
    poiyomi = next(item for item in dependency_entries if item["id"] == "poiyomi")

    assert result["ok"] is True
    assert result["plan"]["readyToApply"] is False
    assert sorted(result["plan"]["source"]["packageChoices"]) == [
        "AlternateAvatar.unitypackage", "Avatar.unitypackage", "PoiyomiCandidate.unitypackage",
    ]
    assert package_order["importQueue"] == []
    assert package_order["importCount"] == 0
    assert package_order["blockingBeforeImport"] is False
    assert result["dependencyPreflight"]["blockingIssueCount"] == 0
    assert all(item["status"] == "not_detected" for item in dependency_entries)
    assert poiyomi["status"] == "not_detected"
    assert poiyomi["blockingBeforeImport"] is False


def test_selected_only_folder_accepts_one_unique_package(tmp_path: Path) -> None:
    project = tmp_path / "milltina"
    make_project(project)
    folder = tmp_path / "Bundle"
    folder.mkdir()
    make_unitypackage(folder / "Dress_Milltina.unitypackage")

    result = build_outfit_import_plan(
        folder,
        project_path=project,
        base_avatar_name="Milltina",
        dependency_mode="selected_only",
    )

    assert result["plan"]["writeTarget"] == "vrcforge_import_outfit_package"
    assert [item["path"] for item in result["plan"]["source"]["importQueue"]] == ["Dress_Milltina.unitypackage"]
    assert result["plan"]["expectedAssetPathsComplete"] is True
    assert result["plan"]["expectedAssetPaths"] == [
        "Assets/Outfits/Dress.prefab",
        "Assets/Outfits/Textures/body.png",
    ]


def test_auto_folder_accepts_one_unique_package_without_explicit_selection(tmp_path: Path) -> None:
    folder = tmp_path / "Bundle"
    folder.mkdir()
    make_unitypackage(folder / "Dress.unitypackage")

    result = build_outfit_import_plan(folder)

    assert result["plan"]["readyToApply"] is True
    assert [item["path"] for item in result["plan"]["source"]["importQueue"]] == ["Dress.unitypackage"]


def test_selected_only_zip_explicit_package_excludes_companion_scan(tmp_path: Path) -> None:
    project = tmp_path / "milltina"
    make_project(project)
    package = tmp_path / "Bundle.zip"
    with zipfile.ZipFile(package, mode="w") as archive:
        archive.writestr("Dress_Materials.unitypackage", b"SUPPORT")
        archive.writestr("Dress_Milltina.unitypackage", b"TARGET")

    result = build_outfit_import_plan(
        package,
        project_path=project,
        base_avatar_name="Milltina",
        selected_unitypackage="Dress_Milltina.unitypackage",
        dependency_mode="selected_only",
    )

    queue = result["plan"]["source"]["importQueue"]
    assert [item["path"] for item in queue] == ["Dress_Milltina.unitypackage"]


def test_selected_only_loose_folder_without_package_requires_clarification(tmp_path: Path) -> None:
    project = tmp_path / "milltina"
    make_project(project)
    folder = tmp_path / "LooseOutfit"
    folder.mkdir()
    (folder / "Dress.prefab").write_text("prefab", encoding="utf-8")

    result = build_outfit_import_plan(
        folder,
        project_path=project,
        base_avatar_name="Milltina",
        dependency_mode="selected_only",
    )

    assert result["plan"]["writeTarget"] == ""
    assert any("selected_only" in warning for warning in result["plan"]["warnings"])


@pytest.mark.parametrize("dependencies,avatar", [
    ({}, False), ({"com.vrchat.worlds": "3.10.7"}, False), ({"com.vrchat.avatars": "3.10.7"}, True),
])
@pytest.mark.parametrize("loose", [False, True])
def test_setup_and_compatibility_follow_project_sdk(tmp_path: Path, dependencies, avatar, loose) -> None:
    project = tmp_path / "Project"
    make_project(project, dependencies)
    if loose:
        source = tmp_path / "Furniture"
        source.mkdir()
        (source / "Chair.prefab").write_text("GameObject: {}", encoding="utf-8")
    else:
        source = tmp_path / "Furniture.unitypackage"
        make_unitypackage(source)
    result = build_outfit_import_plan(source, project_path=project)
    assert any(item["id"] == "setup" for item in result["plan"]["steps"]) is avatar
    assert ("supports the selected avatar" in str(result["warnings"])) is avatar
    assert ("verify_base_avatar_compatibility" in result["dependencyPreflight"]["recommendedOrder"]) is avatar


def test_avatar_compatibility_mismatch_is_a_hint_not_an_import_gate(tmp_path: Path) -> None:
    project = tmp_path / "milltina"
    make_project(project, {"com.vrchat.avatars": "3.10.7"})
    package = tmp_path / "Dress_Manuka.unitypackage"
    make_unitypackage(package)

    result = build_outfit_import_plan(package, project_path=project, base_avatar_name="Milltina")
    compatibility = result["dependencyPreflight"]["compatibility"]

    assert result["plan"]["readyToApply"] is True
    assert result["plan"]["writeTarget"] == "vrcforge_import_outfit_package"
    assert compatibility["status"] == "mismatch"
    assert compatibility["blockingBeforeImport"] is False


def test_unknown_project_folder_name_does_not_assert_avatar_mismatch(tmp_path: Path) -> None:
    package = tmp_path / "Dress_Milltina.unitypackage"
    make_unitypackage(package)
    project = tmp_path / "test"
    make_project(project, {"com.vrchat.avatars": "3.10.7"})

    preview = build_outfit_import_plan(package, project_path=project)
    assert preview["plan"]["readyToApply"] is True
    assert preview["plan"]["baseAvatarName"] == ""
    assert preview["plan"]["requiresApproval"] is True
    assert preview["dependencyPreflight"]["compatibility"]["status"] == "needs_confirmation"

    known_project = tmp_path / "Manuka-Workshop"
    make_project(known_project, {"com.vrchat.avatars": "3.10.7"})
    preview = build_outfit_import_plan(package, project_path=known_project)
    assert preview["plan"]["readyToApply"] is True
    assert preview["dependencyPreflight"]["compatibility"]["status"] == "needs_confirmation"


def test_avatar_compatibility_does_not_match_short_alias_inside_words(tmp_path: Path) -> None:
    project = tmp_path / "milltina"
    make_project(project, {"com.vrchat.avatars": "3.10.7"})
    package = tmp_path / "GenericDress.unitypackage"
    with tarfile.open(package, mode="w:gz") as archive:
        write_tar_member(archive, "0001/pathname", b"Assets/Outfits/Textures/emission.png")
        write_tar_member(archive, "0001/asset", b"SECRET_TEXTURE_PAYLOAD")

    result = build_outfit_import_plan(package, project_path=project, base_avatar_name="Milltina")
    compatibility = result["dependencyPreflight"]["compatibility"]

    assert compatibility["status"] == "unknown"
    assert "sio" not in compatibility["detectedAvatarNames"]


def test_zip_container_without_unitypackage_needs_manual_review(tmp_path: Path) -> None:
    package = tmp_path / "BoothProduct.zip"
    with zipfile.ZipFile(package, mode="w") as archive:
        archive.writestr("Product/Readme.txt", b"NO_UNITY_PACKAGE")

    result = build_outfit_import_plan(package)
    plan = result["plan"]

    assert result["ok"] is False
    assert plan["kind"] == "manual_review"
    assert plan["readyToApply"] is False
    assert plan["writeTarget"] == ""
    assert any("No importable UnityPackage" in warning or "No UnityPackage" in warning for warning in result["warnings"])
    assert "NO_UNITY_PACKAGE" not in json.dumps(result, ensure_ascii=False)


def test_loose_prefab_plan_targets_assets_folder_without_file_contents(tmp_path: Path) -> None:
    folder = tmp_path / "LooseOutfit"
    (folder / "Textures").mkdir(parents=True)
    (folder / "Dress.prefab").write_text("SECRET_PREFAB_TEXT", encoding="utf-8")
    (folder / "Textures" / "body.png").write_bytes(b"SECRET_TEXTURE_BYTES")

    result = build_outfit_import_plan(folder, target_folder="Assets/VRCForge/ImportedOutfits/Dress")
    rendered = json.dumps(result, ensure_ascii=False)
    plan = result["plan"]

    assert result["ok"] is True
    assert plan["kind"] == "loose_prefab_copy"
    assert plan["readyToApply"] is True
    assert plan["writeTarget"] == "vrcforge_import_outfit_package"
    assert "Assets/VRCForge/ImportedOutfits/Dress/Dress.prefab" in plan["expectedAssetPaths"]
    assert "SECRET_PREFAB_TEXT" not in rendered
    assert "SECRET_TEXTURE_BYTES" not in rendered


def test_loose_avatar_texture_plan_lists_only_explicit_new_textures(tmp_path: Path) -> None:
    folder = tmp_path / "LooseOutfit"
    (folder / "Textures").mkdir(parents=True)
    (folder / "Textures" / "Face.png").write_bytes(b"face")
    (folder / "Textures" / "Body.JPEG").write_bytes(b"body")
    (folder / "Icon.png").write_bytes(b"icon")
    target = "Assets/VRCForge/ImportedOutfits/Dress"

    plan = build_outfit_import_plan(
        folder,
        target_folder=target,
        avatar_texture_paths=["Textures/Face.png", "Textures/Body.JPEG"],
    )["plan"]

    assert plan["readyToApply"] is True
    assert plan["avatarTextureAssets"] == [f"{target}/Textures/Face.png", f"{target}/Textures/Body.JPEG"]
    assert f"{target}/Icon.png" in plan["expectedAssetPaths"]
    assert "avatarTextureAssets" not in build_outfit_import_plan(folder)["plan"]
    assert not (folder / "Textures" / "Face.png.meta").exists()


@pytest.mark.parametrize("path", ["face.png", "../Face.png", "Face.png"])
def test_loose_avatar_texture_plan_rejects_nonexact_or_existing_import_settings(
    tmp_path: Path, path: str,
) -> None:
    (tmp_path / "Face.png").write_bytes(b"face")
    (tmp_path / "Face.png.meta").write_text("preserve settings", encoding="utf-8")

    with pytest.raises(ValueError, match="avatarTexturePaths"):
        build_outfit_import_plan(tmp_path, avatar_texture_paths=[path])


def test_loose_prefab_plan_includes_asmdef_dependency(tmp_path: Path) -> None:
    folder = tmp_path / "LooseOutfit"
    folder.mkdir()
    (folder / "Dress.prefab").write_text("prefab", encoding="utf-8")
    (folder / "Editor.asmdef").write_text('{"name":"Editor"}', encoding="utf-8")

    plan = build_outfit_import_plan(folder, target_folder="Assets/VRCForge/ImportedOutfits/Dress")["plan"]

    assert "Assets/VRCForge/ImportedOutfits/Dress/Editor.asmdef" in plan["expectedAssetPaths"]
    assert plan["riskFacts"]["codePayloadCount"] == 1
    assert plan["riskFacts"]["codePayloadPaths"] == ["Editor.asmdef"]
    assert plan["riskFacts"]["codeBearingPackage"] is True
    assert plan["riskFacts"]["fullProjectCheckpointRequired"] is True
    assert plan["riskFacts"]["checkpointScope"] == "full_project"
    assert plan["riskFacts"]["recommendedRiskLevel"] == "high"


# --- Fix #2: post-import magenta / missing-shader validation -----------------


def test_detect_magenta_flags_missing_and_error_shaders() -> None:
    inventory = {
        "materials": [
            {"material_id": "m_ok", "renderer_path": "Body", "shader_name": "lilToon"},
            {"material_id": "m_missing", "renderer_path": "Dress", "shader_name": ""},
            {"material_id": "m_err", "renderer_path": "Hair", "shader_name": "Hidden/InternalErrorShader"},
        ]
    }

    magenta = detect_magenta_materials(inventory)
    reasons = {item["materialId"]: item["reason"] for item in magenta}

    assert set(reasons) == {"m_missing", "m_err"}
    assert reasons["m_missing"] == "missing_shader_reference"
    assert reasons["m_err"] == "internal_error_shader"


def test_post_import_validation_blocks_on_magenta_with_remediation() -> None:
    inventory = {"materials": [{"material_id": "m_missing", "renderer_path": "Dress", "shader_name": ""}]}

    report = build_post_import_outfit_validation(inventory, base_avatar_name="Milltina")

    assert report["schema"] == planner.POST_IMPORT_VALIDATION_SCHEMA
    assert report["status"] == "magenta_detected"
    assert report["blocking"] is True
    assert report["magentaCount"] == 1
    assert report["affectedRenderers"] == ["Dress"]
    assert report["remediation"]
    assert any("before" in step.lower() for step in report["remediation"])


def test_post_import_validation_passes_on_healthy_materials() -> None:
    inventory = {"materials": [{"material_id": "m_ok", "renderer_path": "Body", "shader_name": "Poiyomi/Toon"}]}

    report = build_post_import_outfit_validation(inventory)

    assert report["status"] == "ok"
    assert report["blocking"] is False
    assert report["magentaCount"] == 0
    assert report["remediation"] == []


# --- Fix #3: externalized / extensible avatar alias table --------------------


def _reset_alias_cache() -> None:
    planner._AVATAR_ALIAS_CACHE = None
    planner._AVATAR_ALIAS_CACHE_KEY = None


def test_avatar_alias_override_extends_builtin_table(tmp_path: Path, monkeypatch) -> None:
    override = tmp_path / "aliases.json"
    override.write_text(json.dumps({"novaria": ["novaria"]}), encoding="utf-8")
    monkeypatch.setenv(planner.AVATAR_ALIAS_OVERRIDE_ENV, str(override))
    _reset_alias_cache()
    try:
        table = planner.avatar_compatibility_aliases()
        assert "milltina" in table  # builtin defaults still present
        assert "novaria" in table  # override merged in
        detected = planner.detect_avatar_aliases(["Assets/Outfits/Novaria_Dress.prefab"])
        assert "novaria" in detected
    finally:
        _reset_alias_cache()


def test_avatar_alias_override_accepts_wrapped_form(tmp_path: Path, monkeypatch) -> None:
    override = tmp_path / "aliases.json"
    override.write_text(json.dumps({"avatars": {"novaria": ["novaria"]}}), encoding="utf-8")
    monkeypatch.setenv(planner.AVATAR_ALIAS_OVERRIDE_ENV, str(override))
    _reset_alias_cache()
    try:
        assert "novaria" in planner.avatar_compatibility_aliases()
    finally:
        _reset_alias_cache()


def test_avatar_alias_override_malformed_file_is_ignored(tmp_path: Path, monkeypatch) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("{not valid json", encoding="utf-8")
    monkeypatch.setenv(planner.AVATAR_ALIAS_OVERRIDE_ENV, str(bad))
    _reset_alias_cache()
    try:
        table = planner.avatar_compatibility_aliases()  # must not raise
        assert table["milltina"]
        assert "novaria" not in table
    finally:
        _reset_alias_cache()


def test_unitypackage_import_space_checks_temp_and_project_volumes_separately(monkeypatch) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(package_inventory.tempfile, "gettempdir", lambda: r"D:\\Temp")
    monkeypatch.setattr(
        package_inventory.shutil,
        "disk_usage",
        lambda path: SimpleNamespace(free=2000 if str(path).startswith("D:") else 1000),
    )

    result = package_inventory.unitypackage_import_space_facts(
        Path(r"C:\\UnityProject"), [1000],
    )

    assert result["ready"] is True
    assert result["temporaryRequiredBytes"] == 2000
    assert result["targetRequiredBytes"] == 1000
    assert result["sharedVolumeRequiredBytes"] is None


def test_unitypackage_import_space_sums_staging_and_target_on_shared_volume(monkeypatch) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(package_inventory.tempfile, "gettempdir", lambda: r"C:\\Temp")
    monkeypatch.setattr(package_inventory.shutil, "disk_usage", lambda _path: SimpleNamespace(free=2999))

    result = package_inventory.unitypackage_import_space_facts(
        Path(r"C:\\UnityProject"), [1000],
    )

    assert result["ready"] is False
    assert result["sharedVolumeRequiredBytes"] == 3000


def test_unitypackage_plan_continues_when_free_space_is_unavailable(tmp_path, monkeypatch):
    project = tmp_path / "Project"
    make_project(project)
    package = tmp_path / "package.unitypackage"
    make_unitypackage(package)

    def unavailable(_path):
        raise PermissionError("cannot read volume statistics")

    monkeypatch.setattr(package_inventory.shutil, "disk_usage", unavailable)
    plan = build_outfit_import_plan(package, project_path=project, dependency_mode="selected_only")["plan"]
    assert plan["readyToApply"]
    assert plan["source"]["diskSpace"]["temporaryAvailableBytes"] is None
    assert plan["source"]["diskSpace"]["targetAvailableBytes"] is None


@pytest.mark.parametrize("unreadable", ["D:", "C:"])
def test_unitypackage_import_still_checks_the_other_volume(monkeypatch, unreadable):
    from types import SimpleNamespace

    def available(path):
        if path.drive == unreadable:
            raise OSError("cannot read volume statistics")
        return SimpleNamespace(free=1)

    monkeypatch.setattr(package_inventory.tempfile, "gettempdir", lambda: r"D:\Temp")
    monkeypatch.setattr(package_inventory.shutil, "disk_usage", available)
    result = package_inventory.unitypackage_import_space_facts(Path(r"C:\Project"), [1000])
    assert result["ready"] is False
    assert result["temporaryAvailableBytes"] == (None if unreadable == "D:" else 1)
    assert result["targetAvailableBytes"] == (None if unreadable == "C:" else 1)
