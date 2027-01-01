"""A stopped editor proves that a writer stopped, never what it wrote."""
from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace

import pytest

from backend.approval import restore_authorization, transaction_recovery as groups
from backend.tools.contracts import AgentGatewayError
from backend.unity.transaction_contract import CORE, NAME
from backend.workspace import processes
from tests.test_batch_writes import group, transaction_service
from tests.test_transaction_group_recovery import _lost
from unity_mcp_core_auth import UnityMcpCoreConnectionError
from unity_mcp_core_client import UnityMcpCoreClient
from unity_write_operation_polling import SCHEMA


@pytest.fixture
def interrupted(group, monkeypatch):
    root = group["project"]
    owner = group["owner"]
    monkeypatch.setattr(groups, "load_unity_mcp_core_connection",
                        lambda root: SimpleNamespace(instance_id="first", project_id="project"))
    incident, core_id = _lost(group, monkeypatch)
    assert incident["transactionOperation"]["coreInstanceId"] == "first"
    assert incident["transactionOperation"]["projectId"] == "project"
    state = {"occupancy": "running", "queries": [],
             "info": {"instanceId": "first", "projectId": "project", "projectPath": str(root)},
             "snapshot": {"schema": SCHEMA, "executionId": core_id, "toolName": CORE, "status": "unknown"}}

    def connect(self, project_root, **kwargs):
        if state.get("offline"):
            raise UnityMcpCoreConnectionError("disconnected")

    def query(self, execution_id):
        state["queries"].append(execution_id)
        return state["snapshot"]

    monkeypatch.setattr(processes, "project_editor_state", lambda path: state["occupancy"])
    monkeypatch.setattr(UnityMcpCoreClient, "__init__", connect)
    monkeypatch.setattr(UnityMcpCoreClient, "_query_write_operation", query)
    monkeypatch.setattr(UnityMcpCoreClient, "core_info", lambda self: state["info"])
    return owner, incident, state


def recheck(owner, incident):
    return owner.recheck_apply_recovery(incident["id"], lambda _: pytest.fail("generic readback"))


@pytest.mark.parametrize("case", ["restart", "replaced", "absent", "same", "unavailable", "running",
                                  "queued", "wrong-project", "wrong-execution", "wrong-tool", "wrong-root"])
def test_manual_recheck_distinguishes_interruption_from_disconnect(interrupted, case):
    owner, incident, state = interrupted
    if case in {"restart", "wrong-execution", "wrong-tool"}:
        state["snapshot"]["error"] = {"code": "editor_restarted"}
    if case in {"replaced", "running", "queued", "wrong-project", "wrong-root"}:
        state["info"]["instanceId"] = "second"
    if case == "replaced":
        state["snapshot"].pop("toolName")  # A genuine unknown Core receipt has no tool field.
    if case in {"running", "queued"}:
        state["snapshot"]["status"] = case
    if case in {"absent", "unavailable"}:
        state.update(offline=True, occupancy="absent" if case == "absent" else "unknown")
    if case == "wrong-project":
        state["info"]["projectId"] = "another"
    if case == "wrong-root":
        state["info"]["projectPath"] = "different"
    if case == "wrong-execution":
        state["snapshot"]["executionId"] = "other"
    if case == "wrong-tool":
        state["snapshot"]["toolName"] = "other"
    result = recheck(owner, incident)
    assert not result["settled"]
    latest, = owner._ports.checkpoint.active_apply_recoveries()
    assert latest["status"] == incident["status"]
    assert latest["transactionOperation"]["terminal"] is (case in {"restart", "replaced", "absent"})
    rejected = state.get("offline") or case in {"wrong-project", "wrong-root"}
    assert state["queries"] == ([] if rejected else [incident["transactionOperation"]["executionId"]])
    with pytest.raises(AgentGatewayError, match=incident["id"]):
        owner._check_transaction_conflict(NAME, {}, incident["projectRoot"])
    restore = ("vrcforge_restore_checkpoint", {"checkpointId": incident["checkpointId"]}, incident["projectRoot"])
    if latest["transactionOperation"]["terminal"]:
        assert latest["lastRecheck"]["status"] == "interrupted_unknown"
        assert latest["lastRecheck"]["recoveryRequired"] is True
        owner._check_transaction_conflict(*restore)
    else:
        with pytest.raises(AgentGatewayError, match=incident["id"]):
            owner._check_transaction_conflict(*restore)


def approval_for(checkpoint, mode=None):
    args = {"checkpointId": checkpoint["id"], "projectRoot": checkpoint["projectRoot"]}
    if mode:
        args["restoreMode"] = mode
    return {"targetTool": "vrcforge_restore_checkpoint", "status": "applying", "id": "separate-approval",
            "approvedAt": "now", "executionId": "separate-execution", "requiresExplicitApproval": True,
            "projectRoot": checkpoint["projectRoot"], "arguments": args}


@pytest.mark.parametrize("fault", [None, "auto", "owned", "checkpoint", "project", "mode", "pending", "implicit"])
def test_manual_restore_binding_only(fault, tmp_path):
    checkpoint = {"id": "cp", "projectRoot": str(tmp_path), "restoreMode": "history"}
    approval = approval_for(checkpoint, "history")
    params = deepcopy(approval["arguments"])
    if fault == "auto":
        params["_vrcforge_incident_restore_auto"] = True
    if fault == "owned":
        approval["arguments"]["_vrcforge_owned_rollback"] = {"owner": "other"}
    if fault == "checkpoint":
        params["checkpointId"] = "other"
    if fault == "project":
        params["projectRoot"] = str(tmp_path / "other")
    if fault == "mode":
        params.pop("restoreMode")
    if fault == "pending":
        approval["status"] = "pending"
    if fault == "implicit":
        approval["requiresExplicitApproval"] = False
    with restore_authorization.applying(approval):
        assert restore_authorization.approved(checkpoint, params) is (fault is None)
    assert not restore_authorization.approved(checkpoint, params)


def _restore_receipt(owner, request, mode):
    approval = request["approval"]
    assert approval["permissionMode"] == mode
    if mode == "roslyn_full_auto":
        assert request["autoApproved"] and not approval.get("requiresExplicitApproval")
        assert approval["status"] == "applied"
        return request
    assert request["status"] == "pending" and approval["requiresExplicitApproval"]
    assert owner.approve(approval["id"])["ok"]
    return owner.apply_approved({"approval_id": approval["id"]})


@pytest.mark.parametrize("mode", ["approval", "auto", "roslyn_full_auto"])
@pytest.mark.parametrize("fault", [None, "same", "project", "dirty", "memory", "disk", "assets", "packages"])
def test_offline_group_needs_fresh_core_disk_and_reference_readback(group, monkeypatch, fault, mode):
    from backend.unity import scene_authoring, transaction
    from backend.unity.footprint import created_asset_hashes
    from tests.test_checkpoint_restore_resume import _restore_request

    gateway, project, owner = group["gateway"], group["project"], group["owner"]
    service = gateway.checkpoint_recovery
    owner.register_write_handler("vrcforge_restore_checkpoint", "Restore", "high", service.restore_checkpoint,
                                 request_preparer=service.prepare_restore_approval)
    monkeypatch.setattr(groups, "load_unity_mcp_core_connection",
                        lambda root: SimpleNamespace(instance_id="first", project_id="project"))
    scene = "Assets/Room.unity"
    paths = [scene, scene + ".meta"]
    for name in paths:
        (project / name).write_text("original")
    digests = created_asset_hashes(project, paths)
    invoke = scene_authoring._invoke
    original = transaction.asset_previews._invoke_authoritative_unity_preview
    state = {"offline": False}

    def preview(*args):
        assert not state["offline"]
        card = original(*args)
        scope = card["scope"]
        handle = 2 if group["apply"] else 1
        scope.update(scene=scene, sceneHandle=handle, saveCallbacksMayAffectOtherAssets=False)
        memory = scope["memory"]
        memory.update(live=str(handle) * 64, packages=("a" if handle == 2 and fault == "packages" else "b") * 64)
        if fault != "assets":
            scope.update(existing=paths, files={scene: ["f" * 32, *digests.values()]})
            memory["scene"] = {"path": scene, "handle": handle, "dirty": handle == 2 and fault == "dirty",
                               "digest": ("c" if handle == 2 and fault == "memory" else "d") * 64}
        return card

    def write(*args):
        result = invoke(*args)
        if fault != "assets":
            (project / scene).write_text("changed")
            result["persistedFiles"].update(created_asset_hashes(project, paths))
            result["sceneSaved"] = True
        return result

    monkeypatch.setattr(transaction.asset_previews, "_invoke_authoritative_unity_preview", preview)
    monkeypatch.setattr(scene_authoring, "_invoke", write)
    monkeypatch.setattr(processes, "project_editor_state", lambda root: "absent" if state["offline"] else "running")
    monkeypatch.setattr(groups, "_terminal_receipt", lambda *a: pytest.fail("queried original writer"))
    result = group["run"]()
    assert result["status"] == "done", result.get("error")
    cid = result["approval"]["checkpoint"]["id"]
    state["offline"] = True
    owner.update_permission_state(mode, acknowledge_roslyn_risk=True)
    receipt = _restore_receipt(owner, _restore_request(gateway, cid), mode)
    payload = receipt["result"]
    assert payload.get("status") == "pending", payload.get("transactionReadback") or payload.get("error")
    assert payload["diskVerified"] and payload["committed"] and not payload["recoveryVerified"]
    assert payload["unityReloadPending"] and not payload["verified"]
    rows = payload["transactionReadback"]["readback"]["stepResults"]
    assert all(row["status"] == "verified" and row["recoveryRequired"] and not row["recoveryVerified"]
               for row in rows)
    assert receipt["status"] == receipt["outcome"]["status"] == "pending"
    if mode != "roslyn_full_auto":
        assert receipt["recoveryId"] == payload["recoveryId"]
    assert (project / scene).read_text() == "original"
    entry, = owner._ports.checkpoint.active_apply_recoveries()
    assert entry["id"] == payload["recoveryId"]
    assert entry["transactionOperation"]["restoreReadbackPending"] and entry["needsUserAttention"]
    assert entry["diskRestored"] and entry["unityReloadPending"]
    owner.reconcile_apply_recovery(entry)
    with pytest.raises(AgentGatewayError, match=entry["id"]):
        owner._check_transaction_conflict(NAME, {}, project)
    assert len(group["preview"]) == 1
    state["offline"] = False
    info = {"instanceId": "first" if fault == "same" else "second", "projectPath": str(project),
            "projectId": "other" if fault == "project" else "project"}
    monkeypatch.setattr(UnityMcpCoreClient, "__init__", lambda *a, **kw: None)
    monkeypatch.setattr(UnityMcpCoreClient, "core_info", lambda self: info)
    if fault == "disk":
        (project / scene).write_text("late drift")
    checked = recheck(owner, entry)
    assert checked["settled"] is (fault in {None, "assets"}), checked["recheck"]
    if checked["settled"]:
        assert checked["recovery"]["status"] == "rolled_back"
        assert not checked["recovery"].get("unityReloadPending")
        assert not checked["recovery"]["transactionOperation"].get("restoreReadbackPending")
        assert checked["recheck"]["readback"]["restoreApprovalId"] == receipt["approval"]["id"]
        assert not owner._ports.checkpoint.active_apply_recoveries()
    else:
        assert owner._ports.checkpoint.active_apply_recoveries()


@pytest.mark.parametrize("mode", ["approval", "auto", "roslyn_full_auto"])
@pytest.mark.parametrize("case", ["approved", "pending", "different", "unreviewed", "explicit-other"])
def test_reviewed_history_may_restore_different_checkpoint_without_closing_another(interrupted, case, mode):
    owner, incident, _ = interrupted
    original = {**incident, "transactionOperation": {**incident["transactionOperation"], "terminal": case != "pending"}}
    owner._ports.checkpoint.append_apply_recovery_entry(original)
    checkpoint = {"id": "latest", "projectRoot": incident["projectRoot"], "strategy": "archive", "restoreMode": "history"}
    args = dict(approval_for(checkpoint, "history")["arguments"])
    preview = {"ok": True, "checkpoint": checkpoint, "changedFiles": ["Assets/X.mat"]}
    if case == "different":
        preview["checkpoint"] = {**checkpoint, "id": "other"}
    if case == "unreviewed":
        preview.pop("changedFiles")
    if case == "explicit-other":
        args["recoveryId"] = incident["id"]
    called = []

    def handler(arguments):
        called.append(restore_authorization.approved(checkpoint, arguments))
        assert not owner._resolve_apply_recoveries_for_checkpoint("latest", resolution="checkpoint_restored")
        return {"ok": True, "status": "restored", "verified": True, "committed": True}

    owner.register_write_handler("vrcforge_restore_checkpoint", "Restore", "high", handler,
                                 pre_write_checkpoint_required=False)
    owner.update_permission_state(mode, acknowledge_roslyn_risk=True)
    with nullcontext() if case == "approved" else pytest.raises(AgentGatewayError, match=incident["id"]):
        request = owner.create_apply_request({"target_tool": "vrcforge_restore_checkpoint", "reason": "reviewed files",
                                              "arguments": args, "preview": preview})
        _restore_receipt(owner, request, mode)
    assert called == ([True] if case == "approved" else [])
    remaining, = owner._ports.checkpoint.active_apply_recoveries()
    assert remaining["id"] == incident["id"]


def test_disk_publication_does_not_finish_a_non_transaction_incident(interrupted):
    owner, incident, _ = interrupted
    entry = {**incident, "targetTool": "vrcforge_create_material"}
    entry.pop("transactionOperation")
    owner._ports.checkpoint.append_apply_recovery_entry(entry)
    payload = {"diskRestored": True, "diskVerified": True, "unityReloadPending": True, "ok": True}
    assert not owner._resolve_apply_recoveries_for_checkpoint(incident["checkpointId"],
                                                              resolution="checkpoint_restored", restore_payload=payload)
    remaining, = owner._ports.checkpoint.active_apply_recoveries()
    assert remaining["status"] == "unknown" and remaining["needsUserAttention"]
    assert remaining["diskRestored"] and remaining["unityReloadPending"]
    assert payload["recoveryId"] == remaining["id"]
    assert owner.reconcile_apply_recovery(remaining, probe_result={"status": "verified", "evidence": {"old": True}}) is None


@pytest.mark.parametrize("mode", ["approval", "auto", "roslyn_full_auto"])
def test_interrupted_history_restore_uses_persisted_approval_and_preserves_other_incident(interrupted, group, mode):
    owner, incident, state = interrupted
    state.update(offline=True, occupancy="absent")
    assert recheck(owner, incident)["recheck"]["status"] == "interrupted_unknown"
    current, = owner._ports.checkpoint.active_apply_recoveries()
    older = {**current, "id": "previous-incident", "checkpointId": "previous-checkpoint",
             "checkpoint": {**current["checkpoint"], "id": "previous-checkpoint"}}
    owner._ports.checkpoint.append_apply_recovery_entry(older)
    project = group["project"]
    service = group["gateway"].checkpoint_recovery
    owner.register_write_handler("vrcforge_restore_checkpoint", "Restore", "high", service.restore_checkpoint,
                                 request_preparer=service.prepare_restore_approval)
    for name in current["transactionOperation"]["scope"]["absent"]:
        (project / name).write_text("incomplete")
    arguments = {"projectRoot": str(project), "checkpointId": current["checkpointId"], "restoreMode": "history"}
    owner.update_permission_state(mode, acknowledge_roslyn_risk=True)
    request = owner.create_apply_request({"target_tool": "vrcforge_restore_checkpoint",
                                          "arguments": arguments, "reason": "Restore the selected snapshot"})
    approval = request["approval"]
    assert approval["preview"]["changedFiles"]
    restored = _restore_receipt(owner, request, mode)
    assert restored["status"] == "pending", restored.get("error") or restored.get("result", {}).get("error")
    assert restored["result"]["diskRestored"] and not restored["result"]["recoveryVerified"]
    assert restored["result"]["recoveryId"] == incident["id"]
    if mode != "roslyn_full_auto":
        assert restored["recoveryId"] == incident["id"]
    active = {row["id"]: row for row in owner._ports.checkpoint.active_apply_recoveries()}
    assert active[older["id"]]["lastRecheck"] == older["lastRecheck"]
    assert active[incident["id"]]["transactionOperation"]["offlineRestore"]["approvalId"] == approval["id"]
    state["info"]["instanceId"] = "another-instance"
    state.update(offline=False, occupancy="running")
    assert recheck(owner, current)["settled"]
    remaining, = owner._ports.checkpoint.active_apply_recoveries()
    assert remaining["id"] == older["id"] and remaining["status"] == older["status"]
