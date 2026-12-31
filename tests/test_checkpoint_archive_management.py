from pathlib import Path
import os
import time

import pytest

from backend.common.values import utc_now_iso
from backend.host.gateway import AgentGateway


@pytest.fixture
def archive_gateway(tmp_path: Path) -> AgentGateway:
    return AgentGateway(tmp_path / "config.json", tmp_path / "audit")


def make_archives(gateway: AgentGateway, count: int, size: int = 16) -> list[Path]:
    root = gateway.checkpoint_recovery.checkpoint_store_dir / "fixture"
    root.mkdir(parents=True, exist_ok=True)
    paths = [root / f"ckpt_{index}.zip" for index in range(count)]
    for path in paths:
        path.write_bytes(b"x" * size)
        gateway.checkpoint_recovery._append_checkpoint({
            "id": path.stem, "archivePath": str(path), "status": "ready",
            "targetTool": "fixture", "createdAt": utc_now_iso(),
        })
    return paths


def test_user_can_delete_last_two_archives_and_usage_refreshes(archive_gateway: AgentGateway) -> None:
    service = archive_gateway.checkpoint_recovery
    archives = make_archives(archive_gateway, 2)
    before = service.checkpoint_archive_usage()
    assert not any(item["autoCleanupProtected"] for item in before["archives"])
    assert not any(item["protected"] for item in before["archives"])

    deleted = service.delete_checkpoint_archives([path.stem for path in archives])

    assert deleted["deletedCount"] == 2
    assert deleted["deletedReferencedCheckpointIds"] == []
    assert deleted["archiveCount"] == 0
    assert deleted["sizeBytes"] == 0
    assert all(not path.exists() for path in archives)
    assert service.checkpoint_archive_usage()["archives"] == []


def test_cleanup_keeps_legacy_recovery_references_until_closed(archive_gateway: AgentGateway) -> None:
    service = archive_gateway.checkpoint_recovery
    main, previous_safety, current_safety, settled, *recent = make_archives(archive_gateway, 6, size=600_000)
    for index, path in enumerate([main, previous_safety, current_safety, settled, *recent]):
        timestamp = time.time() - 1_000 + index
        os.utime(path, (timestamp, timestamp))
    service._append_apply_recovery_entry({
        "id": "rec_superseded_fields", "status": "applying", "checkpoint": {"id": main.stem},
        "restoreSafetyCheckpointIds": [previous_safety.stem],
    })
    service._append_apply_recovery_entry({
        "id": "rec_superseded_fields", "status": "restore_failed",
        "restoreSafetyCheckpoint": {"id": current_safety.stem},
    })
    service._append_apply_recovery_entry({
        "id": "rec_settled", "status": "partial", "resolution": "verified_partial_import",
        "checkpointId": settled.stem,
    })

    assert service.prune_checkpoint_archives(max_size_mb=1)["deletedCount"] == 0
    result = service.delete_checkpoint_archives([p.stem for p in [main, previous_safety, current_safety, settled, *recent]])
    assert {entry["checkpointId"] for entry in result["deleted"]} == {path.stem for path in [settled, *recent]}
    assert all(path.exists() for path in [main, previous_safety, current_safety])
    service._append_apply_recovery_entry({"id": "rec_superseded_fields", "status": "resolved"})
    assert service.delete_checkpoint_archives([main.stem, previous_safety.stem])["deletedCount"] == 2
    assert current_safety.exists()


def test_resumable_partial_retains_original_checkpoint_until_retry_settles(
    archive_gateway: AgentGateway,
) -> None:
    service = archive_gateway.checkpoint_recovery
    original, unrelated, *recent = make_archives(archive_gateway, 4, size=600_000)
    for index, path in enumerate([original, unrelated, *recent]):
        old = time.time() - 1800 + index
        os.utime(path, (old, old))
    service._append_apply_recovery_entry({
        "id": "rec_first", "approvalId": "appr_plan", "checkpointId": original.stem,
        "status": "partial", "resolution": "partial_step_stopped_resumable", "resolvedAt": "2026-12-01T02:00:00Z",
    })
    service._append_apply_recovery_entry({
        "id": "rec_other", "approvalId": "appr_plan", "checkpointId": unrelated.stem, "status": "done",
    })
    assert service.delete_checkpoint_archives([original.stem])["deletedCount"] == 0
    assert original.exists()

    service._append_apply_recovery_entry({
        "id": "rec_retry", "approvalId": "appr_plan", "checkpointId": original.stem, "status": "applying",
    })
    assert service.delete_checkpoint_archives([original.stem])["deletedCount"] == 0
    assert original.exists()

    service._append_apply_recovery_entry({"id": "rec_retry", "status": "done"})
    assert service.delete_checkpoint_archives([original.stem])["deletedCount"] == 1
    assert not original.exists()


def test_empty_selection_does_not_delete(archive_gateway: AgentGateway) -> None:
    archives = make_archives(archive_gateway, 2)
    result = archive_gateway.checkpoint_recovery.delete_checkpoint_archives([])
    assert result["deletedCount"] == 0
    assert all(path.exists() for path in archives)


def test_quota_summary_does_not_read_checkpoint_ledger(archive_gateway: AgentGateway, monkeypatch: pytest.MonkeyPatch) -> None:
    service = archive_gateway.checkpoint_recovery
    make_archives(archive_gateway, 2)
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("Quota checks must not load checkpoint history")
    monkeypatch.setattr(type(service), "_read_checkpoint_entries", forbidden)
    usage = service.checkpoint_archive_usage_summary()
    assert usage["archiveCount"] == 2
    assert usage["sizeBytes"] == 32
    assert "archives" not in usage


def archive_client(gateway: AgentGateway):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.transport.http.checkpoints import build_archive_router

    app = FastAPI()
    app.include_router(build_archive_router(archive_usage=gateway.checkpoint_recovery.checkpoint_archive_usage_summary))
    return TestClient(app)


def test_quota_endpoint_returns_actual_summary(archive_gateway: AgentGateway, monkeypatch: pytest.MonkeyPatch) -> None:
    make_archives(archive_gateway, 1, 100)
    with archive_client(archive_gateway) as app:
        result = app.get("/api/app/checkpoint-archive-usage")
    assert result.status_code == 200
    assert result.json()["ok"] is True
    assert result.json()["sizeBytes"] == 100
    assert result.json()["archiveCount"] == 1
    assert result.json()["defaultDirectory"] == result.json()["directory"]
    assert result.json()["relocated"] is False


def test_archive_location_tracks_gateway_override(archive_gateway: AgentGateway, tmp_path: Path) -> None:
    config = archive_gateway.external_config.ensure_config()
    config.checkpoint_archive_dir = str(tmp_path / "custom")
    archive_gateway.external_config.save_config(config)
    usage = archive_gateway.checkpoint_recovery.checkpoint_archive_usage()
    assert usage["relocated"] is True
    assert usage["directory"] == config.checkpoint_archive_dir


def test_quota_endpoint_reports_when_protected_archives_alone_exceed_budget(
    archive_gateway: AgentGateway, monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = archive_gateway.checkpoint_recovery
    config = archive_gateway.external_config.ensure_config()
    config.checkpoint_archive_max_size_mb = 1
    archive_gateway.external_config.save_config(config)
    recovery, eligible, *recent = make_archives(archive_gateway, 4, size=400_000)
    for index, path in enumerate([recovery, eligible, *recent]):
        old = time.time() - 1800 + index
        os.utime(path, (old, old))
    service._append_apply_recovery_entry(
        {"id": "recovery-in-progress", "checkpointId": recovery.stem, "status": "unknown"},
    )
    for path in recent:
        service._append_apply_recovery_entry({"id": f"rec_{path.stem}", "checkpointId": path.stem, "status": "applying"})

    app = archive_client(archive_gateway)
    try:
        before = app.get("/api/app/checkpoint-archive-usage")
        assert before.status_code == 200
        summary = before.json()
        assert summary["sizeBytes"] == 1_600_000
        assert summary["protectedSizeBytes"] == 1_200_000
        assert service.checkpoint_archive_usage()["protectedSizeBytes"] == summary["protectedSizeBytes"]
        assert service.prune_checkpoint_archives()["deletedCount"] == 0
        assert service.delete_checkpoint_archives([p.stem for p in [recovery, eligible, *recent]])["deletedCount"] == 1
        assert not eligible.exists() and all(path.exists() for path in [recovery, *recent])
        after = app.get("/api/app/checkpoint-archive-usage")
        assert after.status_code == 200
    finally:
        app.close()
    remaining = after.json()
    assert remaining["sizeBytes"] == remaining["protectedSizeBytes"] == 1_200_000
    assert remaining["overLimitBytes"] == 1_200_000 - 1_048_576


@pytest.mark.parametrize(
    ("size", "limit", "over_limit", "excess"),
    [(1_048_576, 1, False, 0), (1_048_577, 1, True, 1), (1_048_577, 0, False, 0)],
)
def test_usage_warns_only_for_actual_bytes_over_enabled_limit(
    archive_gateway: AgentGateway, size: int, limit: int, over_limit: bool, excess: int
) -> None:
    config = archive_gateway.external_config.ensure_config()
    config.checkpoint_archive_max_size_mb = limit
    make_archives(archive_gateway, 1, size)
    usage = archive_gateway.checkpoint_recovery.checkpoint_archive_usage(config)
    assert usage["overLimit"] is over_limit
    assert usage["overLimitBytes"] == excess
    assert usage["limitEnabled"] is (limit > 0)


def test_overage_preserves_all_published_archives(archive_gateway: AgentGateway) -> None:
    service = archive_gateway.checkpoint_recovery
    config = archive_gateway.external_config.ensure_config()
    config.checkpoint_archive_max_size_mb = 1
    archive_gateway.external_config.save_config(config)
    archives = make_archives(archive_gateway, 2, 700_000)
    pruned = service.prune_checkpoint_archives()
    assert pruned["deletedCount"] == 0
    assert all(path.exists() for path in archives)
    usage = service.checkpoint_archive_usage()
    assert usage["overLimit"] and usage["overLimitBytes"] == 1_400_000 - 1_048_576


def test_maintenance_preserves_recent_completed_steps(archive_gateway: AgentGateway) -> None:
    service = archive_gateway.checkpoint_recovery
    archives = make_archives(archive_gateway, 3, 700_000)
    result = service.prune_checkpoint_archives(max_size_mb=1)
    assert result["deletedCount"] == 0
    assert all(path.exists() for path in archives)
    assert result["remainingBytes"] == 2_100_000


def test_auto_cleanup_preserves_unregistered_zip_in_archive_directory(archive_gateway: AgentGateway) -> None:
    (known,) = make_archives(archive_gateway, 1, 700_000)
    unknown = known.with_name("ckpt_copy.zip")
    unknown.write_bytes(b"user copy" * 80_000)
    result = archive_gateway.checkpoint_recovery.prune_checkpoint_archives(max_size_mb=1)
    assert result["deletedCount"] == 0
    assert known.exists()
    assert unknown.read_bytes() == b"user copy" * 80_000


def test_maintenance_preserves_old_archives_even_when_over_budget(archive_gateway: AgentGateway) -> None:
    service = archive_gateway.checkpoint_recovery
    archives = make_archives(archive_gateway, 3, 400_000)
    for index, path in enumerate(archives):
        timestamp = time.time() - 901 - (len(archives) - index)
        os.utime(path, (timestamp, timestamp))
    result = service.prune_checkpoint_archives(max_size_mb=1)
    assert result["deletedCount"] == 0 and result["overLimit"]
    assert all(path.exists() for path in archives)


def test_explicit_user_delete_can_remove_recent_completed_checkpoint(archive_gateway: AgentGateway) -> None:
    archives = make_archives(archive_gateway, 3)
    result = archive_gateway.checkpoint_recovery.delete_checkpoint_archives([archives[0].stem])
    assert result["deletedCount"] == 1
    assert not archives[0].exists()
