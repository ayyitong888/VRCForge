"""Transactions retain one execution and never own a bystander's file on failure."""
import pytest

from approved_unity_execution import current_approved_unity_execution
from backend.unity import scene_authoring, transaction
from backend.unity.footprint import created_asset_hashes
from backend.unity.transaction_contract import CORE
from backend.workspace import processes
from tests.test_batch_writes import group, transaction_service
from unity_mcp_core_client import UnityMcpCoreClient


def _lost(group, monkeypatch, mode="roslyn_full_auto"):
    monkeypatch.setattr(UnityMcpCoreClient, "core_info", lambda self: {
        "projectPath": str(group["project"]), "projectId": "project", "instanceId": "first",
    })
    seen = []
    def disconnect(name, params, plan):
        execution = current_approved_unity_execution()
        seen.append(execution.diagnostic_context()["executionId"])
        execution.claim(CORE, plan, group["project"]).complete()
        group["apply"].append(plan)
        raise ConnectionError("lost response")
    monkeypatch.setattr(scene_authoring, "_invoke", disconnect)
    result = group["run"](mode)
    if mode == "approval":
        owner = group["owner"]
        assert result["status"] == "awaiting_approval" and not seen
        assert owner.approve(result["approvalId"])["ok"]
        result = owner.apply_approved({"approval_id": result["approvalId"]})
    assert result["status"] in {"unknown", "partial"}
    active, = group["owner"]._ports.checkpoint.active_apply_recoveries()
    return active, seen[0]


def test_disconnected_execution_cannot_be_replayed_or_settled_by_generic_probe(group, monkeypatch):
    active, core_id = _lost(group, monkeypatch)
    owner = group["owner"]
    reads = []
    def read(self, tool_name, *, execution_context, observation=None):
        reads.append((tool_name, execution_context["executionId"]))
    monkeypatch.setattr(UnityMcpCoreClient, "__init__", lambda self, *a, **kw: None)
    monkeypatch.setattr(UnityMcpCoreClient, "recover_write_operation", read)
    owner.reconcile_apply_recovery(active, probe_result={"status": "rolled_back", "readback": {"covered": True}})
    recheck = owner.recheck_apply_recovery(active["id"], lambda _: {"status": "verified", "evidence": {"covered": True}})
    assert recheck and not recheck["settled"]
    assert group["run"]()["status"] in {"not_executed", "denied"}
    assert len(group["apply"]) == len(group["checkpoint"]) == 1
    assert reads and set(reads) == {(CORE, core_id)}
    latest, = owner._ports.checkpoint.active_apply_recoveries()
    assert latest["transactionOperation"]["executionId"] == core_id != latest["executionId"]
    assert "createdAssetPostState" not in latest["checkpoint"]


def test_late_refusal_retains_the_unmodified_transaction_after_restart(group, monkeypatch, tmp_path):
    from tests.test_mcp_write_transaction_contract import _gateway

    active, core_id = _lost(group, monkeypatch)
    reopened = _gateway(tmp_path).approval_transactions
    monkeypatch.setattr(UnityMcpCoreClient, "__init__", lambda self, *a, **kw: None)

    def lookup(self, name, *, execution_context, observation=None):
        assert name == CORE and execution_context == {"executionId": core_id}
        return {"structuredContent": {"success": True, "data": {
            "ok": False, "mutationStarted": False, "failedStep": "x", "error": "not started"}}}

    monkeypatch.setattr(UnityMcpCoreClient, "recover_write_operation", lookup)
    outcome = reopened.recheck_apply_recovery(active["id"], lambda _: pytest.fail("generic probe"))
    assert outcome["settled"] and outcome["recheck"]["status"] == "not_executed"
    rows = outcome["recheck"]["readback"]["stepResults"]
    assert all(row["status"] == "not_executed" and row["changed"] is False for row in rows)
    assert not any(row["recoveryRequired"] for row in rows)
    assert len(group["apply"]) == 1


def test_failure_preserves_unowned_file_and_does_not_certify_restore(group, monkeypatch):
    path = group["project"] / "Assets/x.mat"
    def fail(name, params, plan):
        current_approved_unity_execution().claim(CORE, plan, group["project"]).complete()
        path.write_text("external", encoding="utf-8")
        return {"ok": False, "mutationStarted": True, "failedStep": "y", "cancelled": True,
                "rolledBack": True, "rollbackErrors": [], "status": "rolled_back", "error": "stop"}
    monkeypatch.setattr(scene_authoring, "_invoke", fail)
    result = group["run"]()
    owner = group["owner"]
    active, = owner._ports.checkpoint.active_apply_recoveries()
    assert "createdAssetPostState" not in active["checkpoint"]
    assert "Assets/x.mat" in result["result"]["transactionReadback"]["changedFiles"]
    assert owner._resolve_apply_recoveries_for_checkpoint(active["checkpointId"], resolution="restored",
                                                         restore_payload={"covered": True}) == []
    assert owner._ports.checkpoint.active_apply_recoveries() and path.read_text() == "external"


@pytest.mark.parametrize("bad", ["no_disk", "foreign_output", "pending"])
def test_success_requires_complete_owned_side_effects(group, monkeypatch, bad):
    invoke = scene_authoring._invoke

    def invalid(name, params, plan):
        receipt = invoke(name, params, plan)
        if bad == "no_disk":
            (group["project"] / plan["scope"]["absent"][0]).unlink()
        elif bad == "foreign_output":
            receipt["outputs"] = {"unapproved.material": {}}
        else:
            receipt["pending"] = True
        return receipt

    monkeypatch.setattr(scene_authoring, "_invoke", invalid)
    result = group["run"]()
    assert result["status"] in {"unknown", "partial"}
    assert result["outcome"]["safeToRetry"] is False
    assert group["owner"]._ports.checkpoint.active_apply_recoveries()


def test_legacy_preview_cannot_start_a_write_group(group, monkeypatch):
    original = transaction.asset_previews._invoke_authoritative_unity_preview

    def old(*args):
        preview = original(*args)
        preview["scope"].pop("memory")
        return preview

    monkeypatch.setattr(transaction.asset_previews, "_invoke_authoritative_unity_preview", old)
    result = group["run"]()
    assert result["status"] == "not_executed"
    assert not group["apply"] and not group["checkpoint"]


@pytest.mark.parametrize("mode", ["approval", "auto", "roslyn_full_auto"])
@pytest.mark.parametrize("mismatch", [None, "file", "step", "missing", "unknown"])
def test_late_receipt_binds_original_id_and_post_state_without_replay(group, monkeypatch, mismatch, mode):
    active, core_id = _lost(group, monkeypatch, mode)
    assert len(group["review"]) == int(mode == "auto")
    owner = group["owner"]
    scope = group["apply"][0]["scope"]
    for name in scope["absent"]:
        (group["project"] / name).write_text("persisted")
    receipt = {"ok": True, "verified": True, "mutationStarted": True, "stepsCompleted": 2, "changed": True,
               "verifiedSteps": ["x", "y"], "persistedFiles": created_asset_hashes(group["project"], scope["absent"]),
               "createdAssetPaths": scope["absent"]}
    if mismatch == "file":
        (group["project"] / scope["absent"][0]).write_text("external")
    elif mismatch == "step":
        receipt["verifiedSteps"].reverse()
    elif mismatch == "missing":
        receipt.pop("persistedFiles")
    elif mismatch == "unknown":
        receipt["status"] = "unknown"
    monkeypatch.setattr(UnityMcpCoreClient, "__init__", lambda self, *a, **kw: None)

    def read(self, tool_name, *, execution_context, observation=None):
        assert tool_name == CORE and execution_context == {"executionId": core_id}
        return {"structuredContent": {"success": True, "data": receipt}}

    monkeypatch.setattr(UnityMcpCoreClient, "recover_write_operation", read)
    checked = owner.recheck_apply_recovery(active["id"], lambda _: pytest.fail("generic probe"))
    assert checked["settled"] is (mismatch is None), checked["recheck"]
    assert len(group["apply"]) == len(group["checkpoint"]) == 1
    assert len(group["review"]) == int(mode == "auto")
    if mismatch is None:
        assert checked["recovery"]["status"] == "done"
        rows = checked["recheck"]["readback"]["stepResults"]
        assert [(row["id"], row["status"]) for row in rows] == [("x", "verified"), ("y", "verified")]
        assert all(row["executionId"] == core_id for row in rows)
        assert checked["recovery"]["checkpoint"]["createdAssetPostState"] == receipt["persistedFiles"]
    else:
        pending, = owner._ports.checkpoint.active_apply_recoveries()
        assert "createdAssetPostState" not in pending["checkpoint"]
        if mismatch == "unknown":
            assert not pending["transactionOperation"]["terminal"]


@pytest.mark.parametrize("drift", [False, True])
def test_stop_needs_fresh_memory_and_reference_readback(group, monkeypatch, drift):
    original = transaction.asset_previews._invoke_authoritative_unity_preview

    def preview(*args):
        card = original(*args)
        if group["apply"] and drift:
            card["scope"]["memory"]["assets"]["unexpected"] = "changed"
        return card

    monkeypatch.setattr(transaction.asset_previews, "_invoke_authoritative_unity_preview", preview)
    group["result"] = {"ok": False, "mutationStarted": True, "failedStep": "y", "cancelled": True,
                       "startedStepIds": ["x", "y"], "completedStepIds": ["x"],
                       "rolledBack": True, "rollbackErrors": [], "createdAssetPaths": [], "error": "stop"}
    result = group["run"]()
    assert result["result"]["transactionReadback"]["scopeMatched"] is not drift
    assert result["result"]["recoveryVerified"] is not drift
    assert (result["status"] == "rolled_back") is not drift
    rows = result["result"]["stepResults"]
    assert all(row["recoveryVerified"] is not drift for row in rows)
    assert all(row["recoveryRequired"] is drift for row in rows)
    assert rows[1]["status"] == "failed" and not rows[1]["readbackVerified"]
    assert bool(group["owner"]._ports.checkpoint.active_apply_recoveries()) is drift
    assert len(group["apply"]) == 1 and len(group["preview"]) == 2


def test_public_card_has_read_sources_without_payloads(group):
    from chat_display_projection import display_approval
    source = {"stepId": "before", "runtimeTool": "vrcforge_read_text_file"}
    group["context"]["_batchReadReceipts"] = [{**source, "result": {"value": "private"}}]
    record = group["owner"]._ports.state.approvals[group["run"]("approval")["approvalId"]]
    assert display_approval(record)["preview"]["writeGroup"]["reads"] == [source]


def _undo_group(gateway, checkpoint_id, mode):
    from tests.test_checkpoint_restore_resume import _apply, _request, _restore_request

    gateway.approval_transactions.update_permission_state(mode, acknowledge_roslyn_risk=True)
    if mode != "roslyn_full_auto":
        return _apply(gateway, _request(gateway, checkpoint_id))
    receipt = _restore_request(gateway, checkpoint_id)
    assert receipt["autoApproved"] and not receipt["approval"].get("requiresExplicitApproval")
    return receipt


@pytest.mark.parametrize("mode", ["approval", "auto", "roslyn_full_auto"])
@pytest.mark.parametrize("drift", [False, True])
def test_completed_group_undo_needs_independent_readback_even_without_active_entry(group, monkeypatch, drift, mode):
    monkeypatch.setattr(processes, "project_editor_state", lambda path: "running")
    gateway = group["gateway"]
    service = gateway.checkpoint_recovery
    owner = group["owner"]
    owner.register_write_handler("vrcforge_restore_checkpoint", "Restore", "high", service.restore_checkpoint,
                                 request_preparer=service.prepare_restore_approval)
    result = group["run"]()
    assert result["status"] == "done" and not owner._ports.checkpoint.active_apply_recoveries()
    checkpoint_id = result["approval"]["checkpoint"]["id"]
    checkpoint = service._load_checkpoint(checkpoint_id)
    assert checkpoint["transactionOperation"]["terminal"] is True
    original = transaction.asset_previews._invoke_authoritative_unity_preview

    def recheck(*args):
        card = original(*args)
        if drift:
            card["scope"]["memory"]["assets"]["unexpected"] = "external"
        return card

    monkeypatch.setattr(transaction.asset_previews, "_invoke_authoritative_unity_preview", recheck)
    service.checkpoint_restore_prepare_handler = lambda *args, **kwargs: {"ok": True, "saved": False}
    service.checkpoint_restore_handler = lambda *args, **kwargs: {"ok": True}
    receipt = _undo_group(gateway, checkpoint_id, mode)
    payload = receipt["result"]
    assert all(not (group["project"] / name).exists() for name in checkpoint["archiveAbsentFiles"])
    assert payload["recoveryVerified"] is not drift
    rows = payload["transactionReadback"]["readback"]["stepResults"]
    assert all(row["status"] == "verified" and row["recoveryVerified"] is not drift for row in rows)
    assert all(row["recoveryRequired"] is drift for row in rows)
    assert payload["ok"] is not drift
    assert bool(owner._ports.checkpoint.active_apply_recoveries()) is drift
    if drift:
        assert payload["transactionReadback"]["readback"]["differentFields"] == ["memory"]
        assert payload["partialRestore"] and not payload["committed"]
    else:
        assert receipt["status"] == "done" and payload["persistedReadback"]


def test_restore_cannot_overtake_disconnected_execution(group, monkeypatch):
    from backend.tools.contracts import AgentGatewayError
    active, _ = _lost(group, monkeypatch)
    owner = group["owner"]
    for tool in ("vrcforge_restore_checkpoint", "vrcforge_resolve_interrupted_apply_recovery"):
        with pytest.raises(AgentGatewayError, match="Recheck"):
            owner._check_transaction_conflict(tool, {"recoveryId": active["id"]}, group["project"])
    with pytest.raises(AgentGatewayError, match="Recheck"):
        owner._check_transaction_conflict("vrcforge_restore_checkpoint", {"checkpointId": "earlier"}, group["project"])
    assert owner._owned_rollback("vrcforge_restore_checkpoint", {"checkpointId": active["checkpointId"],
                                "restoreResume": {"safetyCheckpointId": "safety"}}, group["context"]) == (None, None)


@pytest.mark.parametrize("mode", ["approval", "auto", "roslyn_full_auto"])
@pytest.mark.parametrize("fault", [None, "legacy", "reference", "packages", "meta", "reload"])
def test_separate_approved_scene_reload_needs_stable_identity(group, monkeypatch, fault, mode):
    monkeypatch.setattr(processes, "project_editor_state", lambda path: "running")
    owner, gateway, project = group["owner"], group["gateway"], group["project"]
    service = gateway.checkpoint_recovery
    owner.register_write_handler("vrcforge_restore_checkpoint", "Restore", "high", service.restore_checkpoint,
                                 request_preparer=service.prepare_restore_approval)
    original = transaction.asset_previews._invoke_authoritative_unity_preview
    invoke = scene_authoring._invoke
    scene = "Assets/Room.unity"
    paths = [scene, scene + ".meta"]
    for path in paths:
        (project / path).write_text("original")
    digests = created_asset_hashes(project, paths)

    def preview(*args):
        card = original(*args)
        scope = card["scope"]
        reopened = bool(group["apply"])
        handle = 2 if reopened else 1
        scope.update(scene=scene, existing=paths, sceneHandle=handle, files={scene: ["f" * 32, *digests.values()]})
        if fault == "meta" and reopened:
            scope["files"][scene].pop()
        memory = scope["memory"]
        memory["scene"] = {"path": scene, "handle": handle, "dirty": False,
                           "digest": ("a" if reopened and fault == "reference" else "b") * 64}
        if fault != "legacy":
            memory.update(live=("c" if reopened else "d") * 64,
                          packages=("e" if reopened and fault == "packages" else "f") * 64)
        return card

    def write(*args):
        result = invoke(*args)
        (project / scene).write_text("changed")
        result["persistedFiles"].update(created_asset_hashes(project, paths))
        return {**result, "sceneSaved": True}

    def stage(loaded):
        def state(value):
            return {"path": scene, "loaded": value, "active": value, "dirty": False}
        item = {"asset": scene, "before": state(not loaded), "after": state(loaded), "status": "succeeded"}
        return {"ok": True, "phase": "reload" if loaded else "prepare_restore", "projectPath": str(project),
                "transaction": {"items": [] if loaded and fault == "reload" else [item]}}

    monkeypatch.setattr(transaction.asset_previews, "_invoke_authoritative_unity_preview", preview)
    monkeypatch.setattr(scene_authoring, "_invoke", write)
    service.checkpoint_restore_prepare_handler = lambda *a, **kw: stage(False)
    service.checkpoint_restore_handler = lambda *a, **kw: stage(True)
    result = group["run"]()
    assert result["status"] == "done", result.get("error")
    cid = result["approval"]["checkpoint"]["id"]
    receipt = _undo_group(gateway, cid, mode)
    assert (project / scene).read_text() == "original"
    payload = receipt["result"]
    assert (receipt["status"] == "done") is (fault is None), payload.get("transactionReadback")
    assert payload["recoveryVerified"] is (fault is None)
    if not fault:
        facts = payload["transactionReadback"]["readback"]
        assert facts["restoreApprovalId"] == receipt["approval"]["id"]
        assert facts["executionId"] == payload["checkpoint"]["transactionOperation"]["executionId"]
    else:
        assert payload["partialRestore"] and payload["commitState"] == "partial"


def test_existing_asset_missing_meta_identity_is_not_a_recovery_baseline(tmp_path):
    from backend.tools.contracts import AgentGatewayError
    asset = "Assets/Q.mat"
    scope = {"project": str(tmp_path), "existing": [asset, asset + ".meta"], "absent": [],
             "objects": {}, "diff": [{}], "files": {asset: ["f" * 32, "1" * 64]},
             "memory": {"assets": {asset: "2" * 64}}}
    with pytest.raises(AgentGatewayError, match="baseline"):
        transaction.validate_baseline([{}], scope, tmp_path)


@pytest.mark.parametrize("fault", [
    None, "old", "live", "prepare", "dirty", "approval", "no_meta",
    "nested", "omit_directory", "unapproved_directory", "unbound_directory",
    "no_directory_meta", "duplicate_target", "extra_target", "orphan_meta",
])
def test_exact_asset_refresh_preserves_every_memory_identity(fault, tmp_path):
    from copy import deepcopy
    from backend.approval import restore_authorization, transaction_recovery as groups
    project = str(tmp_path)
    scene, asset = "Assets/Room.unity", "Assets/Folder/Sub/new.mat"
    directories = ["Assets/Folder", "Assets/Folder/Sub"] if fault in {
        "nested", "omit_directory", "unapproved_directory", "unbound_directory", "no_directory_meta",
    } else []
    paths = [asset, asset + ".meta", *(name + ".meta" for name in directories)]
    if fault == "no_directory_meta":
        paths.pop()
    if fault == "orphan_meta":
        paths.append("Assets/unbound.meta")
    targets = [asset, *reversed(directories)]
    if fault == "omit_directory":
        targets.pop()
    if fault == "duplicate_target":
        targets.append(asset)
    if fault == "extra_target":
        targets.append("Assets/other")
    scope = {"project": project, "scene": scene, "sceneHandle": 1, "files": {}, "objects": {},
             "existing": [], "absent": paths.copy(), "memory": {"assets": {}},
             "directories": [] if fault == "unapproved_directory" else directories,
             "saveCallbacksMayAffectOtherAssets": False}
    if fault != "old":
        scope["memory"].update(live="1" * 64, packages="2" * 64)
    if fault == "no_meta":
        scope["absent"].pop()
    current = deepcopy(scope)
    current["sceneHandle"] = 2
    if fault == "live":
        current["memory"]["live"] = "3" * 64
    recovery = {"checkpointId": "cp", "approvalId": "write", "executionId": "host",
                "transactionOperation": {"scope": scope, "executionId": "core"}}
    approval = {"id": "restore", "status": "applying", "targetTool": "vrcforge_restore_checkpoint",
                "projectRoot": project, "approvedAt": "now", "executionId": "undo",
                "requiresExplicitApproval": fault != "approval", "arguments": {"checkpointId": "cp"}}
    state = {"path": scene, "loaded": True, "active": True, "dirty": False}
    item = {"asset": scene, "before": state, "after": {**state, "dirty": fault == "dirty"}, "status": "succeeded"}
    payload = {"checkpointId": "cp", "ok": True,
               "checkpoint": {"id": "cp", "approvalId": "write", "executionId": "host",
                              "assetFootprint": {"archiveFiles": [], "archiveAbsentFiles": paths,
                                                 "archiveAbsentDirectories": [] if fault == "unbound_directory" else directories}},
               "unityRestorePrepare": {"ok": True, "phase": "prepare_restore", "projectPath": project,
                                       "scenes": [], "mutationStarted": False,
                                       "checkpointFiles": [] if fault == "prepare" else targets},
               "unityReload": {"ok": True, "phase": "reload", "projectPath": project,
                               "transaction": {"items": [item]}}}
    with restore_authorization.applying(approval):
        assert groups._approved_reopen(recovery, payload, current) == ("restore" if fault in (None, "nested") else None)
    assert groups._approved_reopen(recovery, payload, current) is None


@pytest.mark.parametrize("case,allowed", [
    ("same", True), ("rotation", True), ("associated_dirty", True), ("boundary", True),
    ("too_large", False), ("independent_dirty", False), ("other_dirty", False), ("invalid_bit", False),
    ("nan", False), ("infinity", False), ("malformed", False), ("truncated", False),
    ("missing", False), ("extra", False), ("changed_digest", False), ("signed_zero_dirty", False),
    ("noncanonical", False), ("no_approval", False), ("dirty_scene", False),
])
def test_rotation_noise_only_after_verified_reopen(case, allowed, tmp_path):
    import base64
    import struct
    from copy import deepcopy
    from backend.approval import restore_authorization, transaction_recovery as groups

    project, scene = str(tmp_path), "Assets/S.unity"
    def row(bit=0, x=0.0):
        return struct.pack("<Bffff", bit, x, 0., 0., 1.)

    def encode(data):
        return base64.b64encode(data).decode("ascii")

    def stage(loaded):
        def state(flag):
            return {"path": scene, "loaded": flag, "active": flag, "dirty": False}
        item = {"asset": scene, "before": state(not loaded), "after": state(loaded), "status": "succeeded"}
        return {"ok": True, "phase": "reload" if loaded else "prepare_restore",
                "projectPath": project, "transaction": {"items": [item]}}

    witness = {"path": scene, "dirty": False, "digest": "a" * 64, "handle": 1,
               "transformState": encode(row() + row())}
    scope = {"scene": scene, "sceneHandle": 1, "project": project, "files": {scene: ["guid", "file", "meta"]},
             "memory": {"scene": witness, "live": "d" * 64, "packages": "b" * 64}}
    recovery = {"approvalId": "write", "executionId": "host", "checkpointId": "cp",
                "transactionOperation": {"scope": scope}}
    payload = {"checkpointId": "cp", "ok": True, "unityRestorePrepare": stage(False), "unityReload": stage(True),
               "checkpoint": {"id": "cp", "approvalId": "write", "executionId": "host"}}
    approval = {"id": "undo", "executionId": "restore", "targetTool": "vrcforge_restore_checkpoint",
                "requiresExplicitApproval": case != "no_approval", "approvedAt": "now", "status": "applying",
                "arguments": {"checkpointId": "cp"}, "projectRoot": project}
    current = deepcopy(scope)
    after = current["memory"]["scene"]
    current["memory"]["live"] = "e" * 64
    current["sceneHandle"] = after["handle"] = 2
    x = {"same": 0., "independent_dirty": 0., "boundary": 2**-22, "too_large": 3 * 2**-23,
         "nan": float("nan"), "infinity": float("inf"), "signed_zero_dirty": -0.}.get(case, 2**-23)
    bit = 2 if case == "invalid_bit" else int(case in {"independent_dirty", "associated_dirty", "signed_zero_dirty"})
    raw = row(bit, x) + row(int(case == "other_dirty"))
    after["transformState"] = encode(raw)
    if case == "malformed":
        after["transformState"] += "!"
    if case == "truncated":
        after["transformState"] = encode(raw[:-1])
    if case == "missing":
        del after["transformState"]
    if case == "extra":
        after["transformState"] = encode(raw + row())
    if case == "changed_digest":
        after["digest"] = "c" * 64
    if case == "dirty_scene":
        after["dirty"] = True
    if case == "noncanonical":
        after["transformState"] = encode(raw)[:-3] + "x=="
    with restore_authorization.applying(approval):
        assert groups._approved_reopen(recovery, payload, current) == ("undo" if allowed else None)


@pytest.fixture
def unsettled_group(transaction_service):
    from backend.unity.transaction_contract import NAME
    gateway, project = transaction_service
    owner = gateway.approval_transactions
    row = {"id": "unfinished", "approvalId": "original", "checkpointId": "original-checkpoint",
           "targetTool": NAME, "status": "rollback_failed", "resolution": "restore_readback_pending",
           "projectRoot": str(project), "transactionOperation": {
               "terminal": True, "restoreReadbackPending": True,
               "scope": {"absent": ["Assets/a.mat", "Assets/a.mat.meta"], "existing": [],
                         "directories": [], "objects": {"object-id": {}}}}}
    return owner, project, row


def test_terminal_incident_blocks_ordinary_writers_before_and_after_admission(unsettled_group, monkeypatch):
    from backend.tools.contracts import AgentGatewayError
    from backend.unity.transaction_contract import NAME, OPERATIONS
    owner, project, row = unsettled_group
    def no_probe(*args, **kwargs):
        pytest.fail("A write request cannot clear an active terminal transaction.")
    monkeypatch.setattr(type(owner), "reconcile_apply_recovery", no_probe)
    for status, pending in (("rollback_failed", False), ("unknown", False), ("unknown", True)):
        operation = {**row["transactionOperation"], "restoreReadbackPending": pending}
        owner._ports.checkpoint.append_apply_recovery_entry({
            **row, "status": status, "transactionOperation": operation,
            "resolution": "restore_readback_pending" if pending else "",
        })
        for tool, args in ((OPERATIONS["material"][0], {"materialPath": "Assets/a.mat"}),
                           (OPERATIONS["curve"][0], {"clipPath": "Assets/new.anim"}),
                           ("vrcforge_save_scene", {}), ("vrcforge_shell_execute", {"classification_snapshot": {"readOnly": False}}),
                           (NAME, {})):
            with pytest.raises(AgentGatewayError, match=row["id"]) as exc:
                owner.reconcile_apply_recoveries_for_target(project_root=project, target_tool=tool, arguments=args)
            assert exc.value.status_code == 409 and exc.value.external_error["mutationStarted"] is False
            with pytest.raises(AgentGatewayError, match=row["id"]) as exc:
                owner._check_transaction_conflict(tool, args, project)
            assert exc.value.status_code == 409
    owner._ports.checkpoint.append_apply_recovery_entry({**row, "status": "restored"})
    owner._check_transaction_conflict(NAME, {}, project)


def test_terminal_incident_project_scope_and_exact_selectors(unsettled_group):
    from backend.tools.contracts import AgentGatewayError
    owner, project, row = unsettled_group
    owner._ports.checkpoint.append_apply_recovery_entry(row)
    check = owner._check_transaction_conflict
    for tool in ("vrcforge_restore_checkpoint", "vrcforge_resolve_interrupted_apply_recovery"):
        check(tool, {"checkpointId": row["checkpointId"]}, project)
        check(tool, {"recovery_id": row["id"]}, project)
        check(tool, {"id": row["id"], "checkpoint_id": row["checkpointId"]}, project)
        for args in ({}, {"checkpointId": "other"}, {"recoveryId": "other"},
                     {"recoveryId": row["id"], "checkpointId": "other"},
                     {"checkpointId": row["checkpointId"], "checkpoint_id": "other"}):
            with pytest.raises(AgentGatewayError, match=row["id"]) as exc:
                check(tool, args, project)
            assert exc.value.status_code == 409
    check("vrcforge_shell_execute", {"classification_snapshot": {"readOnly": True}}, project)
    for args in ({"assetPath": "Assets/a.mat"}, {"materialPath": "assets/A.MAT"},
                 {"arguments": {"material_path": "Assets/a.mat"}}, {"globalObjectId": "object-id"}):
        with pytest.raises(AgentGatewayError, match=row["id"]):
            check("writer", args, None)
        check("writer", args, project.parent / "Different")
    check("writer", {"assetPath": "Assets/no-match.mat"}, None)


def test_terminal_incident_blocks_existing_internal_and_external_approvals(unsettled_group):
    from backend.tools.contracts import AgentGatewayError
    from backend.unity.transaction_contract import OPERATIONS
    owner, project, row = unsettled_group
    tool = OPERATIONS["material"][0]
    owner.register_write_handler(tool, "Material", "medium", lambda _: pytest.fail("handler ran"),
                                 requires_approved_execution_context=True, pre_write_checkpoint_required=True,
                                 approved_execution_plan_builder=lambda args: [("vrc_test_write", {})])
    args = {"projectPath": str(project), "materialPath": "Assets/a.mat"}
    request = {"target_tool": tool, "arguments": args, "reason": "test"}
    approval = owner.create_apply_request(request, internal_wrapper=True)["approval"]["id"]
    owner.approve(approval)
    prepared = owner.prepare_external_mcp_write(tool, args)
    owner._ports.checkpoint.append_apply_recovery_entry(row)
    for action in (lambda: owner.create_apply_request(request, internal_wrapper=True),
                   lambda: owner.prepare_external_mcp_write(tool, args),
                   lambda: owner.apply_approved({"approval_id": approval}),
                   lambda: owner.execute_prepared_external_mcp_write(prepared)):
        with pytest.raises(AgentGatewayError, match=row["id"]) as exc:
            action()
        assert exc.value.status_code == 409
    assert len(owner._ports.state.approvals) == 1


def test_active_transaction_allows_authoritative_previews_only(unsettled_group):
    from backend.tools.contracts import AgentGatewayError, PreparedWritePreview
    owner, project, row = unsettled_group
    owner._ports.checkpoint.append_apply_recovery_entry(row)
    tool = "vrcforge_test_readonly_preview"
    def prepare(args, _):
        return args, PreparedWritePreview({"ok": True}) if args.get("dry_run") else None
    owner.register_write_handler(tool, "Preview", "medium", lambda _: pytest.fail("handler ran"),
                                 request_preparer=prepare, requires_approved_execution_context=False,
                                 pre_write_checkpoint_required=False)
    args = {"projectRoot": str(project), "dry_run": True}
    preview = owner.create_apply_request({"target_tool": tool, "arguments": args})
    assert preview["nonWrite"] and not preview["mutationStarted"]
    prepared = owner.prepare_external_mcp_write(tool, args)
    assert owner.execute_prepared_external_mcp_write(prepared)["nonWrite"]
    with pytest.raises(AgentGatewayError, match=row["id"]):
        owner.prepare_external_mcp_write(tool, {"projectRoot": str(project), "preview": True})


@pytest.mark.parametrize("admission", ["approved", "approving", "external"])
def test_incident_appearing_in_queue_rejects_before_approval_transition(unsettled_group, monkeypatch, admission):
    from backend.tools.contracts import AgentGatewayError
    from backend.unity.transaction_contract import OPERATIONS
    owner, project, row = unsettled_group
    tool = OPERATIONS["material"][0]
    owner.register_write_handler(tool, "Material", "medium", lambda _: pytest.fail("handler ran"),
                                 requires_approved_execution_context=True, pre_write_checkpoint_required=True,
                                 approved_execution_plan_builder=lambda args: [("vrc_test_write", {})])
    args = {"projectPath": str(project), "materialPath": "Assets/a.mat"}
    if admission == "external":
        prepared = owner.prepare_external_mcp_write(tool, args)
        action = lambda: owner.execute_prepared_external_mcp_write(prepared)
    else:
        request = owner.create_apply_request({"target_tool": tool, "arguments": args, "reason": "test"},
                                             internal_wrapper=True)
        approval = request["approval"]["id"]
        if admission == "approved":
            owner.approve(approval)
        action = lambda: owner.apply_approved({"approval_id": approval})

    reserve = type(owner)._project_write_lane
    def arrive(service, *args, **kwargs):
        if admission == "approving":
            owner.approve(approval)
        service._ports.checkpoint.append_apply_recovery_entry(row)
        return reserve(service, *args, **kwargs)

    monkeypatch.setattr(type(owner), "_project_write_lane", arrive)
    with pytest.raises(AgentGatewayError, match=row["id"]) as exc:
        action()
    assert exc.value.status_code == 409 and exc.value.external_error["mutationStarted"] is False
    assert not owner._ports.state.in_flight_apply_writes
    if admission != "external":
        assert owner._ports.state.approvals[approval]["status"] == "approved"
    key, acquired = owner._try_acquire_project_write(project)
    assert acquired
    owner._release_project_write(key)


@pytest.mark.parametrize("started,restored", [([], False), (["x"], False), (["x"], True), (["x", "y"], True)])
def test_recovery_only_claims_steps_that_entered_apply(group, started, restored):
    from backend.approval.transaction_steps import batch_write_failure
    group["result"] = {"ok": False, "error": "cancelled", "cancelled": True,
                       "failedStep": started[-1] if started else "x", "mutationStarted": bool(started),
                       "startedStepIds": started, "completedStepIds": started[:-1],
                       "rolledBack": restored, "rollbackErrors": [] if restored else ["not reverted"],
                       "createdAssetPaths": []}
    result = group["run"]()["result"]
    summary = batch_write_failure(group["source"], result)
    assert summary.get("notExecuted", []) == ["x", "y"][len(started):]
    assert summary.get("restoredStepIds", []) == (started if restored else [])
    assert bool(summary.get("recoveryRequired")) == bool(started and not restored)
    for row in result["stepResults"][len(started):]:
        assert row["dispatched"] is False and row["changed"] is False


def test_recovery_aggregates_by_source_without_guessing_from_failed_position():
    from backend.approval.transaction_results import step_results

    operation = {"steps": [{"id": key} for key in ("a", "b", "c")],
                 "sourceStepIds": {"a": "first", "b": "first", "c": "second"},
                 "failure": {"mutationStarted": True, "failedStep": "b",
                             "startedStepIds": ["a"], "completedStepIds": ["a"]}}
    first, second = step_results(operation, restored=True)
    assert first["id"] == "first" and first["recoveryVerified"]
    assert second["id"] == "second" and not second["dispatched"] and not second["recoveryVerified"]
    del operation["failure"]["startedStepIds"]
    del operation["failure"]["completedStepIds"]
    assert not any(row["recoveryVerified"] for row in step_results(operation, restored=True))
