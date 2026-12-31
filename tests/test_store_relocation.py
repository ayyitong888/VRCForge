"""Replay the move-cut, move-exception and move-ok checkpoint windows against the live service."""
import json
import os
from pathlib import Path
from random import Random
import shutil
import subprocess
import sys
import time
from threading import Event, Thread
from unittest.mock import patch

import pytest

from backend.approval import snapshot_lifecycle, store_relocation
from backend.approval.snapshot_store import SnapshotArchive
from backend.external import config
from backend.host.gateway import AgentGateway


NAME = "Assets/file.bin"
ORIGINAL = Random(3).randbytes(400)


def _open(base):
    return AgentGateway(base / "config.json", base / "audit").checkpoint_recovery


def _prepare(base, limit=4096):
    owner = _open(base)
    with owner._ports.edit_config() as settings:
        settings.checkpoint_archive_dir = str(base / "custom")
        settings.checkpoint_archive_max_size_mb = limit
    owner.stop_archive_maintenance()
    project = base / "project"
    (project / "Assets").mkdir(parents=True)
    (project / NAME).write_bytes(ORIGINAL)
    start = time.perf_counter()
    source = owner._create_archive_checkpoint(project, dict(
        id="source", createdAt="2026-12-30T00:00:00Z", projectRoot=str(project), targetTool="file_tool",
    ))
    assert source["ok"], source
    print("checkpoint write ms", round((time.perf_counter() - start) * 1000, 2))
    return owner


def _crash(base, cut):
    owner = _prepare(base, 0 if cut == "quota-off" else 4096)
    save = config.atomic_write_durable_json
    copy = shutil.copy2
    publish = store_relocation.publish_new
    unlink = Path.unlink
    touch = Path.touch

    def reserve(path, *args, **kwargs):
        touch(path, *args, **kwargs)
        if cut == "reserve" and path.name.startswith(".relocate-"):
            os._exit(23)

    def publish_one(src, dst):
        publish(src, dst)
        if cut == "publish":
            os._exit(23)

    def remove(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if cut == "cleanup" and path.name == "source.zip":
            os._exit(23)

    def transfer(*args, **kwargs):
        intent = json.loads(store_relocation.intent_path(owner).read_text(encoding="utf-8"))
        assert set(intent) == {"fromDir", "toDir", "managedArchives"}
        if cut == "reserved":
            os._exit(23)
        if cut == "partial":
            Path(args[1]).write_bytes(b"partial")
            os._exit(23)
        copy(*args, **kwargs)
        if cut == "copy":
            os._exit(23)

    def commit(path, payload):
        if cut in ("before", "quota-off"):
            os._exit(23)
        save(path, payload)
        if cut == "after":
            os._exit(23)

    with (patch.object(config, "atomic_write_durable_json", commit), patch.object(shutil, "copy2", transfer),
          patch.object(store_relocation, "publish_new", publish_one), patch.object(Path, "unlink", remove),
          patch.object(Path, "touch", reserve)):
        raise AssertionError(owner.relocate_checkpoint_archives(str(base / "dest")))


def _exit_at(base, cut):
    child = subprocess.run(
        [sys.executable, "-c", "from tests.test_store_relocation import _crash, Path, sys; "
         "_crash(Path(sys.argv[1]), sys.argv[2])", str(base), cut],
        cwd=Path(__file__).resolve().parents[1], timeout=45,
    )
    assert child.returncode == 23
    print(cut, "exit", child.returncode)


def _startup(base):
    owner = _open(base)
    prune = snapshot_lifecycle.prune_archives
    observed = []
    resume = store_relocation.reconcile

    def timed(service):
        pending = store_relocation.intent_path(service).exists()
        start = time.perf_counter()
        try:
            return resume(service)
        finally:
            if pending:
                print("fault reconciliation ms", round((time.perf_counter() - start) * 1000, 2))

    def before_prune(service, *args, **kwargs):
        observed.append(Path(service._load_checkpoint("source")["archivePath"]).parents[1])
        return prune(service, *args, **kwargs)

    start = time.perf_counter()
    with (patch.object(snapshot_lifecycle, "prune_archives", before_prune),
          patch.object(store_relocation, "reconcile", timed)):
        owner.start_archive_maintenance()
        timer = owner._archive_prune_timer
        if timer:
            timer.join(timeout=10)
            assert not timer.is_alive()
        owner.stop_archive_maintenance()
    print("startup including timer ms", round((time.perf_counter() - start) * 1000, 2), "prune", observed)
    return owner, observed


def _read(owner, expected):
    assert owner.checkpoint_store_dir == expected
    source, = owner.list_checkpoints()["checkpoints"]
    assert Path(source["archivePath"]).parents[1] == expected
    assert owner._checkpoint_available(source)["ok"]
    with SnapshotArchive(owner._resolve_checkpoint_archive_path(source, "archive")) as archive:
        assert archive.read(NAME) == ORIGINAL
    return source


@pytest.mark.parametrize("cut", ["before", "after", "quota-off", "copy", "publish", "cleanup", "reserve"])
def test_restart_uses_committed_directory_before_prune_and_can_retry(tmp_path, cut):
    _exit_at(tmp_path, cut)
    old, new = tmp_path / "custom", tmp_path / "dest"
    expected, retired = (new, old) if cut in ("after", "cleanup") else (old, new)
    assert {new, old} <= set(_open(tmp_path).protected_storage_paths)
    for _ in range(2):
        owner, observed = _startup(tmp_path)
        assert observed == ([] if cut == "quota-off" else [expected])
        _read(owner, expected)
        assert not list(retired.glob("*")) and not store_relocation.intent_path(owner).exists()
    start = time.perf_counter()
    result = owner.relocate_checkpoint_archives(str(new))
    print("retry ms", round((time.perf_counter() - start) * 1000, 2), result)
    assert result["ok"] and bool(result.get("unchanged")) == (expected == new)
    source = _read(owner, new)
    target = tmp_path / "project" / NAME
    target.write_bytes(b"edited")
    assert owner.preview_restore_checkpoint({"checkpointId": "source", "restoreMode": "history"})["ok"]
    assert owner._restore_archive_checkpoint(source)["ok"]
    assert target.read_bytes() == ORIGINAL
    print(cut, "listed twice, previewed, restored and read back", len(ORIGINAL), "bytes")


def test_archive_move_preserves_permission_revoked_during_copy(tmp_path, monkeypatch):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.approval_transactions.update_permission_state("roslyn_full_auto")
    copy = store_relocation._copy

    def copy_and_revoke(owner, intent):
        result = copy(owner, intent)
        gateway.approval_transactions.update_permission_state("approval")
        return result

    monkeypatch.setattr(store_relocation, "_copy", copy_and_revoke)
    target = tmp_path / "dest"
    assert gateway.checkpoint_recovery.relocate_checkpoint_archives(str(target))["ok"]
    persisted = gateway.external_config.ensure_config()
    assert Path(persisted.checkpoint_archive_dir) == target
    assert persisted.execution_mode == "approval"


@pytest.mark.parametrize("committed", [False, True])
def test_save_exception_follows_durable_config(tmp_path, committed):
    owner = _prepare(tmp_path)
    save = config.atomic_write_durable_json

    def fail(path, payload):
        if committed:
            save(path, payload)
        raise OSError("config save interrupted")

    with patch.object(config, "atomic_write_durable_json", fail):
        result = owner.relocate_checkpoint_archives(str(tmp_path / "dest"))
    expected = tmp_path / ("dest" if committed else "custom")
    assert Path(json.loads((tmp_path / "config.json").read_text())["checkpoint_archive_dir"]) == expected
    _read(owner, expected)
    assert result["ok"] == committed


def test_move_uses_only_recorded_archive_paths_and_shared_dependencies(tmp_path):
    owner = _prepare(tmp_path)
    source = owner._load_checkpoint("source")
    archive = Path(source["archivePath"])
    sibling = owner._create_archive_checkpoint(tmp_path / "project", {
        "id": "second", "createdAt": source["createdAt"], "targetTool": "file_tool",
        "projectRoot": str(tmp_path / "project"),
    })
    assert sibling["ok"]
    old, new = tmp_path / "custom", tmp_path / "dest"
    unknown = old / "private.zip"
    foreign = old / "foreign" / archive.name
    foreign.parent.mkdir()
    unknown.write_bytes(b"my own backup")
    foreign.write_bytes(archive.read_bytes())
    blob = next(old.rglob("*.blob"))
    other = blob.with_name("b" * 62 + ".blob")
    other.write_bytes(b"unmanaged")
    with owner.checkpoint_log_path.open("ab") as handle:
        handle.write(b"{bad record}\n")
    start = time.perf_counter()
    result = owner.relocate_checkpoint_archives(str(new))
    print("normal move ms", round((time.perf_counter() - start) * 1000, 2), result)
    assert result["ok"] and result["copiedCount"] == result["removedOldCount"] == 2
    assert result["rewrittenCount"] == 2 and b"{bad record}\n" in owner.checkpoint_log_path.read_bytes()
    assert unknown.read_bytes() == b"my own backup" and foreign.exists() and other.read_bytes() == b"unmanaged"
    assert not (new / "private.zip").exists() and not (new / "foreign").exists()
    assert not blob.exists() and len(list(new.rglob("*.blob"))) == 1
    for cid in ("source", "second"):
        saved = owner._load_checkpoint(cid)
        assert Path(saved["archivePath"]).parent == new / archive.parent.name
        with SnapshotArchive(saved["archivePath"]) as contents:
            assert contents.read(NAME) == ORIGINAL


@pytest.mark.parametrize("cut", ["before", "after"])
def test_retire_preserves_same_name_replacement_and_modified_blob(tmp_path, cut):
    _exit_at(tmp_path, cut)
    old, new = tmp_path / "custom", tmp_path / "dest"
    live, retired = (new, old) if cut == "after" else (old, new)
    archive = next(retired.rglob("source.zip"))
    blob = next(retired.rglob("*.blob"))
    unknown = retired / "user.zip"
    unknown.write_bytes(b"private")
    replacement = retired / "new-file"
    replacement.write_bytes(archive.read_bytes())
    replacement.replace(archive)
    blob.write_bytes(b"edited")
    owner, _ = _startup(tmp_path)
    _read(owner, live)
    assert unknown.read_bytes() == b"private" and archive.is_file() and blob.read_bytes() == b"edited"
    assert owner.relocate_checkpoint_archives(str(retired))["code"] == "destination_not_empty"


def test_partial_copy_is_not_identifiable_as_a_complete_duplicate(tmp_path):
    _exit_at(tmp_path, "partial")
    owner, _ = _startup(tmp_path)
    _read(owner, tmp_path / "custom")
    remaining, = (tmp_path / "dest").iterdir()
    assert remaining.read_bytes() == b"partial"
    assert owner.relocate_checkpoint_archives(str(tmp_path / "dest"))["code"] == "destination_not_empty"


def test_stop_wakes_maintenance_waiting_for_active_project_without_losing_recovery(tmp_path, monkeypatch):
    _exit_at(tmp_path, "before")
    owner = _open(tmp_path)
    started = Event()
    maintenance = type(owner)._storage_maintenance

    def entered(self):
        started.set()
        return maintenance(self)

    monkeypatch.setattr(type(owner), "_storage_maintenance", entered)
    with owner.project_storage_scope(tmp_path / "project"):
        owner.start_archive_maintenance()
        assert started.wait(5)
        stopper = Thread(target=owner.stop_archive_maintenance)
        stopper.start()
        stopper.join(timeout=5)
        assert not stopper.is_alive() and store_relocation.intent_path(owner).exists()
        assert all(list((tmp_path / name).rglob("source.zip")) for name in ("custom", "dest"))
    restarted, _ = _startup(tmp_path)
    _read(restarted, tmp_path / "custom")


def test_relocation_rejects_nested_paths_and_destination_filled_during_copy(tmp_path, monkeypatch):
    owner = _prepare(tmp_path)
    assert owner.relocate_checkpoint_archives("relative")["code"] == "not_absolute"
    assert owner.relocate_checkpoint_archives(str(tmp_path))["code"] == "nested"
    assert owner.relocate_checkpoint_archives(str(tmp_path / "custom" / "new"))["code"] == "nested"
    copy = shutil.copy2
    new = tmp_path / "new"
    foreign = new / Path(owner._load_checkpoint("source")["archivePath"]).relative_to(tmp_path / "custom")

    def fill(src, dst):
        copy(src, dst)
        foreign.parent.mkdir(exist_ok=True)
        foreign.write_bytes(b"private")

    monkeypatch.setattr(shutil, "copy2", fill)
    assert owner.relocate_checkpoint_archives(str(new))["code"] == "copy_failed"
    assert foreign.read_bytes() == b"private"
    _read(owner, tmp_path / "custom")


def test_conflicting_config_or_escaping_intent_stops_before_prune(tmp_path):
    _exit_at(tmp_path, "before")
    marker = store_relocation.intent_path(_open(tmp_path))
    intent = json.loads(marker.read_text(encoding="utf-8"))
    paths = [*tmp_path.rglob("source.zip"), *tmp_path.rglob("*.blob")]
    before = {path: path.read_bytes() for path in paths}
    assert len(paths) == 4
    for invalid in (dict(intent, fromDir=str(tmp_path / "elsewhere")),
                    dict(intent, managedArchives={"../source.zip": next(iter(intent["managedArchives"].values()))})):
        marker.write_text(json.dumps(invalid), encoding="utf-8")
        _, observed = _startup(tmp_path)
        assert not observed and marker.exists()
        assert all(path.read_bytes() == content for path, content in before.items())


@pytest.mark.parametrize("cut", ["reserve", "reserved"])
def test_reserved_names_do_not_authorize_deleting_foreign_files(tmp_path, cut):
    _exit_at(tmp_path, cut)
    new = tmp_path / "dest"
    stage = next(new.glob(".relocate-*.tmp"))
    foreign = new / (".relocate-" + "c" * 32 + ".tmp")
    foreign.touch()
    if cut == "reserve":
        stage.write_bytes(b"external change before reservation identity")
    else:
        replacement = tmp_path / "replacement"
        replacement.touch()
        replacement.replace(stage)
    content = stage.read_bytes()
    owner, _ = _startup(tmp_path)
    _read(owner, tmp_path / "custom")
    assert stage.read_bytes() == content and foreign.exists()
    assert owner.relocate_checkpoint_archives(str(new))["code"] == "destination_not_empty"
