"""Actual checkpoint service, persisted record and archive; no Unity fixture."""
import pytest

from backend.host.gateway import AgentGateway


@pytest.mark.parametrize("operation", ["preview", "restore"])
@pytest.mark.parametrize("field", ["projectPath", "project_root", "projectRoot", "project_path",
                                 "unity_project", "unityProject", "workspace_root", "workspaceRoot", "cwd"])
def test_explicit_conflicting_project_is_rejected_before_checkpoint_io(tmp_path, operation, field):
    service = AgentGateway(tmp_path / "config.json", tmp_path / "audit").checkpoint_recovery
    project = tmp_path / "files"
    target = project / "Assets" / "value.txt"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"snapshot")
    checkpoint = service._create_archive_checkpoint(project, {
        "id": "ckpt_project_scope", "projectRoot": str(project), "status": "unavailable",
        "createdAt": "2026-09-15T00:00:00+00:00", "targetTool": "vrcforge_scene_save"})
    assert checkpoint["ok"]
    service._append_checkpoint(checkpoint)
    assert service._load_checkpoint(checkpoint["id"]) is not None
    target.write_bytes(b"current")
    arguments = {"checkpointId": checkpoint["id"], field: str(tmp_path / "different"), "preview": False}
    result = (service.preview_restore_checkpoint(arguments) if operation == "preview"
              else service.restore_checkpoint(arguments))
    assert result["ok"] is False
    assert result.get("errorCode") == "checkpoint_project_mismatch"
    assert target.read_bytes() == b"current"
    assert service.preview_restore_checkpoint({"checkpointId": checkpoint["id"]})["ok"]
    assert service.preview_restore_checkpoint({"checkpointId": checkpoint["id"], field: str(project)})["ok"]


def test_checkpoint_project_constraint_does_not_require_a_live_editor_binding():
    from jsonschema import Draft202012Validator
    from unity_tool_schema_projection import canonical_unity_read_tool_input_schema, canonical_unity_write_tool_input_schema
    read = canonical_unity_read_tool_input_schema("vrcforge_preview_restore_checkpoint")
    write = canonical_unity_write_tool_input_schema("vrcforge_restore_checkpoint")
    for extra in ({}, {"projectPath": "D:/Expected"}):
        Draft202012Validator(read).validate({"checkpointId": "retained", **extra})
        Draft202012Validator(write).validate({"checkpointId": "retained", "preview": False, **extra})


def test_checkpoint_id_remains_unambiguous_after_multiple_project_scopes(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.workspace_guard.register_runtime_project_scope(str(tmp_path / "one"))
    gateway.workspace_guard.register_runtime_project_scope(str(tmp_path / "two"))
    for name in ("vrcforge_preview_restore_checkpoint", "vrcforge_restore_checkpoint"):
        gateway.external_project_scope.bind(name, {"checkpointId": "retained"})


def test_recreated_same_path_project_isolates_old_checkpoints_and_rejects_shell_stop(tmp_path):
    from backend.common.values import utc_now_iso
    from project_lifecycle_service import ProjectLifecycleService

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    service = gateway.checkpoint_recovery
    receipts_dir = tmp_path / "receipts"
    service.project_lifecycle_receipts_dir_resolver = lambda: receipts_dir

    template = tmp_path / "template"
    (template / "Assets").mkdir(parents=True)
    (template / "Packages").mkdir(parents=True)
    (template / "ProjectSettings").mkdir(parents=True)
    (template / "Packages" / "manifest.json").write_text("{}", encoding="utf-8")
    (template / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 2022.3.22f1\n", encoding="utf-8")

    lifecycle = ProjectLifecycleService(
        prefs_path=tmp_path / "prefs.json",
        receipts_dir=receipts_dir,
        template_roots=(tmp_path,),
    )
    project = tmp_path / "SamePath"
    lifecycle.create_project({"projectPath": str(project), "templatePath": str(template)})
    target = project / "Assets" / "value.txt"
    target.write_bytes(b"old-project")

    old_ckpt = service._create_archive_checkpoint(project, {
        "id": "ckpt_old_instance",
        "projectRoot": str(project),
        "status": "ready",
        "createdAt": "2026-12-01T00:00:00+00:00",
        "targetTool": "vrcforge_scene_save",
    })
    service._append_checkpoint({
        "id": "ckpt_old_shell",
        "projectRoot": str(project),
        "status": "pending_shell",
        "shellOperation": True,
        "shellSessionId": "shell-old",
        "createdAt": "2026-12-01T00:00:00+00:00",
        "targetTool": "vrcforge_run_shell",
    })
    assert [row["id"] for row in service.list_checkpoints({"projectRoot": str(project)})["checkpoints"]] == [
        "ckpt_old_shell", "ckpt_old_instance",
    ]

    # Registering the same project preserves its checkpoints.
    lifecycle.register_project({"projectPath": str(project)})
    assert len(service.list_checkpoints({"projectRoot": str(project)})["checkpoints"]) == 2

    # Delete and recreate at the exact same path -> old checkpoints no longer belong to new project.
    import shutil
    shutil.rmtree(project)
    lifecycle.record_project_deleted(project, mode="recycle_bin")
    lifecycle.create_project({"projectPath": str(project), "templatePath": str(template)})
    (project / "Assets" / "value.txt").write_bytes(b"new-project")

    assert service.list_checkpoints({"projectRoot": str(project)})["checkpoints"] == []

    stop_calls = []
    service.shell_operation_stop_handler = lambda cid: stop_calls.append(cid) or True
    for cid in ("ckpt_old_instance", "ckpt_old_shell"):
        preview = service.preview_restore_checkpoint({"checkpointId": cid})
        assert preview["ok"] is False and preview["errorCode"] == "checkpoint_project_instance_mismatch"
        restore = service.restore_checkpoint({"checkpointId": cid, "preview": False})
        assert restore["ok"] is False and restore["errorCode"] == "checkpoint_project_instance_mismatch"
    assert stop_calls == []
    assert (project / "Assets" / "value.txt").read_bytes() == b"new-project"

    # A new checkpoint created for the new project works normally.
    new_ckpt = service._create_archive_checkpoint(project, {
        "id": "ckpt_new_instance",
        "projectRoot": str(project),
        "status": "ready",
        "createdAt": utc_now_iso(),
        "targetTool": "vrcforge_scene_save",
    })
    assert [row["id"] for row in service.list_checkpoints({"projectRoot": str(project)})["checkpoints"]] == [
        "ckpt_new_instance",
    ]
    assert service.preview_restore_checkpoint({"checkpointId": "ckpt_new_instance"})["ok"] is True
