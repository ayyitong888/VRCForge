"""Phase 1.7 regression tests: non-blocking recovery records, auto-readback settlement, and RC5 deadlock replay."""
from __future__ import annotations

import copy
import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from approved_unity_execution import current_approved_unity_execution
from backend.approval import transaction_dispatch
from backend.unity import scene as unity_scene
import backend.approval.transactions as transactions
from backend.host import composition as ds
from backend.host.gateway import AgentGateway
from prepared_file_imports import capture_regular_file
from prepared_outfit_import_workflow_service import _journal_import_progress
from prepared_unity_execution import build_prepared_execution_plan, install_prepared_calls
from tests.test_unity_import_recovery import receipt  # noqa: F401 - pytest fixture


def _make_project(tmp_path: Path) -> Path:
    project = tmp_path / "UnityProject"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True, exist_ok=True)
    (project / "Packages" / "manifest.json").write_text("{}", encoding="utf-8")
    (project / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 2022.3.22f1\n", encoding="utf-8")
    return project


def _make_gateway(tmp_path: Path) -> AgentGateway:
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    cfg = gateway.external_config.ensure_config()
    cfg.enabled = True
    cfg.execution_mode = "roslyn_full_auto"
    cfg.roslyn_risk_acknowledged = True
    gateway.external_config.save_config(cfg)
    gateway.approval_transactions.checkpoint_prepare_handler = lambda _path: {"ok": True}
    return gateway


def _approve_and_apply(gateway: AgentGateway, tool: str, args: dict, *, session_id: str = "sess-1") -> dict:
    created = gateway.approval_transactions.create_apply_request(
        {
            "target_tool": tool,
            "arguments": args,
            "task_context": {"sessionId": session_id, "turnId": "turn-1", "actionId": f"act-{tool}"},
        }
    )
    if created.get("status") == "pending" and isinstance(created.get("approval"), dict):
        approval_id = created["approval"]["id"]
        gateway.approval_transactions.approve(approval_id)
        return gateway.approval_transactions.apply_approved({"approval_id": approval_id})
    return created


def test_delete_recovery_only_accepts_a_confirmed_absence(monkeypatch, tmp_path):
    from backend.host import composition as ds
    from types import SimpleNamespace

    monkeypatch.setattr(ds.RECOVERY_READBACK, "unity_status", SimpleNamespace(build_unity_status_snapshot=lambda **_: {"connected": True}))
    recovery = {"projectRoot": str(tmp_path), "targetTool": "vrcforge_delete_gameobject",
                "readbackHint": {"gameObjectPath": "Root/Target"}}
    for code, status in [("unity_core_tool_rejected", "unknown"), ("gameobject_not_found", "done")]:
        def transport(*args, **kwargs):
            return SimpleNamespace(exit_code=0, payload={"isError": True, "structuredContent": {
                "success": False, "code": code, "message": "Core read failed"}})
        monkeypatch.setattr(unity_scene, "invoke_unity_mcp", transport)
        result = ds.RECOVERY_READBACK.probe_interrupted_apply_recovery_readback(recovery)
        assert result["status"] == status
        if status == "done":
            assert result["readback"]["exists"] is False
        else:
            assert "Core read failed" in result["why"]
            assert result["next"]
    def interrupted(*args, **kwargs):
        raise ConnectionError("Unity disconnected")
    monkeypatch.setattr(unity_scene, "invoke_unity_mcp", interrupted)
    result = ds.RECOVERY_READBACK.probe_interrupted_apply_recovery_readback(recovery)
    assert result["status"] == "unknown" and "Unity disconnected" in result["why"]


def test_scene_save_keeps_the_known_partial_receipt_after_undetermined_readback(tmp_path, monkeypatch):
    project = _make_project(tmp_path)
    gateway = _make_gateway(tmp_path)
    service = gateway.approval_transactions
    tool = "vrcforge_save_new_scene"
    scene = "Assets/NewScene.unity"
    failed_asset = "Packages/com.example.builtin/Editor/Window.cs"
    reason = "An approved additional asset could not be verified."
    receipt = {"ok": False, "status": "partial", "code": "asset_save_unverified", "error": reason,
               "committed": True, "commitState": "committed", "mutationStarted": True, "mutationApplied": True,
               "saved": True, "scenePath": scene, "sceneGuid": "a" * 32, "readbackVerified": False,
               "assetSaveErrors": [{"path": failed_asset, "error": reason}],
               "remainingDirtyAssets": [{"path": "Assets/Unrelated.mat"}, {"path": failed_asset}]}
    service.register_write_handler(tool, "Save a new scene", "medium", lambda _: receipt)
    monkeypatch.setattr("backend.approval.recovery.build_agent_connection_request", lambda params: params)
    monkeypatch.setattr(ds.RECOVERY_READBACK, "load_settings", lambda params: params)

    observed = {}
    calls = []

    def read_scene(settings, tool, params, **_):
        assert settings == {"projectPath": str(project)}
        assert tool == "vrc_get_asset_info"
        assert params == {"recoveryScenePath": scene}
        calls.append(params)
        return SimpleNamespace(payload={"data": observed})

    monkeypatch.setattr("backend.approval.recovery.invoke_unity_mcp", read_scene)

    _approve_and_apply(gateway, tool, {"projectRoot": str(project), "arguments": {"scenePath": scene}})
    recovery = gateway.checkpoint_recovery._active_apply_recoveries()[0]
    assert recovery["status"] == "partial" and recovery["resultSummary"]["saved"] is True
    probe = ds.RECOVERY_READBACK.probe_interrupted_apply_recovery_readback(recovery)
    assert probe["status"] == "unavailable"
    unavailable = service.reconcile_apply_recovery(recovery, probe_result=probe)
    assert unavailable["status"] == "partial" and unavailable["needsUserAttention"] is False
    assert unavailable["autoReconcileStatus"] == "unavailable"

    observed = {"path": scene, "guid": "a" * 32, "diskGuid": "a" * 32,
                "loaded": True, "diskReadable": True, "dirty": False}
    probe = ds.RECOVERY_READBACK.probe_interrupted_apply_recovery_readback(unavailable)
    assert probe["status"] == "unverified" and probe["readback"] == observed
    settled = service.reconcile_apply_recovery(unavailable, probe_result=probe)
    assert settled["status"] == "partial"
    assert settled["resolution"] == "write_partial_failure"
    assert settled["needsUserAttention"] is False
    assert settled["resultSummary"] == recovery["resultSummary"]
    assert settled["writeFailure"] == recovery["writeFailure"]
    assert settled["autoReconcileStatus"] == "unverified"
    assert settled["error"] == reason
    assert settled["unverifiedTargets"] == [failed_asset]
    assert settled["affectedTargets"] == [scene]
    assert service.reconcile_apply_recovery(settled, probe_result=probe) is None

    # A real failed readback (guid mismatch) before dismissal still raises needsUserAttention.
    observed = {"path": scene, "guid": "a" * 32, "diskGuid": "b" * 32,
                "loaded": True, "diskReadable": True, "dirty": False}
    probe = ds.RECOVERY_READBACK.probe_interrupted_apply_recovery_readback(settled)
    assert probe["status"] == "failed" and len(calls) == 3
    undismissed_failed = service.reconcile_apply_recovery(settled, probe_result=probe)
    assert undismissed_failed["autoReconcileStatus"] == "failed" and undismissed_failed["needsUserAttention"] is True

    gateway.checkpoint_recovery.dismiss_apply_recovery_reminder(recovery["id"])
    dismissed = gateway.checkpoint_recovery._active_apply_recoveries()[0]
    observed = {"path": scene, "guid": "a" * 32, "loaded": False,
                "diskReadable": False, "diskMissing": True}
    probe = ds.RECOVERY_READBACK.probe_interrupted_apply_recovery_readback(dismissed)
    assert probe["status"] == "failed" and len(calls) == 4
    failed = service.reconcile_apply_recovery(dismissed, probe_result=probe)
    assert failed["autoReconcileStatus"] == "failed" and failed["status"] == "partial"
    assert failed["reminderDismissed"] is True and failed["needsUserAttention"] is False
    assert failed["error"] == reason and failed["resultSummary"] == recovery["resultSummary"]

    # Upgrade a legacy sequence without treating its generic readback as a new receipt.
    gateway.checkpoint_recovery._append_apply_recovery_entry({
        "id": recovery["id"], "status": "unknown", "resolution": "auto_readback_undetermined",
        "autoReconcileStatus": "undetermined", "needsUserAttention": True,
        "resultSummary": {"status": "unknown"},
    })
    legacy = gateway.checkpoint_recovery._active_apply_recoveries()[0]
    assert legacy["status"] == "partial" and legacy["resultSummary"] == recovery["resultSummary"]
    assert legacy["unverifiedTargets"] == [failed_asset]


def test_auto_readback_cannot_reopen_a_recovery_settled_during_the_probe(tmp_path):
    gateway = _make_gateway(tmp_path)
    service = gateway.approval_transactions
    records = gateway.checkpoint_recovery
    records._append_apply_recovery_entry({
        "id": "pending-write", "status": "partial", "resolution": "write_partial_failure",
        "targetTool": "vrcforge_test_write",
    })
    pending = records._active_apply_recoveries()[0]

    def probe(_):
        records._append_apply_recovery_entry({
            "id": pending["id"], "status": "done", "resolution": "write_completed",
            "resultSummary": {"verified": True},
        })
        return {"status": "unknown", "reason": "An earlier read could not verify the write."}

    service.recovery_readback_probe = probe
    assert service.reconcile_apply_recovery(pending) is None
    assert records._active_apply_recoveries() == []
    settled = records._coalesced_apply_recoveries(include_resolved=True)[0]
    assert settled["status"] == "done" and settled["resultSummary"] == {"verified": True}


def test_domain_reload_records_unknown_and_settles_on_reconnect_without_blocking(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    gateway = _make_gateway(tmp_path)
    service = gateway.approval_transactions
    ui_pushes: list[list[dict]] = []
    service.on_recovery_changed = lambda: ui_pushes.append(
        gateway.checkpoint_recovery.list_interrupted_apply_recoveries()["recoveries"]
    )
    unity_live_state = {"Avatar/Body": False}
    reconnected = {"ready": False}

    def toggle_active(args: dict) -> dict:
        go = args["gameObjectPath"]
        target_active = args["active"]
        if go == "Avatar/Body" and not reconnected["ready"]:
            unity_live_state[go] = target_active
            raise RuntimeError("Unity domain reload interrupted IPC connection")
        unity_live_state[go] = target_active
        return {
            "ok": True,
            "action": "set_gameobject_active",
            "preview": False,
            "newActive": target_active,
            "sceneSaved": False,
            "inMemoryReadback": True,
            "readbackVerified": True,
            "verified": True,
            "mutationStarted": True,
            "mutationApplied": True,
            "committed": True,
            "commitState": "committed",
        }

    service.register_write_handler("vrcforge_set_gameobject_active", "Set active", "medium", toggle_active)

    failed = _approve_and_apply(
        gateway,
        "vrcforge_set_gameobject_active",
        {"projectRoot": str(project), "gameObjectPath": "Avatar/Body", "active": True},
        session_id="sess-domain-reload",
    )
    assert failed["status"] in {"unknown", "failed"}

    listing = gateway.checkpoint_recovery.list_interrupted_apply_recoveries()
    assert listing["blockingWrites"] is False
    assert listing["activeCount"] == 1
    rec = listing["recoveries"][0]
    assert rec["status"] == "unknown"
    assert rec["blockingWrites"] is False
    assert rec["affectedTargets"] == ["Avatar/Body"]

    service.recovery_readback_probe = lambda item: {
        "status": "done"
        if unity_live_state.get(item["readbackHint"]["gameObjectPath"]) == item["readbackHint"]["active"]
        else "not_executed",
        "readback": {"activeSelf": unity_live_state.get(item["readbackHint"]["gameObjectPath"])},
    }

    reconciled = service.reconcile_unsettled_apply_recoveries(project_root=str(project))
    assert len(reconciled) == 1
    assert reconciled[0]["status"] == "done"
    assert reconciled[0]["needsUserAttention"] is False

    # Model receives settled notification and frontend receives push update.
    notices = service.consume_settled_recovery_notices(project_root=str(project), session_id="sess-domain-reload")
    assert len(notices) == 1
    assert notices[0]["status"] == "done"
    assert notices[0]["affectedTargets"] == ["Avatar/Body"]
    assert ui_pushes and ui_pushes[-1] == []

    # Follow-up write succeeds cleanly without any global write-block gate.
    reconnected["ready"] = True
    after = _approve_and_apply(
        gateway,
        "vrcforge_set_gameobject_active",
        {"projectRoot": str(project), "gameObjectPath": "Avatar/Body", "active": False},
    )
    assert after["status"] == "done"
    assert unity_live_state["Avatar/Body"] is False


def test_interrupted_write_does_not_block_or_probe_different_target(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    gateway = _make_gateway(tmp_path)
    service = gateway.approval_transactions
    probed_ids: list[str] = []
    service.recovery_readback_probe = lambda item: probed_ids.append(item["id"]) or {"status": "done"}

    def write_handler(args: dict) -> dict:
        if args["gameObjectPath"] == "Avatar/Body":
            raise RuntimeError("Unity timeout")
        return {
            "ok": True,
            "action": "set_gameobject_active",
            "preview": False,
            "newActive": args["active"],
            "sceneSaved": True,
            "persistedReadback": True,
            "verified": True,
            "mutationStarted": True,
            "mutationApplied": True,
            "committed": True,
            "commitState": "committed",
        }

    service.register_write_handler("vrcforge_set_gameobject_active", "Set active", "medium", write_handler)
    _approve_and_apply(
        gateway,
        "vrcforge_set_gameobject_active",
        {"projectRoot": str(project), "gameObjectPath": "Avatar/Body", "active": True},
    )
    assert len(gateway.checkpoint_recovery._active_apply_recoveries()) == 1

    # Immediate write to a DIFFERENT target proceeds without waiting on or settling Avatar/Body.
    other = _approve_and_apply(
        gateway,
        "vrcforge_set_gameobject_active",
        {"projectRoot": str(project), "gameObjectPath": "Avatar/Hair", "active": False},
    )
    assert other["status"] == "done"
    assert probed_ids == []
    assert len(gateway.checkpoint_recovery._active_apply_recoveries()) == 1


def test_same_target_write_settles_prior_recovery_before_preview_prepare(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    gateway = _make_gateway(tmp_path)
    service = gateway.approval_transactions
    events: list[str] = []
    live_state = {"Avatar/Body": False}

    def prepare(args: dict, _preview) -> tuple[dict, dict]:
        events.append(f"preview:active={live_state[args['gameObjectPath']]}")
        return args, {"currentActive": live_state[args["gameObjectPath"]], "requestedActive": args["active"]}

    def execute(args: dict) -> dict:
        go = args["gameObjectPath"]
        live_state[go] = args["active"]
        if len(events) == 1:
            raise RuntimeError("Unity disconnected after mutating Avatar/Body")
        events.append(f"write:{args['active']}")
        return {"ok": True, "action": "set_gameobject_active", "preview": False,
                "newActive": live_state[go], "readback": {"gameObjectPath": go, "active": live_state[go]},
                "readbackVerified": live_state[go] == args["active"]}

    service.register_write_handler(
        "vrcforge_set_gameobject_active",
        "Set active",
        "medium",
        execute,
        request_preparer=prepare,
    )
    _approve_and_apply(
        gateway,
        "vrcforge_set_gameobject_active",
        {"projectRoot": str(project), "gameObjectPath": "Avatar/Body", "active": True},
    )

    def probe(item: dict) -> dict:
        events.append(f"probe:{item['id']}")
        return {"status": "done", "readback": {"activeSelf": live_state["Avatar/Body"]}}

    service.recovery_readback_probe = probe
    req = service.create_apply_request(
        {
            "target_tool": "vrcforge_set_gameobject_active",
            "arguments": {"projectRoot": str(project), "gameObjectPath": "Avatar/Body", "active": False},
        }
    )
    assert events[1].startswith("probe:")
    assert events[2] == "preview:active=True"
    assert events[3] == "write:False"
    assert req["settledRecoveries"][0]["status"] == "done"
    assert gateway.checkpoint_recovery._active_apply_recoveries() == []


def test_undetermined_probe_and_rollback_failure_flag_attention_without_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = _make_project(tmp_path)
    gateway = _make_gateway(tmp_path)
    service = gateway.approval_transactions
    service.register_write_handler(
        "vrcforge_set_gameobject_active",
        "Set active",
        "medium",
        lambda args: (_ for _ in ()).throw(RuntimeError("crash"))
        if args["gameObjectPath"] in {"Avatar/DeletedObj", "Avatar/BadRollback"}
        else {
            "ok": True,
            "action": "set_gameobject_active",
            "preview": False,
            "newActive": args["active"],
            "sceneSaved": True,
            "persistedReadback": True,
            "verified": True,
            "mutationStarted": True,
            "mutationApplied": True,
            "committed": True,
            "commitState": "committed",
        },
    )

    _approve_and_apply(
        gateway,
        "vrcforge_set_gameobject_active",
        {"projectRoot": str(project), "gameObjectPath": "Avatar/DeletedObj", "active": True},
    )

    # Probe via dashboard_server's real readback logic when target GameObject is gone.
    monkeypatch.setattr(
        ds.RECOVERY_READBACK,
        "unity_status",
        SimpleNamespace(build_unity_status_snapshot=lambda **_kw: {"connected": True}),
    )
    monkeypatch.setattr(
        unity_scene,
        "get_gameobject_sync",
        lambda _params: {"ok": False, "code": "gameobject_not_found", "error": "Not found"},
    )
    rec = gateway.checkpoint_recovery._active_apply_recoveries()[0]
    probe = ds.RECOVERY_READBACK.probe_interrupted_apply_recovery_readback(rec)
    settled = service.reconcile_apply_recovery(rec, probe_result=probe)
    assert settled is not None
    assert settled["status"] == "unknown"
    assert settled["needsUserAttention"] is True
    assert settled["autoReconcileStatus"] == "undetermined"
    assert settled["affectedTargets"] == ["Avatar/DeletedObj"]

    # Rollback failure scenario also flags attention and preserves non-blocking behavior.
    _approve_and_apply(
        gateway,
        "vrcforge_set_gameobject_active",
        {"projectRoot": str(project), "gameObjectPath": "Avatar/BadRollback", "active": True},
    )
    rollback_rec = next(
        r for r in gateway.checkpoint_recovery._active_apply_recoveries()
        if r["affectedTargets"] == ["Avatar/BadRollback"]
    )
    gateway.checkpoint_recovery.checkpoint_restore_prepare_handler = lambda _root, **_kw: {"ok": True, "scenes": []}
    gateway.checkpoint_recovery.checkpoint_restore_handler = lambda _root, _ctx: {"ok": False, "error": "Reload failed"}
    restore_res = gateway.checkpoint_recovery.restore_checkpoint(
        {"checkpointId": rollback_rec["checkpointId"], "recoveryId": rollback_rec["id"], "preview": False}
    )
    assert restore_res["ok"] is False
    updated_rec = gateway.checkpoint_recovery._select_apply_recovery({"recoveryId": rollback_rec["id"]})
    assert updated_rec["status"] == "rollback_failed"
    assert updated_rec["needsUserAttention"] is True
    assert updated_rec["affectedTargets"] == ["Avatar/BadRollback"]

    # Other writes still proceed normally despite unresolved attention records.
    other = _approve_and_apply(
        gateway,
        "vrcforge_set_gameobject_active",
        {"projectRoot": str(project), "gameObjectPath": "Avatar/Other", "active": True},
    )
    assert other["status"] == "done"


def test_active_unity_job_records_pending_and_settles_when_job_finishes(tmp_path: Path) -> None:
    project = _make_project(tmp_path)
    gateway = _make_gateway(tmp_path)
    service = gateway.approval_transactions
    job_id = "f" * 32

    def interrupted_job(_args: dict) -> dict:
        return {
            "ok": False,
            "status": "transport_error",
            "jobId": job_id,
            "mutationStarted": True,
            "commitState": "unknown",
            "unityJobState": {"jobId": job_id, "startedForThisJob": True},
            "error": "Timeout polling Unity background job",
        }

    service.register_write_handler("vrcforge_setup_outfit", "Setup outfit", "high", interrupted_job)
    _approve_and_apply(
        gateway,
        "vrcforge_setup_outfit",
        {"projectRoot": str(project), "avatarPath": "Avatar", "jobId": job_id},
    )
    rec = gateway.checkpoint_recovery._active_apply_recoveries()[0]
    assert rec["status"] == "pending"
    assert rec["jobId"] == job_id
    assert rec["blockingWrites"] is False

    poll_state = {"done": False}
    service.recovery_readback_probe = lambda _item: (
        {"status": "done", "readback": {"jobId": job_id, "status": "completed"}}
        if poll_state["done"]
        else {"status": "pending", "jobId": job_id, "readback": {"status": "running"}}
    )
    first_poll = service.reconcile_unsettled_apply_recoveries(project_root=str(project))
    assert len(first_poll) == 1 and first_poll[0]["status"] == "pending"
    assert service.reconcile_unsettled_apply_recoveries(project_root=str(project)) == []
    poll_state["done"] = True
    settled = service.reconcile_unsettled_apply_recoveries(project_root=str(project))
    assert len(settled) == 1 and settled[0]["status"] == "done"


def test_replay_rc5_face_tracking_import_deadlock_no_longer_deadlocks(
    receipt, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replay KNOWN_ISSUES RC5 scenario: import interrupted on domain reload must not lock subsequent writes."""
    for marker in ("Packages", "ProjectSettings"):
        (receipt.project / marker).mkdir(exist_ok=True)
    call = {
        key: receipt.status[key]
        for key in ("projectPath", "unityPackagePath", "expectedSha256", "expectedSize", "expectedAssetPaths", "interactive")
    }
    calls = [
        ("vrc_import_unitypackage", call),
        ("vrc_refresh_asset_database", {"projectPath": str(receipt.project), "resolvePackages": False, "packageResolveTimeoutSeconds": 120}),
    ]
    identity, digest = capture_regular_file(receipt.package, label="FaceTracking.unitypackage")
    identity["sha256"] = digest
    import_args = install_prepared_calls(
        {"projectPath": str(receipt.project)},
        calls,
        {
            "kind": "unitypackage_import",
            "queue": [{"role": "target", "identity": identity, "materializationIndex": None}],
            "materializations": [],
            "targetIndex": 0,
            "expectedAssetPaths": receipt.status["expectedAssetPaths"],
            "projectIdentity": {"projectPath": str(receipt.project)},
        },
    )
    gateway = _make_gateway(receipt.root)
    service = gateway.approval_transactions
    initial = {**receipt.status, "pending": True, "status": "pending", "commitState": "pending", "startedForThisJob": True}
    failed = {
        "ok": False,
        "jobId": receipt.status["jobId"],
        "status": "transport_error",
        "failureLayer": "unity_core_job_polling",
        "unityImports": [],
        "mutationStarted": True,
        "committed": True,
        "commitState": "unknown",
        "checkpointRecoveryRequired": True,
        "error": "Domain reload dropped Unity asset readback after FaceTracking import.",
        "unityJobState": {"jobId": receipt.status["jobId"], "startedForThisJob": True},
    }

    def import_handler(_arguments: dict) -> dict:
        _journal_import_progress(activeImportIndex=0, importDispatched=True)
        current_approved_unity_execution().claim("vrc_import_unitypackage", call, receipt.project).complete()
        _journal_import_progress(jobReceipt=initial)
        for owner in (transactions, transaction_dispatch):
            monkeypatch.setattr(owner, "utc_now_iso", lambda: receipt.approval["failedAt"])
        return copy.deepcopy(failed)

    service.register_write_handler(
        "vrcforge_import_outfit_package",
        "Import face-tracking package",
        "medium",
        import_handler,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=build_prepared_execution_plan,
        checkpoint_prepare_handler=lambda _root, _args: {"ok": True},
    )
    service.register_write_handler(
        "vrcforge_set_gameobject_active",
        "Set active",
        "medium",
        lambda args: {
            "ok": True,
            "action": "set_gameobject_active",
            "preview": False,
            "newActive": args["active"],
            "sceneSaved": True,
            "persistedReadback": True,
            "verified": True,
            "mutationStarted": True,
            "mutationApplied": True,
            "committed": True,
            "commitState": "committed",
        },
    )

    monkeypatch.setattr(transactions, "utc_now_iso", lambda: receipt.approval["approvedAt"])
    monkeypatch.setattr(type(service), "_scan_mutation", lambda *a: nullcontext({}))

    prepared = service.prepare_external_mcp_write("vrcforge_import_outfit_package", import_args)
    import_res = service.execute_prepared_external_mcp_write(prepared)
    assert import_res["status"] in {"unknown", "pending", "partial"}

    recoveries = gateway.checkpoint_recovery.list_interrupted_apply_recoveries()
    assert recoveries["blockingWrites"] is False
    assert recoveries["activeCount"] == 1
    assert recoveries["recoveries"][0]["status"] == "pending"
    assert recoveries["recoveries"][0]["jobId"] == receipt.status["jobId"]

    # Previously this next write hit a global recovery deadlock; now it succeeds immediately.
    next_write = _approve_and_apply(
        gateway,
        "vrcforge_set_gameobject_active",
        {"projectRoot": str(receipt.project), "gameObjectPath": "Avatar/Hair", "active": True},
    )
    assert next_write["status"] == "done"

    # Once Unity reconnects and reports completed job status, auto-reconciliation settles the import cleanly.
    reconciled = service.reconcile_unitypackage_import_recovery(
        {"projectPath": str(receipt.project), "jobId": receipt.status["jobId"]},
        receipt.status,
    )
    assert len(reconciled) == 1
    assert reconciled[0]["status"] == "partial"
    assert gateway.checkpoint_recovery._active_apply_recoveries() == []


def test_known_failures_and_unverified_pending_do_not_record_unknown_or_attention(tmp_path: Path, monkeypatch) -> None:
    project = _make_project(tmp_path)
    gateway = _make_gateway(tmp_path)
    service = gateway.approval_transactions

    def partial_write(_args: dict) -> dict:
        return {"ok": True, "readbackVerified": False, "assetPath": "Assets/Mat.mat"}

    def unverified_write(_args: dict) -> dict:
        return {"ok": True, "assetPath": "Assets/Mat.mat"}

    def sync_reject(_args: dict) -> dict:
        return {
            "ok": False,
            "error": "Target asset does not exist.",
            "mutationStarted": False,
            "committed": False,
            "commitState": "not_started",
        }

    service.register_write_handler("vrcforge_partial_write", "Partial", "medium", partial_write)
    service.register_write_handler("vrcforge_unverified_write", "Unverified", "medium", unverified_write)
    service.register_write_handler("vrcforge_sync_reject", "Reject", "medium", sync_reject)

    partial_res = _approve_and_apply(
        gateway, "vrcforge_partial_write", {"projectRoot": str(project), "assetPath": "Assets/Mat.mat"},
        session_id="sess-known-states",
    )
    assert partial_res["status"] == "partial"

    unverified_res = _approve_and_apply(
        gateway, "vrcforge_unverified_write", {"projectRoot": str(project), "assetPath": "Assets/Mat.mat"},
        session_id="sess-known-states",
    )
    assert unverified_res["status"] == "pending"
    assert unverified_res["outcome"].get("readbackTarget") == "Assets/Mat.mat"

    reject_res = _approve_and_apply(
        gateway, "vrcforge_sync_reject", {"projectRoot": str(project), "assetPath": "Assets/Mat.mat"},
        session_id="sess-known-states",
    )
    assert reject_res["status"] == "not_executed"

    listing = gateway.checkpoint_recovery.list_interrupted_apply_recoveries()
    assert listing["activeCount"] == 2
    assert {(row["targetTool"], row["status"]) for row in listing["recoveries"] if row["status"] in {"partial", "pending"}} == {
        ("vrcforge_partial_write", "partial"), ("vrcforge_unverified_write", "pending"),
    }
    assert all(row.get("needsUserAttention") is False and row.get("status") != "unknown" for row in listing["recoveries"])
    partial = next(row for row in listing["recoveries"] if row["targetTool"] == "vrcforge_partial_write")
    monkeypatch.setattr(ds.RECOVERY_READBACK, "unity_status", SimpleNamespace(build_unity_status_snapshot=lambda **_: {"connected": True}))
    probe = ds.RECOVERY_READBACK.probe_interrupted_apply_recovery_readback(partial)
    assert probe["status"] == "unavailable"
    observed = service.reconcile_apply_recovery(partial, probe_result=probe)
    assert observed["status"] == "partial" and observed["needsUserAttention"] is False
