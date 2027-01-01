"""Exercise the registered writers, one real approval/ledger/archive and a simulated editor."""
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from approved_unity_execution import current_approved_unity_execution
from backend.host import composition
from backend.tools.contracts import AgentGatewayError
from backend.unity import checkpoint_io
from backend.unity.batch_writes import member_arguments
from tests.test_batch_writes import group
from tests.test_native_batch_approval import setup_group
from tests.test_native_call_batch import batch_result
from tests.test_native_permission_modes import _set_mode
from tests.test_native_runtime_gateway import run
from tests.test_prepared_add_outfit_workflow import _mcp, _patch_outfit_core, _patch_outfit_settings
from tests.test_unity_edit_transaction import transaction_service


SCENE = "Assets/Example.unity"
OUTFIT = "vrcforge_add_outfit"
SAVE = "vrcforge_scene_save"
CURVES = "vrcforge_write_animation_curve"


def asset(project, path, value):
    target = project / path
    target.parent.mkdir(exist_ok=True, parents=True)
    target.write_text(value, encoding="utf-8")
    (project / (path + ".meta")).write_text("guid: " + value, encoding="utf-8")


def set_members(state, steps):
    state["source"][:] = steps
    state["args"].clear()
    state["args"].update(member_arguments(steps, state["project"]))


@pytest.fixture
def supervised(group, monkeypatch):
    project, owner = group["project"], group["owner"]
    registered = composition.AGENT_GATEWAY.approval_transactions
    writers = owner._ports.state.write_handlers
    for name in (OUTFIT, SAVE, CURVES):
        writers[name] = replace(registered.registered_write_handler(name))
    group.update(created={}, dirty=False, probes=[], reads=[], parent="parent-id")
    asset(project, SCENE, "a" * 32)
    files = {}
    steps = []
    for index in range(3):
        key = f"part{index}"
        path = f"Assets/{key}.prefab"
        files[path] = str(index + 1) * 32
        asset(project, path, files[path])
        steps.append({"id": key, "tool": OUTFIT, "arguments": {
            "assetPath": path, "avatarPath": "Root", "outfitName": key, "manageWardrobe": False,
            "setupOutfit": False, "unpackPrefab": False,
        }})
    set_members(group, steps)

    def probe(root, *, checkpoint_files):
        assert root == project
        group["probes"].append(checkpoint_files)
        return {"ok": True, "activeScenePath": SCENE, "scenes": [SCENE], "saved": False,
                "dirtyScenePaths": [SCENE] if group["dirty"] else [], "unsavedScenes": [],
                "dirtyAssetPaths": ["Assets/Other.mat"], "blockingDirtyAssetPaths": [],
                "coreInstanceId": "first", "mutationStarted": False}

    def editor(settings, tool, args, **kwargs):
        if tool == "vrc_get_asset_info":
            path = args["assetPath"]
            return _mcp({"ok": True, "assetPath": path, "guid": files[path], "name": path.split("/")[-1][:-7],
                         "dependencyHash": "d" * 32, "assetType": "UnityEngine.GameObject",
                         "prefabAssetType": "Regular", "isPrefab": True})
        if tool == "vrc_get_gameobject":
            path = args["gameObjectPath"]
            if path == "Root":
                identity = group["parent"]
            elif path in group["created"]:
                identity = group["created"][path]
                group["reads"].append(path)
            else:
                return _mcp({"ok": False, "error": "not found"})
            return _mcp({"ok": True, "gameObjectPath": path, "globalObjectId": identity, "scenePath": SCENE,
                         "hierarchyPathCount": 1, "children": [{"gameObjectPath": k} for k in group["created"]]
                         if path == "Root" else []})
        assert tool == "vrc_instantiate_prefab"
        plan = current_approved_unity_execution()
        plan.claim(tool, args, project).complete()
        path = args["expectedResultPath"]
        group["apply"].append(path)
        active, = owner._ports.checkpoint.active_apply_recoveries()
        assert active["transactionOperation"]["current"]["id"] == path.split("/")[-1]
        group["checkpoint"].append(active["checkpointId"])
        if group.get("disconnectAt") == len(group["apply"]):
            raise ConnectionError("lost after submission")
        if group.get("failAt") == len(group["apply"]):
            return _mcp({"ok": False, "error": "editor refused", "status": "not_executed",
                         "mutationStarted": False, "committed": False})
        identity = "object-" + path
        group["created"][path] = identity
        group["dirty"] = True
        return _mcp({"ok": True, "gameObjectPath": path, "globalObjectId": identity,
                     "assetPath": args["assetPath"], "prefabGuid": args["expectedPrefabGuid"],
                     "scenePath": SCENE, "parentGlobalObjectId": group["parent"], "verified": True,
                     "readbackVerified": True, "persistedReadback": False, "inMemoryReadback": True,
                     "sceneSaved": False, "committed": True, "commitState": "committed"})

    _patch_outfit_settings(monkeypatch, lambda _: SimpleNamespace(unity_mcp_timeout_seconds=30))
    _patch_outfit_core(monkeypatch, editor)
    monkeypatch.setattr(checkpoint_io, "prepare_unity_checkpoint_sync", probe)
    return group


@pytest.mark.parametrize("mode", ["auto", "roslyn_full_auto"])
def test_three_registered_additions_share_one_preimage_and_independent_readbacks(supervised, mode):
    state = supervised
    result = state["run"](mode)
    assert result["status"] == "done", str(result.get("error") or result.get("reason") or result)[:620]
    expected = ["Root/" + step["id"] for step in state["source"]]
    assert state["apply"] == expected and state["reads"] == expected
    assert len(set(state["checkpoint"])) == 1
    approval, = state["owner"]._ports.state.approvals.values()
    assert approval["status"] == "applied" and len(state["review"]) == int(mode == "auto")
    assert [row["preview"]["plan"]["outfitPath"] for row in approval["preview"]["scope"]["diff"]] == expected
    if mode == "auto":
        review, = state["review"]
        assert [row["preview"]["plan"]["outfitPath"] for row in review["preview"]["scope"]["diff"]] == expected
    assert set(approval["checkpoint"]["archiveFiles"]) == {SCENE, SCENE + ".meta"}
    assert not state["owner"]._ports.checkpoint.active_apply_recoveries()
    assert result["result"]["persistenceState"] == "in_memory" and not result["result"]["persistedReadback"]
    assert [r["readback"]["gameObjectPath"] for r in result["result"]["readback"]["members"]] == expected


@pytest.mark.parametrize("mode", ["roslyn_full_auto", "approval"])
def test_parent_receipt_distinguishes_applied_attempted_and_unstarted(supervised, monkeypatch, mode):
    state = supervised
    state["failAt"] = 2
    steps = [{"id": row["id"], "tool": row["tool"], "arguments": deepcopy(row["arguments"])}
             for row in state["source"]]
    steps.append({"id": "after", "tool": "vrcforge_read_text_file", "arguments": {"path": "after"}})
    state["source"] = []
    gateway, model = setup_group(state, monkeypatch, mode, propose=lambda rows: rows.__setitem__(slice(None), steps))
    first = run(gateway, state["project"], message="Add these three parts, then inspect the result.")
    if mode == "approval":
        key = first["approval_id"]
        pending = gateway._approvals[key]
        state["owner"].approve(key)
        result = state["owner"].apply_approved({"approval_id": key})
        gateway.continuations.resume_runtime_task_after_approval(pending, result)
        import json
        from tests.test_native_runtime_continuations import _binding
        snapshot = gateway.runtime_sessions.native_conversation("native-session", binding=_binding(state["project"]))
        content, = [row["content"] for row in snapshot["messages"] if row.get("tool_call_id") == "group"]
        receipt = json.loads(content)["batch"]
    else:
        receipt = batch_result(model)["batch"]
    assert list(state["created"]) == ["Root/part0"]
    assert receipt["verifiedStepIds"] == ["part0"]
    assert receipt["failedStepIds"] == ["part1"]
    assert receipt["notExecuted"] == ["part2", "after"]
    assert receipt["recoveryRequired"] and not receipt.get("committedStepIds")


def test_failed_last_member_freezes_one_common_ledger_and_never_replays(supervised):
    state = supervised
    state["failAt"] = 3
    result = state["run"]()
    assert result["status"] != "done" and result["result"]["recoveryRequired"], str(result)[:540]
    active, = state["owner"]._ports.checkpoint.active_apply_recoveries()
    operation = active["transactionOperation"]
    assert operation["terminal"] and operation["failure"]["failedStep"] == state["source"][-1]["id"]
    assert len(operation["receipts"]) == 2 and set(state["checkpoint"]) == {active["checkpointId"]}
    assert result["result"].get("recoveryVerified") is False
    assert state["run"]()["status"] != "done"
    assert len(state["apply"]) == 3


def test_dirty_scene_never_saved_by_common_protection(supervised):
    supervised["dirty"] = True
    result = supervised["run"]()
    assert result["status"] != "done" and "dirty" in str(result)
    assert not supervised["apply"] and not supervised["review"] and supervised["dirty"]


@pytest.mark.parametrize("fault", ["target", "version", "permission", "steer"])
def test_recheck_under_the_project_lane_before_first_write(supervised, monkeypatch, fault):
    state, owner = supervised, supervised["owner"]
    result = state["run"]("approval")
    assert result["status"] == "awaiting_approval", str(result)[:640]
    owner.approve(result["approvalId"])
    if fault == "target":
        state["parent"] = "rebuilt"
    elif fault == "version":
        (state["project"] / SCENE).write_text("external", encoding="utf-8")
    elif fault == "permission":
        monkeypatch.setattr(owner, "_ports", replace(owner._ports, transaction_step_allowed=lambda name, session: name != OUTFIT))
    else:
        monkeypatch.setattr(owner, "_ports", replace(owner._ports, runtime_steer_pending=lambda **scope: True))
    try:
        failed = owner.apply_approved({"approval_id": result["approvalId"]})
    except AgentGatewayError as error:
        failed = str(error)
    assert any(mark in str(failed) for mark in ("drifted", "outside active tool scope", "New user input"))
    assert not state["apply"] and not state["checkpoint"]


@pytest.mark.parametrize("fail", [False, True])
@pytest.mark.parametrize("mode,project_path", [
    ("auto", str), ("approval", str),
    # The desktop sends forward slashes even when the host uses Windows paths.
    ("roslyn_full_auto", Path.as_posix),
])
def test_native_group_then_ordinary_observation(supervised, monkeypatch, fail, mode, project_path):
    state = supervised
    steps = [{"id": row["id"], "tool": row["tool"], "arguments": deepcopy(row["arguments"])}
             for row in state["source"]]
    steps.append({"id": "observe", "tool": "vrcforge_read_text_file",
                  "arguments": {"path": {"$from": steps[-1]["id"], "pointer": "/gameObjectPath"}}})

    def observed(args):
        assert args["path"] == "Root/part2"
        if fail:
            raise ValueError("observation unavailable")
        return {"ok": True, "text": "observed after commit"}

    # Compose through the real native dispatcher without changing the fixture's request source.
    state["source"] = []
    gateway, model = setup_group(state, monkeypatch, mode, propose=lambda original: original.__setitem__(slice(None), steps))
    gateway._tools["vrcforge_read_text_file"].handler = observed
    result = run(gateway, project_path(state["project"]), message="Attach the selected parts and check the result.",
                 maxAgenticTurns=2)
    if mode == "approval":
        approval_id = result["approval_id"]
        pending = gateway._approvals[approval_id]
        state["owner"].approve(approval_id)
        applied = state["owner"].apply_approved({"approval_id": approval_id})
        gateway.continuations.resume_runtime_task_after_approval(pending, applied)
    content = batch_result(model)
    assert len(state["apply"]) == 3, str(content)[:750]
    assert content["batch"]["committedStepIds"] == [row["id"] for row in steps[:-1]]
    if fail:
        assert content["batch"]["summary"] == "写已提交、观察未完成"
    else:
        assert "observed after commit" in str(content)
    assert not state["owner"]._ports.checkpoint.active_apply_recoveries()


@pytest.mark.parametrize("mode", ["roslyn_full_auto", "auto", "approval"])
@pytest.mark.parametrize("reload_verified", [False, True])
def test_failed_group_requires_separate_restore_and_verified_reopen(supervised, monkeypatch, reload_verified, mode):
    from backend.workspace import processes
    from tests.test_checkpoint_restore_resume import _apply

    state, owner = supervised, supervised["owner"]
    gateway, project = state["gateway"], state["project"]
    service = gateway.checkpoint_recovery
    monkeypatch.setattr(processes, "project_editor_state", lambda _: "running")
    owner.register_write_handler("vrcforge_restore_checkpoint", "Restore", "high", service.restore_checkpoint,
                                 request_preparer=service.prepare_restore_approval)
    state["failAt"] = 3
    result = state["run"]()
    assert result["result"]["recoveryRequired"]
    active, = owner._ports.checkpoint.active_apply_recoveries()
    assert len(state["created"]) == 2
    # The editor will not silently discard incomplete in-memory work. Simulate a clean reopen.
    state["dirty"] = False
    state["created"].clear()

    def phase(loaded):
        def scene(opened):
            return {"path": SCENE, "loaded": opened, "active": opened, "dirty": False}
        item = {"asset": SCENE, "before": scene(not loaded), "after": scene(loaded), "status": "succeeded"}
        return {"ok": True, "phase": "reload" if loaded else "prepare_restore", "projectPath": str(project),
                "transaction": {"items": [] if loaded and not reload_verified else [item]}}

    service.checkpoint_restore_prepare_handler = lambda *a, **kw: phase(False)
    service.checkpoint_restore_handler = lambda *a, **kw: phase(True)
    _set_mode(gateway, mode)
    args = {"checkpointId": active["checkpointId"], "projectRoot": str(project), "restoreMode": "history"}
    preview = service.preview_restore_checkpoint(args)
    assert preview["ok"], str(preview)[:560]
    proposal = owner.create_apply_request({
        "target_tool": "vrcforge_restore_checkpoint", "reason": "Restore only the reviewed group checkpoint",
        "arguments": args, "preview": preview,
    })
    if mode == "roslyn_full_auto":
        assert proposal["autoApproved"] and not state["review"]
        assert not any(row["status"] == "pending" for row in owner.list_approvals())
        applied = proposal
    else:
        assert proposal["status"] == "pending" and proposal["approval"]["requiresExplicitApproval"]
        applied = _apply(gateway, proposal["approval"]["id"])
    assert applied["status"] == ("done" if reload_verified else "rollback_failed")
    payload = applied["result"]
    assert payload["recoveryVerified"] is reload_verified, str(payload.get("transactionReadback"))[:610]
    rows = payload["transactionReadback"]["readback"]["stepResults"]
    assert [row["recoveryVerified"] for row in rows] == [reload_verified, reload_verified, False]
    assert [row["changed"] for row in rows] == [True, True, False]
    assert bool(owner._ports.checkpoint.active_apply_recoveries()) is not reload_verified
    assert len(state["apply"]) == 3


def test_replaced_native_input_invalidates_pending_approval(supervised, monkeypatch):
    state = supervised
    steps = deepcopy(state["source"])
    state["source"] = []
    gateway, _ = setup_group(state, monkeypatch, "approval", propose=lambda original: original.__setitem__(slice(None), steps))
    run(gateway, state["project"], message="Attach all three parts.", maxAgenticTurns=2)
    owner = state["owner"]
    pending, = owner._ports.state.approvals.values()
    context = pending["taskContext"]
    native = context.get("_nativeConversation") or context["_nativeConversationRef"]
    gateway.runtime_sessions.begin_native_turn(context["sessionId"], binding=native["binding"],
                                               turn_id="replacement", message="Only inspect, cancel the edits.")
    owner.approve(pending["id"])
    result = owner.apply_approved({"approval_id": pending["id"]})
    assert "replaced" in str(result) and not state["apply"] and not state["checkpoint"]


def test_refused_first_member_without_mutation_leaves_no_pending_recovery(supervised):
    supervised["failAt"] = 1
    result = supervised["run"]()
    assert not supervised["created"]
    assert result["result"]["status"] == "not_executed"
    assert not result["result"]["recoveryRequired"]
    assert not supervised["owner"]._ports.checkpoint.active_apply_recoveries()


@pytest.mark.parametrize("manual", [False, True])
def test_group_unions_each_members_current_authority_once(supervised, manual):
    state = supervised
    state["context"]["actions"] = [
        {"actionId": step["id"], "status": "completed", "kind": "skill", "tool": "inspect",
         "target": {**step["arguments"], "projectPath": str(state["project"])}}
        for step in state["source"]
    ]
    if manual:
        writers = state["owner"]._ports.state.write_handlers
        def permission(args, preview):
            return "Confirm the selected change" if preview["plan"]["outfitPath"] == "Root/part1" else ""
        writers[OUTFIT] = replace(writers[OUTFIT], manual_approval_resolver=permission)
    result = state["run"]("auto" if manual else "roslyn_full_auto")
    approval, = state["owner"]._ports.state.approvals.values()
    assert not state["review"]
    if manual:
        assert result["status"] == "awaiting_approval" and approval["requiresExplicitApproval"]
        assert not state["apply"] and not state["checkpoint"]
        assert len(approval["preview"]["scope"]["diff"]) == 3
        assert [r["manualApprovalReason"] for r in approval["preview"]["writeGroup"]["writers"]] == [
            "", "Confirm the selected change", ""]
    else:
        assert result["status"] == "done" and len(state["apply"]) == 3


@pytest.mark.parametrize("reason", ["permission", "steer", "stop"])
def test_invalidation_after_first_child_stops_the_remaining_group(supervised, monkeypatch, reason):
    state = supervised
    owner = state["owner"]
    callbacks = {
        "permission": {"transaction_step_allowed": lambda tool, session: not state["apply"] or tool != OUTFIT},
        "steer": {"runtime_steer_pending": lambda **_: bool(state["apply"])},
        "stop": {"runtime_cancel_requested": lambda **_: bool(state["apply"])},
    }
    monkeypatch.setattr(owner, "_ports", replace(owner._ports, **callbacks[reason]))
    result = state["run"]()
    assert state["apply"] == ["Root/part0"], str(result)[:420]
    assert result["result"]["notExecuted"] == ["part1", "part2"]
    assert [row["dispatched"] for row in result["result"]["stepResults"]] == [True, False, False]
    active, = owner._ports.checkpoint.active_apply_recoveries()
    assert result["result"]["recoveryRequired"] and active["checkpointId"] == state["checkpoint"][0]


@pytest.mark.parametrize("mode", ["roslyn_full_auto", "auto", "approval"])
def test_second_member_refused_is_distinct_from_the_unsent_tail(supervised, mode):
    state, owner = supervised, supervised["owner"]
    state["failAt"] = 2
    result = state["run"](mode)
    if mode == "approval":
        assert not state["apply"]
        owner.approve(result["approvalId"])
        result = owner.apply_approved({"approval_id": result["approvalId"]})
    assert state["apply"] == ["Root/part0", "Root/part1"] and list(state["created"]) == ["Root/part0"]
    assert len(state["review"]) == int(mode == "auto") and len(set(state["checkpoint"])) == 1
    receipt = result["result"]
    assert receipt["notExecuted"] == ["part2"] and receipt["failedStep"] == "part1"
    rows = receipt["stepResults"]
    assert [row["status"] for row in rows] == ["verified", "failed", "not_executed"]
    assert [row["dispatched"] for row in rows] == [True, True, False]
    assert [row["mutationStarted"] for row in rows] == [True, False, False]
    assert [row["recoveryRequired"] for row in rows] == [True, False, False]
    assert rows[0]["readbackVerified"] and rows[0]["persistenceState"] == "in_memory"
    assert not rows[0]["safeToRetry"] and rows[0]["outputs"]["gameObjectPath"] == "Root/part0"
    active, = owner._ports.checkpoint.active_apply_recoveries()
    assert receipt["checkpointId"] == active["checkpointId"]
    assert rows[1]["executionId"] == active["transactionOperation"]["current"]["executionId"]


@pytest.mark.parametrize("lost_at", [1, 2])
def test_restarted_owner_claims_only_the_inflight_child(supervised, monkeypatch, tmp_path, lost_at):
    from tests.test_mcp_write_transaction_contract import _gateway
    from unity_mcp_core_client import UnityMcpCoreClient

    state = supervised
    state["disconnectAt"] = lost_at
    initial = state["run"]()["result"]
    reopened = _gateway(tmp_path).approval_transactions
    active, = reopened._ports.checkpoint.active_apply_recoveries()
    current = active["transactionOperation"]["current"]
    queries = []
    monkeypatch.setattr(UnityMcpCoreClient, "__init__", lambda self, *a, **kw: None)
    monkeypatch.setattr(UnityMcpCoreClient, "core_info", lambda self: {
        "projectPath": str(state["project"]), "projectId": "project", "instanceId": "first",
    })

    def lookup(self, tool_name, *, execution_context, observation=None):
        queries.append((tool_name, execution_context["executionId"]))
        if len(queries) > 1:
            return {"structuredContent": {"success": True, "data": {
                "ok": False, "mutationStarted": False, "status": "not_executed", "error": "refused"}}}

    monkeypatch.setattr(UnityMcpCoreClient, "recover_write_operation", lookup)

    def recheck():
        return reopened.recheck_apply_recovery(active["id"], lambda _: pytest.fail("generic probe"))

    waiting = recheck()
    final = recheck()
    assert queries == [(current["unityToolName"], current["executionId"])] * 2
    assert len(state["apply"]) == lost_at and len(set(state["checkpoint"])) == 1
    assert not waiting["settled"]
    for view in (initial, waiting["recheck"]["readback"]):
        assert view["stepResults"][lost_at - 1]["status"] == "unknown"
        assert view["stepResults"][lost_at - 1]["mutationStarted"] is None
    assert final["settled"] is (lost_at == 1)
    rows = final["recheck"]["readback"]["stepResults"]
    assert rows[lost_at - 1]["status"] == "failed" and rows[lost_at - 1]["changed"] is False
    assert rows[-1]["status"] == "not_executed"
    if lost_at == 2:
        assert rows[0]["status"] == "verified" and rows[0]["recoveryRequired"]
        assert recheck()["recheck"]["readback"]["stepResults"] == rows
        assert len(queries) == 2


@pytest.mark.parametrize("index", [0, 1])
def test_target_conflict_before_member_submission_does_not_own_a_missing_receipt(supervised, monkeypatch, index):
    from backend.approval import group_execution

    state = supervised
    before = group_execution._call
    conflict = f"Root/part{index}"

    def occupy(*args, **kwargs):
        if len(state["apply"]) == index:
            state["created"][conflict] = "other"
        return before(*args, **kwargs)

    monkeypatch.setattr(group_execution, "_call", occupy)
    result = state["run"]()["result"]
    assert "already exists" in result["error"]
    assert len(state["apply"]) == index
    rows = result["stepResults"]
    assert [r["id"] for r in rows if not r["dispatched"]] == [f"part{i}" for i in range(index, 3)]
    assert rows[index]["dispatched"] is False and rows[index]["status"] == "not_executed"
    assert not rows[index]["recoveryRequired"] and not rows[index]["mutationStarted"]
    assert result["transactionReadback"]["terminal"]
    active = state["owner"]._ports.checkpoint.active_apply_recoveries()
    if index:
        assert len(active) == 1 and active[0]["transactionOperation"]["terminal"]
        assert rows[0]["readbackVerified"] and rows[0]["recoveryRequired"]
    else:
        assert not active
        state["created"].clear()
        monkeypatch.setattr(group_execution, "_call", before)
        assert state["run"]()["status"] == "done"
