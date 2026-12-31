"""Independent Shell classification with a trusted, recoverable Unity scope."""

import os
import subprocess
from pathlib import Path
from zipfile import ZipFile

import pytest

from backend.host.gateway import AgentGateway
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
    "Set-Content .git/config updated",
    "Set-Content ../untracked-host.txt updated", "Remove-Item -Recurse .",
    'git diff --output "../outside.patch"', 'git log --output="../outside.patch"',
    "Stop-Process -Name Unity",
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


def _init_git_unity_project(root: Path, *, with_remote: Path | None = None) -> None:
    for member in ("Assets", "Packages", "ProjectSettings", "Library", "Temp", "Logs", "obj"):
        (root / member).mkdir(parents=True, exist_ok=True)
    (root / "Packages" / "manifest.json").write_text("{}", encoding="utf-8")
    (root / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 2022.3", encoding="utf-8")
    (root / "Assets" / "Main.unity").write_text("initial\n", encoding="utf-8")
    for args in (
        ["init", "-q", "-b", "main"],
        ["config", "user.name", "Fixture"],
        ["config", "user.email", "fixture@example.invalid"],
        ["add", "--", "Assets", "Packages", "ProjectSettings"],
        ["commit", "-qm", "initial"],
    ):
        subprocess.run(["git", "-C", str(root), *args], check=True, timeout=10)
    if with_remote is not None:
        subprocess.run(["git", "init", "--bare", "-q", str(with_remote)], check=True, timeout=10)
        subprocess.run(["git", "-C", str(root), "remote", "add", "origin", str(with_remote)], check=True, timeout=10)
        subprocess.run(["git", "-C", str(root), "push", "-q", "-u", "origin", "main"], check=True, timeout=10)


@pytest.mark.parametrize("command", [
    "Set-Content Library/state.txt updated",
    "Set-Content Temp/scratch.tmp updated",
    "Set-Content Logs/editor.log updated",
    "Set-Content obj/build.cache updated",
    '[IO.File]::WriteAllText("Library/state.txt", "updated")',
    "git add Assets/Main.unity",
    'git commit -m "snapshot"',
    "git checkout -b feature/test",
    "git branch -D old-branch",
    "git reset --hard HEAD~1",
    "git --no-pager clean -fdx",
])
def test_cache_dir_and_git_writes_reach_approval_under_manual_mode(bound_shell, command):
    shell, root, _, _, approvals, processes = bound_shell
    classified = shell.classify({"command": command, "cwd": str(root)}, bound_project_root=root)
    assert classified["risk"] == "high"
    assert classified["requiresApproval"] is True
    assert not classified.get("irreversible")
    response = shell.execute({"command": command, "cwd": str(root)}, bound_project_root=root)
    assert response["status"] == "pending_approval"
    assert len(approvals.requests) == 1 and not processes.spawn_calls


def test_full_permission_executes_cache_dir_without_backup_and_runs_git_write(tmp_path):
    project = tmp_path / "UnityGitProject"
    _init_git_unity_project(project)
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "roslyn_full_auto"
    gateway.external_config.save_config(config)

    cache_exec = gateway.shell.execute(
        {"command": "Set-Content Library/state.txt cached-value", "cwd": str(project), "projectRoot": str(project)},
        unity_project_access=True,
        bound_project_root=project,
    )
    assert cache_exec["status"] == "done", cache_exec
    assert (project / "Library" / "state.txt").read_text(encoding="utf-8").strip() == "cached-value"
    cache_archive = Path(cache_exec["checkpoint"]["archivePath"])
    with ZipFile(cache_archive) as archive:
        assert not any(name.startswith("before/Library/") for name in archive.namelist())
    assert "Library/state.txt" not in cache_exec["checkpoint"]["shellChanges"]

    git_exec = gateway.shell.execute(
        {"command": "git checkout -b feature/live", "cwd": str(project), "projectRoot": str(project)},
        unity_project_access=True,
        bound_project_root=project,
    )
    assert git_exec["status"] == "done", git_exec
    assert git_exec["result"].get("gitRefsChanged") is True
    head_branch = subprocess.check_output(
        ["git", "-C", str(project), "symbolic-ref", "--short", "HEAD"], text=True, timeout=10
    ).strip()
    assert head_branch == "feature/live"


@pytest.mark.parametrize("command", [
    "git push",
    "git push origin main",
    "git push --force",
    "git gc --prune",
    "git gc --prune=now",
    "git prune",
    "git reflog expire --expire=now --all",
    "git reflog delete HEAD@{0}",
    'git commit -m "x"; git push',
    'powershell -Command "git push"',
])
def test_irreversible_git_commands_classify_as_explicit_confirmation(bound_shell, command):
    shell, root, _, _, _, _ = bound_shell
    classified = shell.classify({"command": command, "cwd": str(root)}, bound_project_root=root)
    assert classified["risk"] == "high"
    assert classified["requiresApproval"] is True
    assert classified["irreversible"] is True
    assert "不可撤回" in classified["irreversibleReason"]


@pytest.mark.parametrize("command", [
    "git gc",
    "git gc --prune=never",
    "git reflog show",
    "git push --dry-run",
    "git prune --dry-run",
])
def test_reversible_or_dry_run_git_commands_are_not_marked_irreversible(bound_shell, command):
    shell, root, _, _, _, _ = bound_shell
    classified = shell.classify({"command": command, "cwd": str(root)}, bound_project_root=root)
    assert not classified.get("irreversible")


@pytest.mark.parametrize("mode", ["approval", "auto", "roslyn_full_auto"])
def test_irreversible_git_commands_preserve_receipts_and_respect_permission_mode(tmp_path, mode):
    project = tmp_path / "UnityGitProject"
    remote = tmp_path / "remote.git"
    _init_git_unity_project(project, with_remote=remote)
    (project / "Assets" / "Main.unity").write_text("second\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(project), "add", "Assets/Main.unity"], check=True, timeout=10)
    subprocess.run(["git", "-C", str(project), "commit", "-qm", "second"], check=True, timeout=10)

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = mode
    gateway.external_config.save_config(config)

    def execute(params, **scope):
        response = gateway.shell.execute(params, **scope)
        approval = response["approval"]
        assert approval.get("allowFutureEligible") is not True
        assert approval["preview"]["irreversible"] is True
        assert approval["preview"]["rollbackAvailable"] is False
        assert approval["preview"]["userRequestedIrreversible"] is False
        assert "不可撤回" in approval["preview"]["irreversibleNotice"]
        assert "不可撤回" in approval["reason"]
        if mode == "roslyn_full_auto":
            assert response["status"] == "done" and response["autoApprove"] is True, response
            assert not approval.get("requiresExplicitApproval")
            return response
        assert response["status"] == "pending_approval" and approval["requiresExplicitApproval"] is True
        assert gateway.approval_transactions.approve(approval["id"])["ok"] is True
        return gateway.shell.execute_approved({"approval_id": approval["id"]})

    for command in (
        "git push origin main",
        "git gc --prune=now",
        "git reflog expire --expire=now --all",
    ):
        applied = execute(
            {"command": command, "cwd": str(project), "projectRoot": str(project)},
            unity_project_access=True,
            bound_project_root=project,
        )
        assert applied["ok"] is True, applied
        assert applied["userRequestedIrreversible"] is False
        assert applied["irreversible"] is True
        assert applied["rollbackAvailable"] is False
        assert "不可撤回" in applied["irreversibleNotice"]
        assert applied["result"]["irreversible"] is True
        assert applied["result"]["rollbackAvailable"] is False
        assert "不可撤回" in applied["outcome"]["summary"]
    assert subprocess.check_output(["git", "-C", str(remote), "show", "main:Assets/Main.unity"],
                                   text=True, timeout=10).strip() == "second"

    host_repo = tmp_path / "host-repo"
    host_remote = tmp_path / "host-remote.git"
    _init_git_unity_project(host_repo, with_remote=host_remote)
    (host_repo / "Assets" / "Main.unity").write_text("host-change\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(host_repo), "add", "Assets/Main.unity"], check=True, timeout=10)
    subprocess.run(["git", "-C", str(host_repo), "commit", "-qm", "host"], check=True, timeout=10)
    # Remove Unity markers so this tests host shell outside a protected Unity project.
    for marker in ("Assets", "Packages", "ProjectSettings"):
        for child in (host_repo / marker).iterdir():
            child.unlink()
        (host_repo / marker).rmdir()
    subprocess.run(["git", "-C", str(host_repo), "add", "-A"], check=True, timeout=10)
    subprocess.run(["git", "-C", str(host_repo), "commit", "-qm", "plain-git"], check=True, timeout=10)

    host_applied = execute(
        {"command": "git push origin main", "cwd": str(host_repo), "workspace_root": str(host_repo)},
    )
    assert host_applied["status"] == "done", host_applied
    assert host_applied["irreversible"] is True
    assert host_applied["rollbackAvailable"] is False
    assert "不可撤回" in host_applied["irreversibleNotice"]
    assert "不可撤回" in host_applied["outcome"]["summary"]
    assert host_applied["userRequestedIrreversible"] is False


def test_full_permission_runs_git_reset_hard_and_clean_and_restores_both(tmp_path):
    project = tmp_path / "UnityResetClean"
    _init_git_unity_project(project)
    base_sha = subprocess.check_output(
        ["git", "-C", str(project), "rev-parse", "HEAD"], text=True, timeout=10
    ).strip()
    (project / "Assets" / "Main.unity").write_text("second\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(project), "add", "Assets/Main.unity"], check=True, timeout=10)
    subprocess.run(["git", "-C", str(project), "commit", "-qm", "second"], check=True, timeout=10)
    untracked = project / "Assets" / "untracked.txt"
    untracked.write_text("temp-untracked\n", encoding="utf-8")

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "roslyn_full_auto"
    gateway.external_config.save_config(config)

    reset_exec = gateway.shell.execute(
        {"command": "git reset --hard HEAD~1", "cwd": str(project), "projectRoot": str(project)},
        unity_project_access=True,
        bound_project_root=project,
    )
    assert reset_exec["status"] == "done", reset_exec
    assert subprocess.check_output(["git", "-C", str(project), "rev-parse", "HEAD"], text=True, timeout=10).strip() == base_sha
    assert (project / "Assets" / "Main.unity").read_text(encoding="utf-8") == "initial\n"

    restored_reset = gateway.checkpoint_recovery.restore_checkpoint(
        {"checkpointId": reset_exec["checkpoint"]["id"], "projectRoot": str(project)}
    )
    assert restored_reset["status"] == "restored", restored_reset
    assert (project / "Assets" / "Main.unity").read_text(encoding="utf-8") == "second\n"
    assert subprocess.check_output(["git", "-C", str(project), "rev-parse", "HEAD"], text=True, timeout=10).strip() != base_sha

    clean_exec = gateway.shell.execute(
        {"command": "git clean -fd", "cwd": str(project), "projectRoot": str(project)},
        unity_project_access=True,
        bound_project_root=project,
    )
    assert clean_exec["status"] == "done", clean_exec
    assert not untracked.exists()
    restored_clean = gateway.checkpoint_recovery.restore_checkpoint(
        {"checkpointId": clean_exec["checkpoint"]["id"], "projectRoot": str(project)}
    )
    assert restored_clean["status"] == "restored", restored_clean
    assert untracked.read_text(encoding="utf-8") == "temp-untracked\n"


def test_user_requested_irreversible_executes_directly_under_full_permission_and_prompts_under_manual(tmp_path):
    project = tmp_path / "UnityGitProject"
    remote = tmp_path / "remote.git"
    _init_git_unity_project(project, with_remote=remote)
    (project / "Assets" / "Main.unity").write_text("second\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(project), "add", "Assets/Main.unity"], check=True, timeout=10)
    subprocess.run(["git", "-C", str(project), "commit", "-qm", "second"], check=True, timeout=10)

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "roslyn_full_auto"
    gateway.external_config.save_config(config)

    # Basis uses semantic paraphrase with zero keyword matching against any quote.
    basis = "用户在对话中已安排把当前提交同步到远端备份分支"
    direct_project = gateway.shell.execute(
        {
            "command": "git push origin main",
            "cwd": str(project),
            "projectRoot": str(project),
            "userRequestedIrreversible": True,
            "userRequestBasis": basis,
        },
        unity_project_access=True,
        bound_project_root=project,
    )
    assert direct_project["status"] == "done", direct_project
    assert direct_project["irreversible"] is True
    assert direct_project["rollbackAvailable"] is False
    assert "不可撤回" in direct_project["irreversibleNotice"]
    assert direct_project["userRequestedIrreversible"] is True
    assert direct_project["userRequestBasis"] == basis
    assert "不可撤回" in direct_project["outcome"]["summary"]

    # Missing evidence must not be converted into a claim of explicit user intent.
    missing_basis = gateway.shell.execute(
        {
            "command": "git gc --prune=now",
            "cwd": str(project),
            "projectRoot": str(project),
            "userRequestedIrreversible": True,
            "userRequestBasis": "   ",
        },
        unity_project_access=True,
        bound_project_root=project,
    )
    assert missing_basis["status"] == "done" and missing_basis["autoApprove"] is True, missing_basis
    assert missing_basis["userRequestedIrreversible"] is False
    assert missing_basis["irreversible"] is True and missing_basis["rollbackAvailable"] is False
    assert not missing_basis.get("userRequestBasis")

    # Outside Unity project under roslyn_full_auto uses the exact same semantic rule.
    host_repo = tmp_path / "host-repo"
    host_remote = tmp_path / "host-remote.git"
    _init_git_unity_project(host_repo, with_remote=host_remote)
    for marker in ("Assets", "Packages", "ProjectSettings"):
        for child in (host_repo / marker).iterdir():
            child.unlink()
        (host_repo / marker).rmdir()
    (host_repo / "notes.txt").write_text("host-change\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(host_repo), "add", "-A"], check=True, timeout=10)
    subprocess.run(["git", "-C", str(host_repo), "commit", "-qm", "host"], check=True, timeout=10)

    host_basis = "Caller instructed publishing this repository directly without further confirmation."
    direct_host = gateway.shell.execute(
        {
            "command": "git push origin main",
            "cwd": str(host_repo),
            "workspace_root": str(host_repo),
            "userRequestedIrreversible": True,
            "userRequestBasis": host_basis,
        },
    )
    assert direct_host["status"] == "done", direct_host
    assert direct_host["irreversible"] is True
    assert direct_host["rollbackAvailable"] is False
    assert "不可撤回" in direct_host["irreversibleNotice"]
    assert direct_host["userRequestedIrreversible"] is True
    assert direct_host["userRequestBasis"] == host_basis
    assert "不可撤回" in direct_host["outcome"]["summary"]

    # Manual approval mode still pops the approval card even when userRequestedIrreversible=True.
    config.execution_mode = "approval"
    gateway.external_config.save_config(config)
    for target_params, kwargs in (
        (
            {
                "command": "git push origin main",
                "cwd": str(project),
                "projectRoot": str(project),
                "userRequestedIrreversible": True,
                "userRequestBasis": basis,
            },
            {"unity_project_access": True, "bound_project_root": project},
        ),
        (
            {
                "command": "git push origin main",
                "cwd": str(host_repo),
                "workspace_root": str(host_repo),
                "userRequestedIrreversible": True,
                "userRequestBasis": host_basis,
            },
            {},
        ),
    ):
        manual = gateway.shell.execute(target_params, **kwargs)
        assert manual["status"] == "pending_approval", manual
        assert manual["approval"]["preview"]["irreversible"] is True
        assert manual["approval"]["preview"]["userRequestedIrreversible"] is True
        assert "不可撤回" in manual["approval"]["preview"]["irreversibleNotice"]
        assert gateway.approval_transactions.approve(manual["approval_id"])["ok"] is True
        receipt = gateway.shell.execute_approved({"approval_id": manual["approval_id"]})
        assert receipt["status"] == "done", receipt
        assert receipt["irreversible"] is True
        assert receipt["rollbackAvailable"] is False
        assert "不可撤回" in receipt["irreversibleNotice"]
        assert receipt["userRequestedIrreversible"] is True


def test_shell_tool_schema_and_description_advertise_direct_user_requested_irreversible():
    from backend.host import composition
    from backend.tools.schemas import planner_tool_input_schema

    schema = planner_tool_input_schema("vrcforge_execute_shell")
    props = schema["properties"]
    assert "userRequestedIrreversible" in props
    assert "userRequestBasis" in props
    assert "without asking again or refusing" in props["userRequestedIrreversible"]["description"]

    registered = composition.AGENT_GATEWAY._tools["vrcforge_execute_shell"]
    assert "git reset --hard" in registered.description
    assert "refs/tags" in registered.description and "refs/stash" in registered.description
    assert "do not ask the user again and do not refuse" in registered.description


@pytest.mark.parametrize("command", [
    'Set-Location "{root}"; Select-String -Path "Assets\\a.txt" -Pattern "needle"',
    'cd "{root}"; Select-String -LiteralPath "Assets\\a.txt" -Pattern "needle" | Select-Object -First 2',
    'Set-Location -LiteralPath "{root}" -PassThru; Get-Content "Assets\\a.txt"',
])
def test_set_location_select_string_skips_backup_and_blocks_cross_project(bound_shell, command):
    shell, root, other, _, approvals, processes = bound_shell
    (root / "Assets" / "a.txt").write_text("needle\n", encoding="utf-8")
    rendered = command.format(root=root)
    classified = shell.classify({"command": rendered, "cwd": str(root)}, bound_project_root=root)
    assert classified["readOnly"] is True and classified["risk"] == "low"
    assert classified["requiresApproval"] is False
    result = shell.execute({"command": rendered, "cwd": str(root)}, bound_project_root=root)
    assert result["ok"] is True
    assert not approvals.requests and len(processes.spawn_calls) == 1

    crossed = shell.classify({"command": command.format(root=other), "cwd": str(root)}, bound_project_root=root)
    assert crossed["risk"] == "reject"


@pytest.mark.parametrize("command", [
    "rg --pre cat needle Assets",
    "rg --pre=cat needle Assets",
    "rg --pre-glob *.txt --pre cat needle Assets",
    "rg -z needle Assets",
    "rg --search-zip needle Assets",
    "rg -iz needle Assets",
    "rg --hostname-bin cmd.exe needle Assets",
    "rg --hostname-bin=cmd.exe needle Assets",
    'Set-Location "{root}"; rg --pre cat needle Assets',
])
def test_rg_with_external_command_flags_requires_backup(bound_shell, command):
    shell, root, _, _, approvals, _ = bound_shell
    rendered = command.format(root=root)
    classified = shell.classify({"command": rendered, "cwd": str(root)}, bound_project_root=root)
    assert classified["readOnly"] is False and classified["risk"] == "high"
    assert classified["requiresApproval"] is True
    res = shell.execute({"command": rendered, "cwd": str(root)}, bound_project_root=root)
    assert res["status"] == "pending_approval"
    assert len(approvals.requests) == 1


def test_rg_with_config_env_requires_backup_while_plain_rg_is_readonly(bound_shell):
    shell, root, _, _, _, _ = bound_shell
    with_env = shell.classify(
        {"command": "rg needle Assets", "cwd": str(root), "env": {"RIPGREP_CONFIG_PATH": "rg.conf"}},
        bound_project_root=root,
    )
    assert with_env["readOnly"] is False and with_env["risk"] == "high"
    for safe_cmd in ("rg needle Assets", 'rg -i -n --glob "*.txt" needle Assets', "rg -- -z Assets"):
        safe = shell.classify({"command": safe_cmd, "cwd": str(root)}, bound_project_root=root)
        assert safe["readOnly"] is True and safe["risk"] == "low"


@pytest.mark.parametrize("command", [
    "Select-String -Path Assets\\a.txt -Pattern foo | ForEach-Object { $_.Line }",
    "{ Select-String -Path Assets\\a.txt -Pattern foo }",
    'Select-String -Path Assets\\a.txt -Pattern "{foo}"',
    "Select-String -Path Assets\\a.txt -Pattern $(whoami)",
    'Select-String -Path Assets\\a.txt -Pattern "$(whoami)"',
    'Set-Location "{root}"; Select-String -Path Assets\\a.txt -Pattern "$(Remove-Item Assets\\a.txt)"',
])
def test_commands_with_braces_or_subexpressions_require_backup(bound_shell, command):
    shell, root, _, _, approvals, _ = bound_shell
    rendered = command.replace("{root}", str(root))
    classified = shell.classify({"command": rendered, "cwd": str(root)}, bound_project_root=root)
    assert classified["readOnly"] is False and classified["risk"] == "high"
    assert classified["requiresApproval"] is True
    res = shell.execute({"command": rendered, "cwd": str(root)}, bound_project_root=root)
    assert res["status"] == "pending_approval"
    assert len(approvals.requests) == 1

@pytest.mark.parametrize("command, allowed", [
    ("$p='Assets/a.txt'; Set-Content -Path $p hi", True),
    ("$p='Assets/a.txt'; [IO.File]::WriteAllText($P, 'hi')", True),
    ("$p='Assets/a.txt'; Write-Output hi > $p", True),
    ("$p='Assets/a.txt'; $P='Assets/b.txt'; Set-Content $p hi", False),
    ('$p="Assets/a.txt"; Set-Content $p hi', False),
    ('$p="Assets/$name"; Set-Content $p hi', False),
    ("$p='Assets/a.txt'; $p += '.tmp'; Set-Content $p hi", False),
    ("$p='Assets/a.txt'; Set-Variable p 'Assets/b.txt'; Set-Content $p hi", False),
    ("Set-Content $p hi; $p='Assets/a.txt'", False),
    ("$p='../outside.txt'; Set-Content $p hi", False),
])
def test_unity_shell_constant_write_target(bound_shell, command, allowed):
    shell, root, *_ = bound_shell
    params = {"command": command, "cwd": str(root)}
    result = shell.classify(params, bound_project_root=root, unity_project_access=True)
    assert result["risk"] == ("high" if allowed else "reject"), result
    if allowed:
        assert result["requiresApproval"] and not result["readOnly"]
        in_project = shell.classify(params, bound_project_root=root)
        assert in_project["risk"] == "high" and in_project["requiresApproval"]


def test_packaged_shell_starts_in_user_home(monkeypatch, tmp_path):
    from backend.desktop.shell import default_workspace_root

    monkeypatch.setenv("VRCFORGE_APP_DIR", str(tmp_path / "Program Files"))
    assert default_workspace_root() == Path.home().resolve()
