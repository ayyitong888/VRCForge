import os
import zipfile
from pathlib import Path

import pytest

from backend.approval.snapshot_store import SnapshotArchive, object_path, snapshot_cancellation
from backend.host.gateway import AgentGateway
from tests.test_external_checkpoint_choice import TOOL, arguments, fixture_gateway


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "Project"
    (root / "Assets").mkdir(parents=True)
    service = AgentGateway(tmp_path / "config.json", tmp_path / "audit").checkpoint_recovery
    monkeypatch.setattr(type(service), "schedule_archive_prune", lambda self: None)
    return root, service


def capture(root, service, index, **kwargs):
    return service._create_archive_checkpoint(root, {
        "id": f"ckpt_{index}", "projectRoot": str(root), "createdAt": "2026-12-23T12:00:00Z",
        "targetTool": "fixture", "operationId": f"op_{index}", **kwargs,
    })


def test_incremental_keys_survive_restart_and_interleaved_exact_capture(project, tmp_path):
    root, service = project
    large = root / "Assets" / "texture.png"
    scene = root / "Assets" / "Main.unity"
    scene.write_bytes(b"scene")
    scene.with_suffix(".unity.meta").write_bytes(b"meta")
    large.write_bytes(os.urandom(1024 * 1024))
    before = large.stat()
    first = capture(root, service, 0)
    exact = capture(root, service, 1, archiveFiles=["Assets/Main.unity"])
    assert exact["archiveTiming"]["readBytes"] == 0
    restarted = AgentGateway(tmp_path / "config.json", tmp_path / "audit").checkpoint_recovery
    second = capture(root, restarted, 2)
    assert second["parentCheckpointId"] == exact["id"]
    assert second["archiveTiming"]["readBytes"] == second["storedBytes"] == 0
    large.write_bytes(os.urandom(before.st_size))
    os.utime(large, ns=(before.st_atime_ns, before.st_mtime_ns))
    third = capture(root, restarted, 3)
    assert third["archiveTiming"]["readBytes"] == before.st_size
    with SnapshotArchive(first["archivePath"]) as a, SnapshotArchive(third["archivePath"]) as b:
        assert a.read("Assets/texture.png") != b.read("Assets/texture.png") == large.read_bytes()


def test_middle_snapshot_release_preserves_both_neighbors_and_relocation(project, tmp_path):
    root, service = project
    (root / "Assets" / "texture.png").write_bytes(os.urandom(1024))
    scene = root / "Assets" / "Main.unity"
    versions = []
    for i in range(3):
        scene.write_text(f"version-{i}")
        versions.append(capture(root, service, i))
    with SnapshotArchive(versions[1]["archivePath"]) as middle:
        dropped = object_path(middle.directory, middle.digest("Assets/Main.unity"))
    result = service.delete_checkpoint_archives([versions[1]["id"]])
    assert result["deletedCount"] == 1 and not dropped.exists()
    assert service.relocate_checkpoint_archives(str(tmp_path / "relocated"))["ok"]
    for index in (0, 2):
        checkpoint = service._load_checkpoint(versions[index]["id"])
        scene.write_text("change")
        assert service._restore_archive_checkpoint(checkpoint)["ok"]
        assert scene.read_text() == f"version-{index}"


def test_over_quota_retains_shared_baseline_and_pending_but_collects_old_content(tmp_path, monkeypatch):
    gateway, root, target, _ = fixture_gateway(tmp_path)
    service, approvals = gateway.checkpoint_recovery, gateway.approval_transactions
    monkeypatch.setattr(type(service), "schedule_archive_prune", lambda self: None)
    large = root / "Assets" / "texture.png"
    large.write_bytes(os.urandom(2 * 1024 * 1024))
    old = approvals._execute_write_request(TOOL, arguments(root), "fixture")["approval"]["checkpoint"]
    large.write_bytes(os.urandom(2 * 1024 * 1024))
    current_id = approvals._execute_write_request(TOOL, arguments(root), "fixture")["approval"]["checkpoint"]["id"]
    current = service._load_checkpoint(current_id)
    during = {}

    def write(_):
        active = service._read_checkpoint_entries(limit=1)[0]
        during.update(checkpoint=active, prune=service.prune_checkpoint_archives(max_size_mb=1),
                      delete=service.delete_checkpoint_archives([active["id"]]))
        target.write_text("writing")
        return {"ok": True, "verified": True, "mutationStarted": True,
                "mutationApplied": True, "committed": True, "readback": {"value": target.read_text()}}

    name = "vrcforge_live_checkpoint_fixture"
    approvals.register_write_handler(name, "Write in the test project.", "medium", write,
                                     pre_write_checkpoint_required=True)
    assert approvals._execute_write_request(name, arguments(root), "fixture")["status"] == "done"
    active, result = during["checkpoint"], during["prune"]
    assert active["status"] == "pending_operation"
    assert not result["overLimit"] and result["deletedCount"] == 1
    assert result["baselineBytes"] > 2 * 1024 * 1024
    assert result["budgetedBytes"] == Path(current["archivePath"]).stat().st_size
    assert result["deleted"][0]["checkpointId"] == old["id"]
    assert during["delete"]["deletedCount"] == 0
    assert service.prune_checkpoint_archives(max_size_mb=1)["deletedCount"] == 0
    actual = sum(f.stat().st_size for f in service.checkpoint_store_dir.rglob("*") if f.is_file())
    assert actual == result["remainingBytes"] == service.checkpoint_archive_usage_summary()["sizeBytes"]
    with SnapshotArchive(current["archivePath"]) as archive:
        assert archive.read("Assets/texture.png") == large.read_bytes()
    assert service.restore_checkpoint({"checkpointId": active["id"]})["ok"]
    assert target.read_text() == "after"


@pytest.mark.parametrize("automatic", [False, True])
def test_unfinished_archive_is_reclaimable_when_capture_fails_or_gateway_restarts(tmp_path, monkeypatch, automatic):
    gateway, root, target, _ = fixture_gateway(tmp_path)
    service = gateway.checkpoint_recovery
    monkeypatch.setattr(type(service), "schedule_archive_prune", lambda self: None)
    (root / "Assets" / "texture.png").write_bytes(os.urandom(1_100_000))

    def interrupted(*_):
        raise OSError("after-state unavailable")

    monkeypatch.setattr("backend.approval.recovery.capture_operation", interrupted)
    gateway.approval_transactions._execute_write_request(TOOL, arguments(root), "fixture")
    checkpoint, = service._read_checkpoint_entries(limit=None)
    cid = checkpoint["id"]
    assert checkpoint["status"] == "pending_operation" and target.read_text() == "after"
    if automatic:
        service = AgentGateway(gateway.external_config.path, gateway.audit_dir).checkpoint_recovery
    assert service.restore_checkpoint({"checkpointId": cid})["errorCode"] == "checkpoint_ownership_unknown"
    item, = service.checkpoint_archive_usage()["archives"]
    assert not item["protected"] and not item["autoCleanupProtected"]
    result = service.prune_checkpoint_archives(max_size_mb=1) if automatic else service.delete_checkpoint_archives([cid])
    assert result["deletedCount"] == 1 and result["deleted"][0]["checkpointId"] == cid
    assert not Path(checkpoint["archivePath"]).exists() and target.read_text() == "after"


def test_cancel_mid_stream_has_no_published_tree(project):
    root, service = project
    (root / "Assets" / "a.png").write_bytes(b"first")
    (root / "Assets" / "b.png").write_bytes(os.urandom(2 * 1024 * 1024))
    def stopped():
        return any(service.checkpoint_store_dir.rglob("*.blob"))
    with snapshot_cancellation(stopped):
        record = capture(root, service, 0)
    assert record["status"] == "failed" and "cancelled" in record["error"]
    assert not any(path.is_file() for path in service.checkpoint_store_dir.rglob("*"))


def test_real_legacy_project_zips_rotate_oldest_first_and_keep_one_full_baseline(tmp_path, monkeypatch):
    gateway, root, target, _ = fixture_gateway(tmp_path)
    service = gateway.checkpoint_recovery
    monkeypatch.setattr(type(service), "schedule_archive_prune", lambda self: None)
    paths = []
    content = [os.urandom(size) for size in (700_000, 700_000, 1_048_704)]
    for i, data in enumerate(content):
        (root / "Assets/legacy.png").write_bytes(data)
        result = gateway.approval_transactions._execute_write_request(TOOL, arguments(root, value=str(i)), "fixture")
        assert result["status"] == "done"
        checkpoint = service._load_checkpoint(result["approval"]["checkpoint"]["id"])
        paths.append(Path(checkpoint["archivePath"]))
    # Keep the real ledger entries. Only the on-disk container predates shared objects.
    for i, path in enumerate(paths):
        with SnapshotArchive(path) as snapshot:
            members = {name: snapshot.read(name) for name in snapshot.namelist()}
        with zipfile.ZipFile(path, "w") as archive:
            for name, value in members.items():
                archive.writestr(name, value)
        os.utime(path, (1000 + i, 1000 + i))
    result = service.prune_checkpoint_archives(max_size_mb=1)
    assert [item["checkpointId"] for item in result["deleted"]] == [paths[0].stem]
    assert not paths[0].exists() and not result["overLimit"]
    assert result["baselineBytes"] == paths[2].stat().st_size
    assert result["budgetedBytes"] == paths[1].stat().st_size
    for i in (1, 2):
        with SnapshotArchive(paths[i]) as archive:
            assert archive.read("Assets/legacy.png") == content[i]
    assert service.restore_checkpoint({"checkpointId": paths[1].stem, "restoreMode": "history"})["ok"]
    assert target.read_text() == "0" and (root / "Assets/legacy.png").read_bytes() == content[1]


def test_budget_excludes_each_project_full_snapshot_but_counts_extra_versions(tmp_path, monkeypatch):
    gateway, first, _, _ = fixture_gateway(tmp_path)
    second = tmp_path / "Second"
    for name in ("Assets", "Packages", "ProjectSettings"):
        (second / name).mkdir(parents=True)
    service = gateway.checkpoint_recovery
    monkeypatch.setattr(type(service), "schedule_archive_prune", lambda self: None)
    config = gateway.external_config.ensure_config()
    config.checkpoint_archive_max_size_mb = 1
    gateway.external_config.save_config(config)

    def write(args):
        path = Path(args["projectPath"]) / "Assets" / "value.txt"
        path.write_text(args["value"])
        return {"ok": True, "mutationStarted": True, "mutationApplied": True, "committed": True,
                "verified": True, "readback": {"value": path.read_text()}}

    approvals = gateway.approval_transactions
    tool = "vrcforge_snapshot_budget_fixture"
    approvals.register_write_handler(tool, "Change a fixture.", "medium", write, pre_write_checkpoint_required=True)
    checkpoints = []
    for root in (first, second):
        (root / "Assets" / "large.png").write_bytes(os.urandom(1_100_000))
        (root / "Assets" / "value.txt").write_text("start")
        for value in ("first", "second"):
            result = approvals._execute_write_request(tool, {"projectPath": str(root), "value": value}, "fixture")
            assert result["status"] == "done", result
            checkpoints.append(result["approval"]["checkpoint"]["id"])
    usage = service.checkpoint_archive_usage_summary()
    assert usage["baselineBytes"] > 2_200_000
    assert 0 < usage["budgetedBytes"] == usage["sizeBytes"] - usage["baselineBytes"] < 1_048_576
    assert not usage["overLimit"] and usage["overLimitBytes"] == 0
    result = service.prune_checkpoint_archives()
    assert result["archiveCount"] == 4 and result["deletedCount"] == 0
    assert result["budgetedBytes"] == usage["budgetedBytes"]
    for root, cid in ((first, checkpoints[1]), (second, checkpoints[3])):
        assert service.restore_checkpoint({"checkpointId": cid})["ok"]
        assert (root / "Assets" / "value.txt").read_text() == "first"


def test_identical_trees_outlive_overage_and_interrupted_collection(project, monkeypatch):
    root, service = project
    texture = root / "Assets" / "texture.png"
    texture.write_bytes(os.urandom(1024 * 1024 + 1))
    original = capture(root, service, 0)
    with SnapshotArchive(original["archivePath"]) as archive:
        old = object_path(archive.directory, archive.digest("Assets/texture.png"))
    texture.write_bytes(os.urandom(1024 * 1024 + 1))
    retained = [capture(root, service, i) for i in (1, 2)]
    unlink = Path.unlink

    def fail_deleted_blob(path, *args, **kwargs):
        if path == old:
            raise OSError("interrupted collection")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_deleted_blob)
        assert service.delete_checkpoint_archives([original["id"]])["deletedCount"] == 1
    assert old.exists()
    result = service.prune_checkpoint_archives(max_size_mb=1)
    assert not result["overLimit"] and result["deletedCount"] == 0
    assert result["budgetedBytes"] == Path(retained[0]["archivePath"]).stat().st_size
    assert not old.exists()
    for checkpoint in retained:
        with SnapshotArchive(checkpoint["archivePath"]) as archive:
            assert archive.read("Assets/texture.png") == texture.read_bytes()


def test_corrupt_blob_cannot_replace_live_project_file(project):
    root, service = project
    scene = root / "Assets" / "Main.unity"
    scene.write_text("original")
    version = capture(root, service, 0)
    with SnapshotArchive(version["archivePath"]) as archive:
        obj = object_path(archive.directory, archive.digest("Assets/Main.unity"))
    with zipfile.ZipFile(obj, "w") as replacement:
        replacement.writestr("data", "poisoned")
    scene.write_text("live data")
    assert not service._restore_archive_checkpoint(version)["ok"]
    assert scene.read_text() == "live data"
    assert Path(version["archivePath"]).exists()
