import json
import os
import threading
import time
from pathlib import Path

import pytest

from backend.host.gateway import AgentGateway
from tests.test_checkpoint_archive_management import make_archives
from tests.test_external_checkpoint_choice import arguments, call, fixture_gateway


def test_default_budget_ignores_old_count_and_keeps_existing_size_setting(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    max_size_mb = gateway.external_config.ensure_config().checkpoint_archive_max_size_mb
    assert max_size_mb == 4096
    data = json.loads(gateway.external_config.path.read_text(encoding="utf-8"))
    data.update(checkpoint_archive_max_size_mb=6000, checkpoint_archive_max_count=4)
    gateway.external_config.path.write_text(json.dumps(data), encoding="utf-8")
    gateway = AgentGateway(gateway.external_config.path, gateway.audit_dir)
    paths = make_archives(gateway, 7)
    old = time.time() - 1800
    for path in paths:
        os.utime(path, (old, old))

    result = gateway.checkpoint_recovery.prune_checkpoint_archives()
    assert result["maxSizeMb"] == 6000
    assert result["deletedCount"] == 0
    assert all(path.exists() for path in paths)


def test_explicit_selection_must_wait_for_recovery_to_settle(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    service = gateway.checkpoint_recovery
    path, unselected = make_archives(gateway, 2)
    service._append_apply_recovery_entry({"id": "incident", "checkpointId": path.stem, "status": "unknown"})
    archive = next(row for row in service.checkpoint_archive_usage()["archives"] if row["checkpointId"] == path.stem)
    assert archive["protected"] is True

    result = service.delete_checkpoint_archives([path.stem])
    assert result["deletedCount"] == 0
    assert result["deletedReferencedCheckpointIds"] == []
    assert path.exists() and unselected.exists()
    assert service._active_apply_recoveries()[0]["id"] == "incident"
    service._append_apply_recovery_entry({"id": "incident", "status": "resolved"})
    assert service.delete_checkpoint_archives([path.stem])["deletedCount"] == 1
    assert not path.exists() and unselected.exists()


def test_auto_cleanup_history_keeps_every_deleted_id_outside_the_general_audit(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    service = gateway.checkpoint_recovery
    paths = make_archives(gateway, 26, size=600_000)
    for index, path in enumerate(paths):
        old = time.time() - 1800 + index
        os.utime(path, (old, old))
    result = service.prune_checkpoint_archives(max_size_mb=1)
    assert result["deletedCount"] == 25
    # Restart with a fresh service, without the general audit used by other events.
    gateway.audit.path.unlink()
    reopened = AgentGateway(gateway.external_config.path, gateway.audit_dir)
    usage = reopened.checkpoint_recovery.checkpoint_archive_usage()
    cleanup = usage["recentAutoCleanup"][0]
    assert cleanup["deletedAt"]
    assert cleanup["maxSizeMb"] == 1
    assert [row["checkpointId"] for row in cleanup["deleted"]] == [path.stem for path in paths[:-1]]
    assert all(not path.exists() for path in paths[:-1])


@pytest.mark.parametrize("lane", ["internal", "external"])
def test_checkpoint_creation_uses_the_byte_budget_in_both_write_lanes(tmp_path, lane, monkeypatch):
    gateway, project, _, calls = fixture_gateway(tmp_path)
    config = gateway.external_config.ensure_config()
    config.checkpoint_archive_max_size_mb = 1
    gateway.external_config.save_config(config)
    checkpoint_service = gateway.checkpoint_recovery
    owner = type(checkpoint_service)
    prune = owner.prune_checkpoint_archives
    cleaned = threading.Event()

    def run_prune(service, *args, **kwargs):
        result = prune(service, *args, **kwargs)
        if service is checkpoint_service and threading.current_thread().name == "vrcforge-checkpoint-prune":
            cleaned.set()
        return result

    monkeypatch.setattr(owner, "prune_checkpoint_archives", run_prune)
    old = make_archives(gateway, 4, size=700_000)
    for index, path in enumerate(old):
        timestamp = time.time() - 1800 + index
        os.utime(path, (timestamp, timestamp))
    if lane == "external":
        result = call(gateway, arguments(project))
    else:
        service = gateway.approval_transactions
        request = service.create_apply_request({
            "target_tool": "vrcforge_checkpoint_choice_fixture", "arguments": arguments(project),
        })
        approval_id = request["approval"]["id"]
        service.approve(approval_id)
        result = service.apply_approved({"approval_id": approval_id})

    assert result["status"] == "done", result
    assert len(calls) == 1
    assert cleaned.wait(5), "checkpoint budget was not processed in the background"
    usage = gateway.checkpoint_recovery.checkpoint_archive_usage()
    assert usage["archiveCount"] == 2 and not usage["overLimit"]
    assert all(not path.exists() for path in old[:-1]) and old[-1].exists()
    new = next(row for row in usage["archives"] if row["checkpointId"] == result["checkpoint"]["id"])
    assert Path(new["path"]).exists()
