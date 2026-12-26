"""Post-write observation must not change the result of a completed edit."""

from contextlib import ExitStack
import os
from threading import Event, Thread

import pytest

from backend.host.gateway import AgentGateway
from tests.test_checkpoint_archive_atomic_restore import deny_replace
from tests.test_checkpoint_write_completion import _exact_footprint, _write, project_gateway


def _success():
    return {"ok": True, "committed": True, "verified": True, "changed": True,
            "mutationStarted": True, "mutationApplied": True, "readback": {"saved": True}}


def _assert_skipped(project, gateway, checkpoint, skipped):
    assert checkpoint["status"] == "ready"
    assert checkpoint["afterStateSkippedFiles"] == skipped
    assert set(checkpoint["fileChanges"]) == {"Assets/target.asset"}
    owner = gateway.checkpoint_recovery
    request = {"checkpointId": checkpoint["id"]}
    preview = owner.preview_restore_checkpoint(request)
    assert preview["ok"] and preview["changedFiles"] == ["M\tAssets/target.asset"]
    assert preview["afterStateSkippedFiles"] == skipped
    restored = owner.restore_checkpoint(request)
    assert restored["ok"] and restored["restoredFiles"] == ["Assets/target.asset"]
    assert restored["afterStateSkippedFiles"] == skipped
    assert not restored["deletedFiles"]
    assert (project / "Assets/target.asset").read_bytes() == b"original"


def test_concurrent_large_file_does_not_fail_a_committed_write(project_gateway, tmp_path):
    project, gateway = project_gateway
    busy = project / "Assets/stream.bin"
    ready, stop = Event(), Event()

    def stream():
        block = b"x" * (1024 * 1024)
        with busy.open("wb") as out:
            for _ in range(256):
                out.write(block)
        ready.set()
        # Close each append so Windows publishes the new size while capture reads.
        while not stop.wait(0.003):
            with busy.open("ab") as out:
                out.write(block[:65536])
                if out.tell() > 288 * 1024 * 1024:
                    out.truncate(256 * 1024 * 1024)

    writer = Thread(target=stream)

    def write(path):
        path.write_bytes(b"agent")
        writer.start()
        assert ready.wait(20)
        return _success()

    try:
        receipt, checkpoint = _write(project, gateway, write)
    finally:
        stop.set()
        if writer.ident is not None:
            writer.join()
    assert receipt["status"] == "done" and receipt["result"]["readback"]["saved"]
    size = busy.stat().st_size
    assert size >= 256 * 1024 * 1024
    reopened = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    _assert_skipped(project, reopened, reopened.checkpoint_recovery._load_checkpoint(checkpoint["id"]),
                    ["Assets/stream.bin"])
    assert busy.stat().st_size == size


@pytest.mark.skipif(os.name != "nt", reason="Windows file-sharing denial")
@pytest.mark.parametrize("lane", ["internal", "external"])
def test_exclusive_read_lock_cannot_turn_an_edit_into_denied_or_delete_its_meta(project_gateway, lane):
    project, gateway = project_gateway
    busy, meta = project / "Assets/a.bin", project / "Assets/a.bin.meta"
    busy.write_bytes(b"before")
    meta.write_bytes(b"before meta")

    def write(path):
        path.write_bytes(b"agent")
        busy.write_bytes(b"new content")
        meta.write_bytes(b"new meta")
        files.enter_context(deny_replace(busy, allow_read=False))
        return _success()

    with ExitStack() as files:
        receipt, checkpoint = _write(project, gateway, write, lane)
        assert receipt["status"] == "done" and receipt["result"]["readback"]["saved"]
        _assert_skipped(project, gateway, checkpoint, ["Assets/a.bin", "Assets/a.bin.meta"])
    assert busy.read_bytes() == b"new content" and meta.read_bytes() == b"new meta"


def test_unreadable_destination_keeps_both_sides_of_an_asset_move(project_gateway, monkeypatch):
    from backend.approval import operation_undo

    project, gateway = project_gateway
    old, new = project / "Assets/a.bin", project / "Assets/b.bin"
    old_meta, new_meta = old.with_suffix(".bin.meta"), new.with_suffix(".bin.meta")
    old.write_bytes(b"moved")
    old_meta.write_bytes(b"same guid")
    read = operation_undo.shell_current_file

    def read_except_destination(root, name):
        if root / name == new:
            raise PermissionError("Destination in use")
        return read(root, name)

    def write(path):
        path.write_bytes(b"agent")
        old.rename(new)
        old_meta.rename(new_meta)
        return _success()

    monkeypatch.setattr(operation_undo, "shell_current_file", read_except_destination)
    receipt, checkpoint = _write(project, gateway, write)
    assert receipt["status"] == "done"
    _assert_skipped(project, gateway, checkpoint,
                    ["Assets/a.bin", "Assets/a.bin.meta", "Assets/b.bin", "Assets/b.bin.meta"])
    assert new.read_bytes() == b"moved" and new_meta.read_bytes() == b"same guid"
    assert not old.exists() and not old_meta.exists()


@pytest.mark.parametrize("lane", ["internal", "external"])
@pytest.mark.parametrize("exact", [False, True])
def test_failed_observer_preserves_success_and_does_not_invent_an_after_state(project_gateway, monkeypatch, lane, exact):
    project, gateway = project_gateway

    def unavailable(_project_root, _record):
        raise RuntimeError("Post-state unavailable")

    def unavailable_operation(_self, _checkpoint, _result, *, extra_sources):
        raise RuntimeError("Post-state unavailable")

    def write(path):
        path.write_bytes(b"agent")
        return _success()

    if exact:
        monkeypatch.setattr("backend.approval.write_jobs.capture_created_asset_post_state", unavailable)
    else:
        monkeypatch.setattr(type(gateway.approval_transactions), "_finish_operation_checkpoint", unavailable_operation)
    options = {"checkpoint_prepare_handler": _exact_footprint} if exact else {}
    receipt, checkpoint = _write(project, gateway, write, lane, **options)
    assert receipt["status"] == "done" and receipt["result"]["readback"]["saved"]
    facts = receipt["approval"]["checkpoint"] if lane == "internal" else receipt["checkpoint"]
    assert facts["afterStateError"] == "Post-state unavailable"
    owner = gateway.checkpoint_recovery
    assert not owner.is_checkpoint_active(checkpoint["id"])
    request = {"checkpointId": checkpoint["id"]}
    assert owner.restore_checkpoint(request)["errorCode"] == "checkpoint_ownership_unknown"
    assert (project / "Assets/target.asset").read_bytes() == b"agent"
    assert owner.restore_checkpoint({**request, "restoreMode": "history"})["ok"]
    assert (project / "Assets/target.asset").read_bytes() == b"original"
