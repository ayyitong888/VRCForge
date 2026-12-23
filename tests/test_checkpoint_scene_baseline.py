from backend.approval.snapshot_store import SnapshotArchive
from backend.unity import checkpoint_io
from types import SimpleNamespace

import pytest

from backend.common import values as backend_values
import dashboard_server as server
from backend.workspace import processes as workspace_processes
from tests.test_external_mcp_apply_recovery import _prepared, _receipt
from tests.test_phase1_7_interrupted_recovery_settlement import _approve_and_apply, _make_gateway, _make_project


@pytest.mark.parametrize("channel", ["app", "external"])
@pytest.mark.parametrize("can_save", [True, False])
def test_scene_baseline_precedes_checkpoint_and_write(tmp_path, monkeypatch, channel, can_save):
    project = _make_project(tmp_path)
    gateway = _make_gateway(tmp_path)
    service = gateway.approval_transactions
    tool = "vrcforge_edit_avatar"
    scene_path = "Assets/VRCForge/Setup/Fixture_edit_avatar.unity"
    order = []
    service.register_write_handler(
        tool, "Edit an avatar", "medium", lambda _: order.append("write") or _receipt(),
        requires_approved_execution_context=channel == "external",
        approved_execution_plan_builder=lambda _: [("vrc_edit_avatar", {})] if channel == "external" else None,
    )
    service.checkpoint_prepare_handler = lambda _: order.append("inspect") or {"ok": True}

    def persist(root, stem):
        assert root == project.resolve() and stem == "Fixture_edit_avatar"
        order.append("persist")
        if not can_save:
            return {"ok": False, "code": "checkpoint_scene_save_failed",
                    "error": f"Unity SaveScene returned false for '{scene_path}'.",
                    "savedScenes": [], "saved": False, "mutationStarted": True}
        path = root / scene_path
        path.parent.mkdir(parents=True)
        path.write_bytes(b"pre-write scene state")
        path.with_suffix(".unity.meta").write_bytes(b"guid: tested")
        return {"ok": True, "savedScenes": [{"oldPath": "", "oldGuid": "untitled:-4", "path": scene_path, "guid": "tested"}]}

    service.checkpoint_scene_persist_handler = persist
    if channel == "app":
        result = _approve_and_apply(gateway, tool, {"projectRoot": str(project), "avatarPath": "Fixture"})
    else:
        monkeypatch.setattr(type(service), "_call_external_mcp_write_handler",
                            lambda *_, **__: order.append("write") or _receipt())
        result = service.execute_prepared_external_mcp_write(_prepared(service, tool, project, avatarPath="Fixture"))

    if can_save:
        assert order == ["persist", "inspect", "write"]
        # This is the actual archive made before the requested tool was dispatched.
        checkpoint = next(row for row in gateway.checkpoint_recovery.list_checkpoints({"projectRoot": str(project)})["checkpoints"]
                          if row["targetTool"] == tool)
        with SnapshotArchive(checkpoint["archivePath"]) as archive:
            assert archive.read(scene_path) == b"pre-write scene state"
            assert archive.read(scene_path + ".meta") == b"guid: tested"
    else:
        assert order == ["persist"]
        assert result["status"] == "not_executed" and "SaveScene returned false" in str(result)
        assert result["outcome"]["mutationStarted"] is False
        assert result["outcome"]["toolRoutingStarted"] is False
        assert gateway.checkpoint_recovery._active_apply_recoveries() == []


def test_new_scene_identity_requires_a_fresh_approved_preview(tmp_path):
    project = _make_project(tmp_path)
    service = _make_gateway(tmp_path).approval_transactions
    scene_path = "Assets/VRCForge/Setup/Example_Edit.unity"
    service.checkpoint_scene_persist_handler = lambda *_: {"ok": True, "savedScenes": [
        {"oldPath": "", "oldGuid": "untitled:-4", "path": scene_path, "guid": "new-guid"},
    ]}
    args = {"projectRoot": str(project), "executionTarget": {"scene": {"guid": "untitled:-4"}}}
    checkpoint = service._create_pre_write_checkpoint({"targetTool": "vrcforge_edit_avatar", "executionId": "write"}, args)
    assert checkpoint["ok"] is False and checkpoint["code"] == "checkpoint_scene_preview_stale"
    assert scene_path in checkpoint["error"] and args["executionTarget"]["scene"]["guid"] == "untitled:-4"


def test_explicit_save_first_keeps_the_approved_destination(tmp_path):
    project = _make_project(tmp_path)
    service = _make_gateway(tmp_path).approval_transactions
    service.checkpoint_scene_persist_handler = lambda *_: pytest.fail("explicit Save As would lose its approved destination")
    checkpoint = service._create_pre_write_checkpoint(
        {"targetTool": "vrcforge_save_new_scene", "executionId": "write"},
        {"projectRoot": str(project), "arguments": {"scenePath": "Assets/Approved.unity"}},
    )
    assert checkpoint["ok"] is True


def test_required_but_missing_checkpoint_never_dispatches(tmp_path, monkeypatch):
    project = _make_project(tmp_path)
    gateway = _make_gateway(tmp_path)
    service = gateway.approval_transactions
    name = "vrcforge_edit_avatar"
    dispatched = []
    service.register_write_handler(name, "Edit an avatar", "medium", lambda _: dispatched.append(True) or _receipt())
    monkeypatch.setattr(type(service), "_create_pre_write_checkpoint", lambda *_: None)
    result = _approve_and_apply(gateway, name, {"projectRoot": str(project)})
    assert result["status"] == "not_executed" and not dispatched
    assert "No rollback checkpoint was created" in str(result)


def test_scene_save_success_does_not_override_checkpoint_preflight_failure(tmp_path):
    project = _make_project(tmp_path)
    gateway = _make_gateway(tmp_path)
    service = gateway.approval_transactions
    tool = "vrcforge_edit_avatar"
    service.register_write_handler(tool, "Edit an avatar", "medium", lambda _: pytest.fail("write dispatched"))
    service.checkpoint_scene_persist_handler = lambda *_: {"ok": True, "savedScenes": []}
    service.checkpoint_prepare_handler = lambda _: {"ok": False, "blocking": False, "error": "Disk scope unavailable"}
    result = _approve_and_apply(gateway, tool, {"projectRoot": str(project)})
    assert result["status"] == "not_executed" and "Disk scope unavailable" in str(result)
    assert gateway.checkpoint_recovery._active_apply_recoveries() == []


def test_open_scene_persistence_uses_explicit_app_safety_phase(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace_processes, "_unity_editor_process_state", lambda _: "running")
    monkeypatch.setattr(checkpoint_io, "load_dashboard_settings", lambda _: SimpleNamespace(unity_mcp_timeout_seconds=30))
    observed = []

    def invoke(_settings, tool, arguments, **kwargs):
        observed.append((tool, arguments, kwargs["execution_context"]))
        return SimpleNamespace(exit_code=0, payload={"structuredContent": {
            "data": {"phase": "persist_open_scenes", "savedScenes": []}
        }})

    monkeypatch.setattr(checkpoint_io, "invoke_unity_mcp", invoke)
    monkeypatch.setattr(backend_values, "serialize_result", lambda _: {})
    result = checkpoint_io.persist_checkpoint_open_scenes_sync(tmp_path, "Fixture_Task")
    assert result["ok"] is True
    assert observed == [("vrc_prepare_checkpoint", {"projectPath": str(tmp_path),
                                                    "persistOpenScenes": True, "sceneNameStem": "Fixture_Task"},
                         {"lane": "app_safety_control"})]
