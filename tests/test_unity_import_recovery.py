"""Exact host receipts resolve import uncertainty without claiming workflow success."""
from types import SimpleNamespace
import copy
import hashlib
import io
import json
import tarfile
from pathlib import Path

import pytest

from approved_unity_execution import build_approved_unity_execution_plan


def test_status_query_reconciles_the_exact_host_import_receipt(monkeypatch):
    import dashboard_server as server

    calls = []
    status = {"ok": True, "pending": False, "status": "completed", "jobId": "a" * 32}
    service = SimpleNamespace(reconcile_unitypackage_import_recovery=lambda args, result: calls.append((args, result)) or [{"id": "recovery"}])
    monkeypatch.setattr(server, "AGENT_GATEWAY", SimpleNamespace(approval_transactions=service))
    monkeypatch.setattr(server, "load_dashboard_settings", lambda value: value)
    monkeypatch.setattr(server, "build_agent_connection_request", lambda value: value)
    monkeypatch.setattr(server, "invoke_unity_mcp", lambda *args, **kw: status)
    monkeypatch.setattr(server, "extract_tool_result_payload", lambda value: value)
    request = {"projectPath": "project", "jobId": "a" * 32}
    result = server.get_unitypackage_import_status_sync(request)
    assert calls == [(request, status)]
    assert result["reconciledRecoveries"] == [{"id": "recovery"}]


def test_submitted_import_status_reads_same_job_after_core_reloads(monkeypatch):
    import dashboard_server as server

    job_id = "ab" * 16
    lookups = []

    def invoke(settings, name, arguments, **kwargs):
        lookups.append((name, arguments))
        if len(lookups) == 1:
            raise server.UnityMcpError("Core connection closed", cause_code="unity_core_connection_failed", retryable=True)
        return {"status": "completed", "jobId": job_id, "pending": False}

    monkeypatch.setattr(server, "AGENT_GATEWAY", SimpleNamespace(approval_transactions=SimpleNamespace(
        reconcile_unitypackage_import_recovery=lambda *_: [])))
    monkeypatch.setattr(server, "load_dashboard_settings", lambda value: value)
    monkeypatch.setattr(server, "build_agent_connection_request", lambda value: value)
    monkeypatch.setattr(server, "extract_tool_result_payload", lambda value: value)
    monkeypatch.setattr(server, "invoke_unity_mcp", invoke)
    monkeypatch.setattr(server.time, "sleep", lambda _: None)
    result = server.get_unitypackage_import_status_sync({"projectPath": "project", "jobId": job_id})
    assert result == {"ok": True, "status": "completed", "jobId": job_id, "pending": False}
    assert lookups == [("vrc_import_unitypackage", {"jobId": job_id})] * 2


def test_outfit_refresh_reconnects_before_dispatch_and_returns_current_console(monkeypatch):
    import dashboard_server as server

    calls = []
    attempts = {
        "vrc_refresh_asset_database": iter([server.UnityMcpError(
            "Core runtime descriptor is missing", cause_code="unity_core_starting", retryable=True), {"status": "done"}]),
        "vrc_get_compile_errors": iter([{"isCompiling": True}, {"isCompiling": False, "captureComplete": True, "errorCount": 0}]),
    }

    def invoke(_settings, name, _arguments, **_kwargs):
        calls.append(name)
        result = next(attempts[name])
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(server, "invoke_unity_mcp", invoke)
    monkeypatch.setattr(server, "extract_tool_result_payload", lambda value: value)
    monkeypatch.setattr(server.time, "sleep", lambda _: None)
    result = server._refresh_assets_after_outfit_import(SimpleNamespace(unity_project_path="project"), {})
    assert result["ok"] is True
    assert result["after"]["compile"] == {"isCompiling": False, "captureComplete": True, "errorCount": 0}
    assert calls == ["vrc_refresh_asset_database", "vrc_refresh_asset_database", "vrc_get_compile_errors", "vrc_get_compile_errors"]


def test_outfit_refresh_does_not_resubmit_when_transport_lost_write_response(monkeypatch):
    import dashboard_server as server

    calls = []

    def invoke(*args, **kwargs):
        calls.append(args)
        raise server.UnityMcpError("Core connection closed", cause_code="unity_core_connection_failed",
                                   retryable=True, tool_routing_started=True)

    monkeypatch.setattr(server, "invoke_unity_mcp", invoke)
    with pytest.raises(server.UnityMcpError, match="connection closed"):
        server._refresh_assets_after_outfit_import(SimpleNamespace(unity_project_path="project"), {})
    assert len(calls) == 1


@pytest.fixture
def receipt(tmp_path):
    project = tmp_path / "Project"
    (project / "Assets").mkdir(parents=True)
    package = tmp_path / "Original.unitypackage"
    guid = "1" * 32
    content = b"original prefab bytes"
    meta = f"fileFormatVersion: 2\nguid: {guid}\n".encode()
    with tarfile.open(package, "w:gz") as archive:
        for name, data in {f"{guid}/pathname": b"Assets/Model.prefab", f"{guid}/asset": content, f"{guid}/asset.meta": meta}.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    (project / "Assets/Model.prefab").write_bytes(content)
    (project / "Assets/Model.prefab.meta").write_bytes(meta)
    call = {"projectPath": str(project), "unityPackagePath": str(package), "expectedSha256": hashlib.sha256(package.read_bytes()).hexdigest(),
            "expectedSize": package.stat().st_size, "expectedAssetPaths": ["Assets/Model.prefab"], "interactive": False}
    plan = build_approved_unity_execution_plan([("vrc_import_unitypackage", call),
        ("vrc_refresh_asset_database", {"projectPath": str(project), "resolvePackages": False, "packageResolveTimeoutSeconds": 120})])
    context = {"sessionId": "session", "turnId": "turn", "actionId": "action", "tool": "vrcforge_import_outfit_package"}
    approval = {"id": "approval", "status": "failed", "targetTool": context["tool"], "projectRoot": str(project),
                "taskContext": context, "approvedUnityExecutionPlan": plan, "approvedAt": "2026-10-23T08:18:00+00:00",
                "failedAt": "2026-10-23T08:18:10+00:00", "resultSummary": {"jobId": "a" * 32},
                "arguments": {"packagePath": "intentionally truncated..."}}
    recovery = {"id": "recovery", "status": "needs_recovery", "resolution": "write_failed_after_checkpoint", "approvalId": "approval", "operationId": "approval",
                "targetTool": context["tool"], "projectRoot": str(project)}
    status = {**call, "jobId": "a" * 32, "ok": True, "status": "completed", "pending": False, "committed": True,
              "commitState": "complete", "checkpointRecoveryRequired": False, "createdUtc": "2026-10-23T08:18:01+00:00",
              "completedUtc": "2026-10-23T08:18:11+00:00", "expectedAssets": [{"assetPath": "Assets/Model.prefab", "guid": guid, "assetType": "GameObject"}]}
    result = {"jobId": "a" * 32, "failureLayer": "unity_core_job_polling", "unityImports": [],
              "unityJobState": {"jobId": "a" * 32, "startedForThisJob": True}}
    event = {"event": "runtime_turn_completed", "sessionId": "session", "turnId": "turn", "steps": [
        {"actionId": "action", "tool": context["tool"], "status": "failed", "result": result}]}
    return SimpleNamespace(project=project, package=package, approval=approval, recovery=recovery, status=status, event=event, root=tmp_path)


def verify(fixture):
    from unity_import_recovery import verify_interrupted_package_import

    audit = fixture.root / "approvals.jsonl"
    runtime = fixture.root / "runtime-runs.jsonl"
    audit.write_text("\n".join(json.dumps({"event": event, "approval": fixture.approval})
                               for event in ("approval_approved", "approval_applying", "approval_failed")), encoding="utf8")
    runtime.write_text(json.dumps(fixture.event), encoding="utf8")
    return verify_interrupted_package_import(fixture.recovery, fixture.status, audit_path=audit, runtime_path=runtime)


def test_exact_receipt_and_persisted_content_prove_only_partial_import(receipt):
    proof = verify(receipt)
    assert proof["verified"] is True
    assert proof["workflowComplete"] is False
    assert proof["originalApprovalStatus"] == "failed"
    assert proof["sourceCleanupPerformed"] is False
    assert receipt.approval["status"] == "failed"
    assert receipt.package.exists()


@pytest.mark.parametrize("failure", ["project", "job", "operation", "session", "action", "tool", "duplicate", "pending", "commit", "plan_calls", "multi_import", "content", "guid", "source", "job_time", "restore_attempt", "missing_job_witness"])
def test_incomplete_or_conflicting_evidence_keeps_recovery_blocked(receipt, failure):
    if failure == "project": receipt.status["projectPath"] = str(receipt.root / "Other")
    elif failure == "job": receipt.event["steps"][0]["result"]["jobId"] = "b" * 32
    elif failure == "operation": receipt.recovery["operationId"] = "other"
    elif failure == "session": receipt.event["sessionId"] = "other"
    elif failure == "action": receipt.event["steps"][0]["actionId"] = "other"
    elif failure == "tool": receipt.event["steps"][0]["tool"] = "other"
    elif failure == "duplicate": receipt.event["steps"].append(copy.deepcopy(receipt.event["steps"][0]))
    elif failure == "pending": receipt.status["pending"] = True
    elif failure == "commit": receipt.status["commitState"] = "unknown"
    elif failure == "plan_calls": receipt.approval["approvedUnityExecutionPlan"]["calls"][0]["arguments"]["expectedAssetPaths"] = ["Assets/Other.prefab"]
    elif failure == "multi_import":
        calls = receipt.approval["approvedUnityExecutionPlan"]["calls"]
        receipt.approval["approvedUnityExecutionPlan"] = build_approved_unity_execution_plan([calls[0], *calls])
    elif failure == "content": (receipt.project / "Assets/Model.prefab").write_bytes(b"different")
    elif failure == "guid": (receipt.project / "Assets/Model.prefab.meta").write_text("guid: " + "2" * 32)
    elif failure == "source": receipt.package.write_bytes(b"different")
    elif failure == "job_time": receipt.status["createdUtc"] = "2026-10-23T08:17:00+00:00"
    elif failure == "restore_attempt": receipt.recovery["restoreAttemptCount"] = 1
    elif failure == "missing_job_witness": receipt.approval["resultSummary"].pop("jobId")
    with pytest.raises((ValueError, RuntimeError)):
        verify(receipt)
    assert receipt.recovery["status"] == "needs_recovery"


@pytest.mark.parametrize("gate", ["success", "project_locked", "in_flight", "project_mismatch", "content_drift"])
def test_production_recovery_finish_keeps_original_approval_failed_and_enforces_gates(receipt, gate):
    from agent_gateway import AgentGateway

    verify(receipt)  # Populate only the minimal host audit and runtime receipt.
    gateway = AgentGateway(receipt.root / "config.json", receipt.root)
    service = gateway.approval_transactions
    service._ports.state.approvals["approval"] = copy.deepcopy(receipt.approval)
    gateway.checkpoint_recovery._append_apply_recovery_entry(receipt.recovery)
    if gate == "project_locked":
        key, acquired = service._try_acquire_project_write(receipt.project)
        assert acquired
    elif gate == "in_flight":
        service._ports.state.in_flight_apply_writes["other"] = {"projectRoot": str(receipt.project),
            "projectLockKey": service._project_lock_key(receipt.project)}
    elif gate == "project_mismatch":
        receipt.status["projectPath"] = str(receipt.root / "OtherProject")
    elif gate == "content_drift":
        (receipt.project / "Assets/Model.prefab").write_bytes(b"different")
    try:
        resolved = service.reconcile_unitypackage_import_recovery(
            {"projectPath": str(receipt.project), "jobId": "a" * 32}, receipt.status)
    finally:
        if gate == "project_locked": service._release_project_write(key)
    assert service._ports.state.approvals["approval"]["status"] == "failed"
    assert receipt.package.exists()
    if gate == "success":
        assert resolved[0]["status"] == "partial"
        assert resolved[0]["resolution"] == "verified_partial_import"
        assert resolved[0]["resultSummary"]["workflowComplete"] is False
        assert gateway.checkpoint_recovery._active_apply_recoveries() == []
    else:
        assert resolved == []
        assert gateway.checkpoint_recovery._active_apply_recoveries()[0]["status"] == "needs_recovery"


def test_future_polling_failure_persists_job_witness_in_recovery(tmp_path):
    from agent_gateway import AgentGateway
    from tests.test_agent_gateway_apply_lifecycle import approved_write, create_project

    project = create_project(tmp_path)
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    result = approved_write(gateway, project, handler=lambda arguments: {
        "ok": False, "jobId": "a" * 32, "status": "transport_error",
        "failureLayer": "unity_core_job_polling", "mutationStarted": True,
        "committed": True, "commitState": "unknown", "checkpointRecoveryRequired": True,
        "error": "Import job polling transport failed.",
    })
    assert result["status"] == "partial"
    recovery = gateway.checkpoint_recovery._active_apply_recoveries()[0]
    assert recovery["resultSummary"]["jobId"] == "a" * 32
    assert recovery["operationId"] == result["approval"]["id"]
    assert recovery["status"] == "pending" and recovery["jobId"] == "a" * 32


def test_recheck_partial_import_uses_the_same_job_with_rotated_approval_audit(receipt, monkeypatch):
    import dashboard_server as server
    from agent_gateway import AgentGateway, AgentGatewayError
    from prepared_file_imports import capture_regular_file
    from prepared_unity_execution import install_prepared_calls
    from unity_import_recovery import import_operation_journal_path, make_import_operation_journal

    gateway = AgentGateway(receipt.root / "config.json", receipt.root)
    owner = gateway.checkpoint_recovery
    service = gateway.approval_transactions
    approval, recovery, status = receipt.approval, receipt.recovery, receipt.status
    job = status["jobId"]
    failure = {"ok": False, "jobId": job, "status": "error", "commitState": "unknown",
               "mutationStarted": True, "error": "unitypackage_completed_readback_failed",
               "failureLayer": "unity_core_job_polling", "unityImports": [],
               "unityJobState": {"jobId": job, "startedForThisJob": True}}
    approval.update(status="partial", partialAt=approval["failedAt"], resultSummary=copy.deepcopy(failure))
    identity, digest = capture_regular_file(receipt.package, label="Fixture package")
    identity["sha256"] = digest
    calls = approval["approvedUnityExecutionPlan"]["calls"]
    arguments = install_prepared_calls({"projectPath": str(receipt.project)},
        [(call["toolName"], call["arguments"]) for call in calls],
        {"kind": "unitypackage_import", "queue": [{"role": "target", "identity": identity, "materializationIndex": None}],
         "materializations": [], "targetIndex": 0, "expectedAssetPaths": status["expectedAssetPaths"],
         "projectIdentity": {"projectPath": str(receipt.project)}})
    journal_file = import_operation_journal_path(approval["id"], receipt.root / "approvals.jsonl")
    journal_file.parent.mkdir()
    recovery.update(status="partial", resolution="partial_step_stopped_resumable", resultSummary=copy.deepcopy(failure),
                    createdAt="2026-10-23T08:18:00+00:00", readbackHint={"packagePath": str(receipt.package)})
    journal = make_import_operation_journal(recovery, approval, arguments)
    journal.update(activeImportIndex=0, importDispatched=True, handlerResult=failure,
                   jobReceipt={**status, "pending": True, "status": "running", "startedForThisJob": True})
    journal_file.write_text(json.dumps(journal), encoding="utf-8")
    recovery["importOperation"] = {"schema": journal["schema"], "journalFile": journal_file.name}
    owner._append_apply_recovery_entry(recovery)
    owner._append_apply_recovery_entry({"id": recovery["id"], "createdAt": "2026-10-24T08:18:00+00:00"})
    service._ports.state.approvals[approval["id"]] = copy.deepcopy(approval)
    assert owner._active_apply_recoveries()[0]["operationLabel"] == "Original.unitypackage"
    with pytest.raises(AgentGatewayError, match="Recheck its existing job"):
        service.apply_approved({"approvalId": approval["id"]})

    runtime_events = [
        {"approvalId": approval["id"], "targetTool": recovery["targetTool"],
         "event": f"approval_{label}", "createdAt": timestamp, "toolCallId": "original-call"}
        for label, timestamp in (("approved", "2026-10-23T08:17:59+00:00"), ("approved", approval["approvedAt"]),
                                 ("applying", approval["approvedAt"]),
                                 ("partial", approval["partialAt"]))
    ]
    runtime_events.append({**receipt.event, "approvalIds": [approval["id"]],
                           "steps": [{**receipt.event["steps"][0], "status": "partial", "result": failure}]})
    ledger = receipt.root / "runtime-runs.jsonl"
    calls_to_core = []

    def invoke(_settings, name, kwargs, **_):
        calls_to_core.append((name, kwargs))
        return status

    monkeypatch.setattr(server, "AGENT_GATEWAY", gateway)
    monkeypatch.setattr(server, "load_dashboard_settings", lambda args: args)
    monkeypatch.setattr(server, "build_agent_connection_request", lambda args: args)
    monkeypatch.setattr(server, "invoke_unity_mcp", invoke)
    monkeypatch.setattr(server, "extract_tool_result_payload", lambda payload: payload)
    ledger.write_text("\n".join(map(json.dumps, runtime_events[:-1])), encoding="utf-8")
    assert server.app_recheck_interrupted_apply_recovery(recovery["id"])["settled"] is False
    ledger.write_text("\n".join(map(json.dumps, runtime_events)), encoding="utf-8")
    resolved = server.app_recheck_interrupted_apply_recovery(recovery["id"])
    assert resolved["settled"] is True
    assert resolved["recovery"]["resolution"] == "verified_partial_import"
    assert resolved["recovery"]["createdAt"] == recovery["createdAt"]
    assert resolved["recovery"]["resultSummary"]["originalApprovalStatus"] == "partial"
    assert resolved["recovery"]["resultSummary"]["workflowComplete"] is False
    assert service._ports.state.approvals[approval["id"]]["status"] == "partial"
    assert not owner._active_apply_recoveries()
    assert calls_to_core == [("vrc_import_unitypackage", {"jobId": job})] * 2
