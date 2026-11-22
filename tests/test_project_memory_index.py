from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from project_memory_index import scan_project_memory, read_index


def make_unity_project(root: Path) -> None:
    (root / "Assets" / "Avatar").mkdir(parents=True)
    (root / "Packages").mkdir()
    (root / "ProjectSettings").mkdir()
    (root / "Assets" / "Avatar" / "Hero.prefab").write_text("%YAML prefab", encoding="utf-8")
    (root / "Assets" / "Avatar" / "Hero.prefab.meta").write_text(
        "fileFormatVersion: 2\nguid: 0123456789abcdef0123456789abcdef\n",
        encoding="utf-8",
    )
    (root / "Assets" / "Avatar" / "Body.mat").write_text("material", encoding="utf-8")
    (root / "Packages" / "manifest.json").write_text('{"dependencies":{}}', encoding="utf-8")
    (root / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 2022.3.22f1", encoding="utf-8")


def test_project_memory_second_scan_reuses_hashes_and_reports_no_changes(tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    index_root = tmp_path / "indexes"
    make_unity_project(project)

    first = scan_project_memory(project, index_root)
    second = scan_project_memory(project, index_root)

    assert first["ok"] is True
    assert first["summary"]["firstScan"] is True
    assert first["summary"]["addedFiles"] >= 4
    assert second["ok"] is True
    assert second["summary"]["firstScan"] is False
    assert second["summary"]["changed"] is False
    assert second["summary"]["hashesReused"] == second["summary"]["totalFiles"]
    assert second["summary"]["hashesComputed"] == 0
    assert second["privacy"]["binaryAssetContentsReturned"] is False


def test_project_memory_reports_modified_deleted_guid_and_package_deltas(tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    index_root = tmp_path / "indexes"
    make_unity_project(project)
    scan_project_memory(project, index_root)

    (project / "Assets" / "Avatar" / "Hero.prefab").write_text("%YAML prefab changed", encoding="utf-8")
    (project / "Assets" / "Avatar" / "Hero.prefab.meta").write_text(
        "fileFormatVersion: 2\nguid: fedcba9876543210fedcba9876543210\n",
        encoding="utf-8",
    )
    (project / "Assets" / "Avatar" / "Body.mat").unlink()
    (project / "Packages" / "manifest.json").write_text('{"dependencies":{"nadena.dev.modular-avatar":"1.0.0"}}', encoding="utf-8")

    result = scan_project_memory(project, index_root)
    rendered = json.dumps(result, ensure_ascii=False)

    assert result["ok"] is True
    assert result["summary"]["modifiedFiles"] >= 3
    assert result["summary"]["deletedFiles"] == 1
    assert result["summary"]["guidChangeCount"] == 1
    assert "avatar" in result["summary"]["scannerFamilies"]
    assert "packages" in result["summary"]["scannerFamilies"]
    assert "validation" in result["summary"]["scannerFamilies"]
    assert "Assets/Avatar/Body.mat" in {item["path"] for item in result["changes"]["deleted"]}
    assert "fedcba9876543210fedcba9876543210" in rendered
    assert "%YAML prefab changed" not in rendered


@pytest.mark.parametrize("change", ["replace", "in-place"])
def test_same_size_and_mtime_metadata_edit_refreshes_hash_and_guid(tmp_path: Path, monkeypatch, change) -> None:
    project = tmp_path / "UnityProject"
    index_root = tmp_path / "indexes"
    make_unity_project(project)
    scan_project_memory(project, index_root)

    meta = project / "Assets" / "Avatar" / "Hero.prefab.meta"
    stamp = meta.stat()
    original = meta.read_bytes()
    old_guid = "0123456789abcdef0123456789abcdef"
    new_guid = "fedcba9876543210fedcba9876543210"
    edited = meta if change == "in-place" else tmp_path / "replacement.meta"
    edited.write_bytes(original.replace(old_guid.encode(), new_guid.encode()))
    os.utime(edited, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    if change == "replace":
        edited.replace(meta)

    meta_reads = []
    open_path = Path.open

    def observe_open(path, *args, **kwargs):
        if path == meta:
            meta_reads.append(path)
        return open_path(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", observe_open)
    changed = scan_project_memory(project, index_root)
    assert changed["summary"]["hashesComputed"] == 1
    assert changed["changes"]["guidChanges"] == [
        {"path": "Assets/Avatar/Hero.prefab.meta", "oldGuid": old_guid, "newGuid": new_guid}
    ]
    unchanged = scan_project_memory(project, index_root)
    assert unchanged["summary"]["hashesComputed"] == 0
    assert meta_reads == [meta]


def test_project_index_reports_verified_path_and_structured_identity(tmp_path: Path) -> None:
    project = tmp_path / "project"
    (project / "Assets").mkdir(parents=True)
    (project / "Assets" / "test.txt").write_text("test", encoding="utf-8")

    receipt = scan_project_memory(project, tmp_path / "index-cache")

    assert receipt["ok"] is True and receipt["persistedReadback"] is True
    assert receipt["commitState"] == "complete"
    assert receipt["readback"]["path"] == receipt["indexPath"]
    assert receipt["readback"]["projectId"] == receipt["projectId"]
    assert read_index(Path(receipt["indexPath"]))["scannedAt"] == receipt["readback"]["scannedAt"]
