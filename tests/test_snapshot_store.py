import os
import threading
import zipfile
from contextlib import ExitStack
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
    return root, service


def capture(root, service, index, **kwargs):
    return service._create_archive_checkpoint(root, {
        "id": f"ckpt_{index}", "projectRoot": str(root), "createdAt": "2026-12-23T12:00:00Z",
        "targetTool": "fixture", "operationId": f"op_{index}", **kwargs,
    })


@pytest.mark.parametrize("batch_scan", [False, pytest.param(True, marks=pytest.mark.skipif(
    os.name != "nt", reason="Windows directory enumeration"))])
def test_directory_read_failure_cannot_publish_or_settle_a_partial_snapshot(project, monkeypatch, batch_scan):
    from backend.approval import win_dir_scan

    root, service = project
    held = root / "Assets" / "Existing"
    held.mkdir()
    (root / "Assets" / "seen.txt").write_bytes(b"seen")
    (held / "prior.txt").write_bytes(b"prior")
    (held / "prior.txt.meta").write_bytes(b"meta")
    original = capture(root, service, 0, restoreMode="operation")
    assert original["fileCount"] == 3 and original["pathspecs"] == ["Assets"]
    monkeypatch.setattr(win_dir_scan, "WIN_BATCH_SCAN", batch_scan)
    owner, attr = (win_dir_scan, "iter_dir_entries") if batch_scan else (os, "scandir")
    scan = getattr(owner, attr)

    def busy(path):
        if path == held or path == str(held):
            raise PermissionError("directory busy")
        return scan(path)

    with monkeypatch.context() as patch:
        patch.setattr(owner, attr, busy)
        failed = capture(root, service, 1, restoreMode="operation")
        assert not failed["ok"] and failed["blocking"] and "directory busy" in failed["error"]
        assert not Path(failed["archivePath"]).exists()
        settled = service.settle_archive_checkpoint(original)
        assert "directory busy" in settled["afterStateError"] and "fileChanges" not in settled
        history = service.preview_restore_checkpoint({"checkpointId": original["id"], "restoreMode": "history"})
        assert not history["ok"] and "directory busy" in history["error"]
    for record in (failed, original):
        preview = service.preview_restore_checkpoint({"checkpointId": record["id"]})
        assert not preview["ok"] and not preview.get("changedFiles")


@pytest.mark.parametrize("batch_scan", [False, pytest.param(True, marks=pytest.mark.skipif(
    os.name != "nt", reason="Windows directory enumeration"))])
def test_broken_links_stay_outside_the_recorded_snapshot_when_targets_return(project, monkeypatch, batch_scan):
    from backend.approval import win_dir_scan
    from tests.test_junction_and_link_support import _ntfs_junction

    root, service = project
    monkeypatch.setattr(win_dir_scan, "WIN_BATCH_SCAN", batch_scan)
    kept = root / "Assets" / "kept.txt"
    kept.write_bytes(b"before")
    target = root.parent / "missing"
    link = root / "Assets" / "Lost"
    with ExitStack() as stack:
        for path in (link, root / "Packages"):
            if os.name == "nt":
                stack.enter_context(_ntfs_junction(path, target))
            else:
                path.symlink_to(target)
        record = capture(root, service, 0, restoreMode="operation")
        assert record["ok"] and record["fileCount"] == 1
        saved = service._load_checkpoint(record["id"])
        assert saved["skippedBrokenLinks"] == ["Assets/Lost", "Packages"]
        (target / "empty").mkdir(parents=True)
        (target / "user.txt").write_bytes(b"user")
        kept.write_bytes(b"after")
        settled = service.settle_archive_checkpoint(saved)
        assert set(settled["fileChanges"]) == {"Assets/kept.txt"}
        assert not settled.get("afterStateSkippedFiles")
        params = {"checkpointId": record["id"], "restoreMode": "history"}
        assert service.preview_restore_checkpoint(params)["changedFiles"] == ["M\tAssets/kept.txt"]
        assert service.restore_checkpoint(params)["ok"]
        assert kept.read_bytes() == b"before"
        assert (link / "empty").is_dir() and (link / "user.txt").read_bytes() == b"user"


@pytest.mark.skipif(os.name != "nt", reason="NTFS directory junctions")
@pytest.mark.parametrize("batch_scan", [True, False])
def test_history_restore_preserves_unlisted_directories_and_links(project, monkeypatch, batch_scan):
    from backend.approval import win_dir_scan
    from tests.test_junction_and_link_support import _ntfs_junction

    root, service = project
    monkeypatch.setattr(win_dir_scan, "WIN_BATCH_SCAN", batch_scan)
    assets = root / "Assets"
    original = assets / "Zed"
    (original / "empty").mkdir(parents=True)
    kept = original / "kept.txt"
    kept.write_bytes(b"before")
    external = root.parent / "external"
    (external / "empty").mkdir(parents=True)
    old = root.parent / "linked"
    (old / "empty").mkdir(parents=True)
    (old / "asset.txt").write_bytes(b"linked")
    with _ntfs_junction(assets / "Existing", old) as existing:
        record = capture(root, service, 0, restoreMode="operation")
        with SnapshotArchive(record["archivePath"]) as archive:
            assert archive.read("Assets/Existing/asset.txt") == b"linked"
        params = {"checkpointId": record["id"], "restoreMode": "history"}
        with _ntfs_junction(assets / "New", external) as new, _ntfs_junction(assets / "Alias", original) as alias:
            assert service.preview_restore_checkpoint(params)["changedFiles"] == []
            (external / "user.txt").write_bytes(b"user")
            kept.write_bytes(b"edited")
            extra = assets / "Added" / "extra.txt"
            extra.parent.mkdir()
            extra.write_bytes(b"extra")
            settled = service.settle_archive_checkpoint(record)
            assert set(settled["fileChanges"]) == {"Assets/Zed/kept.txt", "Assets/Added/extra.txt"}
            assert not settled.get("afterStateSkippedFiles")
            assert service.preview_restore_checkpoint(params)["changedFiles"] == [
                "M\tAssets/Zed/kept.txt", "A\tAssets/Added/extra.txt",
            ]
            result = service.restore_checkpoint(params)
            assert result["ok"] and result["deletedFiles"] == ["Assets/Added/extra.txt"]
            assert kept.read_bytes() == b"before" and not extra.parent.exists()
            assert all(link.is_junction() and (link / "empty").is_dir() for link in (existing, new, alias))
            assert (external / "user.txt").read_bytes() == b"user"
            assert service.restore_checkpoint({"checkpointId": result["restoreSafetyCheckpointId"]})["ok"]
            assert kept.read_bytes() == b"edited" and extra.read_bytes() == b"extra"


@pytest.mark.parametrize("batch_scan", [False, pytest.param(True, marks=pytest.mark.skipif(
    os.name != "nt", reason="Windows directory enumeration"))])
def test_zero_diff_history_does_not_remove_directories_or_visit_new_link(project, monkeypatch, batch_scan):
    from backend.approval import win_dir_scan
    from tests.test_junction_and_link_support import _ntfs_junction

    root, service = project
    monkeypatch.setattr(win_dir_scan, "WIN_BATCH_SCAN", batch_scan)
    assets = root / "Assets"
    (assets / "kept.txt").write_bytes(b"stable")
    (assets / "empty").mkdir()
    record = capture(root, service, 0, restoreMode="history")
    target = root.parent / "target"
    (target / "empty").mkdir(parents=True)
    (target / "marker.txt").write_bytes(b"external")
    link = assets / "New"

    def guarded(scan):
        def check_path(path):
            assert Path(path) != link
            return scan(path)
        return check_path

    monkeypatch.setattr(os, "scandir", guarded(os.scandir))
    if batch_scan:
        monkeypatch.setattr(win_dir_scan, "iter_dir_entries", guarded(win_dir_scan.iter_dir_entries))
    with ExitStack() as stack:
        if os.name == "nt":
            stack.enter_context(_ntfs_junction(link, target))
        else:
            link.symlink_to(target, target_is_directory=True)
        params = {"checkpointId": record["id"], "restoreMode": "history"}
        assert service.preview_restore_checkpoint(params)["changedFiles"] == []
        assert service.restore_checkpoint(params)["ok"]
        assert link.is_dir() and (target / "empty").is_dir() and (assets / "empty").is_dir()


@pytest.mark.skipif(os.name != "nt", reason="NTFS directory junctions")
def test_incident_safety_archive_only_captures_verified_links(project):
    from tests.test_junction_and_link_support import _ntfs_junction

    root, service = project
    existing, new = root.parent / "existing", root.parent / "new"
    existing.mkdir()
    new.mkdir()
    (existing / "asset.txt").write_bytes(b"original")
    (new / "marker.txt").write_bytes(b"external")
    with _ntfs_junction(root / "Assets/Existing", existing):
        record = capture(root, service, 0, restoreMode="history")
        service._append_apply_recovery_entry({
            "id": "incident", "status": "needs_recovery", "checkpointId": record["id"],
            "projectRoot": str(root), "checkpoint": record,
        })
        service.checkpoint_restore_prepare_handler = lambda root, **kw: {"ok": True}
        service.checkpoint_restore_handler = lambda *_: {"ok": True}
        (existing / "asset.txt").write_bytes(b"current")
        with _ntfs_junction(root / "Assets/New", new):
            result = service.restore_checkpoint({
                "checkpointId": record["id"], "recoveryId": "incident", "restoreMode": "history",
            })
            assert result["ok"] and (existing / "asset.txt").read_bytes() == b"original"
            backup = service._load_checkpoint(result["restoreSafetyCheckpointId"])
            with SnapshotArchive(backup["archivePath"]) as archive:
                assert set(archive.namelist()) == {"Assets/Existing/asset.txt"}
                assert archive.read("Assets/Existing/asset.txt") == b"current"
                assert set(archive.links) == {"Assets/Existing"}


@pytest.mark.skipif(os.name != "nt", reason="NTFS directory junctions")
@pytest.mark.parametrize("batch_scan", [True, False])
def test_new_junction_cannot_redirect_archived_members(project, monkeypatch, batch_scan):
    from backend.approval import win_dir_scan
    from tests.test_junction_and_link_support import _ntfs_junction

    root, service = project
    monkeypatch.setattr(win_dir_scan, "WIN_BATCH_SCAN", batch_scan)
    original = root / "Assets" / "Folder"
    original.mkdir()
    packages = root / "Packages"
    packages.mkdir()
    (original / "asset.txt").write_bytes(b"before")
    record = capture(root, service, 0, restoreMode="operation")
    packages.rename(root.parent / "saved-packages")
    original.rename(root.parent / "moved")
    external = root.parent / "external"
    external.mkdir()
    (external / "asset.txt").write_bytes(b"external")
    with _ntfs_junction(original, external):
        assert "afterStateError" in service.settle_archive_checkpoint(record)
        params = {"checkpointId": record["id"], "restoreMode": "history"}
        assert not service.preview_restore_checkpoint(params)["ok"]
        result = service.restore_checkpoint(params)
        assert not result["ok"] and "unrecorded link" in result["error"]
        assert not packages.exists()
        proof = result["restoreFailurePolicy"]
        assert not proof["beforeDigest"] and not proof["afterDigest"]
        assert proof["classification"] == "unknown" and proof["counted"]
        assert (external / "asset.txt").read_bytes() == b"external"
    assert service.restore_checkpoint(params)["ok"] and packages.is_dir()


def test_unreadable_project_root_is_not_an_absent_optional_directory(project, monkeypatch):
    root, service = project
    packages = root / "Packages"
    packages.mkdir()
    original_stat = Path.stat

    def unreadable(path, *args, **kwargs):
        if path == packages:
            raise PermissionError("cannot inspect Packages")
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", unreadable)
    failed = capture(root, service, 0, restoreMode="operation")
    assert not failed["ok"] and "cannot inspect Packages" in failed["error"]
    assert not Path(failed["archivePath"]).exists()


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


def test_relocation_never_adopts_or_overwrites_existing_files(project, tmp_path):
    root, service = project
    (root / "Assets" / "Main.unity").write_text("original")
    checkpoint = capture(root, service, 0)
    archive = Path(checkpoint["archivePath"])
    current = service.checkpoint_store_dir
    target = tmp_path / "other" / "checkpoint-archives"
    conflict = target / archive.relative_to(current)
    conflict.parent.mkdir(parents=True)
    conflict.write_bytes(b"another backup")
    other = target / "other.zip"
    other.write_bytes(b"unrelated")

    result = service.relocate_checkpoint_archives(str(target))

    assert not result["ok"] and result["code"] == "destination_not_empty"
    assert conflict.read_bytes() == b"another backup" and other.read_bytes() == b"unrelated"
    assert Path(service.checkpoint_archive_usage()["directory"]) == current and archive.is_file()
    assert service._load_checkpoint(checkpoint["id"])["archivePath"] == str(archive)


@pytest.mark.parametrize("failure", ["copy", "config"])
def test_relocation_failure_keeps_the_old_store_restorable_and_target_reusable(project, tmp_path, monkeypatch, failure):
    import shutil

    root, service = project
    scene = root / "Assets" / "Main.unity"
    scene.write_text("original")
    checkpoint = capture(root, service, 0)
    current = Path(service.checkpoint_archive_usage()["directory"])
    target = tmp_path / "new" / "checkpoint-archives"
    target.mkdir(parents=True)
    copy = shutil.copy2

    def interrupt(*args, **kwargs):
        if failure == "copy":
            copy(*args, **kwargs)
        raise OSError("simulated interruption")

    with monkeypatch.context() as patch:
        if failure == "copy":
            patch.setattr(shutil, "copy2", interrupt)
        else:
            patch.setattr("backend.external.config.atomic_write_durable_json", interrupt)
        result = service.relocate_checkpoint_archives(str(target))
    assert not result["ok"] and not list(target.iterdir())
    restarted = AgentGateway(tmp_path / "config.json", tmp_path / "audit").checkpoint_recovery
    assert Path(restarted.checkpoint_archive_usage()["directory"]) == current
    previous = restarted._load_checkpoint(checkpoint["id"])
    assert previous["archivePath"] == checkpoint["archivePath"]
    scene.write_text("edited")
    assert restarted._restore_archive_checkpoint(previous)["ok"] and scene.read_text() == "original"
    assert restarted.relocate_checkpoint_archives(str(target))["ok"]


def test_relocation_preserves_an_original_changed_during_transfer(project, tmp_path, monkeypatch):
    from backend.external import config

    root, service = project
    (root / "Assets" / "Scene.unity").write_text("original")
    checkpoint = capture(root, service, 0)
    archive = Path(checkpoint["archivePath"])
    save = config.atomic_write_durable_json

    def replace_original(path, payload):
        save(path, payload)
        if payload.get("checkpoint_archive_dir"):
            archive.write_bytes(b"new content")

    monkeypatch.setattr(config, "atomic_write_durable_json", replace_original)
    result = service.relocate_checkpoint_archives(str(tmp_path / "new"))
    assert result["ok"] and result["copiedCount"] == 1 and result["removedOldCount"] == 0
    assert archive.read_bytes() == b"new content"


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


def test_over_quota_retains_shared_baseline_pending_and_old_content(tmp_path, monkeypatch):
    gateway, root, target, _ = fixture_gateway(tmp_path)
    service, approvals = gateway.checkpoint_recovery, gateway.approval_transactions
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
                      delete=service.delete_checkpoint_archives([active["id"]]),
                      usage=service.checkpoint_archive_usage())
        target.write_text("writing")
        return {"ok": True, "verified": True, "mutationStarted": True,
                "mutationApplied": True, "committed": True, "readback": {"value": target.read_text()}}

    name = "vrcforge_live_checkpoint_fixture"
    approvals.register_write_handler(name, "Write in the test project.", "medium", write,
                                     pre_write_checkpoint_required=True)
    assert approvals._execute_write_request(name, arguments(root), "fixture")["status"] == "done"
    active, result = during["checkpoint"], during["prune"]
    assert active["status"] == "pending_operation"
    assert result["overLimit"] and result["deletedCount"] == 0
    assert result["baselineBytes"] > 2 * 1024 * 1024
    reasons = {row["checkpointId"]: row["protectionReason"] for row in during["usage"]["archives"]}
    assert reasons == {current_id: "project_baseline", active["id"]: "active_write", old["id"]: ""}
    assert result["budgetedBytes"] == result["remainingBytes"] - result["baselineBytes"]
    assert Path(service._load_checkpoint(old["id"])["archivePath"]).exists()
    assert during["delete"]["deletedCount"] == 0
    assert service.prune_checkpoint_archives(max_size_mb=1)["deletedCount"] == 0
    actual = sum(f.stat().st_size for f in service.checkpoint_store_dir.rglob("*") if f.is_file())
    assert actual == result["remainingBytes"] == service.checkpoint_archive_usage_summary()["sizeBytes"]
    assert service.delete_checkpoint_archives([old["id"]])["deletedCount"] == 1
    after = service.prune_checkpoint_archives(max_size_mb=1)
    # Settlement has made the just-completed operation the newest full backup.
    assert after["baselineBytes"] == service.checkpoint_archive_usage()["baselineBytes"]
    assert not after["overLimit"] and after["budgetedBytes"] == Path(current["archivePath"]).stat().st_size
    with SnapshotArchive(current["archivePath"]) as archive:
        assert archive.read("Assets/texture.png") == large.read_bytes()
    assert service.restore_checkpoint({"checkpointId": active["id"]})["ok"]
    assert target.read_text() == "after"


@pytest.mark.parametrize("automatic", [False, True])
def test_unfinished_archive_is_reclaimable_when_capture_fails_or_gateway_restarts(tmp_path, monkeypatch, automatic):
    gateway, root, target, _ = fixture_gateway(tmp_path)
    service = gateway.checkpoint_recovery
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
    if automatic:
        assert service.prune_checkpoint_archives(max_size_mb=1)["deletedCount"] == 0
        assert Path(checkpoint["archivePath"]).exists()
    result = service.delete_checkpoint_archives([cid])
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


@pytest.mark.parametrize("fail", [False, True])
def test_full_snapshot_overlaps_flushes_and_joins_before_publication(project, monkeypatch, fail):
    from backend.approval import snapshot_store

    root, service = project
    for name, data in (("a", b"one"), ("b", b"two"), ("c", b"one")):
        (root / "Assets" / name).write_bytes(data)
    both = threading.Barrier(2, timeout=5)
    flush = snapshot_store.fsync_file_path

    def concurrent_flush(path):
        index = both.wait()
        if fail and index == 1:
            raise OSError("object flush failed")
        flush(path)

    monkeypatch.setattr(snapshot_store, "fsync_file_path", concurrent_flush)
    result = capture(root, service, 0)
    if fail:
        assert result["status"] == "failed" and "object flush failed" in result["error"]
        assert not any(path.is_file() for path in service.checkpoint_store_dir.rglob("*"))
    else:
        assert result["ok"], result
        with SnapshotArchive(result["archivePath"]) as archive:
            assert archive.read("Assets/a") == b"one"
            assert archive.read("Assets/b") == b"two"
            assert archive.read("Assets/c") == b"one"
        assert result["storedBytes"] == sum(p.stat().st_size for p in service.checkpoint_store_dir.rglob("*.blob"))


def test_real_legacy_project_zips_survive_maintenance_until_explicit_selection(tmp_path, monkeypatch):
    gateway, root, target, _ = fixture_gateway(tmp_path)
    service = gateway.checkpoint_recovery
    paths = []
    content = [os.urandom(size) for size in (700_000, 700_000, 1_048_704)]
    for i, data in enumerate(content):
        (root / "Assets/legacy.png").write_bytes(data)
        result = gateway.approval_transactions._execute_write_request(TOOL, arguments(root, value=str(i)), "fixture")
        assert result["status"] == "done"
        checkpoint = service._load_checkpoint(result["approval"]["checkpoint"]["id"])
        paths.append(Path(checkpoint["archivePath"]))
    # The legacy ledger records the size of the standalone ZIP, not that of a snapshot tree.
    for i, path in enumerate(paths):
        with SnapshotArchive(path) as snapshot:
            members = {name: snapshot.read(name) for name in snapshot.namelist()}
        with zipfile.ZipFile(path, "w") as archive:
            for name, value in members.items():
                archive.writestr(name, value)
        service._append_checkpoint({**service._load_checkpoint(path.stem), "archiveBytes": path.stat().st_size})
        os.utime(path, (1000 + i, 1000 + i))
    result = service.prune_checkpoint_archives(max_size_mb=1)
    assert result["overLimit"] and not result["deleted"] and all(path.exists() for path in paths)
    assert service.delete_checkpoint_archives([paths[0].stem])["deletedCount"] == 1
    result = service.prune_checkpoint_archives(max_size_mb=1)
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


def test_operation_directory_baseline_stored_in_snapshot_manifest_not_ledger_and_safe_when_missing(project):
    import json
    from backend.approval.operation_undo import capture_operation, remove_created_directories

    root, service = project
    existing_empty = root / "Assets" / "ExistingEmpty"
    existing_empty.mkdir(parents=True)
    (root / "Assets" / "base.txt").write_text("base", encoding="utf-8")
    (root / "Assets" / "base.txt.meta").write_text("guid: " + "a" * 32 + "\n", encoding="utf-8")

    # 1. Full-scope operation checkpoint records directories in snapshot.json, NOT in checkpoints.jsonl.
    ckpt = capture(root, service, 10, restoreMode="operation")
    assert "directoryBaseline" not in ckpt
    raw_lines = [json.loads(line) for line in service.checkpoint_log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert all("directoryBaseline" not in row for row in raw_lines)
    with SnapshotArchive(ckpt["archivePath"]) as archive:
        assert archive.directories == ["Assets/ExistingEmpty"]

    # Manual / narrow checkpoints must NOT store directories in snapshot.json.
    manual = capture(root, service, 11, manual=True)
    with SnapshotArchive(manual["archivePath"]) as archive:
        assert archive.directories is None
    narrow = capture(root, service, 12, restoreMode="operation", archiveFiles=["Assets/base.txt"])
    with SnapshotArchive(narrow["archivePath"]) as archive:
        assert archive.directories is None

    # 2. Simulate write creating two new dirs and writing into existing empty dir.
    (existing_empty / "inside_existing.txt").write_text("new", encoding="utf-8")
    new_empty_after_undo = root / "Assets" / "CreatedByOp"
    new_empty_after_undo.mkdir()
    (new_empty_after_undo / "generated.txt").write_text("gen", encoding="utf-8")
    new_with_later_user = root / "Assets" / "CreatedWithUser"
    new_with_later_user.mkdir()
    (new_with_later_user / "generated.txt").write_text("gen2", encoding="utf-8")

    settled = service.settle_archive_checkpoint(ckpt)
    assert settled["createdDirectories"] == ["Assets/CreatedByOp", "Assets/CreatedWithUser"]
    # Later user file added before undo must preserve its parent directory!
    (new_with_later_user / "user_keep.txt").write_text("keep", encoding="utf-8")
    restored = service.restore_checkpoint({"checkpointId": ckpt["id"]})
    assert restored["ok"], restored
    assert existing_empty.is_dir()
    assert not (existing_empty / "inside_existing.txt").exists()
    assert not new_empty_after_undo.exists()
    assert (new_with_later_user / "user_keep.txt").read_text(encoding="utf-8") == "keep"

    # 3. Old log with explicit empty directoryBaseline=[] takes precedence over ZIP directories.
    (root / "Assets" / "ExistingEmpty" / "from_old.txt").write_text("old", encoding="utf-8")
    old_log_settled = capture_operation(
        {**ckpt, "directoryBaseline": []},
        Path(ckpt["archivePath"]),
        service._iter_archive_project_files,
    )
    assert "Assets/ExistingEmpty" in old_log_settled["createdDirectories"]

    # 4. Missing baseline (legacy ZIP without directories AND log without directoryBaseline) must NOT delete dirs.
    legacy_ckpt = capture(root, service, 13)  # no restoreMode="operation" -> no directories in snapshot.json
    (root / "Assets" / "LegacyAdded").mkdir()
    (root / "Assets" / "LegacyAdded" / "x.txt").write_text("x", encoding="utf-8")
    missing_settled = capture_operation(
        {**legacy_ckpt, "restoreMode": "operation"},
        Path(legacy_ckpt["archivePath"]),
        service._iter_archive_project_files,
    )
    assert missing_settled["createdDirectories"] == []
    remove_created_directories(missing_settled, ["Assets/LegacyAdded/x.txt"])
    assert (root / "Assets" / "LegacyAdded").is_dir()

