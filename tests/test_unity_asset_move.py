"""Exercise the approved move scope and its exact disk rollback."""


from backend.approval.snapshot_store import SnapshotArchive
import pytest

from backend.host.gateway import AgentGateway
from authoritative_unity_writes import prepare_authoritative_unity_write
from backend.approval.checkpoints import capture_created_asset_post_state
from unity_asset_move import (
    RESULT_SCHEMA, TOOL_NAME, build_wrapper_arguments, prepare_asset_move_checkpoint, validate_apply,
)


GUID = "10" * 16
SOURCE = "Assets/DOLOSart/Milltina"
DESTINATION = "Assets/DOLOSart/1.Milltina"


def _metadata(path, guid):
    path.write_text(f"fileFormatVersion: 2\nguid: {guid}\n", encoding="utf-8")


def _move_fixture(tmp_path, is_folder):
    project = tmp_path / "Project"
    parent = project / "Assets" / "DOLOSart"
    parent.mkdir(parents=True)
    (project / "Packages").mkdir()
    (project / "ProjectSettings").mkdir()
    (project / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 2022.3", encoding="utf-8")
    source, destination = (SOURCE, DESTINATION) if is_folder else (SOURCE + ".asset", DESTINATION + ".asset")
    path = project / source
    if is_folder:
        (path / "Empty").mkdir(parents=True)
        _metadata(path / "Empty.meta", "20" * 16)
        (path / "Part.asset").write_bytes(b"synthetic asset bytes")
        _metadata(path / "Part.asset.meta", "30" * 16)
    else:
        path.write_bytes(b"synthetic asset bytes")
    _metadata(project / (source + ".meta"), GUID)
    (parent / "Unrelated.asset").write_bytes(b"outside the operation")
    return project, source, destination


def _approved(project, source, destination, is_folder):
    seen = []

    def preview(tool, arguments):
        seen.append((tool, arguments))
        return {"schema": RESULT_SCHEMA, "sourceAssetPath": source, "destinationAssetPath": destination,
                "guid": GUID, "isFolder": is_folder, "preview": True, "mutationStarted": False, "verified": True}

    request = build_wrapper_arguments({"projectPath": str(project), "sourceAssetPath": source,
                                       "destinationAssetPath": destination})
    prepared, card = prepare_authoritative_unity_write(request, {"guid": "ff" * 16}, preview)
    assert seen == [(TOOL_NAME, {"sourceAssetPath": source, "destinationAssetPath": destination,
                                  "preview": True, "expectedProjectPath": str(project)})]
    assert prepared["arguments"] == {**seen[0][1], "preview": False, "expectedGuid": GUID}
    return prepared, card


@pytest.mark.parametrize("is_folder,lost_receipt", [(False, False), (True, False), (True, True)])
def test_move_checkpoint_has_only_both_asset_endpoints_and_recovers_empty_directories(tmp_path, is_folder, lost_receipt):
    project, source, destination = _move_fixture(tmp_path, is_folder)
    prepared, card = _approved(project, source, destination, is_folder)
    assert card["guid"] == GUID and card["isFolder"] is is_folder
    scopes = []

    def prepare(_project, *, checkpoint_files):
        scopes.append(checkpoint_files)
        return {"ok": True, "saved": False}

    plan = prepare_asset_move_checkpoint(project, prepared, prepare=prepare)
    assert plan["ok"], plan
    footprint = plan["assetFootprint"]
    assert not any("Unrelated" in path for path in scopes[0])
    assert footprint["archiveAbsentDirectories"] == ([destination, destination + "/Empty"] if is_folder else [])
    gateway = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit")
    recovery = gateway.checkpoint_recovery
    checkpoint = recovery._create_archive_checkpoint(project, {
        **footprint, "id": "ckpt_asset_move_fixture", "assetFootprint": footprint, "projectRoot": str(project),
    })
    assert checkpoint["ok"], checkpoint
    with SnapshotArchive(checkpoint["archivePath"]) as archive:
        assert set(archive.namelist()) == set(footprint["archiveFiles"])

    (project / source).rename(project / destination)
    (project / (source + ".meta")).rename(project / (destination + ".meta"))
    if not lost_receipt:
        checkpoint = capture_created_asset_post_state(project, checkpoint)

    result = recovery._restore_archive_checkpoint(checkpoint)
    assert result["ok"], result
    assert (project / source).exists() and not (project / destination).exists()
    assert GUID in (project / (source + ".meta")).read_text(encoding="utf-8")
    assert not (project / (destination + ".meta")).exists()
    if is_folder:
        assert list((project / source / "Empty").iterdir()) == []
        assert "30" * 16 in (project / source / "Part.asset.meta").read_text(encoding="utf-8")


@pytest.mark.parametrize("edited", ["source", "added_child", "modified_meta", "modified_meta_lost_receipt"])
def test_move_restore_preserves_later_user_edits_on_both_sides(tmp_path, edited):
    project, source, destination = _move_fixture(tmp_path, True)
    prepared, _ = _approved(project, source, destination, True)
    plan = prepare_asset_move_checkpoint(project, prepared, prepare=lambda *_a, **_kw: {"ok": True})
    assert plan["ok"], plan
    footprint = plan["assetFootprint"]
    recovery = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit").checkpoint_recovery
    checkpoint = recovery._create_archive_checkpoint(project, {
        **footprint, "id": "ckpt_asset_move_fixture", "assetFootprint": footprint, "projectRoot": str(project),
    })
    (project / source).rename(project / destination)
    meta = project / (destination + ".meta")
    (project / (source + ".meta")).rename(meta)
    if edited != "modified_meta_lost_receipt":
        checkpoint = capture_created_asset_post_state(project, checkpoint)
    if edited == "source":
        (project / source).mkdir()
        changed = project / source / "User.txt"
    elif edited == "added_child":
        changed = project / destination / "User.txt"
    else:
        changed = meta
    changed.write_text("later user change", encoding="utf-8")

    result = recovery._restore_archive_checkpoint(checkpoint)
    assert result["ok"] is False, result
    assert changed.read_text(encoding="utf-8") == "later user change"
    assert meta.is_file() and (project / destination / "Part.asset").read_bytes() == b"synthetic asset bytes"


def test_move_preflight_rejects_guid_drift_and_destination_metadata_without_archiving(tmp_path):
    project, source, destination = _move_fixture(tmp_path, True)
    prepared, _ = _approved(project, source, destination, True)

    def forbidden(*_args, **_kwargs):
        pytest.fail("A stale or occupied move must not prepare an archive")

    _metadata(project / (source + ".meta"), "ff" * 16)
    result = prepare_asset_move_checkpoint(project, prepared, prepare=forbidden)
    assert result["blocking"] and "GUID changed" in result["error"]
    _metadata(project / (source + ".meta"), GUID)
    _metadata(project / (destination + ".meta"), "cc" * 16)
    result = prepare_asset_move_checkpoint(project, prepared, prepare=forbidden)
    assert result["blocking"] and "metadata appeared" in result["error"]


def test_move_success_requires_committed_exact_readback(tmp_path):
    project, source, destination = _move_fixture(tmp_path, False)
    approved, card = _approved(project, source, destination, False)
    receipt = {**card, "preview": False, "committed": True, "commitState": "committed", "mutationStarted": True}
    assert validate_apply(approved["arguments"], receipt) == receipt
    with pytest.raises(ValueError, match="GUID differs"):
        validate_apply(approved["arguments"], {**receipt, "guid": "ab" * 16})
