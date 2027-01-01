"""One checkpoint owns its original Unity journal and just the files that actually changed."""
from copy import deepcopy

import pytest

from backend.unity import checkpoint_footprint, checkpoint_io, editor
from tests.test_checkpoint_write_completion import _write, project_gateway
from tests.test_scene_workflow_checkpoint_scope import _target
from tests.test_batch_scene_operations import group, supervised, transaction_service


def _scene_receipt(**overrides):
    return {"ok": True, "scenePath": "Assets/Main.unity", "sceneMutationJournalId": "entry",
            "coreInstanceId": "editor", "sceneSaved": False, "inMemoryReadback": True,
            "changed": True, "mutationStarted": True, "readbackVerified": True, "committed": True,
            **overrides}


def _rollback(owner, calls):
    def restore(project, checkpoint):
        calls.append((checkpoint["id"], checkpoint["sessionToken"], checkpoint["sceneMutationJournalIds"]))
        return {"ok": True, "revertedCount": 1, "skippedCount": 0}
    owner.scene_precision_rollback_handler = restore


@pytest.mark.parametrize("tool,request_args", [
    ("vrcforge_setup_outfit", {"avatarPath": "Avatar", "outfitPath": "Avatar/Outfit", "targetGlobalObjectId": "object-id"}),
    ("vrcforge_set_gameobject_layer", {"layer": 8, "globalObjectId": "object-id"}),
])
def test_direct_object_identity_binds_one_unchanged_scene(project_gateway, monkeypatch, tool, request_args):
    project, gateway = project_gateway
    (project / "Assets/Main.unity").write_bytes(b"unsaved changes exist in memory")
    target = _target(project, "object")
    queries = []
    def discover(query):
        queries.append(query)
        return {"ok": True, "targets": [deepcopy(target)]}
    monkeypatch.setattr(editor, "list_execution_targets_sync", discover)
    monkeypatch.setattr(checkpoint_io, "prepare_unity_checkpoint_sync", lambda root, **kw: {
        "ok": True, "dirtyScenePaths": ["Assets/Main.unity"], "sessionToken": "editor"})
    service = gateway.approval_transactions
    service.register_write_handler(tool, "Edit scene.", "medium", lambda _: None,
                                   checkpoint_prepare_handler=checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync)
    args = {"projectPath": str(project), **request_args}
    checkpoint = service._create_pre_write_checkpoint({"id": "approved", "targetTool": tool}, args)
    assert checkpoint["strategy"] == "scene_precision" and "archivePath" not in checkpoint
    assert checkpoint["scenePath"] == "Assets/Main.unity"
    assert checkpoint["executionTarget"] == target
    assert queries == [{"projectPath": str(project), "scope": "object", "objectGlobalObjectId": "object-id"}]
    target["object"]["globalObjectId"] = "replacement"
    rejected = service._create_pre_write_checkpoint({"id": "stale", "targetTool": tool}, args)
    assert not rejected["ok"] and rejected["blocking"]


@pytest.mark.parametrize("lane", ["internal", "external"])
@pytest.mark.parametrize("mixed", [False, True])
def test_disk_checkpoint_keeps_only_actual_journal_and_does_not_reopen_scene(project_gateway, lane, mixed):
    project, gateway = project_gateway
    owner = gateway.checkpoint_recovery
    calls = []
    _rollback(owner, calls)
    def write(path):
        if mixed:
            path.write_bytes(b"agent")
        return _scene_receipt(steps=[_scene_receipt(), {"status": "not_executed", "sceneMutationJournalId": "never"}])
    _, checkpoint = _write(project, gateway, write, lane)
    req = {"checkpointId": checkpoint["id"]}
    later = project / "Assets/light.asset"
    later.write_bytes(b"user")
    preview = owner.preview_restore_checkpoint(req)
    assert preview["journalEntryIds"] == ["entry"]
    assert preview["changedFiles"] == (["M\tAssets/target.asset"] if mixed else [])
    prepared = []
    owner.checkpoint_restore_prepare_handler = lambda root, **kw: prepared.append(kw.get("checkpoint_files")) or {"ok": True}
    owner.checkpoint_restore_handler = lambda *_: {"ok": True}
    result = owner.restore_checkpoint(req)
    assert result["ok"] and result["restored"] and result["revertedCount"] == 1, result
    assert calls == [(checkpoint["id"], "editor", ["entry"])]
    assert prepared == ([["Assets/target.asset"]] if mixed else [])
    assert (project / "Assets/target.asset").read_bytes() == b"original"
    assert later.read_bytes() == b"user"
    owner.restore_checkpoint(req)
    assert len(calls) == 1


@pytest.mark.parametrize("scene_only", [False, True])
def test_late_job_binds_matching_terminal_journal_once(project_gateway, scene_only):
    project, gateway = project_gateway
    owner = gateway.checkpoint_recovery
    job = "a" * 32
    status = {"ok": True, "status": "running", "jobId": job, "pending": True}
    reader = "vrcforge_fixture_get_job_status"
    gateway.register_tool(reader, "Poll.", "read/debug", lambda args: dict(status), write=False, polling=True)
    poll = gateway._tools[reader].invoke
    options = {"checkpoint_prepare_handler": lambda *_: {"ok": True, "checkpointStrategy": "scene_precision",
                "scenePath": "Assets/Main.unity", "sessionToken": "editor"}} if scene_only else {}
    _, checkpoint = _write(project, gateway, lambda _: {
        **status, "steps": [_scene_receipt(sceneMutationJournalId="first"),
                            {"status": "denied", "sessionToken": "other", "sceneMutationJournalId": "never"}],
    }, **options)
    status.update(_scene_receipt(status="completed", pending=False))
    poll({"projectPath": str(project.parent), "jobId": job})
    assert not owner._load_checkpoint(checkpoint["id"]).get("journalBound")
    args = {"projectPath": str(project), "jobId": job}
    poll(args)
    status["sceneMutationJournalId"] = "unrelated"
    poll(args)
    checkpoint = owner._load_checkpoint(checkpoint["id"])
    assert checkpoint["status"] == "ready" and checkpoint["sceneMutationJournalIds"] == ["first", "entry"]
    assert owner.preview_restore_checkpoint({"checkpointId": checkpoint["id"]})["journalEntryIds"] == ["first", "entry"]


def test_empty_file_diff_cannot_settle_an_unjournalled_scene_edit(project_gateway):
    project, gateway = project_gateway
    _, checkpoint = _write(project, gateway, lambda _: _scene_receipt(sceneMutationJournalId=""))
    owner = gateway.checkpoint_recovery
    req = {"checkpointId": checkpoint["id"]}
    for result in (owner.preview_restore_checkpoint(req), owner.restore_checkpoint(req)):
        assert not result["ok"] and result["errorCode"] == "scene_snapshot_lost"
        assert not result.get("restored") and not result.get("mutationStarted")


@pytest.mark.parametrize("refuse", [None, 2])
def test_supervised_scene_journal_survives_success_and_partial_refusal(supervised, monkeypatch, refuse):
    from tests.test_batch_scene_operations import editor as bind_editor, props, set_members
    from tests.test_transaction_group_recovery import _undo_group

    state = supervised
    bind_editor(state, monkeypatch)
    state["refuse"] = refuse
    set_members(state, props())
    outcome = state["run"]()
    gateway = state["gateway"]
    owner = gateway.checkpoint_recovery
    checkpoint_id = outcome["result"]["checkpointId"]
    expected = ["1"] if refuse else ["1", "2", "3"]
    preview = owner.preview_restore_checkpoint({"checkpointId": checkpoint_id})
    assert preview.get("journalEntryIds") == expected, str(preview)[:550]
    assert not preview["changedFiles"]
    invoked = []
    def restore(_project, checkpoint):
        invoked.append(checkpoint["sceneMutationJournalIds"])
        return {"ok": True, "revertedCount": len(expected), "skippedCount": 0, "journalEntryIds": expected,
                "coreInstanceId": "first", "sceneSaved": False}
    owner.scene_precision_rollback_handler = restore
    state["owner"].register_write_handler("vrcforge_restore_checkpoint", "Restore", "high", owner.restore_checkpoint,
                                          request_preparer=owner.prepare_restore_approval)
    restored = _undo_group(gateway, checkpoint_id, "approval")
    assert invoked == [expected] and restored["status"] == "done", str(restored)[:900]
    assert restored["result"]["recoveryVerified"] and not restored["result"]["persistedReadback"]
    assert not state["owner"]._ports.checkpoint.active_apply_recoveries()

def test_supervised_mixed_undo_does_not_reload_an_unsaved_scene(supervised, monkeypatch):
    from tests.test_batch_scene_operations import editor as bind_editor, props, set_members
    from tests.test_mixed_curve_batch import curve_editor, curve_request, scene_request
    from backend.workspace import processes
    from tests.test_supervised_batch import SCENE
    from tests.test_transaction_group_recovery import _undo_group

    state = supervised
    root = state["project"]
    monkeypatch.setattr(processes, "project_editor_state", lambda path: "running")
    curve_editor(state, monkeypatch, curve_request(root), scene_request(root))
    curves = state["source"][0]
    bind_editor(state, monkeypatch)
    set_members(state, [curves, props()[0]])
    applied = state["run"]()
    assert applied["status"] == "done", str(applied)[:750]
    checkpoint_id = applied["result"]["checkpointId"]
    owner = state["gateway"].checkpoint_recovery
    checkpoint = owner._load_checkpoint(checkpoint_id)
    prepared = []
    owner.checkpoint_restore_prepare_handler = lambda root, **kw: prepared.extend(kw["checkpoint_files"]) or {"ok": True}
    owner.checkpoint_restore_handler = lambda *_: {"ok": True}
    owner.scene_precision_rollback_handler = lambda *_: {
        "ok": True, "revertedCount": 1, "skippedCount": 0, "journalEntryIds": ["2"],
        "coreInstanceId": "first", "sceneSaved": False}
    state["owner"].register_write_handler("vrcforge_restore_checkpoint", "Restore", "high", owner.restore_checkpoint,
                                          request_preparer=owner.prepare_restore_approval)
    restored = _undo_group(state["gateway"], checkpoint_id, "approval")
    assert prepared and SCENE not in prepared and SCENE + ".meta" not in prepared, str(restored)[:750]
    assert restored["status"] == "done", str(restored.get("result", {}).get("transactionReadback", restored.get("error")))[:1400]
    assert restored["result"]["recoveryVerified"] and restored["result"]["revertedCount"] == 1
    assert (root / "Assets/0.anim").read_text() == "1" * 32
    assert state["dirty"] and checkpoint["sceneMutationJournalIds"] == ["2"]
