"""Crash at the snapshot flush and publication boundaries, using the real writer."""
import hashlib
import json
import os
from pathlib import Path
from random import Random
import subprocess
import sys
import time
from unittest.mock import patch

import pytest

from backend.approval import recovery, snapshot_lifecycle
from backend.approval.snapshot_store import SnapshotArchive
from backend.host.gateway import AgentGateway


NAME = "Assets/file.bin"
CID = "ckpt_20261230_000001_000001_f9abcd"


def _open(base):
    return AgentGateway(base / "config.json", base / "audit").checkpoint_recovery


def _capture(owner, base, cid=CID, names=(NAME,)):
    project = base / "project"
    record = dict(id=cid, createdAt="2026-12-30T00:00:00Z", projectRoot=str(project), targetTool="file_tool")
    return owner._create_archive_checkpoint(project, record, exact_files=list(names))


def _chat(owner, base):
    project = base / "project"
    source = project / recovery.PROJECT_CHAT_CHECKPOINT_MEMBER
    source.parent.mkdir(parents=True, exist_ok=True)
    data = (project / NAME).read_bytes()
    source.write_bytes(data)
    record = dict(id=CID, createdAt="2026-12-30T00:00:00Z", projectRoot=str(project),
                  targetTool="chat", expectedSourceDigest=hashlib.sha256(data).hexdigest())
    return lambda: owner._create_project_chat_checkpoint(project, record)


def _prepare(base):
    owner = _open(base)
    owner.stop_archive_maintenance()
    config = owner._ports.ensure_config()
    config.checkpoint_archive_dir = str(base / "custom")
    config.checkpoint_archive_max_size_mb = 1
    owner._ports.save_config(config)
    source = base / "project" / NAME
    source.parent.mkdir(parents=True)
    source.write_bytes(Random(11).randbytes(1_200_000))
    return owner


def _writer(base, cut):
    owner = _open(base)
    owner._ports.ensure_config()
    owner.stop_archive_maintenance()
    flush, replace = recovery.fsync_file_path, os.replace

    def fire():
        if cut.startswith("active-"):
            print("paused", flush=True)
            assert input() == "resume"
            return
        os._exit(23)

    def flushed(path):
        flush(path)
        if Path(path).name == CID + ".zip.tmp" and not cut.endswith("published"):
            if cut == "gc-control":
                path.unlink()
            fire()

    def published(src, dst):
        replace(src, dst)
        if Path(dst).name == CID + ".zip" and cut.endswith("published"):
            fire()

    with patch.object(recovery, "fsync_file_path", flushed), patch.object(os, "replace", published):
        result = _chat(owner, base)() if cut.startswith("chat-") else _capture(owner, base)
        assert cut.startswith("active-") and result["ok"], result


def _command(base, action):
    return [sys.executable, "-c", "from tests.test_checkpoint_archive_residuals import _child; _child()",
            str(base), action]


def _child():
    base, action = Path(sys.argv[1]), sys.argv[2]
    if not action.startswith("restart"):
        _writer(base, action)
        return
    owner = _open(base)
    prune = snapshot_lifecycle.prune_archives
    observed = {}

    def timed(*args, **kwargs):
        start = time.perf_counter()
        result = prune(*args, **kwargs)
        observed.update(result, pruneMs=round((time.perf_counter() - start) * 1000, 3))
        return result

    start = time.perf_counter()
    with patch.object(snapshot_lifecycle, "prune_archives", timed):
        owner.start_archive_maintenance()
        timer = owner._archive_prune_timer
        timer.join(timeout=10)
        assert not timer.is_alive()
        owner.stop_archive_maintenance()
    observed.update(startupMs=round((time.perf_counter() - start) * 1000, 3),
                    disk=snapshot_lifecycle.stored_bytes(owner.checkpoint_store_dir),
                    usage=owner.checkpoint_archive_usage_summary()["sizeBytes"])
    (base / action).write_text(json.dumps(observed), encoding="utf-8")


def _run(base, action, expected=23):
    proc = subprocess.run(_command(base, action), cwd=Path(__file__).resolve().parents[1], timeout=45)
    assert proc.returncode == expected
    print(action, "exit", proc.returncode)


@pytest.mark.parametrize("cut", ["gc-temp", "gc-published", "gc-control"])
def test_two_startups_reclaim_only_abandoned_tree_and_last_object(tmp_path, cut):
    owner = _prepare(tmp_path)
    _run(tmp_path, cut)
    before = snapshot_lifecycle.stored_bytes(owner.checkpoint_store_dir)
    assert before > snapshot_lifecycle.MB and not snapshot_lifecycle.latest_records(owner)
    rows = []
    for restart in ("restart1", "restart2"):
        _run(tmp_path, restart, 0)
        rows.append(json.loads((tmp_path / restart).read_text(encoding="utf-8")))
        print(cut, restart, "before", before, rows[-1])
    assert [row["disk"] for row in rows] == [0, 0]
    assert [row["deletedCount"] for row in rows] == [int(cut != "gc-control"), 0]
    assert [row["deletedBytes"] for row in rows] == [before, 0]
    assert all(row["usage"] == row["remainingBytes"] == 0 and not row["overLimit"] for row in rows)


@pytest.mark.parametrize("cut", ["active-temp", "active-published"])
def test_live_process_is_never_a_cleanup_candidate(tmp_path, cut):
    owner = _prepare(tmp_path)
    with subprocess.Popen(_command(tmp_path, cut), cwd=Path(__file__).resolve().parents[1],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
        try:
            assert proc.stdout.readline().strip() == "paused"
            usage = owner.checkpoint_archive_usage()
            row, = usage["archives"]
            assert row["protected"] and row["protectionReason"] == "active_write"
            assert owner.prune_checkpoint_archives()["deletedCount"] == 0
            assert owner.delete_checkpoint_archives([CID])["deletedCount"] == 0
        finally:
            proc.communicate("resume\n", timeout=30)
    assert proc.returncode == 0
    with SnapshotArchive(owner._load_checkpoint(CID)["archivePath"]) as archive:
        assert archive.read(NAME) == (tmp_path / "project" / NAME).read_bytes()


def test_normal_write_and_shared_blob_survive_interrupted_publication(tmp_path):
    owner = _prepare(tmp_path)
    start = time.perf_counter()
    record = _capture(owner, tmp_path, "ckpt_committed")
    print("normal write ms", round((time.perf_counter() - start) * 1000, 3))
    assert record["ok"]
    before = snapshot_lifecycle.stored_bytes(owner.checkpoint_store_dir)
    _run(tmp_path, "gc-published")
    owner._append_apply_recovery_entry(dict(id="rec", status="applying", checkpointId=CID))
    assert owner.prune_checkpoint_archives(protected_checkpoint_ids={record["id"]})["deletedCount"] == 0
    assert owner.delete_checkpoint_archives([CID])["deletedCount"] == 0
    owner._append_apply_recovery_entry(dict(id="rec", status="resolved"))
    result = owner.prune_checkpoint_archives(max_size_mb=4)
    assert result["deletedCount"] == 1 and result["remainingBytes"] == before
    with SnapshotArchive(record["archivePath"]) as archive:
        assert archive.read(NAME) == (tmp_path / "project" / NAME).read_bytes()


@pytest.mark.parametrize("cut", ["gc-temp", "gc-published", "chat-published"])
def test_preserve_external_and_unknown_files_in_usage_delete_and_prune(tmp_path, cut):
    owner = _prepare(tmp_path)
    _run(tmp_path, cut)
    root = owner.checkpoint_store_dir
    path, = root.rglob("*.zip*")
    old = path.stat()
    original = path.read_bytes()
    path.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
    now = path.stat()
    assert (now.st_ino, now.st_size, now.st_mtime_ns) == (old.st_ino, old.st_size, old.st_mtime_ns)
    unknown = path.with_name("ckpt_copy.zip")
    unknown.write_bytes(original)
    extra = path.with_name("notes.zip.tmp")
    extra.write_bytes(b"private")
    before = snapshot_lifecycle.stored_bytes(root)
    usage = owner.checkpoint_archive_usage()
    assert usage["sizeBytes"] == before and usage["archiveCount"] == 3
    assert any(row["protectionReason"] == "modified_archive" for row in usage["archives"])
    print(cut, "equal inode/size/mtime with one changed byte", usage["warnings"])
    assert all(row["protected"] and row["autoCleanupProtected"] for row in usage["archives"])
    assert owner.delete_checkpoint_archives([CID, "ckpt_copy", "notes"])["deletedCount"] == 0
    result = owner.prune_checkpoint_archives()
    assert result["warnings"] and result["remainingBytes"] == before and result["overLimit"]
    assert snapshot_lifecycle.stored_bytes(root) == before


@pytest.mark.parametrize("limit", [0, 4096])
def test_startup_without_quota_pressure(tmp_path, limit):
    owner = _prepare(tmp_path)
    config = owner._ports.ensure_config()
    config.checkpoint_archive_max_size_mb = limit
    owner._ports.save_config(config)
    keep = Path(_capture(owner, tmp_path, "ckpt_keep")["archivePath"])
    foreign = keep.parent.parent / "other" / keep.name
    foreign.parent.mkdir()
    foreign.write_bytes(b"user backup")
    _run(tmp_path, "gc-published")
    _run(tmp_path, "restart1", 0)
    assert not keep.with_name(CID + ".zip").exists()
    assert keep.exists() and foreign.read_bytes() == b"user backup"
    assert owner.delete_checkpoint_archives([keep.stem])["deletedCount"] == 1
    assert not keep.exists() and foreign.read_bytes() == b"user backup"


@pytest.mark.parametrize("kind", ["snapshot", "chat"])
def test_write_receipt_cost_and_registered_size_conflict(tmp_path, kind):
    from backend.approval import archive_writes

    owner = _prepare(tmp_path)
    create = _chat(owner, tmp_path) if kind == "chat" else lambda: _capture(owner, tmp_path)
    digest = archive_writes._digest
    measured = []

    def timed(path, stop):
        started = time.perf_counter()
        value = digest(path, stop)
        measured.append(round((time.perf_counter() - started) * 1000, 3))
        return value

    with patch.object(archive_writes, "_digest", timed):
        start = time.perf_counter()
        record = create()
        elapsed = round((time.perf_counter() - start) * 1000, 3)
    assert record["ok"] and not archive_writes.pending(owner)
    path = Path(record["archivePath"])
    print(kind, "normal write ms", elapsed, "container bytes", path.stat().st_size, "digest ms", measured)
    if kind == "snapshot":
        path.write_bytes(b"user replacement")
        assert owner.delete_checkpoint_archives([CID])["deletedCount"] == 0
        assert path.read_bytes() == b"user replacement"


def test_original_archive_reference_protects_a_pending_tree(tmp_path):
    owner = _prepare(tmp_path)
    _run(tmp_path, "gc-published")
    dependent = _capture(owner, tmp_path, "ckpt_dependent")
    owner._append_checkpoint({**dependent, "originalArchiveRefs": {NAME: CID}})
    usage = owner.checkpoint_archive_usage()
    row, = [item for item in usage["archives"] if item["checkpointId"] == CID]
    assert row["protectionReason"] == "operation_original" and row["protected"]
    assert owner.delete_checkpoint_archives([CID])["deletedCount"] == 0
    assert owner.prune_checkpoint_archives(protected_checkpoint_ids={dependent["id"]})["deletedCount"] == 0
    assert owner.delete_checkpoint_archives([dependent["id"], CID])["deletedCount"] == 2
    assert snapshot_lifecycle.stored_bytes(owner.checkpoint_store_dir) == 0


@pytest.mark.parametrize("broken", [b"", b'{"temp":'])
def test_broken_marker_preserved_and_reported(tmp_path, broken):
    owner = _prepare(tmp_path)
    _run(tmp_path, "gc-temp")
    marker = owner.checkpoint_log_path.with_name("checkpoint-writes") / (CID + ".json")
    marker.write_bytes(broken)
    result = owner.prune_checkpoint_archives()
    events = owner._ports.recent_audit_logs()
    assert marker.read_bytes() == broken and result["deletedCount"] == 0
    assert result["warnings"] and result["remainingBytes"] == snapshot_lifecycle.stored_bytes(owner.checkpoint_store_dir)
    assert any(event["event"] == "checkpoint_write_marker_retained" for event in events)
