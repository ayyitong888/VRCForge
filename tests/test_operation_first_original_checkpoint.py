import json
from pathlib import Path
from backend.approval.snapshot_store import SnapshotArchive

from tests.test_shell_operation_checkpoint import _project, _script


def _unity_project(tmp_path):
    project, gateway = _project(tmp_path)
    (project / "Packages").mkdir()
    (project / "Packages/manifest.json").write_text("{}", encoding="utf-8")
    (project / "ProjectSettings/ProjectVersion.txt").write_text("m_EditorVersion: 2022.3.22f1", encoding="utf-8")
    return project, gateway


def _capture(gateway, project, approval, operation, *, shell=False):
    checkpoint = gateway.approval_transactions._create_pre_write_checkpoint(
        {"id": approval, "operationId": operation, "targetTool": (
            "vrcforge_shell_execute" if shell else "vrcforge_set_texture_import_settings"
        )},
        {"projectPath": str(project), "textureAssetPath": "Assets/Probe.png"},
    )
    assert checkpoint["ok"], checkpoint
    return checkpoint


def _archive(checkpoint):
    with SnapshotArchive(checkpoint["archivePath"]) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def test_shell_uses_immediate_predecessor_and_retains_later_user_edit(tmp_path):
    project, gateway = _unity_project(tmp_path)
    asset = project / "Assets/Probe.png"
    asset.write_bytes(b"first-original")
    asset.with_suffix(".png.meta").write_bytes(b"original-meta")
    service = gateway.checkpoint_recovery
    first = _capture(gateway, project, "first", "logical-operation")
    originals = _archive(first)
    assert originals == {"Assets/Probe.png": b"first-original", "Assets/Probe.png.meta": b"original-meta"}

    _script(project, "from pathlib import Path; Path('Assets/Probe.png').write_bytes(b'intermediate-write')")
    first = service.settle_archive_checkpoint(first)
    independent = _capture(gateway, project, "independent", "different-operation")
    assert _archive(independent)["Assets/Probe.png"] == b"intermediate-write"
    assert "originalArchiveRefs" not in independent
    secondary = project / "Assets/Other.txt"
    secondary.write_bytes(b"other-original")

    second = _capture(gateway, project, "second", "logical-operation", shell=True)
    assert "originalArchiveRefs" not in second
    second_members = _archive(second)
    assert {name: value for name, value in second_members.items() if name.startswith("before/")} == {
        "before/Assets/Probe.png": b"intermediate-write",
        "before/Assets/Probe.png.meta": b"original-meta",
        "before/Assets/Other.txt": b"other-original",
        "before/Packages/manifest.json": b"{}",
        "before/ProjectSettings/ProjectVersion.txt": b"m_EditorVersion: 2022.3.22f1",
    }
    assert _archive(first) == originals
    second = service.bind_shell_operation_checkpoint(second, "second-shell")
    _script(project, """
        from pathlib import Path
        Path('Assets/Probe.png').write_bytes(b'second-write')
        Path('Assets/Other.txt').write_bytes(b'other-shell-write')
    """)
    seen = []
    settled = service.settle_shell_operation_checkpoint(
        second, refresh=lambda _root, paths: seen.extend(paths) or {"status": "editor_closed_disk_only"},
    )
    assert settled["status"] == "ready"
    assert set(seen) == {"Assets/Probe.png", "Assets/Other.txt"}
    secondary.write_bytes(b"later-user-edit")
    restored = service.restore_checkpoint({"checkpointId": second["id"], "projectRoot": str(project)})
    assert restored["status"] == "partial", restored
    assert restored["restoredFiles"] == ["Assets/Probe.png"]
    assert restored["conflicts"] == [{"path": "Assets/Other.txt", "reason": "current_content_changed"}]
    assert asset.read_bytes() == b"intermediate-write"
    assert asset.with_suffix(".png.meta").read_bytes() == b"original-meta"
    assert secondary.read_bytes() == b"later-user-edit"
    repeat = service.restore_checkpoint({"checkpointId": second["id"]})
    assert not repeat["mutationStarted"]

    assert service.delete_checkpoint_archives([first["id"]])["deletedCount"] == 1
    assert not Path(first["archivePath"]).exists()
    assert _archive(second)["before/Assets/Probe.png"] == b"intermediate-write"
    assert Path(independent["archivePath"]).exists()


def test_narrow_checkpoint_from_shell_originals_creates_no_duplicate_zip_payload(tmp_path):
    project, gateway = _unity_project(tmp_path)
    asset = project / "Assets/Probe.png"
    asset.write_bytes(b"first-original")
    asset.with_suffix(".png.meta").write_bytes(b"original-meta")
    service = gateway.checkpoint_recovery
    first = _capture(gateway, project, "first", "logical-operation", shell=True)
    first = service.bind_shell_operation_checkpoint(first, "initial-shell")
    _script(project, "from pathlib import Path; Path('Assets/Probe.png').write_bytes(b'intermediate-write')")
    assert service.settle_shell_operation_checkpoint(first)["status"] == "ready"

    second = _capture(gateway, project, "second", "logical-operation")
    assert "originalArchiveRefs" not in second
    assert _archive(second)["Assets/Probe.png"] == b"intermediate-write"
    _script(project, "from pathlib import Path; Path('Assets/Probe.png').write_bytes(b'final-write')")
    service.settle_archive_checkpoint(second)
    preview = service.preview_restore_checkpoint({"checkpointId": second["id"]})
    assert preview["ok"] and preview["changedFiles"] == ["M\tAssets/Probe.png"]
    restored = service.restore_checkpoint({"checkpointId": second["id"]})
    assert restored["ok"] and restored["restoredFiles"] == ["Assets/Probe.png"]
    assert asset.read_bytes() == b"intermediate-write"


def test_two_narrow_checkpoints_share_first_zip_members(tmp_path):
    project, gateway = _unity_project(tmp_path)
    asset = project / "Assets/Probe.png"
    asset.write_bytes(b"first-original")
    asset.with_suffix(".png.meta").write_bytes(b"original-meta")
    first = _capture(gateway, project, "first", "logical-operation")
    asset.write_bytes(b"intermediate-write")
    gateway.checkpoint_recovery.settle_archive_checkpoint(first)
    second = _capture(gateway, project, "second", "logical-operation")
    service = gateway.checkpoint_recovery
    assert _archive(first)["Assets/Probe.png"] == b"first-original"
    assert _archive(second)["Assets/Probe.png"] == b"intermediate-write"
    assert second["archiveTiming"]["reusedFiles"] == 1
    asset.write_bytes(b"final-write")
    service.settle_archive_checkpoint(second)
    assert service.restore_checkpoint({"checkpointId": second["id"]})["ok"]
    assert asset.read_bytes() == b"intermediate-write"
    assert service.restore_checkpoint({"checkpointId": first["id"]})["ok"]
    assert asset.read_bytes() == b"first-original"


def test_shell_step_can_write_back_the_operation_original(tmp_path):
    project, gateway = _unity_project(tmp_path)
    asset = project / "Assets/Probe.png"
    asset.write_bytes(b"first-original")
    asset.with_suffix(".png.meta").write_bytes(b"original-meta")
    _capture(gateway, project, "first", "logical-operation")
    asset.write_bytes(b"intermediate-write")
    service = gateway.checkpoint_recovery
    middle = _capture(gateway, project, "second", "logical-operation", shell=True)
    middle = service.bind_shell_operation_checkpoint(middle, "revert-shell")
    _script(project, "from pathlib import Path; Path('Assets/Probe.png').write_bytes(b'first-original')")
    settled = service.settle_shell_operation_checkpoint(middle)
    assert list(settled["shellChanges"]) == ["Assets/Probe.png"]
    assert service.restore_checkpoint({"checkpointId": middle["id"]})["ok"]
    assert asset.read_bytes() == b"intermediate-write"


def test_narrow_and_shell_original_refs_outlive_ui_ledger_window(tmp_path):
    project, gateway = _unity_project(tmp_path)
    asset = project / "Assets/Probe.png"
    asset.write_bytes(b"first-original")
    asset.with_suffix(".png.meta").write_bytes(b"original-meta")
    first = _capture(gateway, project, "first", "logical-operation")
    asset.write_bytes(b"intermediate-write")
    gateway.checkpoint_recovery.settle_archive_checkpoint(first)
    narrow = _capture(gateway, project, "second", "logical-operation")
    service = gateway.checkpoint_recovery
    with gateway.checkpoint_recovery.checkpoint_log_path.open("a", encoding="utf-8") as ledger:
        for index in range(1000):
            ledger.write(json.dumps({**first, "id": f"ckpt_other_{index}",
                                     "projectRoot": str(tmp_path / "OtherProject")}) + "\n")
    loaded_first = service._load_checkpoint(first["id"])
    loaded_narrow = service._load_checkpoint(narrow["id"])
    assert loaded_first is not None and loaded_first["id"] == first["id"] and loaded_first["status"] == "ready"
    assert loaded_narrow is not None and loaded_narrow["id"] == narrow["id"] and loaded_narrow["status"] == "pending_operation"
    assert service.delete_checkpoint_archives([first["id"]])["deletedCount"] == 1
    current = _capture(gateway, project, "third", "logical-operation")
    assert "originalArchiveRefs" not in current
    asset.write_bytes(b"third-write")
    service.settle_archive_checkpoint(current)
    assert service.restore_checkpoint({"checkpointId": current["id"]})["ok"]
    assert asset.read_bytes() == b"intermediate-write"
    shell = _capture(gateway, project, "fourth", "logical-operation", shell=True)
    shell = service.bind_shell_operation_checkpoint(shell, "late-shell")
    _script(project, "from pathlib import Path; Path('Assets/Probe.png').write_bytes(b'late-shell-write')")
    assert service.settle_shell_operation_checkpoint(shell)["status"] == "ready"
    restored = service.restore_checkpoint({"checkpointId": shell["id"]})
    assert restored["ok"] and restored["restoredFiles"] == ["Assets/Probe.png"]
    assert asset.read_bytes() == b"intermediate-write"
