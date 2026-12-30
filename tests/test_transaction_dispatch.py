"""Exercise real approval, checkpoint, dispatch and restart with a simulated Core."""
import json
import os
from pathlib import Path
import subprocess
import sys
from time import perf_counter

import pytest

from approved_unity_execution import current_approved_unity_execution
from backend.approval import recovery, transaction_recovery as groups, transactions
from backend.tools.contracts import AgentGatewayError
from backend.unity import scene_authoring, transaction
from backend.unity.transaction_contract import CORE, NAME
from backend.workspace import processes
from tests.test_batch_writes import group, transaction_service
from tests.test_mcp_write_transaction_contract import _gateway
from unity_mcp_core_client import UnityMcpCoreClient


def _run(state, patch, lane, fault, folder):
    gateway, owner = state["gateway"], state["owner"]
    path = gateway.checkpoint_recovery.apply_recovery_log_path
    if fault in {"single", "wrong_project"}:
        state["args"]["steps"] = state["args"]["steps"][:1]
        state["context"].pop("_batchWrites")
        preview = transaction.asset_previews._invoke_authoritative_unity_preview

        def legacy(*args):
            card = preview(*args)
            del card["scope"]["memory"]
            del card["scope"]["project"]
            if fault == "wrong_project":
                card["scope"]["project"] = str(folder / "other")
                (folder / "fault").write_text(fault)
            return card

        patch.setattr(transaction.asset_previews, "_invoke_authoritative_unity_preview", legacy)

    config = gateway.external_config.ensure_config()
    config.execution_mode = "roslyn_full_auto"
    config.auto_checkpoints_enabled = True
    gateway.external_config.save_config(config)
    if lane == "external":
        prepared = owner.prepare_external_mcp_write(NAME, state["args"])
        execute = lambda: owner.execute_prepared_external_mcp_write(prepared)
    else:
        execute = state["run"]

    def fail(*args, **kwargs):
        (folder / "fault").write_text(fault)
        raise OSError("dispatch test " + fault)

    handler = owner.registered_write_handler(NAME)
    if fault == "verification":
        patch.setattr(handler, "verification_prepare_handler", fail)
    if fault == "plan":
        patch.setattr(transactions, "validate_approved_unity_execution_plan", fail)
    if fault == "identity":
        patch.setattr(groups, "load_unity_mcp_core_connection", fail)
    original_open = Path.open
    original_sync = recovery.flush_and_fsync
    fsync = os.fsync
    invoke = scene_authoring._invoke
    counts = {"append": 0, "fsync": 0, "dispatch": 0}
    project_key = owner._project_lock_key(state["project"])

    def open_file(file, mode="r", *args, **kwargs):
        if file != path or "a" not in mode:
            return original_open(file, mode, *args, **kwargs)
        if not counts["dispatch"]:
            assert owner._project_write_locks[project_key].locked()
        if fault == "before":
            os._exit(23)
        if fault == "open":
            fail()
        handle = original_open(file, mode, *args, **kwargs)
        write = handle.write

        def record(line):
            if fault == "partial":
                write(line[:45])
                handle.flush()
                os._exit(23)
            counts["append"] += 1
            return write(line)

        handle.write = record
        return handle

    def sync(handle):
        if Path(handle.name) != path:
            return original_sync(handle)

        def disk_sync(fd):
            if fd == handle.fileno():
                counts["fsync"] += 1
                if fault == "fsync":
                    fail()
            return fsync(fd)

        with patch.context() as sync_patch:
            sync_patch.setattr(os, "fsync", disk_sync)
            original_sync(handle)
        if fault == "registered":
            os._exit(23)

    def send(*args):
        assert owner._project_write_locks[project_key].locked()
        execution = current_approved_unity_execution()
        counts["dispatch"] += 1
        with (folder / "sent").open("a") as out:
            print(execution.diagnostic_context()["executionId"], file=out)
        if counts["dispatch"] == 1:
            (folder / "counts").write_text(json.dumps(counts))
        receipt = invoke(*args)
        if fault == "lost":
            (folder / "receipt").write_text(json.dumps(receipt))
            os._exit(23)
        return receipt

    patch.setattr(Path, "open", open_file)
    patch.setattr(recovery, "flush_and_fsync", sync)
    patch.setattr(scene_authoring, "_invoke", send)
    start = perf_counter()
    result = execute()
    print(lane, fault, "write_ms", round((perf_counter() - start) * 1000, 2), result.get("status"),
          result.get("error") if result.get("status") != "done" else "")
    return result


@pytest.mark.parametrize("lane", ["internal", "external"])
@pytest.mark.parametrize("fault", ["normal", "single", "wrong_project", "identity", "plan", "verification", "open", "fsync"])
def test_registration(group, monkeypatch, tmp_path, lane, fault):
    with monkeypatch.context() as patch:
        result = _run(group, patch, lane, fault, tmp_path)
    service = group["gateway"].checkpoint_recovery
    rows = list(service._iter_apply_recovery_entries())
    if fault in {"normal", "single"}:
        counts = json.loads((tmp_path / "counts").read_text())
        print(lane, fault, "before dispatch", counts)
        assert counts == {"append": 1, "fsync": 1, "dispatch": 1}
        assert result["status"] == "done" and len(group["apply"]) == 1
        assert not group["owner"]._ports.checkpoint.active_apply_recoveries()
        op = json.loads(service.apply_recovery_log_path.read_bytes().splitlines()[0])["transactionOperation"]
        assert op["executionId"] == (tmp_path / "sent").read_text().strip()
        if fault == "single":
            assert op["baselineMode"] == "checkpoint_only" and "memory" not in op["scope"]
        elif lane == "internal":
            assert op["sourceStepIds"] == {"x": "x", "y": "y"}
    else:
        assert (tmp_path / "fault").read_text() == fault
        assert not group["apply"] and not (tmp_path / "sent").exists()
        if fault != "fsync":
            assert not rows
            assert result["status"] == "not_executed"
            return
        assert len(service.apply_recovery_log_path.read_bytes().splitlines()) == 1
        _offline(tmp_path, monkeypatch)
        assert result["status"] == "not_executed"
        op = rows[0]["transactionOperation"]
    assert (op["coreInstanceId"], op["projectId"]) == ("first", "project")


@pytest.mark.parametrize("lane", ["internal", "external"])
@pytest.mark.parametrize("fault", ["plan", "fsync"])
def test_failed_registration_releases_full_archive_writer(group, monkeypatch, tmp_path, lane, fault):
    from backend.approval.snapshot_lifecycle import recovery_ids

    preview = transaction.asset_previews._invoke_authoritative_unity_preview

    def full_scope(*args):
        card = preview(*args)
        card["scope"]["saveCallbacksMayAffectOtherAssets"] = True
        return card

    monkeypatch.setattr(transaction.asset_previews, "_invoke_authoritative_unity_preview", full_scope)
    monkeypatch.setattr(transaction.checkpoint_io, "prepare_unity_checkpoint_sync",
                        lambda *a, **kw: {"ok": True, "saved": False})
    with monkeypatch.context() as patch:
        result = _run(group, patch, lane, fault, tmp_path)
    service = group["gateway"].checkpoint_recovery
    checkpoint, = service._read_checkpoint_entries(limit=None)
    cid = checkpoint["id"]
    assert result["status"] == "not_executed" and not group["apply"]
    assert checkpoint["status"] == "pending_operation" and Path(checkpoint["archivePath"]).is_file()
    assert not service.is_checkpoint_active(cid)
    assert (cid in recovery_ids(service, {cid: checkpoint})) is (fault == "fsync")


@pytest.mark.parametrize("lane", ["internal", "external"])
def test_explicit_group_requires_checkpoint(group, lane):
    owner, gateway = group["owner"], group["gateway"]
    group["context"].pop("_batchWrites")
    if lane == "internal":
        result = group["run"](enabled=False)
    else:
        config = gateway.external_config.ensure_config()
        config.execution_mode = "roslyn_full_auto"
        config.auto_checkpoints_enabled = False
        gateway.external_config.save_config(config)
        prepared = owner.prepare_external_mcp_write(NAME, group["args"])
        result = owner.execute_prepared_external_mcp_write(prepared)
    assert result["status"] == "not_executed"
    assert not group["apply"] and not group["checkpoint"]
    assert not owner._ports.checkpoint.active_apply_recoveries()


def _offline(folder, patch):
    def disconnected(*args, **kwargs):
        raise OSError("simulated offline")

    patch.setattr(UnityMcpCoreClient, "__init__", disconnected)
    start = perf_counter()
    gateway = _gateway(folder)
    owner = gateway.approval_transactions
    row, = owner._ports.checkpoint.active_apply_recoveries()
    op = row["transactionOperation"]
    assert op["executionId"] and op["executionId"] != row["executionId"] and op["terminal"] is False
    print("restart_read_ms", round((perf_counter() - start) * 1000, 2))
    start = perf_counter()
    restore = "vrcforge_restore_checkpoint", {"checkpointId": row["checkpointId"]}, row["projectRoot"]
    resolve = "vrcforge_resolve_interrupted_apply_recovery", {"recoveryId": row["id"]}, row["projectRoot"]
    ordinary = NAME, {}, row["projectRoot"]
    for occupancy in ("running", "unknown", "absent", "absent"):
        patch.setattr(processes, "project_editor_state", lambda root: occupancy)
        checked = owner.recheck_apply_recovery(row["id"], lambda _: pytest.fail("generic probe"))
        assert not checked["settled"]
        terminal = occupancy == "absent"
        assert checked["recovery"]["transactionOperation"]["terminal"] is terminal
        if terminal:
            assert checked["recheck"]["status"] == "interrupted_unknown"
            owner._check_transaction_conflict(*restore)
            owner._check_transaction_conflict(*resolve)
        for action in ([ordinary] if terminal else [ordinary, restore, resolve]):
            with pytest.raises(AgentGatewayError) as exc:
                owner._check_transaction_conflict(*action)
            assert exc.value.status_code == 409
    assert gateway.checkpoint_recovery.resolve_interrupted_apply_recovery(resolve[1])["ok"]
    assert not owner._ports.checkpoint.active_apply_recoveries()
    print("four_rechecks_and_close_ms", round((perf_counter() - start) * 1000, 2))


@pytest.mark.parametrize("lane", ["internal", "external"])
@pytest.mark.parametrize("fault", ["before", "partial", "registered", "lost"])
def test_crash(tmp_path, monkeypatch, lane, fault):
    tests = Path(__file__).resolve().parent
    child = subprocess.run([sys.executable, "-m", "tests.test_transaction_dispatch", str(tmp_path), lane, fault],
                           cwd=tests.parent, env={**os.environ, "PYTHONPATH": str(tests)},
                           timeout=45, capture_output=True, text=True)
    assert child.returncode == 23, (child.stdout, child.stderr)
    start = perf_counter()
    gateway = _gateway(tmp_path)
    service = gateway.checkpoint_recovery
    path = service.apply_recovery_log_path
    sent = tmp_path / "sent"
    assert sent.exists() is (fault == "lost")
    print(lane, fault, "exit", child.returncode, "dispatch", int(sent.exists()))
    if fault in {"before", "partial"}:
        assert not gateway.approval_transactions._ports.checkpoint.active_apply_recoveries()
        if fault == "partial":
            partial = path.read_bytes()
            assert partial and not partial.endswith(b"\n")
            service._append_apply_recovery_entry({"id": "next", "status": "done"})
            assert path.read_bytes().startswith(partial + b"\n")
            assert [r["id"] for r in service._iter_apply_recovery_entries()] == ["next"]
        return
    lines = path.read_bytes().splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    op = row["transactionOperation"]
    assert (op["coreInstanceId"], op["projectId"]) == ("first", "project")
    if fault == "registered":
        _offline(tmp_path, monkeypatch)
        return
    assert sent.read_text().splitlines() == [op["executionId"]]
    receipt = json.loads((tmp_path / "receipt").read_text())
    queries = []

    def recover(self, tool, *, execution_context, observation):
        queries.append((tool, execution_context))
        return {"structuredContent": {"success": True, "data": receipt}}

    monkeypatch.setattr(UnityMcpCoreClient, "__init__", lambda *args, **kwargs: None)
    monkeypatch.setattr(UnityMcpCoreClient, "core_info", lambda self: {
        "projectPath": row["projectRoot"], "projectId": "project", "instanceId": "first",
    })
    monkeypatch.setattr(UnityMcpCoreClient, "recover_write_operation", recover)
    checked = gateway.approval_transactions.recheck_apply_recovery(row["id"], lambda _: pytest.fail("generic probe"))
    assert checked["settled"] and checked["recovery"]["status"] == "done", checked["recheck"]
    assert queries == [(CORE, {"executionId": op["executionId"]})]
    assert sent.read_text().splitlines() == [op["executionId"]]
    print(lane, "lost restart_and_recheck_ms", round((perf_counter() - start) * 1000, 2))


@pytest.mark.parametrize("tail", [b'{"broken":"\xe4', b'{"broken":\r', b""])
def test_append_preserves_previous_unterminated_record_or_fragment(tmp_path, tail):
    service = _gateway(tmp_path).checkpoint_recovery
    service._append_apply_recovery_entry({"id": "previous", "status": "done"})
    path = service.apply_recovery_log_path
    prior = path.read_bytes()
    prefix = prior + tail if tail else prior.rstrip(b"\r\n")
    path.write_bytes(prefix)
    assert [r["id"] for r in service._iter_apply_recovery_entries()] == ["previous"]
    service._append_apply_recovery_entry({"id": "next", "status": "done"})
    assert path.read_bytes().startswith(prefix + b"\n")
    assert [r["id"] for r in service._iter_apply_recovery_entries()] == ["previous", "next"]


if __name__ == "__main__":
    folder = Path(sys.argv[1])
    with pytest.MonkeyPatch.context() as patch:
        state = group.__wrapped__(transaction_service.__wrapped__(folder, patch), patch)
        _run(state, patch, sys.argv[2], sys.argv[3], folder)
