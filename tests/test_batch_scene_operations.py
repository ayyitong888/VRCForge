"""Real approval, checkpoint and recovery owners with a simulated scene Core."""
from types import SimpleNamespace

import pytest

from approved_unity_execution import current_approved_unity_execution
from backend.unity import approved_writes, asset_previews, import_jobs, scene
from backend.workspace import processes
from tests.test_batch_writes import group
from tests.test_mixed_scene_writers import register
from tests.test_native_batch_approval import setup_group
from tests.test_native_call_batch import batch_result
from tests.test_native_runtime_gateway import run
from tests.test_prepared_add_outfit_workflow import _mcp
from tests.test_scene_save_precision_checkpoint import _scene_save_preview
from tests.test_supervised_batch import asset, SAVE, SCENE, set_members, supervised
from tests.test_unity_edit_transaction import transaction_service


CREATE = "vrcforge_instantiate_prefab"
DELETE = "vrcforge_delete_gameobject"
DEST = "Assets/Alternate.unity"


def editor(state, monkeypatch, source=SCENE):
    root = state["project"]
    register(state, CREATE)
    register(state, DELETE)
    state.update(calls=[], active=source)
    asset(root, source, "a" * 32)

    def preview(params, name, args):
        assert args["preview"]
        if name == "vrc_scene_save":
            result = _scene_save_preview(root, action=args["action"],
                                         save_callbacks_may_affect_other_assets=state.get("callbacks", False))
            result.update(scenePath=source, sceneGuid="a" * 32,
                          destinationScenePath=args.get("destinationScenePath", ""),
                          applyBinding={"expectedSceneGuid": "a" * 32, "expectedProjectPath": root.as_posix()})
            if args["action"] == "save":
                result["applyBinding"]["expectedSceneClean"] = True
            return result
        if name == "vrc_delete_gameobject":
            return {"preview": True, "action": "delete_gameobject", "gameObjectPath": args.get("gameObjectPath") or "Desk",
                    "globalObjectId": "removed-id", "childCount": 1, "componentCount": 2}
        assert name == "vrc_instantiate_prefab"
        path = args["assetPath"]
        return {"preview": True, "action": "instantiate_prefab", "assetPath": path, "scenePath": source,
                "parentPath": args["parentPath"], "name": args["name"], "parentGlobalObjectId": "parent",
                "prefabGuid": (root / path).read_text(encoding="utf-8"),
                "expectedResultPath": args["parentPath"] + "/" + args["name"]}

    def invoke(settings, name, args, **kwargs):
        assert not args.get("preview")
        current_approved_unity_execution().claim(name, args, root).complete()
        state["calls"].append((name, args))
        if state.get("refuse") == len(state["calls"]):
            return _mcp({"ok": False, "error": "target changed", "mutationStarted": False,
                         "committed": False, "commitState": "not_started", "writeOccurred": False})
        success = {"ok": True, "verified": True, "preview": False, "changed": True,
                   "readbackVerified": True, "mutationStarted": True, "committed": True, "commitState": "committed"}
        if name == "vrc_scene_save":
            assert args["scenePath"] == source and not args.get("saveProjectAssets")
            assert not args["targetAssetGuids"]
            target = args["destinationScenePath"] if args["action"] == "save_as" else source
            if target != source:
                assert not (root / target).exists()
                asset(root, target, "b" * 32)
                if state.get("fault") == "source":
                    (root / source).write_text("unexpected source edit", encoding="utf-8")
                if state.get("fault") == "metadata":
                    (root / (target + ".meta")).write_text("guid: " + "c" * 32, encoding="utf-8")
            else:
                assert args["expectedSceneClean"] is False
                (root / source).write_text("updated", encoding="utf-8")
            state.update(active=target, dirty=False)
            return _mcp({**success, "schema": "vrcforge.scene_save.v1", "sceneSaved": True, "sceneVerified": True,
                         "savedAssets": [], "remainingDirtyAssets": [], "readback": {
                             "path": target, "guid": ("b" if target != source else "a") * 32,
                             "scene": {"path": target, "active": True, "loaded": True, "dirty": False}}})
        state["dirty"] = True
        common = {**success, "inMemoryReadback": True, "persistedReadback": False, "sceneSaved": False,
                  "scenePath": source, "coreInstanceId": "first", "sceneMutationJournalId": str(len(state["calls"]))}
        if name == "vrc_delete_gameobject":
            assert args["globalObjectId"] == "removed-id" and args["scenePath"] == source
            path = args.get("gameObjectPath") or "Desk"
            return _mcp({**common, "gameObjectPath": path, "globalObjectId": "removed-id",
                         "readback": {"inMemory": True, "persisted": False, "deleted": True, "gameObjectPath": path}})
        assert name == "vrc_instantiate_prefab"
        row = preview({}, name, {**args, "preview": True})
        path = row.pop("expectedResultPath")
        identity = "created-" + args["name"]
        state["created"][path] = identity
        return _mcp({**row, **common, "gameObjectPath": path, "globalObjectId": identity,
                     "readback": {"inMemory": True, "persisted": False, "data": {
                         "exists": True, "gameObjectPath": path, "globalObjectId": identity,
                         "prefabPath": row["assetPath"], "prefabGuid": row["prefabGuid"]}}})

    for module in (import_jobs, scene, approved_writes):
        monkeypatch.setattr(module, "invoke_unity_mcp", invoke)
        monkeypatch.setattr(module, "load_dashboard_settings", lambda _: SimpleNamespace(unity_mcp_timeout_seconds=30))
    monkeypatch.setattr(asset_previews, "_invoke_authoritative_unity_preview", preview)


def props():
    return [{"id": key, "tool": CREATE, "arguments": {
        "name": key, "parentPath": "Desk", "assetPath": f"Assets/part{i}.prefab", "worldPositionStays": False}}
            for i, key in enumerate(("Lamp", "Book", "Clock"))]


@pytest.mark.parametrize("refuse", [None, 2])
def test_common_prefab_identity_and_partial_memory_write(supervised, monkeypatch, refuse):
    state = supervised
    editor(state, monkeypatch)
    state["refuse"] = refuse
    set_members(state, props())
    outcome = state["run"]()
    result = outcome["result"]
    assert len(state["calls"]) == (refuse or 3), str(outcome)[:600]
    assert len(state["created"]) == (1 if refuse else 3)
    assert [r["status"] for r in result["stepResults"]] == (
        ["verified", "failed", "not_executed"] if refuse else ["verified"] * 3)
    for (_, call), row in zip(state["calls"], result["stepResults"]):
        assert call["worldPositionStays"] is False and call["expectedScenePath"] == SCENE
        assert call["expectedParentGlobalObjectId"] == "parent"
        if row["status"] == "verified":
            assert row["persistenceState"] == "in_memory"
            assert row["outputs"]["globalObjectId"] == state["created"][call["expectedResultPath"]]
            assert row["readback"]["prefabGuid"] == call["expectedPrefabGuid"]
    assert bool(state["owner"]._ports.checkpoint.active_apply_recoveries()) is bool(refuse)
    assert (state["project"] / SCENE).read_text() == "a" * 32


@pytest.mark.parametrize("refuse", [None, 1, 2])
def test_delete_is_verified_before_saving_the_scene(supervised, monkeypatch, refuse):
    state = supervised
    editor(state, monkeypatch)
    state["refuse"] = refuse
    set_members(state, [{"id": "remove", "tool": DELETE, "arguments": {"scenePath": SCENE, "gameObjectPath": "Desk"}},
                        {"id": "save", "tool": SAVE, "arguments": {"action": "save", "scenePath": SCENE}}])
    outcome = state["run"]()
    assert [name for name, _ in state["calls"]] == ["vrc_delete_gameobject", "vrc_scene_save"][:refuse], str(outcome)[:650]
    rows = outcome["result"]["stepResults"]
    if refuse == 1:
        assert rows[1]["status"] == "not_executed"
    else:
        assert rows[0]["readback"]["deleted"] is True
        assert rows[0]["persistenceState"] == ("in_memory" if refuse else "persisted")
    assert (state["project"] / SCENE).read_text() == ("a" * 32 if refuse else "updated")


def test_delete_by_identity_binds_its_scene_before_authorization(supervised, monkeypatch):
    state = supervised
    editor(state, monkeypatch)
    monkeypatch.setattr(scene, "get_gameobject_sync", lambda args: {
        "ok": True, "globalObjectId": args["globalObjectId"], "gameObjectPath": "Desk", "scenePath": SCENE,
    })
    set_members(state, [{"id": "remove", "tool": DELETE, "arguments": {"globalObjectId": "removed-id"}},
                        {"id": "save", "tool": SAVE, "arguments": {"action": "save", "scenePath": SCENE}}])
    outcome = state["run"]()
    assert outcome["status"] == "done", str(outcome)[:680]
    assert state["calls"][0][1]["scenePath"] == SCENE
    assert outcome["result"]["stepResults"][0]["readback"]["gameObjectPath"] == "Desk"


@pytest.mark.parametrize("fault", ["source", "metadata"])
def test_save_as_does_not_certify_a_changed_source_or_wrong_destination_identity(supervised, monkeypatch, fault):
    state = supervised
    editor(state, monkeypatch)
    state["fault"] = fault
    set_members(state, [props()[0], {"id": "save", "tool": SAVE, "arguments": {
        "scenePath": SCENE, "action": "save_as", "destinationScenePath": DEST}}])
    outcome = state["run"]()
    assert len(state["calls"]) == 2 and outcome["result"]["recoveryRequired"]
    assert state["owner"]._ports.checkpoint.active_apply_recoveries()
    assert not outcome["result"]["stepResults"][-1]["readbackVerified"]


@pytest.mark.parametrize("callbacks", [True, False])
def test_save_as_restores_new_files_and_reopens_original_scene(supervised, monkeypatch, callbacks):
    state = supervised
    editor(state, monkeypatch)
    state["callbacks"] = callbacks
    root, owner = state["project"], state["owner"]
    set_members(state, [props()[0], {"id": "save", "tool": SAVE, "arguments": {
        "scenePath": SCENE, "action": "save_as", "destinationScenePath": DEST}}])
    outcome = state["run"]()
    assert outcome["status"] == "done", str(outcome)[:750]
    assert state["active"] == DEST and (root / SCENE).read_text() == "a" * 32
    assert (root / DEST).is_file() and (root / (DEST + ".meta")).is_file()
    save = outcome["result"]["stepResults"][-1]["readback"]
    assert save["scenePath"] == DEST and save["sceneGuid"] == "b" * 32 and save["sourceScenePath"] == SCENE
    assert save["sourceSceneChanged"] is False and save["activeScenePath"] == DEST
    approval, = owner._ports.state.approvals.values()
    scope = approval["preview"]["scope"]
    assert scope["saveCallbacksMayAffectOtherAssets"] is callbacks
    assert set(scope["absent"]) == {DEST, DEST + ".meta"}
    assert set(scope["existing"]) == {SCENE, SCENE + ".meta"}
    service = state["gateway"].checkpoint_recovery
    monkeypatch.setattr(processes, "project_editor_state", lambda _: "running")
    owner.register_write_handler("vrcforge_restore_checkpoint", "Restore", "high", service.restore_checkpoint,
                                 request_preparer=service.prepare_restore_approval)

    def phase(path, loaded):
        def status(opened):
            return {"path": path, "loaded": opened, "active": opened, "dirty": False}
        item = {"asset": path, "before": status(not loaded), "after": status(loaded), "status": "succeeded"}
        state["active"] = path if loaded else ""
        return {"ok": True, "phase": "reload" if loaded else "prepare_restore", "projectPath": str(root),
                "scenes": [path], "activeScenePath": path, "transaction": {"items": [item]}}

    service.checkpoint_restore_prepare_handler = lambda *a, **kw: phase(DEST, False)
    service.checkpoint_restore_handler = lambda *a, **kw: phase(SCENE, True)
    args = {"checkpointId": approval["checkpoint"]["id"], "projectRoot": str(root), "restoreMode": "history"}
    preview = service.preview_restore_checkpoint(args)
    assert preview["ok"], str(preview)[:560]
    applied = owner.create_apply_request({"target_tool": "vrcforge_restore_checkpoint",
                                          "reason": "Undo the approved scene snapshot", "arguments": args,
                                          "preview": preview})
    assert applied["status"] == "done", str(applied.get("result", applied))[-950:]
    assert applied["result"]["recoveryVerified"]
    assert state["active"] == SCENE and (root / SCENE).read_text() == "a" * 32
    assert not (root / DEST).exists() and not (root / (DEST + ".meta")).exists()


@pytest.mark.parametrize("refuse", [None, 2])
def test_independent_props_keep_separate_undo_points_and_stop_on_failure(supervised, monkeypatch, refuse):
    state = supervised
    editor(state, monkeypatch)
    state.update(source=[], refuse=refuse)
    steps = [{**row, "tool": "unity_instantiate_prefab", "atomicityGroup": row["id"]} for row in props()]
    for step in steps:
        step["arguments"]["projectPath"] = state["project"].as_posix()
    gateway, model = setup_group(state, monkeypatch, "roslyn_full_auto",
                                 propose=lambda current: current.__setitem__(slice(None), steps))
    run(gateway, state["project"], message="Place the three objects independently.", maxAgenticTurns=2)
    receipt = batch_result(model)
    expected = ["Lamp"] if refuse else ["Lamp", "Book", "Clock"]
    assert receipt.get("batch", {}).get("committedStepIds") == expected, str(receipt)[:650]
    assert [call["name"] for _, call in state["calls"]] == ["Lamp", "Book", "Clock"][:refuse]
    if refuse:
        assert "Clock" in receipt["batch"]["notExecuted"]
    approvals = list(state["owner"]._ports.state.approvals.values())
    checkpoints = [a["checkpoint"] for a in approvals if a.get("checkpoint")]
    assert len({c["id"] for c in checkpoints}) == len(expected)
    for i, checkpoint in enumerate(checkpoints):
        assert checkpoint["strategy"] == "scene_precision" and checkpoint["rollbackScope"] == "scene_in_memory"
        handoff = receipt["observations"][i]["handoffReceipt"]
        assert handoff["executionId"] == checkpoint["executionId"] == approvals[i]["executionId"]
        assert handoff["checkpointId"] == checkpoint["id"] and handoff["persistenceState"] == "in_memory"
        assert checkpoint["sceneMutationJournalIds"] == [str(i + 1)] and checkpoint["coreInstanceId"] == "first"
        assert checkpoint["scenePath"] == SCENE and checkpoint["touchesDiskFiles"] is False
    recovery = gateway.checkpoint_recovery

    def undo(project, loaded):
        assert project == state["project"] and loaded["executionId"] == checkpoints[-1]["executionId"]
        assert loaded["sceneMutationJournalIds"] == [str(len(expected))]
        path = "Desk/" + expected[-1]
        state["created"].pop(path)
        return {"ok": True, "phase": "rollback_scene", "status": "rolled_back", "revertedCount": 1,
                "revertedItems": [{"kind": "created_gameobject", "target": path}], "skippedUserEdits": [],
                "skippedCount": 0, "partialRestore": False, "sceneSaved": False, "persistenceState": "in_memory"}

    recovery.scene_precision_rollback_handler = undo
    restored = recovery.restore_checkpoint({"checkpointId": checkpoints[-1]["id"], "preview": False})
    assert restored["ok"] and restored["revertedCount"] == 1, str(restored)[:500]
    assert list(state["created"]) == ["Desk/" + name for name in expected[:-1]]
    assert (state["project"] / SCENE).read_text() == "a" * 32


@pytest.mark.parametrize("mode", ["auto", "approval"])
def test_refusing_scene_deletion_leaves_scene_unsaved(supervised, monkeypatch, mode):
    state = supervised
    editor(state, monkeypatch)
    state["source"] = []
    steps = [{"tool": "unity_delete_gameobject", "arguments": {"scenePath": SCENE, "gameObjectPath": "Desk"}},
             {"tool": "unity_scene_save", "arguments": {"action": "save", "scenePath": SCENE}}]
    for step in steps:
        step["arguments"]["projectPath"] = state["project"].as_posix()
    gateway, _ = setup_group(state, monkeypatch, mode, propose=lambda current: current.__setitem__(slice(None), steps))
    run(gateway, state["project"], message="Delete the desk and save this scene.", maxAgenticTurns=2)
    owner = state["owner"]
    pending, = owner._ports.state.approvals.values()
    assert pending["status"] == "pending" and pending["riskLevel"] == "high"
    owner.reject(pending["id"])
    assert not state["calls"] and (state["project"] / SCENE).read_text() == "a" * 32
