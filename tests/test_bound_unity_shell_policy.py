"""Independent Shell classification with a trusted, recoverable Unity scope."""

import os
from pathlib import Path

import pytest

from agent_unity_path_guard import UnityPathGuard
from tests.test_agent_shell_service import service


@pytest.fixture
def bound_shell(tmp_path):
    root, other, staging = (tmp_path / name for name in ("Bound Project", "Other Project", "Staging"))
    for project in (root, other):
        for member in ("Assets", "Packages", "ProjectSettings", "Library", "Temp", "Logs", "obj", ".git"):
            (project / member).mkdir(parents=True)
    staging.mkdir()
    shell, approvals, processes, _ = service(staging)
    shell.bind_project_path_guard(lambda: UnityPathGuard([root, other], current_root=other))
    return shell, root, other, staging, approvals, processes


@pytest.mark.parametrize("command", [
    "Rename-Item -Path:Assets/Old -NewName:New",
    "Move-Item Assets/Folder Assets/OtherFolder",
    "Remove-Item -Recurse Assets/Folder",
    "Remove-Item Assets/Existing.prefab.meta",
    "Set-Content Packages/manifest.json updated",
    "Write-Output content > Assets/Main.unity",
])
def test_recoverable_project_writes_reach_approval_with_either_shell_entry(bound_shell, command):
    shell, root, _, _, approvals, processes = bound_shell
    params = {"command": command, "cwd": str(root)}
    ordinary = shell.classify(params, bound_project_root=root)
    unity = shell.classify(params, bound_project_root=root, unity_project_access=True)
    assert ordinary == unity
    assert ordinary["requiresApproval"] and ordinary["projectRoot"] == str(root)
    response = shell.execute(params, bound_project_root=root)
    assert response["status"] == "pending_approval"
    assert len(approvals.requests) == 1 and not processes.spawn_calls


@pytest.mark.parametrize("command", [
    "Set-Content Library/state.txt updated", "Set-Content .git/config updated",
    "Set-Content ../untracked-host.txt updated", "Remove-Item -Recurse .",
    'git diff --output "../outside.patch"', 'git log --output="../outside.patch"',
    "git add Assets/Main.unity", "Stop-Process -Name Unity",
    '[IO.File]::WriteAllText("Library/state.txt", "updated")',
])
def test_shell_rejects_writes_outside_its_checkpoint(bound_shell, command):
    shell, root, _, _, approvals, processes = bound_shell
    response = shell.execute({"command": command, "cwd": str(root)}, bound_project_root=root)
    assert response["status"] == "rejected"
    assert not approvals.requests and not processes.spawn_calls


def test_shell_uses_session_binding_and_refuses_cross_project_targets(bound_shell):
    shell, root, other, staging, _, _ = bound_shell
    command = f'Get-Content "{other / "Assets/file.txt"}"'
    untrusted = shell.classify({"command": command, "cwd": str(staging), "projectRoot": str(other)})
    crossed = shell.classify({"command": command, "cwd": str(root)}, bound_project_root=root)
    bound = shell.classify({"command": "Get-Content Assets/file.txt", "cwd": str(root)},
                           bound_project_root=root)
    assert untrusted["risk"] == crossed["risk"] == "reject"
    assert bound["readOnly"] and bound["projectRoot"] == str(root)
    move = shell.classify({"command": f'Move-Item Assets/File.txt "{other / "Assets/Moved.txt"}"',
                           "cwd": str(root)}, bound_project_root=root)
    assert move["risk"] == "reject"


def test_copy_warns_about_missing_meta_before_checkpoint_and_move_requires_source_recovery(bound_shell):
    shell, root, _, staging, approvals, processes = bound_shell
    source = staging / "Existing.prefab"
    source.write_text("fixture", encoding="utf-8")
    for verb, status in (("Copy-Item", "pending_approval"), ("Move-Item", "rejected")):
        command = f'{verb} -LiteralPath "{source}" -Destination "{root / "Assets"}"'
        result = shell.execute({"command": command, "cwd": str(staging)}, bound_project_root=root)
        assert result["status"] == status
        assert "GUID" in result["classification"]["metaWarnings"][0]
    assert len(approvals.requests) == 1 and not processes.spawn_calls and source.exists()


def test_recursive_shell_write_refuses_a_directory_with_a_link(bound_shell):
    shell, root, _, staging, approvals, processes = bound_shell
    folder = root / "Assets" / "Folder"
    folder.mkdir()
    try:
        (folder / "Outside").symlink_to(staging, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Directory links are unavailable in this test account: {exc}")
    result = shell.execute({"command": "Remove-Item -Recurse Assets/Folder", "cwd": str(root)},
                           bound_project_root=root)
    assert result["status"] == "rejected"
    assert "links" in result["error"]
    assert folder.is_dir() and staging.is_dir() and not approvals.requests and not processes.spawn_calls


@pytest.mark.parametrize("command", [
    "git status --short --untracked-files=all", "git diff --cached --name-only -- Assets/Main.unity",
    "git log --oneline -5", "git show --stat HEAD",
    "Get-ChildItem Assets | Select-Object -First 1", "python --version", "Test-Path Assets/Main.unity",
])
def test_bound_git_status_diff_and_literal_inspection_are_read_only(bound_shell, command):
    shell, root, _, _, _, _ = bound_shell
    classified = shell.classify({"command": command, "cwd": str(root)}, bound_project_root=root)
    assert classified["readOnly"] and classified["risk"] == "low"
    assert classified["projectRoot"] == str(root)
    if command.startswith("git "):
        argv = classified["gitReadOnlyArgv"]
        assert "--no-pager" in argv and "--no-optional-locks" in argv and "core.fsmonitor=false" in argv
        if any(verb in argv for verb in ("diff", "log", "show")):
            assert "--no-ext-diff" in argv and "--no-textconv" in argv


def test_bound_effectful_or_unknown_pipelines_still_require_approval(bound_shell):
    shell, root, _, _, _, _ = bound_shell
    for command in ("Get-ChildItem Assets | Set-Content Assets/summary.txt",
                    "Get-ChildItem Assets | ForEach-Object { $_ }", "python tools/update.py",
                    "git diff --ext-diff", "git show --ext-diff HEAD"):
        classified = shell.classify({"command": command, "cwd": str(root)}, bound_project_root=root)
        assert not classified["readOnly"] and classified["requiresApproval"]


def test_approval_persists_real_options_and_does_not_read_large_referenced_file(bound_shell, monkeypatch):
    shell, root, _, _, approvals, processes = bound_shell
    sparse = root / "Assets" / "Large.bin"
    sparse.write_bytes(b"fixture")
    original = Path.open
    stat = Path.stat

    def reject_open(self, *args, **kwargs):
        if self == sparse:
            pytest.fail("Shell read the referenced asset while making an approval")
        return original(self, *args, **kwargs)

    def large_size(self, *args, **kwargs):
        stats = stat(self, *args, **kwargs)
        if self != sparse:
            return stats
        fields = list(stats)
        fields[6] = 1024**3 + 1
        return os.stat_result(fields)

    monkeypatch.setattr(Path, "open", reject_open)
    monkeypatch.setattr(Path, "stat", large_size)
    params = {"command": "Remove-Item Assets/Large.bin", "cwd": str(root), "env": {"MODE": "fixture"},
              "timeout": 0, "pty": True, "background": True, "yieldMs": 0,
              "sessionId": "bound", "turnId": "request"}
    assert shell.execute(params, bound_project_root=root)["status"] == "pending_approval"
    arguments = approvals.requests[0].arguments
    assert {key: arguments[key] for key in ("env", "background", "pty", "yieldMs", "timeout_seconds")} == {
        "env": {"MODE": "fixture"}, "background": True, "pty": True, "yieldMs": 0, "timeout_seconds": 0,
    }
    assert not any("hash" in key.lower() for key in arguments)
    assert not processes.spawn_calls
