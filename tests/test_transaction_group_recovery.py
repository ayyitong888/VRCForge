"""Transactions retain one execution and never own a bystander's file on failure."""
import pytest

from approved_unity_execution import current_approved_unity_execution
from backend.unity import scene_authoring, transaction
from backend.unity.footprint import created_asset_hashes
from backend.unity.transaction_contract import CORE
from tests.test_batch_writes import group, transaction_service
from unity_mcp_core_client import UnityMcpCoreClient


def _lost(group, monkeypatch):
    seen = []
    def disconnect(name, params, plan):
        execution = current_approved_unity_execution()
        seen.append(execution.diagnostic_context()["executionId"])
        execution.claim(CORE, plan, group["project"]).complete()
        group["apply"].append(plan)
        raise ConnectionError("lost response")
    monkeypatch.setattr(scene_authoring, "_invoke", disconnect)
    result = group["run"]()
    assert result["status"] in {"unknown", "partial"}
    active, = group["owner"]._ports.checkpoint.active_apply_recoveries()
    return active, seen[0]


def test_disconnected_execution_cannot_be_replayed_or_settled_by_generic_probe(group, monkeypatch):
    active, core_id = _lost(group, monkeypatch)
    owner = group["owner"]
    reads = []
    def read(self, tool_name, *, execution_context):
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


@pytest.mark.parametrize("mismatch", [None, "file", "step", "missing", "unknown"])
def test_late_receipt_binds_original_id_and_post_state_without_replay(group, monkeypatch, mismatch):
    active, core_id = _lost(group, monkeypatch)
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

    def read(self, tool_name, *, execution_context):
        assert tool_name == CORE and execution_context == {"executionId": core_id}
        return {"structuredContent": {"success": True, "data": receipt}}

    monkeypatch.setattr(UnityMcpCoreClient, "recover_write_operation", read)
    checked = owner.recheck_apply_recovery(active["id"], lambda _: pytest.fail("generic probe"))
    assert checked["settled"] is (mismatch is None), checked["recheck"]
    assert len(group["apply"]) == len(group["review"]) == len(group["checkpoint"]) == 1
    if mismatch is None:
        assert checked["recovery"]["status"] == "done"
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
                       "rolledBack": True, "rollbackErrors": [], "createdAssetPaths": [], "error": "stop"}
    result = group["run"]()
    assert result["result"]["transactionReadback"]["scopeMatched"] is not drift
    assert result["result"]["recoveryVerified"] is not drift
    assert (result["status"] == "rolled_back") is not drift
    assert bool(group["owner"]._ports.checkpoint.active_apply_recoveries()) is drift
    assert len(group["apply"]) == 1 and len(group["preview"]) == 2


def test_public_card_has_read_sources_without_payloads(group):
    from chat_display_projection import display_approval
    source = {"stepId": "before", "runtimeTool": "vrcforge_read_text_file"}
    group["context"]["_batchReadReceipts"] = [{**source, "result": {"value": "private"}}]
    record = group["owner"]._ports.state.approvals[group["run"]("approval")["approvalId"]]
    assert display_approval(record)["preview"]["writeGroup"]["reads"] == [source]


@pytest.mark.parametrize("drift", [False, True])
def test_completed_group_undo_needs_independent_readback_even_without_active_entry(group, monkeypatch, drift):
    from tests.test_checkpoint_restore_resume import _apply, _request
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
    receipt = _apply(gateway, _request(gateway, checkpoint_id))
    payload = receipt["result"]
    assert all(not (group["project"] / name).exists() for name in checkpoint["archiveAbsentFiles"])
    assert payload["recoveryVerified"] is not drift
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


@pytest.mark.parametrize("fault", [None, "legacy", "reference", "packages", "meta", "reload"])
def test_separate_approved_scene_reload_needs_stable_identity(group, monkeypatch, fault):
    from tests.test_checkpoint_restore_resume import _apply, _request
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
    receipt = _apply(gateway, _request(gateway, cid))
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
    from backend.approval import transaction_recovery as groups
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
    with groups.restore_approval(approval):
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
    from backend.approval import transaction_recovery as groups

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
    with groups.restore_approval(approval):
        assert groups._approved_reopen(recovery, payload, current) == ("undo" if allowed else None)
