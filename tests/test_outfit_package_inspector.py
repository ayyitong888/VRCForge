from __future__ import annotations

import json
import io
import os
import tarfile
import zipfile
from pathlib import Path

from outfit_package_inspector import inspect_outfit_package


def write_tar_member(archive: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    archive.addfile(info, fileobj=__import__("io").BytesIO(data))


def write_tar_directory(archive: tarfile.TarFile, name: str) -> None:
    info = tarfile.TarInfo(name)
    info.type = tarfile.DIRTYPE
    archive.addfile(info)


def make_unitypackage(path: Path) -> None:
    with tarfile.open(path, mode="w:gz") as archive:
        write_tar_member(archive, "0001/pathname", b"Assets/Outfits/Dress.prefab")
        write_tar_member(archive, "0001/asset", b"SECRET_PREFAB_PAYLOAD_SHOULD_NOT_APPEAR")
        write_tar_member(archive, "0002/pathname", b"Assets/Outfits/Textures/body.png")
        write_tar_member(archive, "0002/asset", b"SECRET_TEXTURE_PAYLOAD_SHOULD_NOT_APPEAR")


def test_folder_censuses_zip_entries_without_opening_contents_and_discloses_rar(tmp_path):
    from outfit_import_receipt import package_preview_receipt

    for archive_name, names in {"a.zip": ["sub/One.unitypackage", "Two.unitypackage"],
                                "b.zip": ["Three.unitypackage"], "c.zip": ["Four.unitypackage", "Five.unitypackage"]}.items():
        with zipfile.ZipFile(tmp_path / archive_name, "w") as archive:
            for name in names:
                archive.writestr(name, "payload-is-not-inspected")
    (tmp_path / "unopened.rar").write_bytes(b"rar")
    result = inspect_outfit_package(tmp_path)
    summary = result["summary"]
    assert summary["unityPackageCount"] == 0
    assert summary["archiveUnityPackageCount"] == 5
    assert summary["archiveCensusComplete"] is False
    assert "No UnityPackage or loose outfit assets were detected." not in result["warnings"]
    archives = {item["path"]: item for item in result["archives"]}
    assert archives["a.zip"]["status"] == "listed"
    assert archives["a.zip"]["unityPackagePaths"] == ["sub/One.unitypackage", "Two.unitypackage"]
    assert archives["unopened.rar"]["status"] == "unsupported"
    assert "unityPackageCount" not in archives["unopened.rar"]
    receipt = package_preview_receipt(result)
    assert receipt["inventory"]["archiveUnityPackageCount"] == 5
    assert receipt["inventory"]["missingMatchProvesAbsence"] is False
    assert receipt["nextTool"] == "vrcforge_inspect_outfit_package"


def test_unitypackage_inspection_reads_pathnames_not_asset_payload(tmp_path: Path) -> None:
    package = tmp_path / "dress.unitypackage"
    make_unitypackage(package)

    result = inspect_outfit_package(package)
    rendered = json.dumps(result, ensure_ascii=False)

    assert result["ok"] is True
    assert result["schema"] == "vrcforge.outfit_package_inspection.v1"
    assert result["source"]["type"] == "unitypackage"
    assert result["summary"]["unityPackageCount"] == 1
    assert result["summary"]["prefabCandidateCount"] == 1
    assert result["summary"]["textureCount"] == 1
    assert result["privacy"]["readsAssetBinaryContents"] is False
    assert result["warnings"] == []
    assert "Assets/Outfits/Dress.prefab" in rendered
    assert "SECRET_PREFAB_PAYLOAD_SHOULD_NOT_APPEAR" not in rendered
    assert "SECRET_TEXTURE_PAYLOAD_SHOULD_NOT_APPEAR" not in rendered


def test_unitypackage_scan_limit_is_twenty_gib_and_reports_expanded_tar_size(tmp_path: Path) -> None:
    from outfit_package_inspector import MAX_UNITYPACKAGE_SCAN_INPUT_BYTES

    package = tmp_path / "expanded-size.unitypackage"
    make_unitypackage(package)
    result = inspect_outfit_package(package, max_entries=10)

    assert MAX_UNITYPACKAGE_SCAN_INPUT_BYTES == 20 * 1024 * 1024 * 1024
    assert result["summary"]["truncated"] is False
    assert result["unityPackages"][0]["pathnamesEvidenceComplete"] is True
    assert result["unityPackages"][0]["archiveTarBytes"] > package.stat().st_size


def test_native_unity_export_dot_prefix_parses_file_and_folder_entries(tmp_path: Path) -> None:
    package = tmp_path / "native-export.unitypackage"
    with tarfile.open(package, mode="w:gz") as archive:
        write_tar_directory(archive, ".")
        write_tar_directory(archive, "./" + "f" * 32)
        write_tar_directory(archive, "./" + "a" * 32)
        write_tar_member(archive, "./" + "f" * 32 + "/pathname", b"Assets/Outfits/Textures")
        write_tar_member(
            archive,
            "./" + "f" * 32 + "/asset.meta",
            b"fileFormatVersion: 2\r\nguid: " + b"f" * 32 + b"\rfolderAsset: yes\r\n",
        )
        write_tar_member(archive, "./" + "a" * 32 + "/pathname", b"Assets/Outfits/Textures/Probe.png")
        write_tar_member(
            archive,
            "./" + "a" * 32 + "/asset.meta",
            b"fileFormatVersion: 2\r\nguid: " + b"a" * 32 + b"\r",
        )
        write_tar_member(archive, "./" + "a" * 32 + "/asset", b"PNG payload")
        write_tar_member(archive, "./bad/../pathname", b"Assets/Outfits/Escaped.png")

    result = inspect_outfit_package(package)
    receipt = result["unityPackages"][0]

    assert receipt["pathnamesEvidence"] == [
        {
            "packagePath": package.name,
            "path": "Assets/Outfits/Textures/Probe.png",
            "category": "texture",
        }
    ]
    assert receipt["folderPathnameCount"] == 1
    assert receipt["folderPathnamesEvidence"] == ["Assets/Outfits/Textures"]
    assert receipt["missingAssetPayloadCount"] == 0
    assert receipt["pathnamesEvidenceComplete"] is True
    assert "Assets/Outfits/Escaped.png" not in json.dumps(receipt)


def test_unitypackage_pathname_evidence_is_complete_beyond_agent_summary_limit(tmp_path: Path) -> None:
    package = tmp_path / "large.unitypackage"
    with tarfile.open(package, mode="w:gz") as archive:
        for index in range(1251):
            write_tar_member(
                archive,
                f"{index:04d}/pathname",
                f"Assets/Outfits/Item{index:04d}.prefab".encode(),
            )
            write_tar_member(archive, f"{index:04d}/asset", b"")

    result = inspect_outfit_package(package)
    receipt = result["unityPackages"][0]

    assert result["summary"]["entryCount"] == 1251
    assert receipt["parsedPathnameCount"] == 1251
    assert receipt["pathnamesReturnedCount"] == 200
    assert receipt["pathnamesReturnedTruncated"] is True
    assert receipt["pathnamesEvidenceCount"] == 1251
    assert receipt["pathnamesEvidenceComplete"] is True
    assert len(receipt["pathnamesEvidence"]) == 1251
    assert receipt["pathnamesEvidence"][-1]["path"] == "Assets/Outfits/Item1250.prefab"


def test_booth_zip_lists_nested_unitypackage_without_reading_payload(tmp_path: Path) -> None:
    package = tmp_path / "product.zip"
    with zipfile.ZipFile(package, mode="w") as archive:
        archive.writestr("Product/Dress.unitypackage", b"SECRET_NESTED_PACKAGE_PAYLOAD")
        archive.writestr("Product/preview.png", b"SECRET_PREVIEW_BYTES")
        archive.writestr("readme.txt", "manual")

    result = inspect_outfit_package(package)
    rendered = json.dumps(result, ensure_ascii=False)

    assert result["ok"] is True
    assert result["source"]["type"] == "zip"
    assert result["summary"]["unityPackageCount"] == 1
    assert result["summary"]["textureCount"] == 1
    assert result["summary"]["nestedUnityPackageCount"] == 0
    assert result["unityPackages"][0]["path"] == "Product/Dress.unitypackage"
    assert result["unityPackages"][0]["inspectionSkipped"] == "invalid_nested_package"
    assert "SECRET_NESTED_PACKAGE_PAYLOAD" not in rendered
    assert "SECRET_PREVIEW_BYTES" not in rendered


def test_booth_zip_inspects_nested_unitypackage_pathnames_without_asset_payload(tmp_path: Path) -> None:
    unitypackage = io.BytesIO()
    with tarfile.open(fileobj=unitypackage, mode="w:gz") as archive:
        write_tar_member(archive, "0001/pathname", b"Assets/Outfits/Dress.prefab")
        write_tar_member(archive, "0001/asset", b"SECRET_PREFAB_PAYLOAD")
        write_tar_member(archive, "0002/pathname", b"Assets/Outfits/Textures/body.png")
        write_tar_member(archive, "0002/asset", b"SECRET_TEXTURE_PAYLOAD")

    package = tmp_path / "product.zip"
    with zipfile.ZipFile(package, mode="w") as outer:
        outer.writestr("Product/Dress.unitypackage", unitypackage.getvalue())
        outer.writestr("Product/preview.png", b"SECRET_PREVIEW_BYTES")

    result = inspect_outfit_package(package)
    rendered = json.dumps(result, ensure_ascii=False)

    assert result["summary"]["unityPackageCount"] == 1
    assert result["summary"]["outerEntryCount"] == 2
    assert result["summary"]["nestedUnityPackageCount"] == 1
    assert result["summary"]["nestedPathnameCount"] == 2
    assert result["summary"]["prefabCandidateCount"] == 1
    assert result["summary"]["textureCount"] == 2  # outer preview plus nested texture
    assert result["summary"]["canParseUnityPackagePathnames"] is True
    assert result["prefabCandidates"][0]["path"] == "Product/Dress.unitypackage!/Assets/Outfits/Dress.prefab"
    nested = result["unityPackages"][0]
    assert nested["pathnamesEvidenceComplete"] is True
    assert [item["path"] for item in nested["pathnamesEvidence"]] == [
        "Assets/Outfits/Dress.prefab",
        "Assets/Outfits/Textures/body.png",
    ]
    assert "SECRET_PREFAB_PAYLOAD" not in rendered
    assert "SECRET_TEXTURE_PAYLOAD" not in rendered
    assert "SECRET_PREVIEW_BYTES" not in rendered


def test_nested_unitypackage_uses_shared_scan_input_limit(tmp_path: Path, monkeypatch) -> None:
    package = tmp_path / "oversized.zip"
    with zipfile.ZipFile(package, mode="w") as archive:
        archive.writestr("Product/Dress.unitypackage", b"not-read")

    monkeypatch.setattr("outfit_package_inspector.MAX_UNITYPACKAGE_SCAN_INPUT_BYTES", 1)
    result = inspect_outfit_package(package)

    assert result["summary"]["nestedUnityPackageCount"] == 0
    assert result["unityPackages"][0]["inspectionSkipped"] == "invalid_nested_package"
    assert any("scan input byte limit exceeded" in warning for warning in result["warnings"])


def test_large_asset_member_does_not_hide_later_pathname(tmp_path: Path, monkeypatch) -> None:
    unitypackage = io.BytesIO()
    with tarfile.open(fileobj=unitypackage, mode="w:gz") as archive:
        write_tar_member(archive, "0001/pathname", b"Assets/Outfits/BeforeLimit.prefab")
        write_tar_member(archive, "0001/asset", b"")
        write_tar_member(archive, "0002/asset", b"X" * 30000)
        write_tar_member(archive, "0003/pathname", b"Assets/Outfits/AfterLimit.prefab")
        write_tar_member(archive, "0003/asset", b"")

    package = tmp_path / "byte-limited.zip"
    with zipfile.ZipFile(package, mode="w") as outer:
        outer.writestr("Product/Large.unitypackage", unitypackage.getvalue())

    monkeypatch.setattr("outfit_package_inspector.MAX_UNITYPACKAGE_SCAN_INPUT_BYTES", 20000)
    result = inspect_outfit_package(package)

    assert result["summary"]["nestedUnityPackageCount"] == 1
    assert result["summary"]["nestedPathnamesTruncated"] is False
    assert [item["path"].split("!/")[-1] for item in result["prefabCandidates"]] == [
        "Assets/Outfits/BeforeLimit.prefab",
        "Assets/Outfits/AfterLimit.prefab",
    ]


def test_nested_unitypackage_enforces_scan_input_byte_limit(tmp_path: Path, monkeypatch) -> None:
    unitypackage = io.BytesIO()
    with tarfile.open(fileobj=unitypackage, mode="w:gz") as archive:
        write_tar_member(archive, "0001/pathname", b"Assets/Outfits/Probe.prefab")
        write_tar_member(archive, "0001/asset", os.urandom(30000))
    package = tmp_path / "input-byte-limited.zip"
    with zipfile.ZipFile(package, mode="w") as outer:
        outer.writestr("Product/Large.unitypackage", unitypackage.getvalue())
    monkeypatch.setattr("outfit_package_inspector.MAX_UNITYPACKAGE_SCAN_INPUT_BYTES", 20000)

    result = inspect_outfit_package(package)

    assert result["summary"]["nestedUnityPackageCount"] == 1
    assert result["summary"]["nestedPathnamesTruncated"] is True
    assert result["unityPackages"][0]["pathnamesEvidenceComplete"] is False
    assert any("scan input byte limit" in warning for warning in result["warnings"])


def test_unitypackage_member_limit_still_truncates_inventory(tmp_path: Path, monkeypatch) -> None:
    package = tmp_path / "member-limited.unitypackage"
    with tarfile.open(package, mode="w:gz") as archive:
        write_tar_member(archive, "0001/pathname", b"Assets/Outfits/Before.prefab")
        write_tar_member(archive, "0001/asset", b"")
        write_tar_member(archive, "0002/pathname", b"Assets/Outfits/After.prefab")
    monkeypatch.setattr("outfit_package_inspector.MAX_UNITYPACKAGE_MEMBERS", 2)

    result = inspect_outfit_package(package)

    assert result["summary"]["truncated"] is True
    assert result["unityPackages"][0]["archiveMemberCount"] == 3
    assert [item["path"] for item in result["unityPackages"][0]["pathnamesEvidence"]] == [
        "Assets/Outfits/Before.prefab",
    ]


def test_nested_unitypackage_pathname_traversal_is_rejected(tmp_path: Path) -> None:
    unitypackage = io.BytesIO()
    with tarfile.open(fileobj=unitypackage, mode="w:gz") as archive:
        write_tar_member(archive, "0001/pathname", b"../../outside.prefab")
        write_tar_member(archive, "0002/pathname", b"/Assets/absolute.prefab")
        write_tar_member(archive, "0003/pathname", b"Assets/Outfits/Valid.prefab")
        write_tar_member(archive, "0003/asset", b"prefab payload")

    package = tmp_path / "unsafe-inner.zip"
    with zipfile.ZipFile(package, mode="w") as outer:
        outer.writestr("Product/Unsafe.unitypackage", unitypackage.getvalue())

    result = inspect_outfit_package(package)

    assert result["summary"]["unsafePathnameCount"] == 2
    assert [row["pathname"] for row in result["facts"]["exceptionItems"]] == ["../../outside.prefab", "/Assets/absolute.prefab"]
    assert result["summary"]["prefabCandidateCount"] == 1
    assert result["prefabCandidates"][0]["path"].endswith("!/Assets/Outfits/Valid.prefab")
    assert all("outside.prefab" not in item["path"] for item in result["unityPackages"][0]["pathnamesEvidence"])


def test_zip_inspection_skips_unsafe_and_duplicate_entries(tmp_path: Path) -> None:
    package = tmp_path / "unsafe.zip"
    with zipfile.ZipFile(package, mode="w") as archive:
        archive.writestr("../escape.prefab", "bad")
        archive.writestr("C:/absolute.prefab", "bad")
        archive.writestr("Product/Dress.prefab", "ok")
        archive.writestr("product/dress.prefab", "duplicate")

    result = inspect_outfit_package(package)

    assert result["ok"] is True
    assert result["summary"]["unsafeEntryCount"] == 2
    assert result["summary"]["duplicateEntryCount"] == 1
    assert result["summary"]["prefabCandidateCount"] == 1
    assert result["prefabCandidates"][0]["path"] == "Product/Dress.prefab"
    assert any("unsafe archive" in warning for warning in result["warnings"])
    assert any("duplicate archive" in warning for warning in result["warnings"])


def test_loose_prefab_texture_folder_reports_candidates_without_file_contents(tmp_path: Path) -> None:
    folder = tmp_path / "LooseOutfit"
    (folder / "Textures").mkdir(parents=True)
    (folder / "Materials").mkdir()
    (folder / "Dress.prefab").write_text("SECRET_PREFAB_TEXT_SHOULD_NOT_APPEAR", encoding="utf-8")
    (folder / "Textures" / "body.png").write_bytes(b"SECRET_PNG_BYTES_SHOULD_NOT_APPEAR")
    (folder / "Materials" / "body.mat").write_text("SECRET_MAT_TEXT_SHOULD_NOT_APPEAR", encoding="utf-8")
    (folder / "model.fbx").write_bytes(b"SECRET_FBX_BYTES_SHOULD_NOT_APPEAR")

    result = inspect_outfit_package(folder)
    rendered = json.dumps(result, ensure_ascii=False)

    assert result["ok"] is True
    assert result["source"]["type"] == "folder"
    assert result["summary"]["prefabCandidateCount"] == 1
    assert result["summary"]["textureCount"] == 1
    assert result["summary"]["materialCount"] == 1
    assert result["summary"]["modelCount"] == 1
    assert result["summary"]["importPlanKind"] == "loose_prefab_assets"
    assert "Loose prefab workflow requires explicit user confirmation" in result["warnings"][0]
    assert "SECRET_PREFAB_TEXT_SHOULD_NOT_APPEAR" not in rendered
    assert "SECRET_PNG_BYTES_SHOULD_NOT_APPEAR" not in rendered
    assert "SECRET_MAT_TEXT_SHOULD_NOT_APPEAR" not in rendered
    assert "SECRET_FBX_BYTES_SHOULD_NOT_APPEAR" not in rendered


def test_folder_unitypackage_inventory_is_inspected_before_import_planning(tmp_path: Path) -> None:
    folder = tmp_path / "PackageFolder"
    folder.mkdir()
    package = folder / "Dress.unitypackage"
    make_unitypackage(package)

    result = inspect_outfit_package(folder)

    assert result["summary"]["nestedUnityPackageCount"] == 1
    assert result["summary"]["nestedPathnameCount"] == 2
    assert result["unityPackages"][0]["pathnamesEvidenceComplete"] is True
    assert [item["path"] for item in result["unityPackages"][0]["pathnamesEvidence"]] == [
        "Assets/Outfits/Dress.prefab",
        "Assets/Outfits/Textures/body.png",
    ]


def test_loose_outfit_inspection_exposes_editor_asmdef_as_copyable_dependency(tmp_path: Path) -> None:
    folder = tmp_path / "LooseOutfit"
    folder.mkdir()
    (folder / "Dress.prefab").write_text("prefab", encoding="utf-8")
    (folder / "Editor.asmdef").write_text('{"name":"Editor"}', encoding="utf-8")

    result = inspect_outfit_package(folder)

    assert result["summary"]["assemblyDefinitionCount"] == 1
    assert result["assemblyDefinitions"][0]["path"] == "Editor.asmdef"

def test_nested_archive_source_cursor_reopens_private_index_and_does_not_reread_archive(tmp_path, monkeypatch):
    from outfit_package_inspector import ArchiveInspectionIndex, ArchiveInspectionStreams

    package = tmp_path / "outfit.unitypackage"
    make_unitypackage(package)
    source = tmp_path / "outfit.zip"
    with zipfile.ZipFile(source, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write(package, package.name)
    database = tmp_path / "profile" / "archive-index.sqlite"
    streams = ArchiveInspectionStreams()
    owner = ArchiveInspectionIndex(database, "first-session", streams=streams)
    receipt = inspect_outfit_package(source, max_entries=1, archive_index=owner)
    coverage = receipt["sourceRead"]
    assert coverage["status"] == "partial"
    assert coverage["processedCount"] == 2
    assert coverage["remainingAtLeast"] == 1
    assert coverage["remainingCount"] is None and coverage["totalCount"] is None
    assert receipt["unityPackages"][0]["pathnamesEvidenceCount"] == 1

    cursor = coverage["nextRequest"]["arguments"]["archiveCursor"]

    def refuse_archive_open(*args, **kwargs):
        raise AssertionError("reader rescanned source instead of using its index")

    monkeypatch.setattr(zipfile, "ZipFile", refuse_archive_open)
    other = ArchiveInspectionIndex(database, "different-session")
    assert inspect_outfit_package(None, archive_index=other, archive_cursor=cursor)["ok"] is False
    reopened = ArchiveInspectionIndex(database, "first-session", streams=streams)
    resumed = inspect_outfit_package(None, archive_index=reopened, archive_cursor=cursor)
    assert resumed["sourceRead"] == {
        "countUnit": "archive_entries_and_pathnames", "status": "complete",
        "processedCount": 3, "remainingCount": 0, "totalCount": 3,
    }
    assert resumed["unityPackages"][0]["pathnamesEvidenceCount"] == 2
    assert inspect_outfit_package(None, archive_index=reopened, archive_cursor=cursor) == resumed
    assert "SECRET_" not in json.dumps(resumed)


def test_archive_scan_steps_on_demand_and_planner_consumes_completed_child_receipt(tmp_path, monkeypatch):
    import outfit_import_planner
    import outfit_package_inspector as inspector

    package = tmp_path / "outfit.unitypackage"
    make_unitypackage(package)
    database = tmp_path / "profile" / "archive.sqlite"
    child = inspector.ArchiveInspectionIndex(database, "child", planner_owner="parent")
    parent = inspector.ArchiveInspectionIndex(database, "parent")
    foreign = inspector.ArchiveInspectionIndex(database, "unrelated")
    requests = []
    original_reader = inspector._page_unitypackage

    def counted(*args, **kwargs):
        with inspector.closing(original_reader(*args, **kwargs)) as stream:
            for page in stream:
                requests.append(page[1]["status"])
                yield page

    monkeypatch.setattr(inspector, "_page_unitypackage", counted)
    first = inspector.inspect_outfit_package(package, max_entries=1, archive_index=child)
    assert requests == ["partial"]
    assert parent.completed(package) is None
    cursor = first["sourceRead"]["nextRequest"]["arguments"]["archiveCursor"]
    assert not parent.resume(cursor, package)["ok"]
    assert not child.resume(cursor, tmp_path / "different.unitypackage")["ok"]
    assert not child.resume(cursor[:-1] + "0", package)["ok"]
    complete = child.resume(cursor, package)
    assert requests == ["partial", "complete"]
    assert parent.completed(package) == complete
    assert foreign.completed(package) is None
    assert outfit_import_planner.build_outfit_import_plan(
        package, max_entries=1, archive_index=parent
    )["inspection"] == complete
    assert requests == ["partial", "complete"]
    with package.open("ab") as target:
        target.write(b"changed")
    assert parent.completed(package) is None
    assert not child.resume(cursor, package)["ok"]


def test_unconsumed_archive_cursor_survives_reader_expiry(tmp_path):
    from outfit_package_inspector import ArchiveInspectionIndex, ArchiveInspectionStreams

    package = tmp_path / "outfit.unitypackage"
    make_unitypackage(package)
    database = tmp_path / "index.sqlite"
    streams = ArchiveInspectionStreams()
    index = ArchiveInspectionIndex(database, "session", streams=streams)
    receipt = index.inspect(package, max_entries=1)
    cursor = receipt["sourceRead"]["nextRequest"]["arguments"]["archiveCursor"]
    token = cursor.split("_")[1]
    streams.take((database, "session", token, 1)).close()
    restarted = ArchiveInspectionIndex(database, "session")
    completed = restarted.resume(cursor, package)
    assert completed["sourceRead"]["status"] == "complete"
    assert restarted.resume(cursor, package) == completed
