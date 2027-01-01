from pathlib import Path
import os
import pytest

from tests.test_operation_first_original_checkpoint import _unity_project
from tests.test_shell_operation_checkpoint import _checkpoint


def _begin(gateway, project):
    return gateway.approval_transactions._create_pre_write_checkpoint(
        {"id": "approved", "operationId": "same-op", "executionId": "run-1", "targetTool": "vrcforge_fixture_write"},
        {"projectRoot": str(project)},
    )


@pytest.mark.parametrize("shell", [False, True])
def test_undo_uses_observed_after_state_even_when_times_match(tmp_path, shell):
    project, gateway = _unity_project(tmp_path)
    recovery = gateway.checkpoint_recovery
    a, b = (project / "Assets" / f"{name}.asset" for name in ("a", "b"))
    a.write_bytes(b"orig")
    b.write_bytes(b"orig")
    stamp = a.stat()
    checkpoint = _checkpoint(gateway, project) if shell else _begin(gateway, project)
    a.write_bytes(b"edit")
    os.utime(a, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    if shell:
        checkpoint = recovery.settle_shell_operation_checkpoint(checkpoint)
    else:
        checkpoint = gateway.approval_transactions._finish_operation_checkpoint(checkpoint, {"ok": True})
    b.write_bytes(b"user")
    extra = project / "Assets/new.asset"
    extra.write_bytes(b"later")
    result = recovery.restore_checkpoint({"checkpointId": checkpoint["id"]})
    assert (a.read_bytes(), b.read_bytes(), extra.read_bytes()) == (b"orig", b"user", b"later"), result
    assert result["restoredFiles"] == ["Assets/a.asset"]
    assert not result.get("deletedFiles")
    assert not recovery.restore_checkpoint({"checkpointId": checkpoint["id"]}).get("restoredFiles")


def test_disk_undo_protects_later_user_edit_and_distinguishes_history(tmp_path):
    project, gateway = _unity_project(tmp_path)
    a = project / "Assets/a.asset"
    a.write_bytes(b"first")
    checkpoint = _begin(gateway, project)
    a.write_bytes(b"agent")
    gateway.approval_transactions._finish_operation_checkpoint(checkpoint, {"ok": True})
    a.write_bytes(b"later")
    recovery = gateway.checkpoint_recovery
    params = {"checkpointId": checkpoint["id"]}
    result = recovery.restore_checkpoint(params)
    assert a.read_bytes() == b"later"
    assert result["conflicts"][0]["path"] == "Assets/a.asset"
    assert recovery.restore_checkpoint({**params, "restoreMode": "history"})["ok"]
    assert a.read_bytes() == b"first"


def test_undo_rechecks_claimed_bytes_at_publication(tmp_path, monkeypatch):
    project, gateway = _unity_project(tmp_path)
    target = project / "Assets/a.asset"
    target.write_bytes(b"original")
    checkpoint = _begin(gateway, project)
    target.write_bytes(b"agent")
    recovery = gateway.checkpoint_recovery
    checkpoint = recovery.settle_archive_checkpoint(checkpoint)
    replace = os.replace

    def concurrent_write(source, destination):
        if source == target:
            target.write_bytes(b"user")
        return replace(source, destination)

    monkeypatch.setattr(os, "replace", concurrent_write)
    result = recovery.restore_checkpoint({"checkpointId": checkpoint["id"]})
    assert not result["ok"]
    assert target.read_bytes() == b"user"
    assert Path(checkpoint["archivePath"]).is_file()


def test_unsettled_undo_never_assumes_a_later_edit_belongs_to_the_agent(tmp_path):
    from backend.host.gateway import AgentGateway
    from tests.test_checkpoint_write_completion import _write

    project, gateway = _unity_project(tmp_path)
    running = gateway.checkpoint_recovery
    observed = []

    def interrupt(path):
        path.write_bytes(b"partial")
        checkpoint, = running.list_checkpoints()["checkpoints"]
        observed.append(checkpoint["id"])
        request = {"checkpointId": checkpoint["id"], "restoreMode": "history"}
        assert running.restore_checkpoint(request)["errorCode"] == "checkpoint_operation_active"
        assert path.read_bytes() == b"partial"
        raise SystemExit("no terminal receipt")

    with pytest.raises(SystemExit, match="no terminal receipt"):
        _write(project, gateway, interrupt)
    target = project / "Assets/later"
    target.write_text("unknown")
    recovery = AgentGateway(tmp_path / "config.json", tmp_path / "audit").checkpoint_recovery
    result = recovery.restore_checkpoint({"checkpointId": observed[0]})
    assert result["errorCode"] == "checkpoint_ownership_unknown"
    assert target.read_text() == "unknown"
    assert not result["mutationStarted"]


def test_legacy_git_requires_explicit_history_and_never_cleans_or_stages(tmp_path):
    from tests.test_shell_operation_checkpoint import _git

    project, gateway = _unity_project(tmp_path)
    asset = project / "Assets/asset"
    asset.write_bytes(b"first")
    _git(project, "init", "-q")
    _git(project, "add", "Assets")
    _git(project, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "base")
    recovery = gateway.checkpoint_recovery
    recovery._append_checkpoint(dict(id="legacy", createdAt="2026-01-01T00:00:00Z", targetTool="fixture",
        strategy="git", ok=True, status="ready", gitRoot=str(project), checkpointRef=_git(project, "rev-parse", "HEAD"),
        projectRoot=str(project), pathspecs=["Assets"]))
    asset.write_bytes(b"staged")
    _git(project, "add", "Assets")
    asset.write_bytes(b"later")
    new = project / "Assets/user"
    new.write_bytes(b"untracked")
    assert not recovery.restore_checkpoint({"checkpointId": "legacy"})["ok"]
    assert asset.read_bytes() == b"later"
    assert recovery.restore_checkpoint({"checkpointId": "legacy", "restoreMode": "history"})["ok"]
    assert asset.read_bytes() == b"first"
    assert new.read_bytes() == b"untracked"
    assert _git(project, "show", ":Assets/asset") == "staged"


@pytest.mark.parametrize("fault", ["", "missing", "stale_guid", "stale_object", "wrong_restored_guid", "drift", "conflict"])
def test_import_undo_compares_exact_pre_write_disk_and_reloaded_assets(tmp_path, fault):
    from agent_tool_result_contract import normalize_agent_tool_result

    project, gateway = _unity_project(tmp_path)
    service = gateway.checkpoint_recovery
    asset = project / "Assets/Original.asset"
    meta = project / "Assets/Original.asset.meta"
    added = project / "Assets/Added.png"
    settings = project / "ProjectSettings/Plugin.json"
    asset.write_bytes(b"original")
    meta.write_text("guid: " + "a" * 32)
    settings.write_bytes(b"before")
    gateway.approval_transactions.checkpoint_prepare_handler = lambda _path: {
        "ok": True, "assetIdentityReadbackRequired": True,
    }
    checkpoint = _begin(gateway, project)
    asset.write_bytes(b"imported")
    meta.write_text("guid: " + "b" * 32)
    added.write_bytes(b"created")
    settings.write_bytes(b"after")
    gateway.approval_transactions._finish_operation_checkpoint(checkpoint, {"ok": True})
    if fault == "conflict":
        added.write_bytes(b"user")

    requested = []
    def reload(root, context):
        requested.extend(context.get("restoreAssetPaths", []))
        if fault == "drift":
            settings.write_bytes(b"plugin")
        observed = {
            "Assets/Original.asset": {"guid": ("b" if fault == "wrong_restored_guid" else "a") * 32,
                                       "mainAssetType": "ScriptableObject"},
            "Assets/Added.png": {"guid": "c" * 32 if fault == "stale_guid" else "",
                                 "mainAssetType": "Texture2D" if fault == "stale_object" else ""},
        }
        if fault == "missing":
            del observed["Assets/Added.png"]
        return {"ok": True, "coreReady": True, "mainThreadReadVerified": True, "assetIdentities": observed}

    service.checkpoint_restore_prepare_handler = lambda *_args, **_kwargs: {"ok": True}
    service.checkpoint_restore_handler = reload
    result = service.restore_checkpoint({"checkpointId": checkpoint["id"]})
    assert result["ok"] and asset.read_bytes() == b"original", result
    outcome = normalize_agent_tool_result(result, tool_name="vrcforge_restore_checkpoint", write=True)
    if fault == "conflict":
        assert result["partialRestore"] and added.read_bytes() == b"user"
        assert outcome["status"] != "done"
        return
    assert sorted(requested) == ["Assets/Added.png", "Assets/Original.asset"]
    if fault:
        assert outcome["status"] == "pending"
        assert not result.get("persistedReadback")
        assert result["importRestoreObservation"]["unverifiedPaths"]
    else:
        assert outcome["status"] == "done"
        assert result["readback"]["fileCount"] == 4
        assert result["readback"]["assetCount"] == 2
