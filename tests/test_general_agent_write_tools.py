from hashlib import sha256
from pathlib import Path

import pytest

from tests.external_mcp_approval_support import target_effect_verified
from general_agent_write_tools import (
    GENERAL_AGENT_WRITE_TOOL_NAMES,
    apply_patch,
    delete_path,
    edit_file,
    move_path,
    write_file,
    general_write_manual_approval_reason,
)


@pytest.mark.parametrize(
    "tool_name",
    ["edit_file", "delete_path", "move_path", "apply_patch"],
)
def test_existing_file_mutations_require_manual_approval_in_auto_mode(tool_name: str) -> None:
    assert general_write_manual_approval_reason(tool_name, {})


def test_registered_file_writes_leave_recovery_assets_to_the_user(tmp_path: Path) -> None:
    from backend.host.gateway import AgentGateway
    from backend.tools.contracts import AgentGatewayError
    from backend.tools.general import register_general_tools

    gateway = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit")
    owner, tx = gateway.checkpoint_recovery, gateway.approval_transactions
    register_general_tools(gateway.register_tool, tx.register_write_handler,
                           checkpoint_paths=lambda: owner.protected_storage_paths)
    config = gateway.external_config.ensure_config()
    config.checkpoint_archive_dir = str(tmp_path / "recovery" / "store")
    config.roslyn_risk_acknowledged = True
    archive = Path(config.checkpoint_archive_dir) / "snapshot"
    archive.parent.mkdir(parents=True)
    archive.write_text("keep")
    note = tmp_path / "another" / "ordinary.txt"
    note.parent.mkdir()
    note.write_text("ordinary")
    project = tmp_path / "project"
    for name in ("Assets", "Packages", "ProjectSettings"):
        (project / name).mkdir(parents=True)
    witness = project / "Library/VRCForge/CheckpointEvidence/saved.json"
    witness.parent.mkdir(parents=True)
    witness.write_text("keep")
    try:
        for mode in ("approval", "auto", "roslyn_full_auto"):
            config.execution_mode = mode
            gateway.external_config.save_config(config)
            for tool, arguments in (
                ("write_file", {"path": str(archive), "content": "wrong", "overwrite": True}),
                ("edit_file", {"path": str(owner.adjustment_checkpoint_log_path), "content": "wrong"}),
                ("delete_path", {"path": str(archive)}),
                ("delete_path", {"path": str(witness)}),
                ("move_path", {"source": str(archive.parent.parent), "destination": str(tmp_path / "gone")}),
                ("move_path", {"source": str(note), "destination": str(archive), "overwrite": True}),
                ("apply_patch", {"path": str(owner.checkpoint_log_path), "patch": "unused"}),
            ):
                with pytest.raises(AgentGatewayError, match="blocked by policy") as denied:
                    tx.create_apply_request({"target_tool": f"vrcforge_{tool}", "arguments": arguments}, internal_runtime=True)
                assert denied.value.status_code == 403
        assert archive.read_text() == witness.read_text() == "keep" and note.read_text() == "ordinary"
        assert not tx._ports.state.approvals

        # An approval created before the user moved the archive cannot overwrite its new contents.
        config.execution_mode = "approval"
        gateway.external_config.save_config(config)
        pending = tx.create_apply_request({"target_tool": "vrcforge_write_file", "arguments": {
            "path": str(note), "content": "wrong", "overwrite": True,
        }}, internal_runtime=True)
        config.checkpoint_archive_dir = str(note.parent)
        gateway.external_config.save_config(config)
        approval_id = pending["approval"]["id"]
        assert tx.approve(approval_id)["ok"]
        receipt = tx.apply_approved({"approval_id": approval_id})
        assert receipt["status"] == "not_executed" and "blocked by policy" in receipt["error"]
        assert note.read_text() == "ordinary"
    finally:
        gateway.shell.shutdown()


def test_only_in_project_new_file_creation_is_eligible_for_independent_auto_review(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    assert general_write_manual_approval_reason(
        "write_file",
        {
            "path": str(project / "new.txt"),
            "overwrite": False,
            "_generalAllowedRoots": [str(project)],
        },
    ) == ""
    assert general_write_manual_approval_reason("write_file", {"overwrite": True})
    assert general_write_manual_approval_reason(
        "write_file",
        {
            "path": str(tmp_path / "outside.txt"),
            "overwrite": False,
            "_generalAllowedRoots": [str(project)],
        },
    )


def guard_calls():
    calls = []

    def guard(path, *, operation, capability, current_project):
        calls.append((Path(path), operation, capability, current_project))
        return True

    return calls, guard


def test_write_edit_and_guard_context(tmp_path):
    calls, guard = guard_calls()
    path = tmp_path / "note.txt"
    receipt = write_file(path, "one", path_guard=guard, capability="write", current_project="p")
    assert receipt["readbackVerified"] and target_effect_verified(receipt)
    assert receipt["readback"] == {"path": str(path), "bytes": 3, "sha256": sha256(b"one").hexdigest()}
    receipt = edit_file(path, "two", path_guard=guard, capability="write", current_project="p")
    assert receipt["readbackVerified"] and target_effect_verified(receipt)
    assert receipt["readback"] == {"path": str(path), "bytes": 3, "sha256": sha256(b"two").hexdigest()}
    assert path.read_text() == "two"
    assert [item[1] for item in calls] == ["write_file", "edit_file"]
    assert all(item[2:] == ("write", "p") for item in calls)


def test_rejecting_guard_prevents_mutation(tmp_path):
    path = tmp_path / "blocked.txt"
    def reject(*args, **kwargs):
        return False
    with pytest.raises(PermissionError):
        write_file(path, "nope", path_guard=reject, capability="x", current_project="p")
    assert not path.exists()


def test_move_refuses_overwrite_unless_explicit(tmp_path):
    _, guard = guard_calls()
    source, destination = tmp_path / "a.txt", tmp_path / "b.txt"
    write_file(source, "a", path_guard=guard)
    write_file(destination, "b", path_guard=guard)
    with pytest.raises(FileExistsError):
        move_path(source, destination, path_guard=guard)
    receipt = move_path(source, destination, path_guard=guard, overwrite=True)
    assert receipt["readbackVerified"] and target_effect_verified(receipt)
    assert receipt["readback"] == {"sourcePath": str(source), "destinationPath": str(destination),
                                   "sourceAbsent": True, "sameIdentity": True}
    assert destination.read_text() == "a"
    assert not source.exists()


def test_delete_only_file_or_empty_directory(tmp_path):
    _, guard = guard_calls()
    file_path = tmp_path / "x"
    write_file(file_path, "x", path_guard=guard)
    receipt = delete_path(file_path, path_guard=guard)
    assert receipt["readbackVerified"] and target_effect_verified(receipt)
    assert receipt["readback"] == {"path": str(file_path), "exists": False}
    empty = tmp_path / "empty"
    empty.mkdir()
    delete_path(empty, path_guard=guard)
    nonempty = tmp_path / "nonempty"
    nonempty.mkdir()
    write_file(nonempty / "x", "x", path_guard=guard)
    with pytest.raises(OSError):
        delete_path(nonempty, path_guard=guard)


def test_apply_patch_valid_and_malformed_is_atomic(tmp_path):
    _, guard = guard_calls()
    path = tmp_path / "patch.txt"
    write_file(path, "a\nb\n", path_guard=guard)
    valid = "@@ -1,2 +1,2 @@\n a\n-b\n+c\n"
    receipt = apply_patch(path, valid, path_guard=guard)
    assert receipt["readbackVerified"] and target_effect_verified(receipt)
    assert receipt["readback"] == {"path": str(path), "bytes": 4, "sha256": sha256(b"a\nc\n").hexdigest()}
    assert path.read_text() == "a\nc\n"
    with pytest.raises(ValueError):
        apply_patch(path, "@@ malformed\n-bad\n+new\n", path_guard=guard)
    assert path.read_text() == "a\nc\n"


def test_write_does_not_verify_if_published_bytes_change(tmp_path, monkeypatch):
    import general_agent_write_tools as writes

    _, guard = guard_calls()
    publish = writes.os.replace

    def replace_then_change(source, destination):
        publish(source, destination)
        Path(destination).write_text("competing writer", encoding="utf-8")

    monkeypatch.setattr(writes.os, "replace", replace_then_change)
    path = tmp_path / "changed.txt"
    receipt = write_file(path, "expected", path_guard=guard)
    assert receipt["readbackVerified"] is False and not target_effect_verified(receipt)
    assert receipt["commitState"] == "unknown"
    assert "readback" not in receipt
    assert path.read_text(encoding="utf-8") == "competing writer"


@pytest.mark.parametrize("linked_original", [False, True])
def test_write_does_not_verify_if_path_is_replaced_with_matching_bytes(tmp_path, monkeypatch, linked_original):
    import general_agent_write_tools as writes

    _, guard = guard_calls()
    publish = writes.os.replace
    path = tmp_path / "target.txt"
    replacement = tmp_path / "replacement.txt"
    replacement.write_bytes(b"expected")
    relocated = tmp_path / "relocated.txt"
    if linked_original:
        link = tmp_path / "link.txt"
        try:
            link.symlink_to(relocated)
        except OSError as error:
            pytest.skip(f"Creating symlinks is unavailable: {error}")

    def replace_then_swap(source, destination):
        publish(source, destination)
        if linked_original:
            publish(destination, relocated)
            publish(link, destination)
        else:
            publish(replacement, destination)

    monkeypatch.setattr(writes.os, "replace", replace_then_swap)
    assert write_file(path, b"expected", path_guard=guard)["readbackVerified"] is False
    assert path.read_bytes() == b"expected"


def test_readback_compares_identity_once(tmp_path, monkeypatch):
    import general_agent_write_tools as writes

    _, guard = guard_calls()
    real_samestat = writes.os.path.samestat
    comparisons = []

    def compare(left, right):
        comparisons.append((left.st_ino, right.st_ino))
        return real_samestat(left, right)

    monkeypatch.setattr(writes.os.path, "samestat", compare)
    assert write_file(tmp_path / "target.txt", b"expected", path_guard=guard)["readbackVerified"]
    assert len(comparisons) == 1


def test_registry_metadata_has_negative_use_guidance():
    assert set(GENERAL_AGENT_WRITE_TOOL_NAMES) == {
        "edit_file", "write_file", "delete_path", "move_path", "apply_patch"
    }
