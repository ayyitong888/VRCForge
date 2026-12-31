from __future__ import annotations

from backend.approval.snapshot_store import SnapshotArchive
import ast
import json
import os
import re
import tempfile
import threading
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

import backend.approval.recovery
from backend.approval.recovery import AgentCheckpointRecoveryService
from backend.approval.recovery_values import APPLY_RECOVERY_SCHEMA
from backend.host.gateway import AgentGateway


REPO_ROOT = Path(__file__).parents[1]


@pytest.fixture(autouse=True)
def isolate_user_data(tmp_path, monkeypatch):
    monkeypatch.setenv("VRCFORGE_USER_DATA_DIR", str(tmp_path / "user-data"))


def _gateway(root: Path) -> AgentGateway:
    return AgentGateway(root / "config.json", root / "audit")


def test_adjustment_publication_preserves_other_projects_and_an_interrupted_index(tmp_path):
    gateway = _gateway(tmp_path)
    owner = gateway.checkpoint_recovery

    def publish(i):
        owner._append_checkpoint({"id": f"ckpt_{i}", "ok": True, "status": "ready",
                                  "createdAt": "2026-12-31T00:00:00Z",
                                  "projectRoot": str(tmp_path / str(i)), "targetTool": "vrcforge_run_face_tuning"})

    with ThreadPoolExecutor(max_workers=4) as writers:
        list(writers.map(publish, range(12)))
    entries = owner.list_adjustment_checkpoints()["checkpoints"]
    assert {entry["checkpointId"] for entry in entries} == {f"ckpt_{i}" for i in range(12)}

    # A new automatic entry cannot replace a pre-existing, interrupted index.
    path = owner.adjustment_checkpoint_log_path
    partial = path.read_bytes()[:-4]
    path.write_bytes(partial)
    publish(12)
    assert path.read_bytes() == partial and owner._load_checkpoint("ckpt_12")["ok"]
    assert "adjustment_checkpoint_record_failed" in gateway.audit.path.read_text(encoding="utf-8")


def _bind_transaction_test_locks(
    gateway: AgentGateway,
    *,
    storage_lock: object | None = None,
    user_lock: object | None = None,
) -> None:
    if storage_lock is not None:
        gateway._checkpoint_storage_lock = storage_lock  # noqa: SLF001 - exact lock fixture.
        gateway.checkpoint_recovery._ports = replace(  # noqa: SLF001
            gateway.checkpoint_recovery._ports,  # noqa: SLF001
            state=replace(
                gateway.checkpoint_recovery._ports.state,  # noqa: SLF001
                checkpoint_storage_lock=storage_lock,
            ),
        )
        gateway.approval_transactions._ports = replace(  # noqa: SLF001
            gateway.approval_transactions._ports,  # noqa: SLF001
            state=replace(
                gateway.approval_transactions._ports.state,  # noqa: SLF001
                checkpoint_storage_lock=storage_lock,
            ),
        )
    if user_lock is not None:
        gateway.skills._ports = replace(  # noqa: SLF001
            gateway.skills._ports,  # noqa: SLF001
            user_skill_lock=user_lock,
        )
        gateway.checkpoint_recovery._ports = replace(  # noqa: SLF001
            gateway.checkpoint_recovery._ports,  # noqa: SLF001
            skills=replace(gateway.checkpoint_recovery._ports.skills, write_lock=user_lock),  # noqa: SLF001
        )
        gateway.approval_transactions._ports = replace(  # noqa: SLF001
            gateway.approval_transactions._ports,  # noqa: SLF001
            skills=replace(gateway.approval_transactions._ports.skills, write_lock=user_lock),  # noqa: SLF001
        )


def _tree_bytes(root: Path) -> dict[str, bytes]:
    if not root.is_dir():
        return {}
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _create_persisted_local_state_checkpoint(
    gateway: AgentGateway,
    checkpoint_id: str,
) -> dict[str, object]:
    return gateway.checkpoint_recovery._create_local_state_checkpoint(
        {
            "schema": "vrcforge.checkpoint.v1",
            "id": checkpoint_id,
            "createdAt": "2026-08-09T00:00:00+00:00",
            "targetTool": "vrcforge_import_skill_package",
            "status": "unavailable",
        }
    )


def _local_state_restore_fixture(
    root: Path,
    checkpoint_id: str,
) -> tuple[AgentGateway, dict[str, object], dict[str, Path], dict[str, dict[str, bytes]]]:
    gateway = _gateway(root)
    roots = gateway.checkpoint_recovery._local_state_checkpoint_roots()
    package_file = roots["skill-packages"] / "sample" / "installed.json"
    skill_file = roots["skills"] / "sample" / "SKILL.md"
    package_file.parent.mkdir(parents=True)
    skill_file.parent.mkdir(parents=True)
    package_file.write_bytes(b'{"version": "checkpoint"}\n')
    skill_file.write_bytes(b"checkpoint skill\n")
    checkpoint = _create_persisted_local_state_checkpoint(gateway, checkpoint_id)
    assert checkpoint["ok"] is True

    package_file.write_bytes(b'{"version": "live"}\n')
    skill_file.write_bytes(b"live skill\n")
    (package_file.parent / "live-only.bin").write_bytes(b"live package bytes\x00")
    (skill_file.parent / "live-only.bin").write_bytes(b"live skill bytes\x00")
    live = {scope: _tree_bytes(path) for scope, path in roots.items()}
    return gateway, checkpoint, roots, live


def _restore_workspaces(roots: dict[str, Path]) -> list[Path]:
    return sorted(
        path
        for root in roots.values()
        for path in root.parent.glob(f".{root.name}.vrcforge-restore-*")
    )


def test_project_recovery_listing_keeps_legacy_ownerless_entries_without_assigning_a_project(tmp_path: Path) -> None:
    service = _gateway(tmp_path).checkpoint_recovery
    selected, other = str(tmp_path / "selected"), str(tmp_path / "other")
    legacy = {"id": "old-recovery", "status": "needs_recovery"}
    for record in (
        legacy,
        {"id": "selected-recovery", "status": "needs_recovery", "projectRoot": selected},
        {"id": "other-recovery", "status": "needs_recovery", "projectRoot": other},
    ):
        service._append_apply_recovery_entry(record)
    ledger = tmp_path / "audit" / "apply-recoveries.jsonl"
    before = ledger.read_bytes()

    listing = service.list_interrupted_apply_recoveries({"projectRoot": selected})

    assert {row["id"] for row in listing["recoveries"]} == {"old-recovery", "selected-recovery"}
    assert listing["count"] == listing["activeCount"] == 2
    assert service.preview_interrupted_apply_recovery({"recoveryId": legacy["id"]})["recovery"].get("projectRoot") is None
    assert {row["id"] for row in service.doctor_restore_diagnostics({"projectRoot": selected})["recoveries"]} == {
        "old-recovery", "selected-recovery",
    }
    assert ledger.read_bytes() == before


def test_apply_recovery_replays_unicode_separators_and_partial_updates(tmp_path: Path) -> None:
    gateway = _gateway(tmp_path)
    ledger = tmp_path / "audit" / "apply-recoveries.jsonl"
    ledger.parent.mkdir(exist_ok=True)
    rows = [
        {"id": "active", "status": "applying", "reason": "Line one\u2028Line two", "updatedAt": "2026-01-01"},
        {"id": "resolved", "status": "applying", "updatedAt": "2026-01-02"},
        {"id": "active", "checkpointId": "checkpoint", "updatedAt": "2026-01-03"},
        {"id": "resolved", "status": "restored", "updatedAt": "2026-01-04"},
    ]
    with ledger.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps({"schema": APPLY_RECOVERY_SCHEMA, **row}, ensure_ascii=False) + "\n")
        handle.write('{"id": "truncated')

    service = gateway.checkpoint_recovery
    active = service.list_interrupted_apply_recoveries()
    assert active["blockingWrites"] is False
    assert active["activeCount"] == 1
    assert [item["id"] for item in active["recoveries"]] == ["active"]
    assert active["recoveries"][0]["reason"] == "Line one\u2028Line two"
    assert active["recoveries"][0]["checkpointId"] == "checkpoint"
    all_recoveries = service.list_interrupted_apply_recoveries({"includeResolved": True})
    assert [item["id"] for item in all_recoveries["recoveries"]] == ["resolved", "active"]


def test_interrupted_recovery_preview_forwards_bound_execution_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway = _gateway(Path(tempfile.mkdtemp()))
    service = gateway.checkpoint_recovery
    recovery = {
        "id": "recovery-preview-target",
        "checkpointId": "checkpoint-preview-target",
        "projectRoot": "D:/Projects/Bound",
        "status": "needs_recovery",
    }
    target = {
        "schema": "vrcforge.execution_target.v1",
        "scope": "project",
        "project": {"root": recovery["projectRoot"], "projectId": "project-id"},
        "editor": {
            "unityPid": 123,
            "processStartTime": "start",
            "coreInstanceId": "core-id",
        },
    }
    captured: list[dict[str, object]] = []

    monkeypatch.setattr(
        AgentCheckpointRecoveryService,
        "_select_apply_recovery",
        lambda _self, _params, include_resolved=False: recovery,
    )

    def preview_restore(params: dict[str, object]) -> dict[str, object]:
        captured.append(params)
        return {"ok": True, "currentStateDigest": "a" * 64, "changedFiles": []}

    monkeypatch.setattr(
        AgentCheckpointRecoveryService,
        "preview_restore_checkpoint",
        lambda _self, params: preview_restore(params),
    )
    preview = service.preview_interrupted_apply_recovery(
        {
            "recoveryId": recovery["id"],
            "projectPath": recovery["projectRoot"],
            "executionTarget": target,
        }
    )

    assert preview["ok"] is True
    assert captured == [
        {
            "checkpointId": recovery["checkpointId"],
            "projectPath": recovery["projectRoot"],
            "executionTarget": target,
        }
    ]


class _TrackingLock:
    def __init__(self, name: str, events: list[str]) -> None:
        self._lock = threading.RLock()
        self._name = name
        self._events = events
        self.depth = 0

    def __enter__(self) -> object:
        self._lock.acquire()
        self.depth += 1
        self._events.append(f"{self._name}:enter")
        return self

    def __exit__(self, *_args: object) -> None:
        self._events.append(f"{self._name}:exit")
        self.depth -= 1
        self._lock.release()


def _preview_local_state_changes(
    gateway: AgentGateway,
    checkpoint: dict[str, object],
) -> str:
    preview = gateway.checkpoint_recovery.preview_restore_checkpoint(
        {"checkpointId": str(checkpoint["id"])}
    )
    assert preview["ok"] is True
    assert "currentStateDigest" not in preview
    return preview["changedFiles"]


def _preview_local_state_changes_direct(
    gateway: AgentGateway,
    checkpoint: dict[str, object],
) -> str:
    preview = gateway.checkpoint_recovery._preview_local_state_checkpoint(checkpoint)
    assert preview["ok"] is True
    assert "currentStateDigest" not in preview
    return preview["changedFiles"]


def _register_checkpoint_restore_handler(gateway: AgentGateway) -> None:
    gateway.approval_transactions.register_write_handler(
        "vrcforge_restore_checkpoint",
        "Restore a frozen checkpoint state.",
        "high",
        gateway.checkpoint_recovery.restore_checkpoint,
    )


def _class_definition(path: Path, class_name: str) -> ast.ClassDef:
    tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    return next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == class_name
    )


def test_checkpoint_recovery_service_owns_no_second_runtime_or_lock() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        gateway = _gateway(Path(temp_dir))
        service = gateway.checkpoint_recovery

        assert isinstance(service, AgentCheckpointRecoveryService)
        assert not hasattr(service, "_host")
        assert "__getattr__" not in AgentCheckpointRecoveryService.__dict__
        assert service._ports.state.checkpoint_storage_lock is gateway._checkpoint_storage_lock
        assert service._ports.state.skill_package_write_lock is gateway._skill_package_write_lock
        assert service._ports.skills.write_lock is gateway.skills.write_lock


def test_local_state_checkpoint_uses_package_then_exact_user_lock() -> None:
    events: list[str] = []

    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        package_lock = _TrackingLock("package", events)
        user_lock = _TrackingLock("user", events)
        gateway = AgentGateway(
            root / "config" / "agent_gateway.json",
            root / "audit",
            skill_package_write_lock=package_lock,
        )
        _bind_transaction_test_locks(gateway, user_lock=user_lock)
        skill_file = gateway.skills.user_skills_dir / "sample" / "SKILL.md"
        skill_file.parent.mkdir(parents=True)
        skill_file.write_text("sample\n", encoding="utf-8")

        checkpoint = gateway.checkpoint_recovery._create_local_state_checkpoint({"id": "lock-order"})
        assert checkpoint["ok"] is True
        assert events[:4] == [
            "package:enter",
            "user:enter",
            "user:exit",
            "package:exit",
        ]

        events.clear()
        preview = gateway.checkpoint_recovery._preview_local_state_checkpoint(checkpoint)
        assert preview["ok"] is True
        assert "currentStateDigest" not in preview
        assert events == [
            "package:enter",
            "user:enter",
            "user:exit",
            "package:exit",
        ]

        events.clear()
        assert gateway.checkpoint_recovery._restore_local_state_checkpoint(checkpoint)["ok"] is True
        assert events == [
            "package:enter",
            "user:enter",
            "user:exit",
            "package:exit",
        ]


def test_local_state_approved_write_holds_storage_package_and_user_locks_through_handler() -> None:
    events: list[str] = []
    handler_lock_depths: list[tuple[int, int, int]] = []

    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        storage_lock = _TrackingLock("storage", events)
        package_lock = _TrackingLock("package", events)
        user_lock = _TrackingLock("user", events)
        gateway = AgentGateway(
            root / "config" / "agent_gateway.json",
            root / "audit",
            skill_package_write_lock=package_lock,
        )
        _bind_transaction_test_locks(
            gateway,
            storage_lock=storage_lock,
            user_lock=user_lock,
        )

        def approved_handler(_arguments: dict[str, object]) -> dict[str, object]:
            events.append("handler")
            handler_lock_depths.append(
                (storage_lock.depth, package_lock.depth, user_lock.depth)
            )
            return {"ok": True, "changed": False}

        gateway.approval_transactions.register_write_handler(
            "vrcforge_import_skill_package",
            "Import an isolated skill package fixture.",
            "medium",
            approved_handler,
        )
        request = gateway.approval_transactions.create_apply_request(
            {
                "target_tool": "vrcforge_import_skill_package",
                "arguments": {"packagePath": "fixture.vsk"},
            }
        )
        gateway.approval_transactions.approve(request["approval"]["id"])

        applied = gateway.approval_transactions.apply_approved(
            {"approval_id": request["approval"]["id"]}
        )

        assert applied["status"] == "pending"
        assert applied["checkpoint"]["strategy"] == "local_state_archive"
        assert handler_lock_depths == [(1, 1, 1)]
        assert events[:3] == ["storage:enter", "package:enter", "user:enter"]
        assert events[-3:] == ["user:exit", "package:exit", "storage:exit"]
        assert storage_lock.depth == package_lock.depth == user_lock.depth == 0


def test_local_state_approved_write_without_shared_package_lock_fails_closed() -> None:
    handler_calls: list[dict[str, object]] = []

    with tempfile.TemporaryDirectory() as temp_dir:
        gateway = _gateway(Path(temp_dir))
        gateway.approval_transactions.register_write_handler(
            "vrcforge_import_skill_package",
            "Import an isolated skill package fixture.",
            "medium",
            lambda arguments: handler_calls.append(arguments) or {"ok": True},
        )
        request = gateway.approval_transactions.create_apply_request(
            {
                "target_tool": "vrcforge_import_skill_package",
                "arguments": {"packagePath": "fixture.vsk"},
            }
        )
        gateway.approval_transactions.approve(request["approval"]["id"])

        applied = gateway.approval_transactions.apply_approved(
            {"approval_id": request["approval"]["id"]}
        )

        assert applied["status"] == "not_executed"
        assert applied["writeFailure"]["mutationStarted"] is False
        assert (
            applied["error"]
            == "Local-state approved writes require the shared skill-package lock."
        )
        assert handler_calls == []
        assert "checkpoint" not in applied


def test_local_state_checkpoint_rejects_linked_root_and_nested_path_before_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        gateway = _gateway(root)
        skill_file = gateway.skills.user_skills_dir / "sample" / "SKILL.md"
        skill_file.parent.mkdir(parents=True)
        skill_file.write_text("before\n", encoding="utf-8")
        checkpoint = gateway.checkpoint_recovery._create_local_state_checkpoint({"id": "safe-state"})
        assert checkpoint["ok"] is True
        skill_file.write_text("after\n", encoding="utf-8")

        real_link_check = backend.approval.recovery._path_is_link_like
        linked_root = gateway.skills.user_skills_dir
        monkeypatch.setattr(
            backend.approval.recovery,
            "_path_is_link_like",
            lambda path, _linked_root=linked_root, _real_link_check=real_link_check: (
                Path(path) == _linked_root or _real_link_check(path)
            ),
        )

        preview = gateway.checkpoint_recovery._preview_local_state_checkpoint(checkpoint)
        restored = gateway.checkpoint_recovery._restore_local_state_checkpoint(checkpoint)
        blocked = gateway.checkpoint_recovery._create_local_state_checkpoint({"id": "linked-state"})

        assert preview["ok"] is False
        assert restored["ok"] is False
        assert blocked["ok"] is False
        assert "regular directory" in restored["error"]
        assert skill_file.read_text(encoding="utf-8") == "after\n"

    monkeypatch.setattr(backend.approval.recovery, "_path_is_link_like", real_link_check)
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        monkeypatch.setenv("VRCFORGE_USER_DATA_DIR", str(root / "user-data"))
        gateway = _gateway(root)
        nested = gateway.skills.user_skills_dir / "linked-child"
        nested.mkdir(parents=True)
        (nested / "outside.txt").write_text("outside\n", encoding="utf-8")
        real_link_check = backend.approval.recovery._path_is_link_like
        monkeypatch.setattr(
            backend.approval.recovery,
            "_path_is_link_like",
            lambda path, _nested=nested, _real_link_check=real_link_check: (
                Path(path) == _nested or _real_link_check(path)
            ),
        )

        blocked = gateway.checkpoint_recovery._create_local_state_checkpoint({"id": "nested-link"})

        assert blocked["ok"] is False
        assert "linked local state path" in blocked["error"]


def test_corrupt_local_state_archive_does_not_change_live_roots() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        gateway, checkpoint, roots, live = _local_state_restore_fixture(
            Path(temp_dir),
            "corrupt-archive",
        )
        archive_path = Path(str(checkpoint["archivePath"]))
        archive_bytes = bytearray(archive_path.read_bytes())
        with zipfile.ZipFile(archive_path, "r") as archive:
            member = next(info for info in archive.infolist() if not info.is_dir())
        _preview_local_state_changes_direct(gateway, checkpoint)
        header_offset = member.header_offset
        name_size = int.from_bytes(archive_bytes[header_offset + 26 : header_offset + 28], "little")
        extra_size = int.from_bytes(archive_bytes[header_offset + 28 : header_offset + 30], "little")
        payload_offset = header_offset + 30 + name_size + extra_size
        archive_bytes[payload_offset] ^= 0xFF
        archive_path.write_bytes(archive_bytes)

        result = gateway.checkpoint_recovery._restore_local_state_checkpoint(checkpoint)

        assert result["ok"] is False
        assert "restore failed" in str(result["error"]).lower()
        assert {scope: _tree_bytes(path) for scope, path in roots.items()} == live
        assert _restore_workspaces(roots) == []


def test_local_state_staging_failure_does_not_change_live_roots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        gateway, checkpoint, roots, live = _local_state_restore_fixture(
            Path(temp_dir),
            "stage-failure",
        )
        _preview_local_state_changes_direct(gateway, checkpoint)

        copy_stream = backend.approval.recovery.shutil.copyfileobj
        def fail_stage_copy(source: object, destination: object, *args, **kwargs: object) -> None:
            if not isinstance(source, zipfile.ZipExtFile):
                return copy_stream(source, destination, *args, **kwargs)
            destination.write(source.read(1))
            raise OSError("injected local state staging failure")

        monkeypatch.setattr(
            backend.approval.recovery.shutil,
            "copyfileobj",
            fail_stage_copy,
        )

        result = gateway.checkpoint_recovery._restore_local_state_checkpoint(checkpoint)

        assert result["ok"] is False
        assert "injected local state staging failure" in str(result["error"])
        assert {scope: _tree_bytes(path) for scope, path in roots.items()} == live
        assert _restore_workspaces(roots) == []


def test_local_state_restore_publishes_both_staged_roots_and_cleans_workspaces() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        gateway, checkpoint, roots, _live = _local_state_restore_fixture(
            Path(temp_dir),
            "successful-two-root-restore",
        )
        _preview_local_state_changes_direct(gateway, checkpoint)

        result = gateway.checkpoint_recovery._restore_local_state_checkpoint(checkpoint)

        assert result["ok"] is True
        assert _tree_bytes(roots["skill-packages"]) == {
            "sample/installed.json": b'{"version": "checkpoint"}\n',
        }
        assert _tree_bytes(roots["skills"]) == {
            "sample/SKILL.md": b"checkpoint skill\n",
        }
        assert _restore_workspaces(roots) == []


def test_second_local_state_root_publish_failure_rolls_back_both_roots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        gateway, checkpoint, roots, live = _local_state_restore_fixture(
            Path(temp_dir),
            "second-publish-failure",
        )
        _preview_local_state_changes_direct(gateway, checkpoint)
        real_replace = backend.approval.recovery.os.replace

        def fail_second_publish(source: os.PathLike[str], destination: os.PathLike[str]) -> None:
            source_path = Path(source)
            destination_path = Path(destination)
            if (
                destination_path == roots["skills"]
                and source_path.name.endswith(".staged")
            ):
                raise OSError("injected second local state publish failure")
            real_replace(source, destination)

        monkeypatch.setattr(backend.approval.recovery.os, "replace", fail_second_publish)

        result = gateway.checkpoint_recovery._restore_local_state_checkpoint(checkpoint)

        assert result["ok"] is False
        assert "injected second local state publish failure" in str(result["error"])
        assert {scope: _tree_bytes(path) for scope, path in roots.items()} == live
        assert _restore_workspaces(roots) == []


def test_local_state_rollback_failure_preserves_named_backup_recovery_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        gateway, checkpoint, roots, live = _local_state_restore_fixture(
            Path(temp_dir),
            "rollback-failure",
        )
        _preview_local_state_changes_direct(gateway, checkpoint)
        real_replace = backend.approval.recovery.os.replace
        publish_failed = False

        def fail_publish_and_first_rollback(
            source: os.PathLike[str],
            destination: os.PathLike[str],
        ) -> None:
            nonlocal publish_failed
            source_path = Path(source)
            destination_path = Path(destination)
            if (
                destination_path == roots["skills"]
                and source_path.name.endswith(".staged")
            ):
                publish_failed = True
                raise OSError("injected second local state publish failure")
            if (
                publish_failed
                and destination_path == roots["skill-packages"]
                and source_path.name.endswith(".backup")
            ):
                raise OSError("injected local state rollback failure")
            real_replace(source, destination)

        monkeypatch.setattr(
            backend.approval.recovery.os,
            "replace",
            fail_publish_and_first_rollback,
        )

        result = gateway.checkpoint_recovery._restore_local_state_checkpoint(checkpoint)

        assert result["ok"] is False
        assert "recovery data remains at" in str(result["error"])
        recovery_paths = [Path(path) for path in result["recoveryPaths"]]
        assert len(recovery_paths) == 1
        assert recovery_paths[0].name.endswith(".backup")
        assert recovery_paths[0].is_dir()
        assert _tree_bytes(recovery_paths[0]) == live["skill-packages"]
        assert not roots["skill-packages"].exists()
        assert _tree_bytes(roots["skills"]) == live["skills"]
        assert _restore_workspaces(roots) == recovery_paths


def test_local_state_preview_and_backup_cover_live_files_and_empty_directories(tmp_path):
    gateway = _gateway(tmp_path)
    checkpoint = _create_persisted_local_state_checkpoint(gateway, "tree-components")
    service = gateway.checkpoint_recovery
    root = service._local_state_checkpoint_roots()["skill-packages"]
    assert not _preview_local_state_changes(gateway, checkpoint)
    root.mkdir(parents=True)
    (root / "empty-directory").mkdir()
    state_file = root / "same-size.bin"
    state_file.write_bytes(b"aa")
    assert "A\tskill-packages/same-size.bin" in _preview_local_state_changes(gateway, checkpoint)
    state_file.write_bytes(b"bb")
    state_file.rename(root / "renamed.bin")
    (root / "renamed.bin").write_bytes(b"longer")
    assert "A\tskill-packages/renamed.bin" in _preview_local_state_changes(gateway, checkpoint)
    result = service.restore_checkpoint({"checkpointId": checkpoint["id"]})
    assert result["ok"], result
    with zipfile.ZipFile(result["safetyBackup"]["archivePath"]) as archive:
        assert archive.read("skill-packages/renamed.bin") == b"longer"
        assert "skill-packages/empty-directory/" in archive.namelist()


def test_local_state_checkpoint_restores_empty_directories_exactly() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        gateway = _gateway(Path(temp_dir))
        roots = gateway.checkpoint_recovery._local_state_checkpoint_roots()
        empty_directory = roots["skills"] / "empty-skill" / "support"
        empty_directory.mkdir(parents=True)
        checkpoint = _create_persisted_local_state_checkpoint(
            gateway,
            "empty-directory-restore",
        )
        assert checkpoint["ok"] is True

        empty_directory.rmdir()
        empty_directory.parent.rmdir()
        _preview_local_state_changes_direct(gateway, checkpoint)
        result = gateway.checkpoint_recovery._restore_local_state_checkpoint(checkpoint)

        assert result["ok"] is True
        assert empty_directory.is_dir()
        assert _restore_workspaces(roots) == []


def test_manual_local_restore_keeps_recent_files_in_restorable_checkpoint(tmp_path):
    gateway, checkpoint, roots, _ = _local_state_restore_fixture(tmp_path, "pre-restore-copy")
    service = gateway.checkpoint_recovery
    assert service.preview_restore_checkpoint({"checkpointId": checkpoint["id"]})["ok"]
    for scope, root in roots.items():
        (root / "recent.txt").write_bytes(scope.encode())
    before = {scope: _tree_bytes(root) for scope, root in roots.items()}
    restored = service.restore_checkpoint({"checkpointId": checkpoint["id"]})
    assert restored["ok"], restored.get("error")
    backup = restored["safetyBackup"]
    assert backup["safetyBackupForCheckpointId"] == checkpoint["id"]
    assert all(not (root / "recent.txt").exists() for root in roots.values())
    recovered = service.restore_checkpoint({"checkpointId": backup["id"]})
    assert recovered["ok"], recovered.get("error")
    assert {scope: _tree_bytes(root) for scope, root in roots.items()} == before


@pytest.mark.parametrize(
    "supplied_digest",
    [None, "0" * 63, "g" * 64],
    ids=["missing", "wrong-length", "non-hex"],
)
def test_local_restore_with_missing_or_old_digest_preserves_pre_restore_bytes(
    supplied_digest: str | None,
) -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        gateway, checkpoint, roots, live = _local_state_restore_fixture(
            Path(temp_dir),
            f"invalid-digest-{supplied_digest is None}",
        )
        params: dict[str, object] = {
            "checkpointId": checkpoint["id"],
            "preview": False,
        }
        if supplied_digest is not None:
            params["currentStateDigest"] = supplied_digest

        result = gateway.checkpoint_recovery.restore_checkpoint(params)

        assert result["ok"] is True, result
        with zipfile.ZipFile(result["safetyBackup"]["archivePath"]) as backup:
            assert {name: backup.read(name) for name in backup.namelist() if not name.endswith("/")} == {
                scope + "/" + name: data for scope, files in live.items() for name, data in files.items()}
        assert _restore_workspaces(roots) == []


@pytest.mark.parametrize("changed_scope", ["skill-packages", "skills"])
@pytest.mark.parametrize("drift", ["add", "replace", "in-place"])
def test_local_state_approved_restore_preserves_each_root_change_after_preview(
    changed_scope: str, drift: str, monkeypatch,
) -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        gateway, checkpoint, roots, _live = _local_state_restore_fixture(
            Path(temp_dir),
            f"approval-drift-{changed_scope}",
        )
        _register_checkpoint_restore_handler(gateway)
        _preview_local_state_changes(gateway, checkpoint)
        request = gateway.approval_transactions.create_apply_request(
            {
                "target_tool": "vrcforge_restore_checkpoint",
                "arguments": {
                    "checkpointId": checkpoint["id"],
                    "preview": False,
                },
            }
        )
        assert "currentStateDigest" not in request["approval"]["arguments"]
        gateway.approval_transactions.approve(request["approval"]["id"])
        if drift == "add":
            drift_file = roots[changed_scope] / "approval-drift.bin"
            drift_file.write_bytes(f"changed {changed_scope}".encode("utf-8"))
        else:
            drift_file = roots[changed_scope] / "sample" / "live-only.bin"
            before = drift_file.stat()
            edited = drift_file if drift == "in-place" else Path(temp_dir) / "replacement.bin"
            edited.write_bytes(b"X" * before.st_size)
            os.utime(edited, ns=(before.st_atime_ns, before.st_mtime_ns))
            if drift == "replace":
                edited.replace(drift_file)
        drifted = {scope: _tree_bytes(path) for scope, path in roots.items()}
        applied = gateway.approval_transactions.apply_approved(
            {"approval_id": request["approval"]["id"]}
        )

        result = applied["result"]
        assert result["ok"] is True, result
        assert result["safetyBackup"]["safetyBackupForCheckpointId"] == checkpoint["id"]
        with zipfile.ZipFile(result["safetyBackup"]["archivePath"]) as backup:
            assert {name: backup.read(name) for name in backup.namelist() if not name.endswith("/")} == {
                scope + "/" + name: data for scope, files in drifted.items() for name, data in files.items()}
        assert _restore_workspaces(roots) == []


@pytest.mark.parametrize("restart", [False, True])
def test_local_state_restore_with_matching_preview_digest_restores_checkpoint(monkeypatch, restart) -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        gateway, checkpoint, roots, _live = _local_state_restore_fixture(
            Path(temp_dir),
            "matching-preview-digest",
        )
        live_reads = Counter()
        open_path = Path.open

        def track_live_reads(path, mode="r", *args, **kwargs):
            if mode == "rb" and any(path.is_relative_to(root) for root in roots.values()):
                live_reads[path] += 1
            return open_path(path, mode, *args, **kwargs)

        live_paths = {path for root in roots.values() for path in root.rglob("*") if path.is_file()}
        monkeypatch.setattr(Path, "open", track_live_reads)
        _preview_local_state_changes(gateway, checkpoint)
        assert live_reads == Counter(dict.fromkeys(live_paths, 1))
        live_reads.clear()
        if restart:
            gateway = _gateway(Path(temp_dir))

        result = gateway.checkpoint_recovery.restore_checkpoint(
            {
                "checkpointId": checkpoint["id"],
                "preview": False,
            }
        )

        assert result["ok"] is True
        assert result["safetyBackup"]["safetyBackupForCheckpointId"] == checkpoint["id"]
        assert live_reads == Counter()
        assert _tree_bytes(roots["skill-packages"]) == {
            "sample/installed.json": b'{"version": "checkpoint"}\n',
        }
        assert _tree_bytes(roots["skills"]) == {
            "sample/SKILL.md": b"checkpoint skill\n",
        }
        assert _restore_workspaces(roots) == []


def test_checkpoint_recovery_internal_calls_stay_inside_the_owner() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        gateway = _gateway(Path(temp_dir))
        with gateway._checkpoint_storage_lock:
            expected = gateway.checkpoint_recovery._list_checkpoints_locked(None)
        assert gateway.checkpoint_recovery.list_checkpoints() == expected


def test_checkpoint_recovery_hooks_remain_late_bound_after_construction() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        gateway = _gateway(Path(temp_dir))

        def prepare(_project_root: Path) -> dict[str, str]:
            return {"status": "prepared"}

        def reload(_project_root: Path, _prepared: dict[str, object]) -> dict[str, str]:
            return {"status": "reloaded"}

        gateway.checkpoint_recovery.checkpoint_restore_prepare_handler = prepare
        gateway.checkpoint_recovery.checkpoint_restore_handler = reload

        assert gateway.checkpoint_recovery.checkpoint_restore_prepare_handler is prepare
        assert gateway.checkpoint_recovery.checkpoint_restore_handler is reload


def test_checkpoint_recovery_owner_retires_gateway_facades_and_impl_names() -> None:
    gateway_class = _class_definition(REPO_ROOT / "backend/host/gateway.py", "AgentGateway")
    service_class = _class_definition(
        REPO_ROOT / "backend/approval/recovery.py",
        "AgentCheckpointRecoveryService",
    )
    gateway_methods = {
        node.name: node
        for node in gateway_class.body
        if isinstance(node, ast.FunctionDef)
    }
    owner_methods = {
        node.name: node
        for node in service_class.body
        if isinstance(node, ast.FunctionDef)
    }
    representative_owner_methods = {
        "list_checkpoints", "inspect_checkpoint_storage", "repair_checkpoint_storage",
        "prune_checkpoint_archives", "list_interrupted_apply_recoveries",
        "resolve_interrupted_apply_recovery", "list_adjustment_checkpoints",
        "preview_restore_checkpoint", "restore_checkpoint", "_create_archive_checkpoint",
        "_create_local_state_checkpoint", "_restore_local_state_checkpoint",
        "_append_checkpoint", "_active_apply_recoveries",
    }

    assert representative_owner_methods <= owner_methods.keys()
    assert representative_owner_methods.isdisjoint(gateway_methods)
    assert all(not name.startswith("_impl_") for name in owner_methods)


def test_agent_gateway_facade_respects_the_monotonic_1_5_size_budget(tmp_path) -> None:
    gateway = _gateway(tmp_path)
    service = gateway.checkpoint_recovery
    assert type(service) is AgentCheckpointRecoveryService
    assert service is gateway.checkpoint_recovery
    assert not hasattr(gateway, "restore_checkpoint")
    assert service.restore_checkpoint.__self__ is service


def test_checkpoint_preview_then_restore_with_approved_arguments(tmp_path, monkeypatch):
    monkeypatch.setenv("VRCFORGE_USER_DATA_DIR", str(tmp_path / "user-data"))
    gateway, point, roots, before = _local_state_restore_fixture(tmp_path, "no-second-confirm")
    service = gateway.checkpoint_recovery
    args = {"checkpointId": point["id"]}
    initial = {scope: _tree_bytes(path) for scope, path in roots.items()}
    preview = service.restore_checkpoint({**args, "preview": True})
    assert preview["ok"] is True, preview
    assert {scope: _tree_bytes(path) for scope, path in roots.items()} == initial
    _preview_local_state_changes_direct(gateway, point)
    result = service.restore_checkpoint({**args, "preview": False})
    assert result["ok"] is True, result
    assert {scope: _tree_bytes(path) for scope, path in roots.items()} != initial

def test_checkpoint_archive_for_another_project_and_list_run_during_capture(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    gateway = _gateway(tmp_path)
    roots = [tmp_path / label for label in ("project-one", "project-two")]
    for root in roots:
        (root / "Assets").mkdir(parents=True)
        (root / "Assets" / "sample.txt").write_text(root.name, encoding="utf-8")
        (root / "Packages").mkdir()
        (root / "ProjectSettings").mkdir()
        (root / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 2022.3.22f1")
    entered = threading.Event()
    release = threading.Event()
    sync_started = threading.Event()
    sync_release = threading.Event()
    first_thread = None
    archive_write = SnapshotArchive.add_file
    fsync = backend.approval.recovery.flush_and_fsync

    def pause_first_archive(archive, filename, *args, **kwargs):
        nonlocal first_thread
        if Path(filename).is_relative_to(roots[0]):
            first_thread = threading.get_ident()
            entered.set()
            assert release.wait(timeout=15)
        return archive_write(archive, filename, *args, **kwargs)

    def pause_first_checkpoint_commit(handle):
        if threading.get_ident() == first_thread and Path(handle.name).name == "checkpoints.jsonl":
            sync_started.set()
            assert sync_release.wait(timeout=15)
        return fsync(handle)

    monkeypatch.setattr(SnapshotArchive, "add_file", pause_first_archive)
    monkeypatch.setattr(backend.approval.recovery, "flush_and_fsync", pause_first_checkpoint_commit)
    create = gateway.approval_transactions.create_manual_project_checkpoint
    with ThreadPoolExecutor(max_workers=3) as workers:
        creating_first = workers.submit(create, {"projectPath": str(roots[0])})
        try:
            assert entered.wait(timeout=5)
            creating_second = workers.submit(create, {"projectPath": str(roots[1])})
            second = creating_second.result(timeout=3)
            assert second["ok"] is True
            release.set()
            assert sync_started.wait(timeout=5)
            publishing_second = workers.submit(create, {"projectPath": str(roots[1])})
            listing_second = workers.submit(gateway.checkpoint_recovery.list_checkpoints, {"projectRoot": str(roots[1])})
            listed = listing_second.result(timeout=3)["checkpoints"]
            assert any(entry["id"] == second["id"] for entry in listed)
            assert publishing_second.result(timeout=3)["ok"] is True
        finally:
            release.set()
            sync_release.set()
        assert creating_first.result(timeout=5)["ok"] is True
