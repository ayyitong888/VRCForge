"""Approved restoration carries the facts that made the result verifiable."""
import pytest

from agent_tool_result_contract import normalize_agent_tool_result
from backend.approval.scene_precision import map_scene_precision_restore_result
from tests.test_checkpoint_write_completion import project_gateway


def test_matching_editor_rollback_reports_exact_reverted_fields_without_claiming_a_save():
    checkpoint = {"id": "checkpoint", "sceneMutationJournalIds": ["entry"], "sessionToken": "editor"}
    reverted = [{"kind": "component_field", "target": f"Avatar#{key}"}
                for key in ("menu", "parameters", "layers")]
    receipt = {"ok": True, "status": "rolled_back", "checkpointId": "checkpoint", "sceneSaved": False,
               "journalEntryIds": ["entry"], "sessionToken": "editor", "revertedItems": reverted,
               "revertedCount": 3, "skippedCount": 0, "partialRestore": False, "snapshotLost": False}
    def project(**changed):
        return map_scene_precision_restore_result(checkpoint, checkpoint, {**receipt, **changed}, "unsaved")

    restored = project()
    assert normalize_agent_tool_result(restored, write=True, tool_name="vrcforge_restore_checkpoint")["status"] == "done"
    assert restored["inMemoryReadback"] and restored["readbackVerified"]
    assert restored["readback"]["persisted"] is False
    assert restored["readback"]["journalEntryIds"] == ["entry"]
    assert restored["readback"]["revertedCount"] == 3
    for changed in ({"sessionToken": "other"}, {"journalEntryIds": ["other"]}, {"checkpointId": "other"},
                    {"partialRestore": True}, {"skippedCount": 1}, {"snapshotLost": True},
                    {"revertedCount": 0}, {"revertedItems": []}, {"sceneSaved": True}):
        assert "readback" not in project(**changed), changed


@pytest.mark.parametrize("fault", ["", "wrong_asset", "stale_removed_asset", "disk_drift", "offline", "missing_meta", "incident"])
def test_restored_footprint_requires_matching_file_and_loaded_object_evidence(project_gateway, fault):
    from tests.test_checkpoint_write_completion import _write

    root, gateway = project_gateway
    prior, new = "Assets/target.asset", "Assets/added.anim"
    meta = prior + ".meta"
    (root / meta).write_text("guid: " + "a" * 32)
    def prepare(*_):
        return {"ok": True, "assetFootprint": {
            "schema": "vrcforge.asset_checkpoint_footprint.v1",
            "archiveFiles": [prior] if fault == "missing_meta" else [prior, meta],
            "archiveAbsentFiles": [new, new + ".meta"], "archiveAbsentDirectories": []}}

    def write(path):
        path.write_bytes(b"changed")
        (root / new).write_bytes(b"new")
        (root / (new + ".meta")).write_text("guid: " + "b" * 32)
        if fault == "incident":
            return {"ok": True, "changed": True, "committed": True}
        return {"ok": True, "changed": True, "committed": True, "verified": True,
                "persistedReadback": True, "readback": {"persisted": True}}

    _, checkpoint = _write(root, gateway, write, checkpoint_prepare_handler=prepare)
    def reload(project, context):
        if fault == "disk_drift":
            (project / prior).write_bytes(b"post-refresh edit")
        return {"ok": True, "coreReady": fault != "offline", "mainThreadReadVerified": True, "assetIdentities": {
            prior: {"guid": ("c" if fault in ("wrong_asset", "incident") else "a") * 32, "mainAssetType": "ScriptableObject"},
            new: {"guid": "", "mainAssetType": "AnimationClip" if fault == "stale_removed_asset" else ""}}}

    gateway.checkpoint_recovery.checkpoint_restore_prepare_handler = lambda *_args, **_kwargs: {"ok": True}
    gateway.checkpoint_recovery.checkpoint_restore_handler = reload
    result = gateway.checkpoint_recovery.restore_checkpoint({"checkpointId": checkpoint["id"]})
    assert result["ok"] and not (root / new).exists()
    outcome = normalize_agent_tool_result(result, write=True, tool_name="vrcforge_restore_checkpoint")
    if fault:
        assert outcome["status"] == "pending" and not result.get("persistedReadback")
    else:
        assert outcome["status"] == "done" and result["persistedReadback"]
        assert result["readback"]["checkpointId"] == checkpoint["id"]
        assert result["readback"]["fileCount"] == 4 and result["readback"]["assetCount"] == 2


@pytest.mark.parametrize("fault", ["", "rewritten", "missing_identity", "project_only"])
def test_operation_undo_observes_each_file_but_only_requests_unity_asset_identities(tmp_path, fault):
    from tests.test_checkpoint_operation_undo import _begin, _unity_project

    root, gateway = _unity_project(tmp_path)
    scene = "Assets/Added.unity"
    settings = "ProjectSettings/Generated.json"
    checkpoint = _begin(gateway, root)
    if fault != "project_only":
        (root / scene).write_bytes(b"scene")
        (root / (scene + ".meta")).write_text("guid: " + "a" * 32)
    else:
        (root / "Packages/manifest.json").write_bytes(b'{"updated":true}')
    (root / settings).write_bytes(b"generated")
    gateway.approval_transactions._finish_operation_checkpoint(checkpoint, {"ok": True})

    requested = []
    def reload(project, context):
        requested.extend(context.get("restoreAssetPaths", []))
        if fault == "rewritten":
            (project / settings).write_bytes(b"regenerated")
        identities = {} if fault == "missing_identity" else {scene: {"guid": "", "mainAssetType": ""}}
        return {"ok": True, "coreReady": True, "mainThreadReadVerified": True, "assetIdentities": identities}

    recovery = gateway.checkpoint_recovery
    recovery.checkpoint_restore_prepare_handler = lambda *_args, **_kwargs: {"ok": True}
    recovery.checkpoint_restore_handler = reload
    result = recovery.restore_checkpoint({"checkpointId": checkpoint["id"]})
    assert result["ok"] and not (root / scene).exists()
    assert requested == ([] if fault == "project_only" else [scene])
    status = normalize_agent_tool_result(result, write=True, tool_name="vrcforge_restore_checkpoint")["status"]
    if fault:
        assert status == "pending" and not result.get("persistedReadback")
        if fault != "project_only":
            assert result["assetRestoreObservation"]["unverifiedPaths"] == [settings if fault == "rewritten" else scene]
    else:
        assert status == "done"
        assert result["readback"]["fileCount"] == 3 and result["readback"]["assetCount"] == 1
