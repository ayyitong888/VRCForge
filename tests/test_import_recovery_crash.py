"""Real journal/ledger crash boundaries with a local package and a simulated Core."""
from copy import deepcopy
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
from time import perf_counter
from types import SimpleNamespace

import pytest

from tests.test_unity_import_recovery import receipt


def _refresh(project, status):
    return {"tool": "vrc_refresh_asset_database", "job_id": "f" * 32, "status": status,
            "projectPath": str(project), "after": {"compile": {"captureComplete": True}}}


def _append(root, **event):
    with (root / "trace.jsonl").open("a", encoding="utf8") as out:
        print(json.dumps(event), file=out)


def _rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf8").splitlines()]


def _gateway(root):
    from backend.host.gateway import AgentGateway
    return AgentGateway(root / "config.json", root / "audit")


def _dispatch(root, stage, patch):
    from approved_unity_execution import current_approved_unity_execution
    from backend.common.values import McpResult, utc_now_iso
    from backend.host import composition
    import prepared_outfit_import_workflow_service as workflow
    from prepared_unity_execution import build_prepared_execution_plan
    from tests.test_prepared_outfit_import_writes import _approved, _prepare

    fixture = receipt.__wrapped__(root)
    project, terminal = fixture.project, fixture.status
    for marker in ("Packages", "ProjectSettings"):
        (project / marker).mkdir()
    assets = {p: p.read_bytes() for p in (project / "Assets").iterdir()}
    for path in assets:
        path.unlink()
    from outfit_import_planner import build_outfit_import_plan
    plan = build_outfit_import_plan(fixture.package, project_path=project)
    args = {"projectPath": str(project), "packagePath": str(fixture.package)}

    def invoke(settings, name, arguments, **kwargs):
        if name == "vrc_poll_job":
            assert arguments == {"job_id": "f" * 32}
            return McpResult(0, "", "", _refresh(project, "done"))
        if name == "vrc_get_compile_errors":
            return McpResult(0, "", "", {"isCompiling": False, "isUpdating": False})
        if "jobId" in arguments:
            assert arguments == {"jobId": terminal["jobId"]}
            _append(root, poll=arguments)
            return McpResult(0, "", "", terminal)
        current_approved_unity_execution().claim(name, arguments, project).complete()
        if name == "vrc_refresh_asset_database":
            if stage.startswith("refresh"):
                _append(root, refresh=name)
                return McpResult(0, "", "", _refresh(project, "queued"))
            return McpResult(0, "", "", {"ok": True})
        _append(root, submit=name)
        for path, content in assets.items():
            path.write_bytes(content)
        terminal.update(createdUtc=utc_now_iso(), startedForThisJob=True, mutationStarted=True)
        initial = {**arguments, "jobId": terminal["jobId"], "createdUtc": terminal["createdUtc"],
                   "ok": True, "pending": True, "status": "running", "mutationStarted": True,
                   "startedForThisJob": True, "committed": False, "commitState": "unknown"}
        # A real submit can omit source metadata that a later poll supplies.
        initial.pop("expectedSha256", None)
        initial.pop("expectedSize", None)
        terminal["completedUtc"] = utc_now_iso()
        (root / "terminal.json").write_text(json.dumps(terminal), encoding="utf8")
        return McpResult(0, "", "", initial)

    patch.setattr(composition, "load_dashboard_settings", lambda _: SimpleNamespace(unity_mcp_timeout_seconds=30, unity_project_path=str(project)))
    patch.setattr(composition, "invoke_unity_mcp", invoke)
    writer = workflow._journal_import_progress

    def progress(**fields):
        writer(**fields)
        if stage in fields or (stage == "internal" and "jobReceipt" in fields):
            os._exit(23)

    patch.setattr(workflow, "_journal_import_progress", progress)
    from backend.approval.recovery import AgentCheckpointRecoveryService
    append = AgentCheckpointRecoveryService._append_apply_recovery_entry

    def record(self, entry, **kwargs):
        result = append(self, entry, **kwargs)
        if stage == "write_pending" and entry.get("resolution") == stage:
            os._exit(23)
        return result

    patch.setattr(AgentCheckpointRecoveryService, "_append_apply_recovery_entry", record)
    gateway = _gateway(root)
    service = gateway.approval_transactions
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)

    handler = _approved(timeout_seconds=0 if stage == "write_pending" else 3, poll_seconds=0)
    if stage.startswith("refresh"):
        from backend.unity import import_jobs
        patch.setattr(import_jobs, "invoke_unity_mcp", invoke)
        if stage.startswith("refresh_timeout"):
            poll = import_jobs.poll_unity_async_job_sync
            patch.setattr(import_jobs, "poll_unity_async_job_sync",
                          lambda *args, label, **_: poll(*args, label=label, timeout_seconds=0))
        handler._ports = replace(handler._ports,
                                 refresh_assets=composition.PREPARED_OUTFIT_IMPORT_APPROVED_WRITE._ports.refresh_assets)
    tool = "vrcforge_import_outfit_package"
    service.register_write_handler(tool, "Import one package", "medium", handler.execute,
        requires_approved_execution_context=True, approved_execution_plan_builder=build_prepared_execution_plan,
        request_preparer=lambda args, preview: _prepare(root, plan, args),
        checkpoint_prepare_handler=lambda root, args: {"ok": True})
    start = perf_counter()
    if stage in {"internal", "refresh_timeout_internal"}:
        request = service.create_apply_request({"target_tool": tool, "arguments": args,
            "requires_explicit_approval": True,
            "task_context": {"sessionId": "session", "turnId": "turn", "actionId": "action", "tool": tool}})
        approval = request["approval"]["id"]
        service.approve(approval)
        result = service.apply_approved({"approval_id": approval})
    else:
        prepared = service.prepare_external_mcp_write(tool, args)
        result = service.execute_prepared_external_mcp_write(prepared)
    if stage.startswith("refresh_timeout"):
        record = _rows(root / "audit/apply-recoveries.jsonl")[-1]
        assert record["status"] == "partial" and record["writeFailure"]["committed"]
        return
    assert stage == "normal" and result["status"] == "done", result.get("error")
    _append(root, normal_ms=(perf_counter() - start) * 1000)


def _restart(root, mode, patch):
    from backend.approval.recovery import RecoveryReadback
    from backend.unity import job_status
    from backend.common.values import McpResult
    terminal = json.loads((root / "terminal.json").read_text(encoding="utf8"))
    job = terminal["jobId"]
    project = terminal["projectPath"]
    gateway = _gateway(root)
    service = gateway.approval_transactions
    probe = RecoveryReadback(gateway.audit, None, None)
    service.recovery_readback_probe = probe.probe_interrupted_apply_recovery_readback

    def read(settings, name, arguments, **kwargs):
        _append(root, query=arguments)
        assert name == "vrc_import_unitypackage" and arguments == {"jobId": job}
        if mode == "offline":
            from vrchat_blendshape_agent import UnityMcpError
            raise UnityMcpError("Editor disconnected")
        if mode == "unknown":
            payload = {"jobId": job, "status": "unknown", "ok": False}
        elif mode == "pending":
            payload = {"jobId": job, "pending": True, "status": "running", "projectPath": project}
        elif mode == "unavailable":
            payload = {"jobId": job, "status": "unavailable", "reason": "unitypackage_import_job_not_found"}
        else:
            payload = terminal
        return McpResult(0, "", "", payload)

    patch.setattr(job_status, "load_dashboard_settings", lambda _: object())
    patch.setattr(job_status, "invoke_unity_mcp", read)
    from backend.unity import import_jobs

    def refresh_status(params):
        _append(root, refreshQuery=params)
        assert params == {"projectPath": project, "jobId": "f" * 32}
        result = _refresh(project, "running" if mode == "refresh_pending" else "done")
        result["before"] = {"project_path": result.pop("projectPath")}
        if mode == "wrong_refresh":
            result["before"]["project_path"] += "-other"
        return import_jobs.normalize_refresh_asset_database_outcome(result)

    patch.setattr(import_jobs, "get_refresh_asset_database_status_sync", refresh_status)
    started = perf_counter()
    if mode == "manual":
        from backend.application.recoveries import recheck_interrupted_apply_recovery_sync
        recovery, = gateway.checkpoint_recovery._active_apply_recoveries()
        recheck_interrupted_apply_recovery_sync({"recoveryId": recovery["id"]}, approval_transactions=service,
            load_settings=None, read_archive=None, probe_import=probe.probe_interrupted_import_readback)
    elif mode == "refresh_callback":
        from backend.application.recoveries import get_refresh_asset_database_status_sync
        get_refresh_asset_database_status_sync({"projectPath": project, "jobId": "f" * 32}, approvals=service)
    elif mode == "callback":
        service.reconcile_unitypackage_import_recovery({"projectPath": project, "jobId": job}, terminal)
    else:
        service.reconcile_unsettled_apply_recoveries(project_root=project)
    elapsed = (perf_counter() - started) * 1000
    current = gateway.checkpoint_recovery._active_apply_recoveries()
    _append(root, phase=mode, elapsed_ms=elapsed, active=len(current),
            rows=len(_rows(root / "audit/apply-recoveries.jsonl")))


def _run(root, mode, expected=0):
    child = subprocess.run([sys.executable, "-m", "tests.test_import_recovery_crash", str(root), mode],
                           cwd=Path(__file__).resolve().parents[1], timeout=45)
    assert child.returncode == expected


@pytest.mark.parametrize("stage,first,last", [
    ("jobReceipt", "pending", "callback"),
    ("internal", "unavailable", "callback"),
    ("jobTerminal", "unavailable", "completed"),
    ("write_pending", "pending", "completed"),
    ("write_pending", "unknown", "completed"),
    ("jobReceipt", "offline", "completed"),
    ("jobTerminal", "pending", "manual"),
])
def test_restart_import(tmp_path, stage, first, last):
    root = tmp_path
    _run(root, stage, 23)
    path = root / "audit/apply-recoveries.jsonl"
    before = _rows(path)
    journal, = (root / "audit/import-operations").glob("*.json")
    operation = json.loads(journal.read_text(encoding="utf8"))
    assert ("jobTerminal" in operation) == (stage == "jobTerminal")
    if stage == "write_pending":
        assert before[-1]["resolution"] == stage and before[-1]["writeFailure"]
    else:
        assert before[-1]["status"] == "applying" and "jobId" not in before[-1]
    _run(root, first)
    observed = _rows(path)[-1]
    _run(root, last)
    assert observed.get("jobId") == operation["jobReceipt"]["jobId"]
    assert observed["autoReconcileStatus"] == ("unavailable" if first == "offline" else first)
    if stage == "write_pending" and first == "pending":
        assert observed["resultSummary"] == before[-1]["resultSummary"]
    elif first == "pending":
        assert observed["status"] == "pending"
    trace = _rows(root / "trace.jsonl")
    print(stage, trace)
    phases = [item for item in trace if "phase" in item]
    assert phases[0]["rows"] > len(before) and phases[0]["active"] == 1
    assert phases[1]["rows"] > phases[0]["rows"] and phases[1]["active"] == 0
    assert [item["submit"] for item in trace if "submit" in item] == ["vrc_import_unitypackage"]
    assert [item["query"] for item in trace if "query" in item] == [
        {"jobId": operation["jobReceipt"]["jobId"]}] * (1 if last == "callback" else 2)
    saved = _rows(path)[-1]
    assert saved["status"] == "partial" and saved["resolution"] == "verified_partial_import"
    assert saved["resultSummary"]["verified"] and saved["resultSummary"]["workflowComplete"] is False
    key = "originalApprovalStatus" if stage == "internal" else "originalOperationStatus"
    assert saved["resultSummary"][key] == before[-1]["status"]
    assert not any(e["event"] in {"external_mcp_write_failed", "external_mcp_write_completed"}
                   for e in _rows(root / "audit/approvals.jsonl"))


@pytest.mark.parametrize("stage,last", [("refreshJobId", "completed"), ("refreshTerminal", "callback"),
                                         ("refreshTerminal", "manual")])
def test_reconnect_uses_original_refresh_without_dispatching_again(tmp_path, stage, last):
    _run(tmp_path, stage, 23)
    if stage == "refreshJobId":
        _run(tmp_path, "wrong_refresh")
        assert _rows(tmp_path / "trace.jsonl")[-1]["active"] == 1
        _run(tmp_path, "refresh_pending")
        assert _rows(tmp_path / "trace.jsonl")[-1]["active"] == 1
    _run(tmp_path, last)
    trace = _rows(tmp_path / "trace.jsonl")
    assert sum("submit" in e for e in trace) == sum("refresh" in e for e in trace) == 1
    assert sum("refreshQuery" in e for e in trace) == (3 if stage == "refreshJobId" else 0)
    result = _rows(tmp_path / "audit/apply-recoveries.jsonl")[-1]
    assert result["status"] == "done" and result["readback"]["workflowComplete"] is True
    assert result["readback"]["refreshJobId"] == "f" * 32
    assert "asset_database_refresh" not in result["readback"]["remainingPostImportSteps"]


def test_normal_import_and_idle_maintenance(tmp_path):
    _run(tmp_path, "normal")
    _run(tmp_path, "idle")
    trace = _rows(tmp_path / "trace.jsonl")
    print("normal", trace)
    assert trace[-1]["active"] == 0 and not any("query" in item for item in trace)


@pytest.mark.parametrize("stage", ["jobReceipt", "write_pending"])
def test_callback_requires_unique_owner_before_first_poll(tmp_path, monkeypatch, stage):
    from backend.approval.recovery import RecoveryReadback
    from backend.unity import job_status

    _run(tmp_path, stage, 23)
    gateway = _gateway(tmp_path)
    service = gateway.approval_transactions
    readback = RecoveryReadback(gateway.audit, None, None)
    journal, = (tmp_path / "audit/import-operations").glob("*.json")
    operation = json.loads(journal.read_text(encoding="utf8"))
    status = json.loads((tmp_path / "terminal.json").read_text(encoding="utf8"))
    args = {"projectPath": status["projectPath"], "jobId": status["jobId"]}
    recovery, = gateway.checkpoint_recovery._active_apply_recoveries()
    audit = gateway.audit.path
    original = audit.read_bytes()
    owner = {"operationId": recovery["operationId"], "targetTool": recovery["targetTool"],
             "projectRoot": recovery["projectRoot"]}
    monkeypatch.setattr(job_status, "_read_unitypackage_import_status_sync",
                        lambda *_: pytest.fail("Queried a job without unique evidence"))
    cases = ["approval", "project", "instance", "source", "digest", "inventory", "index", "job", "start", "terminal",
             "no_receipt", "no_journal", "no_audit", "ambiguous_start", "completion", "duplicate_failure"]
    if stage == "write_pending":
        cases.extend(["missing_failure", "wrong_failure", "wrong_handler"])
    for case in cases:
        record = deepcopy(operation)
        if case == "approval":
            record["approvalId"] = "other"
        elif case == "project":
            record["jobReceipt"]["projectPath"] += "-other"
        elif case == "instance":
            record["preparedSeal"]["evidence"]["projectIdentity"]["project"]["inode"] += 1
        elif case == "digest":
            record["jobReceipt"]["expectedSha256"] = "0" * 64
        elif case == "source":
            record["jobReceipt"]["unityPackagePath"] += ".other"
        elif case == "inventory":
            record["jobReceipt"]["expectedAssetPaths"] = ["Assets/Another.prefab"]
        elif case == "index":
            record["activeImportIndex"] = False
        elif case == "job":
            record["jobReceipt"]["jobId"] = "bad-id"
        elif case == "start":
            record["jobReceipt"]["startedForThisJob"] = False
        elif case == "terminal":
            record["jobTerminal"] = {**status, "jobId": "b" * 32}
        elif case == "no_receipt":
            del record["jobReceipt"]
        elif case == "no_audit":
            audit.write_bytes(b"")
        elif case == "ambiguous_start":
            gateway.audit.append(next(e for e in _rows(audit) if e["event"] == "apply_recovery_started"))
        elif case == "completion":
            gateway.audit.append({"event": "external_mcp_write_completed", **owner})
        elif case == "duplicate_failure":
            for _ in range(2):
                gateway.audit.append({"event": "external_mcp_write_failed", **owner})
        elif case in {"missing_failure", "wrong_failure"}:
            failure = None if case == "missing_failure" else {**recovery["writeFailure"], "mutationStarted": False}
            gateway.checkpoint_recovery._append_apply_recovery_entry({"id": recovery["id"], "writeFailure": failure})
        elif case == "wrong_handler":
            record["handlerResult"]["unityJobState"]["jobId"] = "b" * 32
        if case == "no_journal":
            journal.unlink()
        else:
            journal.write_text(json.dumps(record), encoding="utf8")
        current, = gateway.checkpoint_recovery._active_apply_recoveries()
        assert readback.probe_interrupted_import_readback(current)["status"] == "unknown", case
        assert service.reconcile_unitypackage_import_recovery(args, status) == [], case
        assert gateway.checkpoint_recovery._active_apply_recoveries() == [current], case
        audit.write_bytes(original)
        if case in {"missing_failure", "wrong_failure"}:
            gateway.checkpoint_recovery._append_apply_recovery_entry(recovery)
    journal.write_text(json.dumps(operation), encoding="utf8")
    for conflict in ({"createdUtc": "2020-01-01T00:00:00Z"}, {"expectedSha256": "f" * 64},
                     {"expectedSize": 99999}, {"expectedSize": 99999, "expectedSha256": "f" * 64},
                     {"unityJobState": {"jobId": status["jobId"], "expectedSize": 99999}}):
        observed = {**status, **conflict}
        monkeypatch.setattr(job_status, "_read_unitypackage_import_status_sync", lambda _: observed)
        assert readback.probe_interrupted_import_readback(recovery)["status"] == "unknown", conflict
        assert service.reconcile_unitypackage_import_recovery(args, observed) == [], conflict
    status.pop("expectedSize")
    status.pop("expectedSha256")
    resolved, = service.reconcile_unitypackage_import_recovery(args, status)
    assert resolved["resolution"] == "verified_partial_import"
    assert service.reconcile_unitypackage_import_recovery(args, status) == []
    _run(tmp_path, "idle")
    assert _rows(tmp_path / "trace.jsonl")[-1]["active"] == 0


def test_conflicting_owner_is_not_polled_on_next_boot(tmp_path):
    _run(tmp_path, "write_pending", 23)
    journal, = (tmp_path / "audit/import-operations").glob("*.json")
    operation = json.loads(journal.read_text(encoding="utf8"))
    operation["handlerResult"]["unityJobState"]["jobId"] = "b" * 32
    journal.write_text(json.dumps(operation), encoding="utf8")
    _run(tmp_path, "completed")
    _run(tmp_path, "completed")
    trace = _rows(tmp_path / "trace.jsonl")
    assert [e["active"] for e in trace if "phase" in e] == [1, 1]
    assert not any("query" in e for e in trace)


@pytest.mark.parametrize("lane", ["internal", "external"])
@pytest.mark.parametrize("last", ["completed", "callback", "manual", "refresh_callback"])
def test_late_refresh_follows_only_its_own_job(tmp_path, lane, last):
    with pytest.MonkeyPatch.context() as patch:
        _dispatch(tmp_path, "refresh_timeout_" + lane, patch)
    ledger = tmp_path / "audit/apply-recoveries.jsonl"
    recorded = _rows(ledger)[-1]
    for mode in ("wrong_refresh", "refresh_pending", last):
        with pytest.MonkeyPatch.context() as patch:
            _restart(tmp_path, mode, patch)
    trace = _rows(tmp_path / "trace.jsonl")
    assert [item["active"] for item in trace if "active" in item] == [1, 1, 0]
    assert not any("query" in item for item in trace)
    assert sum("submit" in item for item in trace) == sum("refresh" in item for item in trace) == 1
    assert sum("refreshQuery" in item for item in trace) == 3
    saved = _rows(ledger)[-1]
    assert saved["id"] == recorded["id"] and saved["checkpointId"] == recorded["checkpointId"]
    assert saved["status"] == "done" and saved["resolution"] == "verified_import"
    assert saved["readback"]["refreshJobId"] == "f" * 32 and saved["jobId"] == "a" * 32
    assert saved["readback"]["workflowComplete"] is True
    with pytest.MonkeyPatch.context() as patch:
        _restart(tmp_path, "callback", patch)
    assert _rows(ledger)[-1] == saved


if __name__ == "__main__":
    folder, mode = Path(sys.argv[1]), sys.argv[2]
    with pytest.MonkeyPatch.context() as patch:
        if mode in {"jobReceipt", "jobTerminal", "write_pending", "normal", "internal", "refreshJobId", "refreshTerminal"}:
            _dispatch(folder, mode, patch)
        else:
            _restart(folder, mode, patch)
