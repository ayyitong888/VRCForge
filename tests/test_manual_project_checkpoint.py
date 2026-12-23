from __future__ import annotations

from backend.approval.snapshot_store import SnapshotArchive
from pathlib import Path

import backend.approval.recovery
from backend.host.gateway import AgentGateway
from external_mcp_tool_blocks import EXTERNAL_MCP_WRITE_TOOL_BLOCKS
from mcp_tool_descriptor import write_runtime_identity_required
from unity_tool_schema_projection import canonical_unity_write_tool_input_schema
from tests.external_mcp_approval_support import review_external_proposal


def test_manual_checkpoint_archives_and_restores_project_files_including_packages(tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    for directory in ("Assets", "Packages", "ProjectSettings"):
        (project / directory).mkdir(parents=True)
    original = {
        "Assets/asset.txt": b"original asset\n",
        "Packages/manifest.json": b'{"dependencies":{"com.example":"1.0.0"}}\n',
        "ProjectSettings/ProjectVersion.txt": b"m_EditorVersion: 2022.3.0f1\n",
    }
    for relative, content in original.items():
        path = project / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "approval"
    gateway.external_config.save_config(config)
    tool = "vrcforge_create_project_checkpoint"
    gateway.approval_transactions.register_write_handler(
        tool,
        "Create an explicitly requested project checkpoint.",
        "medium",
        gateway.approval_transactions.create_manual_project_checkpoint,
        pre_write_checkpoint_required=False,
    )
    registry = gateway.registry_projection.build_tool_registry(config)
    checkpoint_tool = next(item for item in registry["tools"] if item["name"] == tool)
    rollback_policy = checkpoint_tool["rollbackPolicy"]
    assert checkpoint_tool["requiresApproval"] is True
    assert checkpoint_tool["requiresCheckpoint"] is False
    assert rollback_policy["kind"] == "create_new_backup_artifact"
    assert rollback_policy["required"] is False
    assert rollback_policy["approvalRequired"] is True
    assert rollback_policy["preWriteCheckpointRequired"] is False
    assert rollback_policy["checkpointScope"] == []
    assert rollback_policy["restoreTool"] == ""
    assert "restoring it is a separate approved write" in rollback_policy["note"]
    gateway.external_catalog.register_external_mcp_unity_tool(tool, "checkpoint")
    session = "external:manual-checkpoint"
    gateway._runtime_session_state.set_checkpoint_choice(
        session, {"mode": "skip", "quote": "Skip automatic checkpoints for this session"},
    )

    request = {"projectPath": str(project)}
    with gateway.resources.resource_context(session):
        proposal = gateway.external_tools.call_external_mcp_tool(tool, request)
        assert proposal["status"] == "awaiting_approval", proposal
        receipt = gateway.external_tools.call_external_mcp_tool(tool, {
            **request,
            "confirmation": review_external_proposal(gateway, proposal),
        })
    assert receipt["status"] == "done", receipt
    assert "checkpointSkipped" not in receipt
    result = receipt["result"]
    assert result["ok"] is True and result["status"] == "done"
    stored, = [row for row in gateway.checkpoint_recovery.list_checkpoints(
        {"projectRoot": str(project)})["checkpoints"] if row["id"] == result["id"]]
    assert stored["status"] == "ready"
    assert result["checkpointStatus"] == stored["status"]
    assert result["targetTool"] == tool
    assert receipt["checkpointId"] == result["id"]
    assert receipt["outcome"]["status"] == "done"
    assert receipt["outcome"]["readback"] == {
        "checkpointId": result["id"], "archiveBytes": Path(result["archivePath"]).stat().st_size,
    }
    assert receipt["outcome"]["persistenceState"] == "persisted"
    assert set(result["pathspecs"]) == {"Assets", "Packages", "ProjectSettings"}
    with SnapshotArchive(result["archivePath"]) as archive:
        assert set(archive.namelist()) >= set(original)
        assert {name: archive.read(name) for name in original} == original

    (project / "Packages/manifest.json").write_text('{"dependencies":{"com.example":"2.0.0"}}\n', encoding="utf-8")
    (project / "Assets/asset.txt").write_text("changed asset\n", encoding="utf-8")
    (project / "ProjectSettings/ProjectVersion.txt").write_text("m_EditorVersion: changed\n", encoding="utf-8")
    (project / "Packages/new-package.txt").write_text("created after checkpoint\n", encoding="utf-8")

    service = gateway.checkpoint_recovery
    preview = service.preview_restore_checkpoint({"checkpointId": result["id"], "projectRoot": str(project)})
    assert preview["ok"] is True
    restored = service.restore_checkpoint({
        "checkpointId": result["id"], "projectRoot": str(project), "preview": False,
    })
    assert restored["ok"] is True, restored
    assert restored["commitState"] == "committed"
    assert restored["persistenceState"] == "persisted"
    assert "persistedReadback" not in restored
    for relative, content in original.items():
        assert (project / relative).read_bytes() == content
    assert not (project / "Packages/new-package.txt").exists()


def test_manual_checkpoint_contract_is_application_owned_and_in_checkpoint_block() -> None:
    tool = "vrcforge_create_project_checkpoint"
    schema = canonical_unity_write_tool_input_schema(tool)
    assert schema["required"] == ["projectPath"]
    assert "executionTarget" not in schema["properties"]
    assert "checkpointChoice" not in schema["properties"]
    assert write_runtime_identity_required(tool) is False
    assert tool in EXTERNAL_MCP_WRITE_TOOL_BLOCKS["checkpoint"]


def test_disabled_automatic_backup_skips_desktop_input_but_keeps_manual_archive(tmp_path):
    project = tmp_path / "Project"
    for directory in ("Assets", "Packages", "ProjectSettings"):
        (project / directory).mkdir(parents=True)
    (project / "Assets/probe.txt").write_text("before", encoding="utf-8")
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.auto_checkpoints_enabled = False
    gateway.external_config.save_config(config)
    action = {"actionId": "desktop-test", "projectPath": str(project), "autoCheckpointsEnabled": True}
    assert gateway._desktop.checkpoint_input(action) == ""
    result = gateway.approval_transactions.create_manual_project_checkpoint({"projectPath": str(project)})
    assert result["ok"] and result["manual"]
    with SnapshotArchive(result["archivePath"]) as archive:
        assert archive.read("Assets/probe.txt") == b"before"
    config.auto_checkpoints_enabled = True
    gateway.external_config.save_config(config)
    assert gateway._desktop.checkpoint_input(action)


def test_manual_checkpoint_archive_failure_removes_partial_archive(tmp_path: Path, monkeypatch) -> None:
    project = tmp_path / "UnityProject"
    for directory in ("Assets", "Packages", "ProjectSettings"):
        (project / directory).mkdir(parents=True)
    (project / "Packages/manifest.json").write_text("{}", encoding="utf-8")
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")

    def fail_archive_write(*_args, **_kwargs):
        raise OSError("fixture archive write failure")

    monkeypatch.setattr(SnapshotArchive, "add_file", fail_archive_write)
    result = gateway.approval_transactions.create_manual_project_checkpoint({"projectPath": str(project)})
    assert result["ok"] is False and result["status"] == "failed"
    archive_path = Path(result["archivePath"])
    assert not archive_path.exists()
    assert not archive_path.with_suffix(".zip.tmp").exists()
