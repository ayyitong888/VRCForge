from __future__ import annotations

import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

import prepared_archive_imports as archive_imports


def _zip(path: Path, entries: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, body in entries.items():
            archive.writestr(name, body)


def _facts(tmp_path: Path) -> tuple[Path, Path, dict]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    source = tmp_path / "upload.zip"
    _zip(source, {"nested/a.unitypackage": b"first", "b.unitypackage": b"second"})
    temp = tmp_path / "sealed-temp"
    temp.mkdir()
    facts = archive_imports.prepare_zip_member_materialization(
        source=source,
        temp_parent=temp,
        selected_members=[
            {"path": "nested/a.unitypackage", "targetName": "queue-01.unitypackage"},
            {"path": "b.unitypackage", "targetName": "queue-02.unitypackage"},
        ],
    )
    return source, temp, facts


def test_selected_members_seal_raw_normalized_manifest_and_queue_order(tmp_path: Path) -> None:
    _source, _temp, facts = _facts(tmp_path)
    assert facts["schema"] == "vrcforge.prepared-zip-materialization.v1"
    assert [item["path"] for item in facts["selected"]] == ["nested/a.unitypackage", "b.unitypackage"]
    assert [item["zipPath"] for item in facts["selected"]] == ["nested/a.unitypackage", "b.unitypackage"]
    assert all({"size", "sha256", "compressedSize", "compressionRatio"} <= set(item) for item in facts["selected"])


def test_materialize_exact_create_new_files_in_selected_order_and_explicit_cleanup(tmp_path: Path) -> None:
    _source, temp, facts = _facts(tmp_path)
    receipt = archive_imports.execute_zip_member_materialization(facts)
    assert [Path(item).name for item in receipt["files"]] == ["queue-01.unitypackage", "queue-02.unitypackage"]
    assert (temp / "queue-01.unitypackage").read_bytes() == b"first"
    assert (temp / "queue-02.unitypackage").read_bytes() == b"second"
    assert archive_imports.cleanup_owned_zip_materialization(receipt) == ""
    assert not list(temp.iterdir())


def test_replaced_archive_is_checked_and_read_during_materialization(tmp_path):
    source, temp, facts = _facts(tmp_path)
    _zip(source, {"nested/a.unitypackage": b"new contents", "b.unitypackage": b"current"})
    receipt = archive_imports.execute_zip_member_materialization(facts)
    assert (temp / "queue-01.unitypackage").read_bytes() == b"new contents"
    assert (temp / "queue-02.unitypackage").read_bytes() == b"current"
    assert archive_imports.cleanup_owned_zip_materialization(receipt) == ""
    _zip(source, {"nested/a.unitypackage": b"a" * 200_000, "b.unitypackage": b"current"})
    with pytest.raises(ValueError, match="compression ratio"):
        archive_imports.execute_zip_member_materialization(facts)
    assert list(temp.iterdir()) == []
    _zip(source, {"nested/a.unitypackage": b"first", "b.unitypackage": b"second", "../escape.unitypackage": b"outside"})
    with pytest.raises(ValueError, match="Archive member path is unsafe"):
        archive_imports.execute_zip_member_materialization(facts)
    assert list(temp.iterdir()) == []
    assert not (tmp_path / "escape.unitypackage").exists()


def test_source_drift_and_target_race_write_nothing_and_keep_foreign_file(tmp_path: Path) -> None:
    source, temp, facts = _facts(tmp_path)
    source.write_bytes(b"not an archive")
    with pytest.raises((ValueError, zipfile.BadZipFile), match="zip file|ZIP"):
        archive_imports.execute_zip_member_materialization(facts)
    assert not list(temp.iterdir())

    _source, temp, facts = _facts(tmp_path / "race")
    foreign = temp / "queue-01.unitypackage"
    foreign.write_bytes(b"foreign")
    with pytest.raises(ValueError, match="appeared after approval"):
        archive_imports.execute_zip_member_materialization(facts)
    assert foreign.read_bytes() == b"foreign"


def test_ratio_and_tampered_selected_facts_are_rejected_before_output(tmp_path: Path) -> None:
    source = tmp_path / "ratio.zip"
    _zip(source, {"huge.unitypackage": b"0" * 200_000})
    temp = tmp_path / "temp"
    temp.mkdir()
    with pytest.raises(ValueError, match="compression ratio"):
        archive_imports.prepare_zip_member_materialization(
            source=source, temp_parent=temp,
            selected_members=[{"path": "huge.unitypackage", "targetName": "only.unitypackage"}],
        )

    _source, temp, facts = _facts(tmp_path / "tamper")
    facts["selected"][0]["compressionRatio"] = 0.0
    receipt = archive_imports.execute_zip_member_materialization(facts)
    assert (temp / "queue-01.unitypackage").read_bytes() == b"first"
    assert archive_imports.cleanup_owned_zip_materialization(receipt) == ""
    assert not list(temp.iterdir())


def test_selected_package_uses_its_bounded_cap_without_expanding_unselected_entries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = tmp_path / "selected-only.zip"
    selected = "Nested/MaterialPack.unitypackage"
    with zipfile.ZipFile(source, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(selected, b"123456")
        archive.writestr("Unused/padding.bin", b"0123456789")
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(archive_imports, "MAX_UNCOMPRESSED_BYTES", 4)

    facts = archive_imports.prepare_zip_member_materialization(
        source=source,
        temp_parent=temp,
        selected_members=[{"path": selected, "targetName": "selected.unitypackage"}],
    )
    receipt = archive_imports.execute_zip_member_materialization(facts)

    assert facts["selected"][0]["size"] == 6
    assert [item["path"] for item in facts["manifest"]] == [selected]
    assert (temp / "selected.unitypackage").read_bytes() == b"123456"
    assert archive_imports.cleanup_owned_zip_materialization(receipt) == ""


def test_selected_package_prepare_rejects_insufficient_temporary_space(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = tmp_path / "insufficient-space.zip"
    _zip(source, {"MaterialPack.unitypackage": b"123456"})
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(archive_imports.shutil, "disk_usage", lambda _path: SimpleNamespace(free=5))

    with pytest.raises(ValueError, match="Insufficient free space"):
        archive_imports.prepare_zip_member_materialization(
            source=source,
            temp_parent=temp,
            selected_members=[{"path": "MaterialPack.unitypackage", "targetName": "selected.unitypackage"}],
        )

    assert not list(temp.iterdir())


def test_selected_package_set_checks_cumulative_temporary_space(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = tmp_path / "cumulative-selected.zip"
    _zip(source, {"one.unitypackage": b"12345", "two.unitypackage": b"67890"})
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(archive_imports.shutil, "disk_usage", lambda _path: SimpleNamespace(free=8))

    with pytest.raises(ValueError, match="Insufficient free space"):
        archive_imports.prepare_zip_member_materialization(
            source=source,
            temp_parent=temp,
            selected_members=[
                {"path": "one.unitypackage", "targetName": "one.unitypackage"},
                {"path": "two.unitypackage", "targetName": "two.unitypackage"},
            ],
        )

    assert not list(temp.iterdir())


def test_selected_member_actual_bytes_must_match_central_directory(tmp_path: Path) -> None:
    source = tmp_path / "size-mismatch.zip"
    _zip(source, {"package.unitypackage": b"actual"})
    with zipfile.ZipFile(source) as archive:
        info = archive.getinfo("package.unitypackage")
        local_header = info.header_offset
        central_directory = archive.start_dir
    contents = bytearray(source.read_bytes())
    import struct

    struct.pack_into("<I", contents, local_header + 22, info.file_size + 1)
    central_header = contents.find(b"PK\x01\x02", central_directory)
    assert central_header >= 0
    struct.pack_into("<I", contents, central_header + 24, info.file_size + 1)
    source.write_bytes(contents)
    temp = tmp_path / "temp"
    temp.mkdir()

    with pytest.raises(ValueError, match="did not match its central-directory record"):
        archive_imports.prepare_zip_member_materialization(
            source=source,
            temp_parent=temp,
            selected_members=[{"path": "package.unitypackage", "targetName": "selected.unitypackage"}],
        )

    assert not list(temp.iterdir())


def test_unselected_path_attack_is_rejected_during_selected_materialization(
    tmp_path: Path,
) -> None:
    source = tmp_path / "unsafe-unselected.zip"
    _zip(source, {"safe.unitypackage": b"safe", "../escape.unitypackage": b"outside"})
    temp = tmp_path / "temp"
    temp.mkdir()

    with pytest.raises(ValueError, match="Archive member path is unsafe"):
        archive_imports.prepare_zip_member_materialization(
            source=source,
            temp_parent=temp,
            selected_members=[{"path": "safe.unitypackage", "targetName": "safe.unitypackage"}],
        )

    assert not list(temp.iterdir())


def test_second_member_failure_cleans_only_owned_first_output(monkeypatch, tmp_path: Path) -> None:
    _source, temp, facts = _facts(tmp_path)
    original_open = zipfile.ZipFile.open
    def fail_second(self, name, mode="r", *args, **kwargs):
        if mode == "r" and name == "b.unitypackage" and (temp / "queue-01.unitypackage").is_file():
            raise OSError("second member read failed")
        return original_open(self, name, mode, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", fail_second)
    with pytest.raises(OSError, match="second member read failed"):
        archive_imports.execute_zip_member_materialization(facts)
    assert not list(temp.iterdir())


def test_cleanup_refuses_foreign_directory_without_escaping(tmp_path: Path) -> None:
    _source, temp, facts = _facts(tmp_path)
    receipt = archive_imports.execute_zip_member_materialization(facts)
    foreign = temp / "queue-02.unitypackage"
    foreign.unlink()
    foreign.mkdir()

    error = archive_imports.cleanup_owned_zip_materialization(receipt)

    assert "refused an unverified node" in error
    assert foreign.is_dir()
