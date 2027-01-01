"""Exact host receipts resolve import uncertainty without claiming workflow success."""

from types import SimpleNamespace
import copy
import hashlib
import io
import json
import tarfile
from pathlib import Path

import pytest
from backend.host import composition as server

from backend.application import recoveries
from backend.common import values as backend_values
from approved_unity_execution import build_approved_unity_execution_plan
import backend.unity.import_jobs as import_jobs
import backend.unity.job_status as job_status


def test_status_query_reconciles_the_exact_host_import_receipt(monkeypatch):
    from backend.host import composition as server

    calls = []
    status = {"ok": True, "pending": False, "status": "completed", "jobId": "a" * 32}
    service = SimpleNamespace(reconcile_unitypackage_import_recovery=lambda args, result: calls.append((args, result)) or [{"id": "recovery"}])
    monkeypatch.setattr(job_status, "load_dashboard_settings", lambda value: value)
    monkeypatch.setattr(job_status, "build_agent_connection_request", lambda value: value)
    monkeypatch.setattr(job_status, "invoke_unity_mcp", lambda *args, **kw: status)
    monkeypatch.setattr(backend_values, "extract_tool_result_payload", lambda value: value)
    request = {"projectPath": "project", "jobId": "a" * 32}
    result = recoveries.get_unitypackage_import_status_sync(request, approvals=service)
    assert calls == [(request, status)]
    assert result["reconciledRecoveries"] == [{"id": "recovery"}]


def test_submitted_import_status_reads_same_job_after_core_reloads(monkeypatch):
    from backend.host import composition as server

    job_id = "ab" * 16
    lookups = []

    def invoke(settings, name, arguments, **kwargs):
        lookups.append((name, arguments))
        if len(lookups) == 1:
            raise server.UnityMcpError("Core connection closed", cause_code="unity_core_connection_failed", retryable=True)
        return {"status": "completed", "jobId": job_id, "pending": False}

    service = SimpleNamespace(reconcile_unitypackage_import_recovery=lambda *_: [])
    monkeypatch.setattr(job_status, "load_dashboard_settings", lambda value: value)
    monkeypatch.setattr(job_status, "build_agent_connection_request", lambda value: value)
    monkeypatch.setattr(backend_values, "extract_tool_result_payload", lambda value: value)
    monkeypatch.setattr(job_status, "invoke_unity_mcp", invoke)
    monkeypatch.setattr(import_jobs.time, "sleep", lambda _: None)
    result = recoveries.get_unitypackage_import_status_sync({"projectPath": "project", "jobId": job_id}, approvals=service)
    assert result == {"ok": True, "status": "completed", "jobId": job_id, "pending": False}
    assert lookups == [("vrc_import_unitypackage", {"jobId": job_id})] * 2


def test_outfit_refresh_reconnects_before_dispatch_and_returns_current_console(monkeypatch):
    from backend.host import composition as server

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

    monkeypatch.setattr(import_jobs, "invoke_unity_mcp", invoke)
    monkeypatch.setattr(backend_values, "extract_tool_result_payload", lambda value: value)
    monkeypatch.setattr(server.time, "sleep", lambda _: None)
    result = import_jobs._refresh_assets_after_outfit_import(SimpleNamespace(unity_project_path="project"), {})
    assert result["ok"] is True
    assert result["after"]["compile"] == {"isCompiling": False, "captureComplete": True, "errorCount": 0}
    assert calls == ["vrc_refresh_asset_database", "vrc_refresh_asset_database", "vrc_get_compile_errors", "vrc_get_compile_errors"]


def test_outfit_refresh_does_not_resubmit_when_transport_lost_write_response(monkeypatch):
    from backend.host import composition as server

    calls = []

    def invoke(*args, **kwargs):
        calls.append(args)
        raise server.UnityMcpError("Core connection closed", cause_code="unity_core_connection_failed",
                                   retryable=True, tool_routing_started=True)

    monkeypatch.setattr(import_jobs, "invoke_unity_mcp", invoke)
    with pytest.raises(server.UnityMcpError, match="connection closed"):
        import_jobs._refresh_assets_after_outfit_import(SimpleNamespace(unity_project_path="project"), {})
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
    status = {**call, "importCompletedObserved": True, "importCompletionEvidence": "matched_import_package_completed_event",
              "jobId": "a" * 32, "ok": True, "status": "completed", "pending": False, "committed": True,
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


def test_interrupted_embedded_import_requires_original_root_group_guid(receipt):
    from test_prepared_outfit_import_writes import _embedded_package_fixture

    package, root, payloads = _embedded_package_fixture(receipt.root)
    expected = []
    for index, (name, payload) in enumerate(payloads.items(), 1):
        target = receipt.project / name
        guid = f"{index:032x}"
        if payload is not None:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
            Path(str(target) + ".meta").write_text(f"guid: {guid}\n")
        expected.append({"assetPath": name, "guid": guid, "assetType": "UnityEditor.DefaultAsset"})
    call = {"projectPath": str(receipt.project), "unityPackagePath": str(package), "interactive": False,
            "expectedAssetPaths": list(payloads), "expectedSize": package.stat().st_size,
            "expectedSha256": hashlib.sha256(package.read_bytes()).hexdigest()}
    receipt.status.update(call, expectedAssets=expected)
    receipt.approval["approvedUnityExecutionPlan"] = build_approved_unity_execution_plan([
        ("vrc_import_unitypackage", call),
        ("vrc_refresh_asset_database", {"projectPath": str(receipt.project), "resolvePackages": False, "packageResolveTimeoutSeconds": 120}),
    ])
    assert verify(receipt)["assetCount"] == len(payloads)
    assert expected[0]["assetPath"] == root
    expected[0]["guid"] = "9" * 32
    with pytest.raises(ValueError, match="Package root GUID"):
        verify(receipt)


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
    from backend.host.gateway import AgentGateway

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
    from backend.host.gateway import AgentGateway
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
    from backend.host import composition as server
    from backend.host.gateway import AgentGateway
    from backend.tools.contracts import AgentGatewayError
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
    approval.update(status="partial", partialAt=approval["failedAt"], resultSummary=copy.deepcopy(failure),
                    permissionMode=service.permission_audit_context()["permissionMode"])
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
    monkeypatch.setattr(job_status, "load_dashboard_settings", lambda args: args)
    monkeypatch.setattr(job_status, "build_agent_connection_request", lambda args: args)
    monkeypatch.setattr(job_status, "invoke_unity_mcp", invoke)
    monkeypatch.setattr(backend_values, "extract_tool_result_payload", lambda payload: payload)
    ledger.write_text("\n".join(map(json.dumps, runtime_events[:-1])), encoding="utf-8")
    from fastapi.testclient import TestClient
    from backend.approval.recovery import RecoveryReadback

    bindings = server.RECHECK_INTERRUPTED_APPLY_RECOVERY.keywords
    monkeypatch.setitem(bindings, "approval_transactions", gateway.approval_transactions)
    readback = RecoveryReadback(gateway.audit, server.UNITY_STATUS, server.load_dashboard_settings)
    monkeypatch.setitem(bindings, "probe_import", readback.probe_interrupted_import_readback)
    client = TestClient(server.app)
    def recheck():
        response = client.post(f"/api/app/recoveries/{recovery['id']}/recheck")
        assert response.status_code == 200, response.text
        return response.json()

    assert recheck()["settled"] is False
    ledger.write_text("\n".join(map(json.dumps, runtime_events)), encoding="utf-8")
    resolved = recheck()
    assert resolved["settled"] is True
    assert resolved["recovery"]["resolution"] == "verified_partial_import"
    assert resolved["recovery"]["createdAt"] == recovery["createdAt"]
    assert resolved["recovery"]["resultSummary"]["originalApprovalStatus"] == "partial"
    assert resolved["recovery"]["resultSummary"]["workflowComplete"] is False
    assert service._ports.state.approvals[approval["id"]]["status"] == "partial"
    assert not owner._active_apply_recoveries()
    assert calls_to_core == [("vrc_import_unitypackage", {"jobId": job})] * 2


def test_import_job_not_found_and_reminder_dismiss_preserve_history_without_alerting(receipt, monkeypatch):
    from backend.host import composition as server
    from fastapi.testclient import TestClient
    from backend.host.gateway import AgentGateway
    from prepared_file_imports import capture_regular_file
    from prepared_unity_execution import install_prepared_calls
    from unity_import_recovery import import_operation_journal_path, make_import_operation_journal

    gateway = AgentGateway(receipt.root / "config.json", receipt.root)
    owner = gateway.checkpoint_recovery
    service = gateway.approval_transactions
    approval, recovery, status = receipt.approval, receipt.recovery, receipt.status
    job = status["jobId"]
    failure = {
        "ok": False, "jobId": job, "status": "error", "commitState": "unknown",
        "mutationStarted": True, "error": "unitypackage_completed_readback_failed",
        "failureLayer": "unity_core_job_polling", "unityImports": [],
        "unityJobState": {"jobId": job, "startedForThisJob": True},
    }
    approval.update(status="partial", partialAt=approval["failedAt"], resultSummary=copy.deepcopy(failure))
    identity, digest = capture_regular_file(receipt.package, label="Fixture package")
    identity["sha256"] = digest
    calls = approval["approvedUnityExecutionPlan"]["calls"]
    arguments = install_prepared_calls(
        {"projectPath": str(receipt.project)},
        [(call["toolName"], call["arguments"]) for call in calls],
        {
            "kind": "unitypackage_import",
            "queue": [{"role": "target", "identity": identity, "materializationIndex": None}],
            "materializations": [], "targetIndex": 0, "expectedAssetPaths": status["expectedAssetPaths"],
            "projectIdentity": {"projectPath": str(receipt.project)},
        },
    )
    journal_file = import_operation_journal_path(approval["id"], receipt.root / "approvals.jsonl")
    journal_file.parent.mkdir(exist_ok=True)
    recovery.update(
        status="partial", resolution="partial_step_stopped_resumable", resultSummary=copy.deepcopy(failure),
        createdAt="2026-11-28T10:59:24+00:00", readbackHint={"packagePath": str(receipt.package)},
    )
    journal = make_import_operation_journal(recovery, approval, arguments)
    journal_file.write_text(json.dumps(journal), encoding="utf-8")
    recovery["importOperation"] = {"schema": journal["schema"], "journalFile": journal_file.name}
    owner._append_apply_recovery_entry(recovery)
    # Simulate an already-polluted historical entry from an earlier build.
    owner._append_apply_recovery_entry({
        **recovery,
        "needsUserAttention": True,
        "autoReconcileStatus": "undetermined",
        "autoReconcileReason": "unitypackage_import_job_not_found",
    })
    assert owner._active_apply_recoveries() == []
    assert owner.list_interrupted_apply_recoveries({"includeResolved": True})["recoveries"][0]["status"] == "partial"

    # When an active import job later disappears on Unity restart, reconcile retires polling without attention.
    second = {**recovery, "id": "rec-job-gone", "needsUserAttention": False, "autoReconcileStatus": "", "autoReconcileReason": ""}
    owner._append_apply_recovery_entry(second)
    core_calls = []

    def missing_job(_settings, name, kwargs, **_):
        core_calls.append((name, kwargs))
        return {"ok": False, "pending": False, "status": "unavailable", "jobId": job, "reason": "unitypackage_import_job_not_found"}

    live_recovery = server.AGENT_GATEWAY.checkpoint_recovery
    monkeypatch.setattr(server, "AGENT_GATEWAY", gateway)
    monkeypatch.setattr(server, "load_dashboard_settings", lambda args: args)
    monkeypatch.setattr(server, "build_agent_connection_request", lambda args: args)
    monkeypatch.setattr(server, "invoke_unity_mcp", missing_job)
    monkeypatch.setattr(job_status, "load_dashboard_settings", lambda args: args)
    monkeypatch.setattr(job_status, "build_agent_connection_request", lambda args: args)
    monkeypatch.setattr(job_status, "invoke_unity_mcp", missing_job)
    monkeypatch.setattr(backend_values, "extract_tool_result_payload", lambda payload: payload)
    service.recovery_readback_probe = server.RECOVERY_READBACK.probe_interrupted_apply_recovery_readback
    reconciled = service.reconcile_unsettled_apply_recoveries(project_root=str(receipt.project))
    assert len(reconciled) == 1
    assert reconciled[0]["importJobUnavailable"] is True
    assert reconciled[0]["needsUserAttention"] is False
    assert reconciled[0]["status"] == "partial"
    assert service.reconcile_unsettled_apply_recoveries(project_root=str(receipt.project)) == []
    assert len(core_calls) == 1
    same_project = owner.list_interrupted_apply_recoveries({"projectRoot": str(receipt.project)})
    assert same_project["activeCount"] == 0
    same_project_job_gone = next(row for row in same_project["recoveries"] if row["id"] == "rec-job-gone")
    assert same_project_job_gone["status"] == "partial"
    assert same_project_job_gone["importJobUnavailable"] is True
    assert same_project_job_gone["needsUserAttention"] is False

    # Cross-session project summary exposes active and unverified partial recoveries without consuming completion notices.
    owner._append_apply_recovery_entry({
        "id": "rec-active-notice", "status": "needs_recovery", "resolution": "write_partial_failure",
        "projectRoot": str(receipt.project), "sessionId": "session-origin", "targetTool": "vrcforge_set_material_texture",
        "needsUserAttention": True, "error": "partial write",
    })
    service._enqueue_recovery_notice({"id": "rec-settled", "projectRoot": str(receipt.project), "sessionId": "session-origin", "status": "done"})
    assert service.consume_settled_recovery_notices(project_root=str(receipt.project), session_id="session-other") == []
    summary = owner.active_project_recovery_summary(project_root=str(receipt.project), session_id="session-other")
    by_id = {row["id"]: row for row in summary}
    assert by_id["rec-active-notice"]["sameSession"] is False
    assert by_id["rec-job-gone"]["jobQueryAvailable"] is False

    # Direct dismiss updates only reminder state without approval or destroying status/evidence.
    monkeypatch.setattr(live_recovery, "_ports", owner._ports)
    monkeypatch.setattr(server.APP_AUTH, "session_token", "test-token")
    client = TestClient(server.app, client=("127.0.0.1", 50000))
    resp = client.post(
        "/api/app/recoveries/rec-active-notice/resolve",
        headers={"Authorization": "Bearer test-token"},
        json={"preview": False, "note": "Keep status, hide banner."},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["dismissed"] is True
    assert service.list_approvals() == []
    current = owner._select_apply_recovery({"recoveryId": "rec-active-notice"}, include_resolved=True)
    assert current["status"] == "needs_recovery"
    assert current["reminderDismissed"] is True
    assert current["needsUserAttention"] is False
    # Subsequent undetermined reconcile keeps reminderDismissed and needsUserAttention=False.
    after = service.reconcile_apply_recovery(
        current,
        probe_result={"status": "unknown", "needsUserAttention": True, "reason": "still unclear"},
    )
    assert after is not None
    assert after["reminderDismissed"] is True
    assert after["needsUserAttention"] is False
    assert service.reconcile_apply_recovery(
        after,
        probe_result={"status": "unknown", "needsUserAttention": True, "reason": "still unclear"},
    ) is None
    assert owner._select_apply_recovery({"recoveryId": "rec-active-notice"}, include_resolved=True)["needsUserAttention"] is False


def test_partial_import_readback_failure_sets_agent_facts_without_attention_banner(tmp_path):
    from backend.host.gateway import AgentGateway
    from approved_unity_execution import current_approved_unity_execution
    from prepared_file_imports import capture_regular_file
    from prepared_unity_execution import build_prepared_execution_plan, install_prepared_calls
    from tests.test_agent_gateway_apply_lifecycle import create_project

    project = create_project(tmp_path)
    package = tmp_path / "Outfit.unitypackage"
    package.write_bytes(b"pkg")
    identity, digest = capture_regular_file(package, label="Fixture package")
    identity["sha256"] = digest
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    service = gateway.approval_transactions
    job_id = "b" * 32

    def handle_import(_args):
        plan = current_approved_unity_execution()
        claim = plan.claim(plan.calls[0].tool_name, plan.calls[0].arguments, project)
        claim.complete()
        return {
            "ok": False,
            "jobId": job_id,
            "status": "error",
            "error": "unitypackage_completed_readback_failed",
            "failureLayer": "unity_core_job_polling",
            "mutationStarted": True,
            "commitState": "unknown",
            "unityJobState": {
                "jobId": job_id,
                "startedForThisJob": True,
                "importCompletedObserved": True,
                "readbackFailurePath": "Assets/Missing.asset",
                "readbackFailureReason": "assetType=missing",
                "facts": {"diskExists": True, "sizeBytes": 40723724, "unresolvedScriptGuids": ["44c4987a40f7ec94f8e64e20854be1c7"]},
                "decision": {"code": "unity_asset_unloadable", "summary": "Unity could not load Assets/Missing.asset; file exists."},
            },
        }

    prepared_arguments = install_prepared_calls(
        {"projectPath": str(project)},
        [("vrc_import_unitypackage", {"projectPath": str(project), "unityPackagePath": str(package)}),
         ("vrc_refresh_asset_database", {"projectPath": str(project)})],
        {
            "kind": "unitypackage_import",
            "queue": [{"role": "target", "identity": identity, "materializationIndex": None}],
            "materializations": [],
            "targetIndex": 0,
            "expectedAssetPaths": ["Assets/Missing.asset"],
            "projectIdentity": {"projectPath": str(project)},
        },
    )
    service.register_write_handler(
        "vrcforge_import_outfit_package",
        "Import outfit package",
        "medium",
        handle_import,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=build_prepared_execution_plan,
        request_preparer=lambda _args, preview: (copy.deepcopy(prepared_arguments), preview),
    )
    created = service.create_apply_request({
        "target_tool": "vrcforge_import_outfit_package",
        "arguments": {"projectPath": str(project)},
        "reason": "Import outfit",
    })
    approval_id = created["approval"]["id"]
    service.approve(approval_id)
    result = service.apply_approved({"approvalId": approval_id})
    assert result["status"] == "partial"
    assert result["resumable"] is False
    assert result["outcome"]["jobId"] == job_id
    assert result["outcome"]["jobQueryAvailable"] is True
    assert result["outcome"]["unverifiedTargets"] == ["Assets/Missing.asset"]
    assert result["outcome"]["facts"]["sizeBytes"] == 40723724
    assert result["outcome"]["decision"]["code"] == "unity_asset_unloadable"
    assert result["outcome"]["decision"]["summary"] in result["outcome"]["summary"]
    assert result["failedStep"] == "import_asset_readback"
    assert result["planProgress"]["remainingSteps"] == ["vrc_refresh_asset_database"]
    assert result["outcome"]["workflowComplete"] is False
    assert result["outcome"]["next"]["arguments"] == {"projectPath": str(project), "jobId": job_id}
    recovery = gateway.checkpoint_recovery._active_apply_recoveries()[0]
    assert recovery["needsUserAttention"] is False
    assert recovery["unverifiedTargets"] == ["Assets/Missing.asset"]


def test_completed_import_readback_failure_leads_from_original_job_to_failed_asset(monkeypatch):
    from tests.test_prepared_outfit_import_writes import _approved
    from dataclasses import replace

    request = {"projectPath": "project", "jobId": "ab" * 16}
    initial = {**request, "pending": True, "expectedAssetPaths": ["Assets/Missing.asset"]}
    terminal = {**request, "ok": False, "pending": False, "status": "error",
                "reason": "unitypackage_completed_readback_failed", "importCompletedObserved": True,
                "readbackFailurePath": "Assets/Missing.asset", "readbackFailureReason": "assetType=missing",
                "facts": {"assetPath": "Assets/Missing.asset", "diskExists": True, "sizeBytes": 40723724},
                "decision": {"code": "unity_asset_unloadable", "summary": "AssetDatabase could not load an existing file."},
                "committed": None, "commitState": "unknown"}
    service = _approved(poll_seconds=0.0)
    service._ports = replace(service._ports, poll_import=lambda settings, job: terminal)
    receipt = service._wait_for_job(SimpleNamespace(), initial)
    assert service._unity_job_state(receipt)["importCompletedObserved"] is True
    assert service._unity_job_state(receipt)["facts"] == terminal["facts"]
    assert receipt["what"] == terminal["decision"]["summary"]
    assert receipt["safeToRetry"] is False and receipt["committed"] is None
    assert receipt["next"] == {"action": "call_tool", "tool": "vrcforge_get_unitypackage_import_status", "arguments": request}

    core_calls = []
    monkeypatch.setattr(job_status, "load_dashboard_settings", lambda value: value)
    monkeypatch.setattr(job_status, "build_agent_connection_request", lambda value: value)
    monkeypatch.setattr(job_status, "invoke_unity_mcp",
                        lambda settings, name, args, **kw: core_calls.append((name, args)) or dict(terminal))
    monkeypatch.setattr(backend_values, "extract_tool_result_payload", lambda value: value)
    read = recoveries.get_unitypackage_import_status_sync(receipt["next"]["arguments"], approvals=None)
    assert core_calls == [("vrc_import_unitypackage", {"jobId": request["jobId"]})]
    assert read["next"] == {"action": "call_tool", "tool": "vrcforge_get_asset_info",
                           "arguments": {"projectPath": "project", "assetPath": "Assets/Missing.asset"}}
    assert read["why"] == "assetType=missing" and read["committed"] is None
