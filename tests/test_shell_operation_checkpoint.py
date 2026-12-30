from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path
from uuid import uuid4

from backend.host.gateway import AgentGateway
from backend.approval.snapshot_store import SnapshotArchive


def _project(tmp_path: Path) -> tuple[Path, AgentGateway]:
    project = tmp_path / "Unity"
    (project / "Assets").mkdir(parents=True)
    (project / "ProjectSettings").mkdir()
    return project, AgentGateway(tmp_path / "config.json", tmp_path / "audit")


def _checkpoint(gateway: AgentGateway, project: Path) -> dict:
    checkpoint = gateway.checkpoint_recovery.create_shell_operation_checkpoint(project, {
        "id": f"ckpt_{uuid4().hex}", "targetTool": "vrcforge_shell_execute", "createdAt": "2026-12-02T09:00:00Z",
    })
    assert checkpoint["ok"], checkpoint
    return gateway.checkpoint_recovery.bind_shell_operation_checkpoint(checkpoint, "shell-session")


def _script(project: Path, script: str) -> None:
    subprocess.run([sys.executable, "-c", textwrap.dedent(script)], cwd=project, check=True, timeout=10)


def _git(project: Path, *arguments: str) -> str:
    return subprocess.check_output(["git", "-C", str(project), *arguments], text=True, timeout=10).strip()


def test_shell_undo_restores_ignored_binary_meta_root_files_and_move(tmp_path):
    project, gateway = _project(tmp_path)
    original = {
        ".gitignore": b"/Assets/ignored.bin\n", "Assets/ignored.bin": b"\x00\xff\xaa",
        "Assets/source.asset": b"\x01\x02", "Assets/source.asset.meta": b"guid: original\n",
        "Assets/edited.asset": b"\x00\x01", "Assets/edited.asset.meta": b"guid: keep-old\n",
        "Assets/deleted.asset": b"\xff\xff", "settings.ini": b"original\n",
    }
    for name, value in original.items():
        (project / name).write_bytes(value)
    _git(project, "init", "-q")
    _git(project, "add", "--", ".gitignore", "Assets", "settings.ini")
    _git(project, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "baseline")
    assert _git(project, "status", "--porcelain") == ""
    original["untracked.ps1"] = b"original script\n"
    (project / "untracked.ps1").write_bytes(original["untracked.ps1"])
    ckpt = _checkpoint(gateway, project)
    _script(project, r'''
        from pathlib import Path
        Path('Assets/ignored.bin').write_bytes(b'\xcd\x00')
        Path('Assets/edited.asset').write_bytes(b'\x03\x04')
        Path('Assets/edited.asset.meta').write_bytes(b'guid: changed\n')
        Path('Assets/source.asset').rename('Assets/dest.asset')
        Path('Assets/source.asset.meta').rename('Assets/dest.asset.meta')
        Path('Assets/deleted.asset').unlink()
        Path('Assets/created.asset').write_bytes(b'new')
        Path('settings.ini').write_bytes(b'new\n')
        Path('untracked.ps1').write_bytes(b'changed script\n')
    ''')
    service = gateway.checkpoint_recovery
    settled = service.settle_shell_operation_checkpoint(ckpt)
    assert settled["status"] == "ready"
    unity = []
    service.checkpoint_restore_prepare_handler = lambda _root, **kwargs: unity.append(("prepare", kwargs)) or {"ok": True}
    service.checkpoint_restore_handler = lambda _root, args: unity.append(("reload", args)) or {"ok": True}

    result = service.restore_checkpoint({"checkpointId": ckpt["id"], "projectRoot": str(project)})

    assert result["status"] == "restored", result
    assert {name: (project / name).read_bytes() for name in original} == original
    assert set(result["deletedFiles"]) == {"Assets/created.asset", "Assets/dest.asset", "Assets/dest.asset.meta"}
    assert all(not (project / name).exists() for name in result["deletedFiles"])
    assert _git(project, "status", "--porcelain") == "?? untracked.ps1"
    assert [phase for phase, _ in unity] == ["prepare", "reload"]
    assert "settings.ini" not in unity[0][1]["checkpoint_files"]
    assert "Assets/edited.asset.meta" in unity[0][1]["checkpoint_files"]
    assert "settings.ini" in unity[1][1]["restoredFiles"]


def test_operation_undo_preserves_later_edits_and_asset_guid_companions(tmp_path):
    project, gateway = _project(tmp_path)
    for name in ("A.asset", "A.asset.meta", "B.asset", "D.asset", "D.asset.meta", "moved.asset", "moved.asset.meta"):
        (project / "Assets" / name).write_text("before " + name, encoding="utf-8")
    ckpt = _checkpoint(gateway, project)
    _script(project, '''
        from pathlib import Path
        for name in ('A.asset', 'A.asset.meta', 'B.asset', 'D.asset'):
            Path('Assets', name).write_text('shell ' + name, encoding='utf-8')
        Path('Assets/moved.asset').rename('Assets/target.asset')
        Path('Assets/moved.asset.meta').rename('Assets/target.asset.meta')
    ''')
    service = gateway.checkpoint_recovery
    settled = service.settle_shell_operation_checkpoint(ckpt)
    assert "Assets/D.asset.meta" in settled["shellGuards"]
    assert "Assets/D.asset.meta" not in settled["shellChanges"]
    (project / "Assets/A.asset").write_text("later user", encoding="utf-8")
    (project / "Assets/C.asset").write_text("later creation", encoding="utf-8")
    (project / "Assets/D.asset.meta").write_text("later GUID", encoding="utf-8")
    (project / "Assets/target.asset").write_text("later move target content", encoding="utf-8")

    result = service.restore_checkpoint({"checkpointId": ckpt["id"]})

    assert result["status"] == "partial", result
    assert result["restoredFiles"] == ["Assets/B.asset"]
    assert result["deletedFiles"] == []
    assert sorted(p["path"] for p in result["conflicts"]) == [
        "Assets/A.asset", "Assets/A.asset.meta", "Assets/D.asset", "Assets/D.asset.meta", "Assets/moved.asset", "Assets/moved.asset.meta",
        "Assets/target.asset", "Assets/target.asset.meta",
    ]
    assert (project / "Assets/A.asset").read_text(encoding="utf-8") == "later user"
    assert (project / "Assets/A.asset.meta").read_text(encoding="utf-8") == "shell A.asset.meta"
    assert (project / "Assets/B.asset").read_text(encoding="utf-8") == "before B.asset"
    assert (project / "Assets/C.asset").read_text(encoding="utf-8") == "later creation"
    assert (project / "Assets/D.asset").read_text(encoding="utf-8") == "shell D.asset"
    assert (project / "Assets/D.asset.meta").read_text(encoding="utf-8") == "later GUID"
    assert (project / "Assets/target.asset.meta").read_text(encoding="utf-8") == "before moved.asset.meta"
    assert not (project / "Assets/moved.asset.meta").exists()
    repeated = service.restore_checkpoint({"checkpointId": ckpt["id"]})
    assert repeated["alreadyRestoredFiles"] == ["Assets/B.asset"]
    assert not repeated["mutationStarted"]


def test_restore_stops_the_bound_operation_before_comparing_files(tmp_path):
    project, gateway = _project(tmp_path)
    target = project / "script.ps1"
    target.write_text("before", encoding="utf-8")
    ckpt = _checkpoint(gateway, project)
    service = gateway.checkpoint_recovery
    calls = []

    def stop(checkpoint_id: str) -> bool:
        calls.append(checkpoint_id)
        target.write_text("last write from the job", encoding="utf-8")
        service.settle_shell_operation_checkpoint(ckpt)
        return True

    service.shell_operation_stop_handler = stop
    preview = service.restore_checkpoint({"checkpointId": ckpt["id"], "preview": True})
    wrong_project = service.restore_checkpoint({"checkpointId": ckpt["id"], "projectRoot": str(tmp_path / "other")})
    wrong_recovery = service.restore_checkpoint({"checkpointId": ckpt["id"], "recoveryId": "other"})
    assert preview["requiresShellStop"] is True
    assert wrong_project["errorCode"] == "checkpoint_project_mismatch"
    assert wrong_recovery["errorCode"] == "checkpoint_recovery_mismatch"
    assert calls == []
    result = service.restore_checkpoint({"checkpointId": ckpt["id"], "projectRoot": str(project)})
    assert calls == [ckpt["id"]]
    assert result["status"] == "restored"
    assert target.read_text(encoding="utf-8") == "before"


def test_shell_undo_reports_files_restored_when_unity_reload_fails(tmp_path):
    project, gateway = _project(tmp_path)
    asset = project / "Assets/script.cs"
    asset.write_text("before", encoding="utf-8")
    checkpoint = _checkpoint(gateway, project)
    asset.write_text("bad script", encoding="utf-8")
    service = gateway.checkpoint_recovery
    service.settle_shell_operation_checkpoint(checkpoint)
    prepared, reloads = [], []
    service.checkpoint_restore_prepare_handler = lambda *_args, **_kwargs: prepared.append(True) or {"ok": True}
    service.checkpoint_restore_handler = lambda _root, args: reloads.append(args) or {"ok": False, "error": "waiting for editor reload"}

    result = service.restore_checkpoint({"checkpointId": checkpoint["id"]})

    assert result["status"] == "restored_unity_reload_failed"
    assert result["restoredFiles"] == ["Assets/script.cs"]
    assert result["checkpointRecoveryRequired"] is True
    assert asset.read_text(encoding="utf-8") == "before"
    assert service.preview_restore_checkpoint({"checkpointId": checkpoint["id"]})["unityRefreshPending"] is True

    still_unavailable = service.restore_checkpoint({"checkpointId": checkpoint["id"]})
    assert still_unavailable["status"] == "restored_unity_reload_failed"
    assert still_unavailable["restoredFiles"] == []
    assert not still_unavailable["mutationStarted"]
    service.checkpoint_restore_handler = lambda _root, args: reloads.append(args) or {"ok": True}
    recovered = service.restore_checkpoint({"checkpointId": checkpoint["id"]})
    assert recovered["status"] == "restored"
    assert recovered["restoredFiles"] == []
    assert len(prepared) == 1
    assert [context["restoredFiles"] for context in reloads] == [["Assets/script.cs"]] * 3
    assert service.preview_restore_checkpoint({"checkpointId": checkpoint["id"]})["unityRefreshPending"] is False


def test_shell_restore_preserves_a_file_edited_during_unity_prepare(tmp_path):
    project, gateway = _project(tmp_path)
    asset = project / "Assets/A.asset"
    asset.write_text("before", encoding="utf-8")
    checkpoint = _checkpoint(gateway, project)
    asset.write_text("shell after", encoding="utf-8")
    service = gateway.checkpoint_recovery
    service.settle_shell_operation_checkpoint(checkpoint)

    def prepare(*_args, **_kwargs):
        asset.write_text("later user", encoding="utf-8")
        return {"ok": True}

    service.checkpoint_restore_prepare_handler = prepare
    service.checkpoint_restore_handler = lambda *_args: {"ok": True}
    result = service.restore_checkpoint({"checkpointId": checkpoint["id"]})

    assert result["status"] == "restore_failed"
    assert asset.read_text(encoding="utf-8") == "later user"
    assert list(asset.parent.iterdir()) == [asset]


def test_shell_undo_restores_empty_directories_and_keeps_later_contents(tmp_path):
    project, gateway = _project(tmp_path)
    (project / "Assets/old").mkdir()
    (project / "Assets/old.meta").write_text("guid: original", encoding="utf-8")
    checkpoint = _checkpoint(gateway, project)
    _script(project, '''
        from pathlib import Path
        Path('Assets/old').rename('Assets/moved')
        Path('Assets/added').mkdir()
        Path('Assets/added.meta').write_text('guid: folder', encoding='utf-8')
    ''')
    service = gateway.checkpoint_recovery
    settled = service.settle_shell_operation_checkpoint(checkpoint)
    assert [message.split(" ", 1)[0] for message in settled["shellMetaWarnings"]] == ["Assets/old.meta"]
    assert "Unity may assign a new GUID" in settled["shellMetaWarnings"][0]
    assert "vrcforge_move_asset" in settled["shellMetaWarnings"][0]
    (project / "Assets/added/user.asset").write_bytes(b"later user")

    result = service.restore_checkpoint({"checkpointId": checkpoint["id"]})

    assert result["status"] == "partial"
    assert result["restoredDirectories"] == ["Assets/old"]
    assert result["deletedDirectories"] == ["Assets/moved"]
    assert result["conflicts"] == [{"path": "Assets/added", "reason": "directory_contents_preserved"}]
    assert (project / "Assets/added/user.asset").read_bytes() == b"later user"
    assert (project / "Assets/added.meta").read_text(encoding="utf-8") == "guid: folder"
    assert (project / "Assets/old.meta").read_text(encoding="utf-8") == "guid: original"


def test_import_generated_meta_is_part_of_the_same_operation(tmp_path):
    project, gateway = _project(tmp_path)
    checkpoint = _checkpoint(gateway, project)
    asset = project / "Assets/created.txt"
    meta = asset.with_suffix(".txt.meta")
    asset.write_bytes(b"from shell")
    service = gateway.checkpoint_recovery

    def refresh(root, paths):
        assert root == project and paths == ["Assets/created.txt"]
        assert service._load_checkpoint(checkpoint["id"])["status"] == "pending_shell"
        meta.write_bytes(b"guid: generated during Unity import")
        return {"ok": True}

    settled = service.settle_shell_operation_checkpoint(checkpoint, refresh=refresh)
    assert list(settled["shellChanges"]) == ["Assets/created.txt", "Assets/created.txt.meta"]
    result = service.restore_checkpoint({"checkpointId": checkpoint["id"]})
    assert result["status"] == "restored"
    assert not asset.exists() and not meta.exists()


def _init_git_repo(project: Path, *, content: str = "v1\n") -> str:
    (project / "Assets/tracked.txt").write_text(content, encoding="utf-8")
    for args in (
        ("init", "-q", "-b", "main"),
        ("config", "user.name", "Fixture"),
        ("config", "user.email", "fixture@example.invalid"),
        ("add", "--", "Assets/tracked.txt"),
        ("commit", "-qm", "v1"),
    ):
        _git(project, *args)
    return _git(project, "rev-parse", "HEAD")


def test_shell_git_restore_recovers_index_and_worktree_without_ref_changes(tmp_path):
    project, gateway = _project(tmp_path)
    head = _init_git_repo(project, content="A\n")
    path = "Assets/tracked.txt"
    (project / path).write_text("B\n", encoding="utf-8")
    _git(project, "add", "--", path)
    (project / path).write_text("C\n", encoding="utf-8")
    checkpoint = _checkpoint(gateway, project)
    refs = _git(project, "show-ref", "--head")

    _git(project, "reset", "--hard", "HEAD")
    assert _git(project, "show-ref", "--head") == refs
    assert _git(project, "show", ":" + path) == "A"
    assert (project / path).read_text(encoding="utf-8") == "A\n"
    service = gateway.checkpoint_recovery
    settled = service.settle_shell_operation_checkpoint(checkpoint)
    preview = service.preview_restore_checkpoint({"checkpointId": checkpoint["id"]})
    result = service.restore_checkpoint({"checkpointId": checkpoint["id"]})

    assert _git(project, "rev-parse", "HEAD") == head
    assert _git(project, "show", ":" + path) == "B"
    assert (project / path).read_text(encoding="utf-8") == "C\n"
    assert _git(project, "status", "--porcelain", "--", path) == "MM Assets/tracked.txt"
    assert settled["shellGitChanged"] is False
    assert preview["changedGitIndexPaths"] == [path], preview
    assert result["status"] == "restored", result
    assert result["restoredGitIndexPaths"] == [path]
    assert service.restore_checkpoint({"checkpointId": checkpoint["id"]})["mutationApplied"] is False


def test_shell_git_restore_preserves_later_staging_and_edits_per_path(tmp_path):
    project, gateway = _project(tmp_path)
    _init_git_repo(project, content="A\n")
    paths = ["Assets/other.txt", "Assets/tracked.txt"]
    file_directory_path = "Assets/shape"
    later_child = file_directory_path + "/child.txt"
    (project / paths[0]).write_text("A\n", encoding="utf-8")
    (project / file_directory_path).write_text("A\n", encoding="utf-8")
    _git(project, "add", "--", paths[0], file_directory_path)
    _git(project, "commit", "-qm", "add second tracked asset")
    for path in paths:
        (project / path).write_text("B\n", encoding="utf-8")
    _git(project, "add", "--", *paths)
    for path in paths:
        (project / path).write_text("C\n", encoding="utf-8")
    checkpoint = _checkpoint(gateway, project)
    _git(project, "reset", "--hard", "HEAD")
    _git(project, "rm", "--", file_directory_path)
    service = gateway.checkpoint_recovery
    service.settle_shell_operation_checkpoint(checkpoint)

    later_path = "Assets/later.txt"
    (project / later_path).write_text("D\n", encoding="utf-8")
    (project / paths[1]).write_text("D\n", encoding="utf-8")
    (project / file_directory_path).mkdir()
    (project / later_child).write_text("D\n", encoding="utf-8")
    _git(project, "add", "--", paths[1], later_path, later_child)
    (project / paths[1]).write_text("E\n", encoding="utf-8")
    result = service.restore_checkpoint({"checkpointId": checkpoint["id"]})

    assert _git(project, "show", ":" + paths[0]) == "B"
    assert (project / paths[0]).read_text(encoding="utf-8") == "C\n"
    assert _git(project, "show", ":" + paths[1]) == "D"
    assert (project / paths[1]).read_text(encoding="utf-8") == "E\n"
    assert _git(project, "show", ":" + later_path) == "D"
    assert _git(project, "show", ":" + later_child) == "D"
    assert result["status"] == "partial", result
    assert result["restoredGitIndexPaths"] == [paths[0]]
    assert {"path": paths[1], "reason": "git_index_changed_after_operation"} in result["conflicts"]
    assert {"path": file_directory_path, "reason": "git_index_changed_after_operation"} in result["conflicts"]


def test_shell_git_restore_keeps_intent_to_add_out_of_staged_contents(tmp_path):
    project, gateway = _project(tmp_path)
    _init_git_repo(project)
    new_pending = "Assets/pending[1].txt"
    tracked_pending = "Assets/tracked.txt"
    staged_empty = "Assets/staged-empty.txt"
    (project / new_pending).write_text("real unstaged content\n", encoding="utf-8")
    (project / tracked_pending).write_text("working content of previously tracked file\n", encoding="utf-8")
    (project / staged_empty).touch()
    _git(project, "rm", "--cached", "--", tracked_pending)
    _git(project, "--literal-pathspecs", "add", "-N", "--", new_pending, tracked_pending)
    _git(project, "add", "--", staged_empty)
    diff = ("diff", "--cached", "--name-status", "--no-renames")
    expected_visible = _git(project, *diff, "--ita-visible-in-index")
    expected_invisible = _git(project, *diff, "--ita-invisible-in-index")
    assert set(expected_invisible.splitlines()) == {f"A\t{staged_empty}", f"D\t{tracked_pending}"}
    checkpoint = _checkpoint(gateway, project)

    _git(project, "reset", "--hard", "HEAD")
    service = gateway.checkpoint_recovery
    service.settle_shell_operation_checkpoint(checkpoint)
    result = service.restore_checkpoint({"checkpointId": checkpoint["id"]})

    assert result["status"] == "restored", result
    assert set(result["restoredGitIndexPaths"]) == {new_pending, tracked_pending, staged_empty}
    assert _git(project, *diff, "--ita-visible-in-index") == expected_visible
    assert _git(project, *diff, "--ita-invisible-in-index") == expected_invisible
    assert (project / new_pending).read_text(encoding="utf-8") == "real unstaged content\n"
    assert (project / tracked_pending).read_text(encoding="utf-8") == "working content of previously tracked file\n"


def test_shell_git_pointer_and_worktree_restore_undoes_commit_and_branch_changes(tmp_path):
    project, gateway = _project(tmp_path)
    base_sha = _init_git_repo(project)
    _git(project, "branch", "side", base_sha)
    (project / "Library").mkdir(exist_ok=True)
    (project / "Library/cache.bin").write_bytes(b"before-cache")

    ckpt = _checkpoint(gateway, project)
    assert ckpt["shellGitBefore"]["headRef"] == "refs/heads/main"
    assert ckpt["shellGitBefore"]["headCommit"] == base_sha

    (project / "Assets/tracked.txt").write_text("v2\n", encoding="utf-8")
    (project / "Library/cache.bin").write_bytes(b"after-cache")
    _git(project, "add", "Assets/tracked.txt")
    _git(project, "commit", "-qm", "v2")
    _git(project, "checkout", "-q", "-b", "feature/shell")
    _git(project, "branch", "-q", "-D", "side")

    service = gateway.checkpoint_recovery
    settled = service.settle_shell_operation_checkpoint(ckpt)
    assert settled["shellGitChanged"] is True
    assert "Library/cache.bin" not in settled["shellChanges"]

    result = service.restore_checkpoint({"checkpointId": ckpt["id"], "projectRoot": str(project)})
    assert result["status"] == "restored", result
    assert result["mutationApplied"] is True
    assert set(result["restoredGitRefs"]) >= {"refs/heads/feature/shell", "refs/heads/main", "refs/heads/side", "HEAD"}
    assert _git(project, "symbolic-ref", "HEAD") == "refs/heads/main"
    assert _git(project, "rev-parse", "HEAD") == base_sha
    assert _git(project, "rev-parse", "refs/heads/side") == base_sha
    assert "refs/heads/feature/shell" not in _git(project, "for-each-ref", "--format=%(refname)", "refs/heads").splitlines()
    assert (project / "Assets/tracked.txt").read_text(encoding="utf-8") == "v1\n"
    assert _git(project, "status", "--porcelain", "--", "Assets") == ""
    assert (project / "Library/cache.bin").read_bytes() == b"after-cache"

    repeat = service.restore_checkpoint({"checkpointId": ckpt["id"], "projectRoot": str(project)})
    assert repeat["status"] == "restored"
    assert repeat["gitRefsAlreadyRestored"] is True
    assert repeat["mutationStarted"] is False


def test_shell_git_pointer_only_restore_and_detached_head(tmp_path):
    project, gateway = _project(tmp_path)
    base_sha = _init_git_repo(project)
    ckpt = _checkpoint(gateway, project)
    _git(project, "checkout", "-q", "--detach", base_sha)
    _git(project, "branch", "temp-only", base_sha)

    service = gateway.checkpoint_recovery
    settled = service.settle_shell_operation_checkpoint(ckpt)
    assert settled["shellChanges"] == {}
    assert settled["shellGitChanged"] is True
    preview = service.preview_restore_checkpoint({"checkpointId": ckpt["id"]})
    assert preview["ok"] and preview["gitRefsChanged"] is True

    result = service.restore_checkpoint({"checkpointId": ckpt["id"]})
    assert result["status"] == "restored", result
    assert result["mutationApplied"] is True
    assert _git(project, "symbolic-ref", "HEAD") == "refs/heads/main"
    assert _git(project, "rev-parse", "HEAD") == base_sha
    assert "refs/heads/temp-only" not in _git(project, "for-each-ref", "--format=%(refname)", "refs/heads").splitlines()


def test_shell_git_restore_preserves_later_manual_commits(tmp_path):
    project, gateway = _project(tmp_path)
    _init_git_repo(project)
    ckpt = _checkpoint(gateway, project)
    _git(project, "checkout", "-q", "-b", "shell-branch")
    service = gateway.checkpoint_recovery
    assert service.settle_shell_operation_checkpoint(ckpt)["shellGitChanged"] is True

    (project / "Assets/later.txt").write_text("user commit\n", encoding="utf-8")
    _git(project, "add", "Assets/later.txt")
    _git(project, "commit", "-qm", "user later commit")
    later_sha = _git(project, "rev-parse", "HEAD")

    result = service.restore_checkpoint({"checkpointId": ckpt["id"]})
    assert result["status"] == "partial", result
    assert {"path": ".git", "reason": "git_refs_changed_after_operation"} in result["conflicts"]
    assert _git(project, "symbolic-ref", "HEAD") == "refs/heads/shell-branch"
    assert _git(project, "rev-parse", "HEAD") == later_sha


def test_shell_git_restore_recovers_tags_stash_and_ignores_remote_fetch(tmp_path):
    project, gateway = _project(tmp_path)
    base_sha = _init_git_repo(project)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True, timeout=10)
    _git(project, "remote", "add", "origin", str(remote))
    _git(project, "push", "-q", "-u", "origin", "main")

    # Create lightweight and annotated tags, and a two-entry stash stack.
    _git(project, "tag", "v1.0-light", base_sha)
    _git(project, "tag", "-a", "v1.0-ann", "-m", "release v1.0", base_sha)
    light_oid = _git(project, "for-each-ref", "--format=%(objectname)", "refs/tags/v1.0-light")
    ann_oid = _git(project, "for-each-ref", "--format=%(objectname)", "refs/tags/v1.0-ann")
    for content, subject in (("older-work\n", "older-wip"), ("stashed-work\n", "saved-wip")):
        (project / "Assets/tracked.txt").write_text(content, encoding="utf-8")
        _git(project, "stash", "push", "-q", "-m", subject)
    stash_before = _git(project, "stash", "list", "--format=%H%x09%gs")

    ckpt = _checkpoint(gateway, project)
    assert ckpt["shellGitBefore"]["refs"]["refs/tags/v1.0-light"] == light_oid
    assert ckpt["shellGitBefore"]["refs"]["refs/tags/v1.0-ann"] == ann_oid
    assert "refs/stash" in ckpt["shellGitBefore"]["refs"]
    assert not any(ref.startswith("refs/remotes/") for ref in ckpt["shellGitBefore"]["refs"])

    # Delete both tags, create a new tag, drop/clear stash.
    _git(project, "tag", "-d", "v1.0-light")
    _git(project, "tag", "-d", "v1.0-ann")
    _git(project, "tag", "v2.0-new", base_sha)
    _git(project, "stash", "clear")
    assert _git(project, "stash", "list") == ""

    service = gateway.checkpoint_recovery
    settled = service.settle_shell_operation_checkpoint(ckpt)
    assert settled["shellGitChanged"] is True

    # Simulate background `git fetch` advancing refs/remotes/origin/main AFTER shell completed.
    other = tmp_path / "other-clone"
    subprocess.run(["git", "clone", "-q", "-b", "main", str(remote), str(other)], check=True, timeout=10)
    _git(other, "config", "user.name", "Other")
    _git(other, "config", "user.email", "other@example.invalid")
    (other / "Assets/tracked.txt").write_text("remote-ahead\n", encoding="utf-8")
    _git(other, "add", "Assets/tracked.txt")
    _git(other, "commit", "-qm", "remote-commit")
    _git(other, "push", "-q", "origin", "main")
    _git(project, "fetch", "-q", "origin")

    result = service.restore_checkpoint({"checkpointId": ckpt["id"], "projectRoot": str(project)})
    assert result["status"] == "restored", result
    assert result["conflicts"] == []
    assert _git(project, "for-each-ref", "--format=%(objectname)", "refs/tags/v1.0-light") == light_oid
    assert _git(project, "for-each-ref", "--format=%(objectname)", "refs/tags/v1.0-ann") == ann_oid
    assert _git(project, "for-each-ref", "--format=%(objectname)", "refs/tags/v2.0-new") == ""
    assert _git(project, "stash", "list", "--format=%H%x09%gs") == stash_before
    _git(project, "stash", "apply", "-q", "stash@{0}")
    assert (project / "Assets/tracked.txt").read_text(encoding="utf-8") == "stashed-work\n"


def test_shell_git_restore_recovers_a_non_tip_stash_drop(tmp_path):
    project, gateway = _project(tmp_path)
    _init_git_repo(project)
    for index in range(3):
        (project / "Assets/tracked.txt").write_text(f"saved work {index}\n", encoding="utf-8")
        _git(project, "stash", "push", "-q", "-m", f"saved-wip-{index}")
    stash_before = _git(project, "stash", "list", "--format=%H%x09%gs")
    tip_before = _git(project, "rev-parse", "refs/stash")

    ckpt = _checkpoint(gateway, project)
    _git(project, "stash", "drop", "-q", "stash@{1}")
    assert _git(project, "rev-parse", "refs/stash") == tip_before
    service = gateway.checkpoint_recovery
    assert service.settle_shell_operation_checkpoint(ckpt)["shellGitChanged"] is True

    result = service.restore_checkpoint({"checkpointId": ckpt["id"], "projectRoot": str(project)})
    assert result["status"] == "restored", result
    assert _git(project, "stash", "list", "--format=%H%x09%gs") == stash_before


def test_shell_diff_skips_unchanged_files_and_reads_size_or_mtime_changes(tmp_path, monkeypatch):
    import os
    import zipfile
    import shell_operation_checkpoint as soc

    project, gateway = _project(tmp_path)
    unchanged = project / "Assets/unchanged.txt"
    size_changed = project / "Assets/size_changed.txt"
    mtime_changed = project / "Assets/mtime_changed.txt"
    unchanged.write_bytes(b"static-content-1234")
    size_changed.write_bytes(b"short")
    mtime_changed.write_bytes(b"same-len-A")
    orig_size_stat = size_changed.stat()
    orig_mtime_stat = mtime_changed.stat()

    ckpt = _checkpoint(gateway, project)
    service = gateway.checkpoint_recovery

    read_paths: list[Path] = []
    real_read = soc._read_content

    def spy_read(path: Path, out=None):
        read_paths.append(path.resolve())
        return real_read(path, out)

    monkeypatch.setattr(soc, "_read_content", spy_read)

    # 1. When size and mtime match, skip reading all unchanged files.
    settled_clean = service.settle_shell_operation_checkpoint(ckpt)
    assert settled_clean["shellChanges"] == {}
    assert read_paths == []

    # 2. Size changed with mtime forced back to original -> must re-read and detect change.
    # 3. Same size with newer mtime -> must re-read and detect change.
    size_changed.write_bytes(b"longer-bytes")
    os.utime(size_changed, ns=(orig_size_stat.st_atime_ns, orig_size_stat.st_mtime_ns))
    mtime_changed.write_bytes(b"same-len-B")
    os.utime(mtime_changed, ns=(orig_mtime_stat.st_atime_ns, orig_mtime_stat.st_mtime_ns + 2_000_000_000))

    read_paths.clear()
    with SnapshotArchive(ckpt["archivePath"]) as archive:
        changes, _, _ = soc.shell_file_changes(project, archive, ckpt.get("shellStoragePath", ""), {})
    assert unchanged.resolve() not in read_paths
    assert size_changed.resolve() in read_paths
    assert mtime_changed.resolve() in read_paths
    assert set(changes) == {"Assets/size_changed.txt", "Assets/mtime_changed.txt"}

    # 4. Legacy archive without stat-before.json falls back to full content read.
    legacy_zip = tmp_path / "legacy-shell.zip"
    with SnapshotArchive(ckpt["archivePath"]) as src, zipfile.ZipFile(legacy_zip, "w") as dst:
        for info in src.infolist():
            if info.filename != soc.SHELL_STAT_BEFORE:
                dst.writestr(info, src.read(info.filename))
    read_paths.clear()
    with zipfile.ZipFile(legacy_zip) as archive:
        soc.shell_file_changes(project, archive, ckpt.get("shellStoragePath", ""), {})
    assert unchanged.resolve() in read_paths


def test_shell_checkpoint_records_segmented_baseline_and_settle_timings(tmp_path: Path) -> None:
    project, gateway = _project(tmp_path)
    (project / "Assets" / "unchanged.txt").write_bytes(b"keep-me-unchanged")
    (project / "Assets" / "edited.txt").write_bytes(b"before-edit")

    ckpt = _checkpoint(gateway, project)
    assert isinstance(ckpt.get("archiveStartedAt"), str) and ckpt["archiveStartedAt"]
    assert isinstance(ckpt.get("archiveFinishedAt"), str) and ckpt["archiveFinishedAt"]
    assert isinstance(ckpt.get("archiveElapsedMs"), float) and ckpt["archiveElapsedMs"] >= 0.0
    baseline_timing = ckpt["shellTiming"]
    for key in ("walkMs", "readMs", "hashMs", "compressMs", "flushMs", "gitMs", "baselineTotalMs"):
        assert isinstance(baseline_timing[key], float) and baseline_timing[key] >= 0.0

    service = gateway.checkpoint_recovery
    settled_clean = service.settle_shell_operation_checkpoint(ckpt, execute_elapsed_ms=12.5)
    t_clean = settled_clean["shellTiming"]
    assert t_clean["executeMs"] == 12.5
    assert t_clean["postCheckPasses"] == 1
    assert t_clean["postCheckHashedFileCount"] == 0
    assert t_clean["postCheckSkippedUnchangedCount"] >= 2
    for key in ("postCheckWalkMs", "postCheckReadMs", "postCheckHashMs", "unityRefreshMs", "postCheckGitMs", "postCheckTotalMs"):
        assert isinstance(t_clean[key], float) and t_clean[key] >= 0.0

    # Edit one file so pass 1 hashes it and triggers Unity refresh pass 2.
    (project / "Assets" / "edited.txt").write_bytes(b"after-shell-edit")
    ckpt2 = _checkpoint(gateway, project)
    (project / "Assets" / "edited.txt").write_bytes(b"changed-content-now")
    refresh_calls: list[list[str]] = []

    def _refresh(_root: Path, asset_paths: list[str]) -> dict:
        refresh_calls.append(list(asset_paths))
        (project / "Assets" / "generated_by_unity.txt").write_bytes(b"meta-output")
        return {"ok": True, "status": "refreshed"}

    settled_changed = service.settle_shell_operation_checkpoint(
        ckpt2, refresh=_refresh, execute_elapsed_ms=34.25,
    )
    t_changed = settled_changed["shellTiming"]
    assert refresh_calls
    assert t_changed["executeMs"] == 34.25
    assert t_changed["postCheckPasses"] == 2
    assert t_changed["postCheckHashedFileCount"] >= 2
    assert t_changed["postCheckSkippedUnchangedCount"] >= 1
    assert t_changed["unityRefreshMs"] >= 0.0

def test_shell_settle_captures_same_stat_edits_before_restore(tmp_path):
    import os

    project, gateway = _project(tmp_path)
    asset = project / "Assets/hidden.txt"
    asset.write_bytes(b"abc")
    before = asset.stat()
    checkpoint = _checkpoint(gateway, project)
    asset.write_bytes(b"xyz")
    os.utime(asset, ns=(before.st_atime_ns, before.st_mtime_ns))
    service = gateway.checkpoint_recovery
    settled = service.settle_shell_operation_checkpoint(checkpoint)
    assert list(settled["shellChanges"]) == ["Assets/hidden.txt"]
    target = {"checkpointId": checkpoint["id"]}
    assert service.preview_restore_checkpoint(target)["changedFiles"] == ["Assets/hidden.txt"]
    assert service.restore_checkpoint(target)["restoredFiles"] == ["Assets/hidden.txt"]
    assert asset.read_bytes() == b"abc"

def test_shell_restore_recovers_same_stat_edits_to_guarded_meta(tmp_path):
    import os

    project, gateway = _project(tmp_path)
    asset = project / "Assets/pair.asset"
    meta = project / "Assets/pair.asset.meta"
    asset.write_bytes(b"first")
    meta.write_bytes(b"guid: abc")
    before = meta.stat()
    checkpoint = _checkpoint(gateway, project)
    asset.write_bytes(b"second")
    meta.write_bytes(b"guid: xyz")
    os.utime(meta, ns=(before.st_atime_ns, before.st_mtime_ns))
    service = gateway.checkpoint_recovery
    settled = service.settle_shell_operation_checkpoint(checkpoint)
    assert "Assets/pair.asset.meta" in settled["shellChanges"]
    result = service.restore_checkpoint({"checkpointId": checkpoint["id"]})
    assert result["status"] == "restored", result
    assert (asset.read_bytes(), meta.read_bytes()) == (b"first", b"guid: abc")
