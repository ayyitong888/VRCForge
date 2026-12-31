"""Cross-project Shell policy with real PowerShell, temporary Unity trees and recovery."""

import json

import pytest

from agent_shell_service import AgentShellError
from agent_unity_path_guard import UnityPathGuard
from backend.host.gateway import AgentGateway
from tests.test_agent_shell_service import service


@pytest.fixture
def layout(tmp_path):
    current, other, staging = (tmp_path / name for name in ("Bound Project", "Other Project", "Materials"))
    for project in (current, other):
        for folder in ("Assets", "Packages", "ProjectSettings"):
            (project / folder).mkdir(parents=True)
    staging.mkdir()
    for name in ("manifest.json", "vpm-manifest.json"):
        (other / "Packages" / name).write_text('{"version": "fixture"}')
    for name in ("one", "two"):
        folder = other / "Packages" / name
        folder.mkdir()
        (folder / "package.json").write_text(name)
    return current, other, staging


@pytest.fixture
def gateway(layout, tmp_path):
    current, other, _ = layout
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "roslyn_full_auto"
    gateway.external_config.save_config(config)
    gateway.shell.bind_project_path_guard(lambda: UnityPathGuard([current, other], current_root=current))
    yield gateway
    gateway.shell.shutdown()


def test_inspection_executes_without_checkpoint(gateway, layout):
    current, other, staging = layout
    packages = other / "Packages"
    for command, cwd, bound, access, expected in (
        (f'Get-ChildItem "{packages}" | Select-Object -ExpandProperty Name', current, current, True, "one"),
        (f'Get-Content "{packages / "manifest.json"}"', current, current, False, "fixture"),
        ("Get-Content Packages/vpm-manifest.json", other, current, True, "fixture"),
        (f'Test-Path "{packages}"', staging, None, False, "True"),
        ("Test-Path Packages", other, None, False, "True"),
    ):
        result = gateway.shell.execute({"command": command, "cwd": str(cwd)}, bound_project_root=bound,
                                       unity_project_access=access)
        assert result["status"] == "executed" and result["ok"], result
        policy = result["classification"]
        assert policy["risk"] == "low" and policy["readOnly"] and not policy["requiresApproval"]
        assert expected in result["result"]["stdout"] and "checkpoint" not in result


def contents(root):
    return {p.relative_to(root): p.read_bytes() if p.is_file() else None for p in root.rglob("*")}


@pytest.mark.parametrize("names,prefix", [(("one",), ""), (("one", "two"), ""),
                                          (("one", "two"), "$ErrorActionPreference='Stop'\n")])
def test_full_permission_copy_without_review_and_hard_restore(gateway, layout, names, prefix):
    current, other, _ = layout
    before, source = contents(current), contents(other)
    commands = [f'Copy-Item -Recurse -Destination Packages/{name} "{other / "Packages" / name}"'
                for name in names]
    params = {"command": prefix + "; ".join(commands), "cwd": str(current), "workspace_root": str(current)}
    gateway.shell.bind_auto_reviewer(lambda _: pytest.fail("Full permission must never request a review"))
    task = {"sessionId": "chat", "projectRoot": str(current), "taskId": "install",
            "currentWriteRequest": {"inputId": "request", "text": "Install dependencies",
                                    "assignmentObjective": "Install dependencies", "assignmentTaskId": "install",
                                    "openWork": [{"progressId": "copy", "instanceId": "1",
                                                  "title": "Install dependencies", "status": "pending"}]}}
    policy = gateway.shell.classify(params, bound_project_root=current)
    assert policy["risk"] == "high" and not policy["readOnly"] and policy["requiresApproval"], policy
    assert policy["projectRoot"] == str(current) and policy["protectionScope"] == "unity_project"
    result = gateway.shell.execute(params, bound_project_root=current, task_context=task)
    assert result["status"] == "done" and result["classification"]["projectRoot"] == str(current), result
    for name in names:
        assert (current / "Packages" / name / "package.json").read_text() == name
    assert contents(other) == source
    restored = gateway.checkpoint_recovery.restore_checkpoint(
        {"checkpointId": result["checkpoint"]["id"], "projectRoot": str(current)})
    assert restored["status"] == "restored", restored
    assert contents(current) == before and contents(other) == source


@pytest.fixture
def policy(layout):
    current, other, staging = layout
    shell, approvals, _, _ = service(staging)
    shell.bind_project_path_guard(lambda: UnityPathGuard([current, other], current_root=current))
    approvals.mode = "roslyn_full_auto"
    yield shell, approvals
    shell.shutdown()


@pytest.mark.parametrize("mode", ["approval", "auto"])
def test_other_modes_keep_the_single_project_boundary(policy, layout, mode):
    shell, approvals = policy
    approvals.mode = mode
    current, other, _ = layout
    for command in (f'Test-Path "{other}"', f'Copy-Item "{other / "Packages/one"}" Packages/one -Recurse'):
        result = shell.classify({"command": command, "cwd": str(current)}, bound_project_root=current)
        assert result["risk"] == "reject" and result["decision"]["rule"] == "shell_project_scope_mismatch"


def test_non_unity_selector_keeps_host_scope_without_granting_unity_writes(gateway, layout):
    _, other, staging = layout
    (staging / "Assets").mkdir()
    params = {"cwd": str(staging), "projectRoot": str(staging)}
    for command in ("Get-ChildItem", "Set-Content note.txt hi"):
        result = gateway.shell.execute({**params, "command": command}, bound_project_root=None)
        assert result["status"] == "executed" and result["ok"], result
        assert result["classification"]["protectionScope"] == "host"
    assert (staging / "note.txt").read_text().strip() == "hi"
    foreign = gateway.shell.classify({**params, "command": f'Set-Content "{other}/note.txt" hi'})
    assert foreign["risk"] == "reject"


def test_missing_parser_copy_metadata_grants_no_copy(policy, layout, monkeypatch):
    shell, _ = policy
    current, other, _ = layout
    parsed = {"commands": [["Copy-Item", str(other / "Packages/one"), "Packages/one"]], "error": "", "readPipeline": True}
    monkeypatch.setattr(shell._parser, "request", lambda *args: json.dumps(parsed))
    command = f'Copy-Item "{other}/Packages/one" Packages/one'
    result = shell.classify({"command": command, "cwd": str(current)}, bound_project_root=current)
    assert result["risk"] == "reject"


def test_copy_error_policy_must_be_a_single_literal_prologue(policy, layout):
    shell, _ = policy
    current, other, _ = layout
    copy = f'Copy-Item "{other}/Packages/one" Packages/one -Recurse'
    for prefix in ("$ErrorActionPreference='Ignore'", "$global:ErrorActionPreference='Stop'",
                   "$ErrorActionPreference=$mode", "$ErrorActionPreference='Stop' > out",
                   "$ErrorActionPreference='Stop'; $dest='Packages/one'",
                   "$ErrorActionPreference='Stop'; $ErrorActionPreference='Stop'"):
        result = shell.classify({"command": prefix + "\n" + copy, "cwd": str(current)}, bound_project_root=current)
        assert result["risk"] == "reject", prefix
        assert "AssignmentStatementAst" in result["why"] and "line 1" in result["why"]
    for command in (copy + "; $ErrorActionPreference='Stop'",
                    f"$ErrorActionPreference='Stop'; Get-ChildItem \"{other}\" | {copy}",
                    f"$ErrorActionPreference='Stop'; {copy}; Set-Content \"{other}/x\" hi"):
        assert shell.classify({"command": command, "cwd": str(current)}, bound_project_root=current)["risk"] == "reject"


def test_dynamic_copy_reports_the_unresolved_operand(policy, layout):
    shell, _ = policy
    current, _, _ = layout
    command = r'foreach ($n in $names) { Copy-Item -LiteralPath "$s\$n" -Destination "$d\$n" -Recurse }'
    result = shell.classify({"command": command, "cwd": str(current)}, bound_project_root=current)
    assert result["risk"] == "reject" and result["decision"]["rule"] == "shell_copy_target_unresolved"
    assert result["facts"]["target"] in result["why"]


def test_static_binding_and_shared_destructive_policy(policy, layout):
    shell, _ = policy
    current, other, _ = layout
    folder = other / "Packages/one"
    git = shell.classify({"command": f'git -C "{other}" status --short', "cwd": str(current)},
                         bound_project_root=current)
    assert git["readOnly"] and "--no-optional-locks" in git["gitReadOnlyArgv"]
    for command in (
        f'cp "{folder}" Packages/one -Recurse',
        f'copy -Destination:Packages/one -Filter "*.txt" -Path "{folder}" -Force -Container',
        f'cpi -LiteralPath "{folder}" -ErrorAction Stop Packages/one -PassThru -Confirm:$false',
        f'Test-Path "{other}"; Copy-Item -Include abc -Exclude xyz "{folder}" Packages/one 2>$null',
        f'Copy-Item -Path:"{folder}" -Destination Packages/one -PassThru | Select-Object Name',
    ):
        result = shell.classify({"command": command, "cwd": str(current)}, unity_project_access=True)
        assert result["risk"] == "high" and result["requiresApproval"], result
    command = f'cpi -Destination Assets -Filter "*.json" "{folder}" -Recurse'
    result = shell.classify({"command": command, "cwd": str(current)}, bound_project_root=current)
    assert "GUID" in result["metaWarnings"][0]
    (folder / ".git").mkdir()
    result = shell.classify({"command": command, "cwd": str(current)}, bound_project_root=current)
    assert result["risk"] == "reject" and result["decision"]["rule"] == "shell_copy_tree_not_restorable"


def test_bound_destination_still_protects_checkpoint_storage(gateway, layout):
    current, other, _ = layout
    config = gateway.external_config.ensure_config()
    config.checkpoint_archive_dir = str(current / "archives")
    gateway.external_config.save_config(config)
    command = f'cpi -Destination archives/new -Recurse "{other / "Packages/one"}"'
    result = gateway.shell.classify({"command": command, "cwd": str(current)}, bound_project_root=current)
    assert result["risk"] == "reject" and result["decision"]["rule"] == "shell_checkpoint_storage"
    evidence = current / "Library/VRCForge/CheckpointEvidence"
    evidence.mkdir(parents=True)
    for command in ("Remove-Item -Recurse Library/VRCForge", "Set-Content Library/VRCForge/CheckpointEvidence/a.json wrong"):
        result = gateway.shell.classify({"command": command, "cwd": str(current)}, bound_project_root=current)
        assert result["decision"]["rule"] == "shell_checkpoint_storage"
    ordinary = gateway.shell.classify({"command": "Set-Content Assets/ordinary.txt ok", "cwd": str(current)},
                                      bound_project_root=current)
    assert ordinary["risk"] != "reject"


def test_unproved_or_external_writes_rejected(policy, layout):
    shell, _ = policy
    current, other, staging = layout
    src = other / "Packages/one"
    for command in (
        f'Set-Content "{src}/x" value', f'Remove-Item "{src}"', f'Move-Item "{src}" Packages/one',
        f'Copy-Item Packages/one "{src}"', f'Get-Content Packages/x > "{src}/x"',
        f'Copy-Item "{src}" Packages/one; Set-Content "{src}/x" value',
        f'Copy-Item "{src}" Packages/one; cp Packages/one "{src}"',
        f'foreach ($p in "{src}") {{ Copy-Item $p Packages/one }}',
        f'Get-ChildItem "{src}" | ForEach-Object {{ Copy-Item $_ Packages/one }}',
        f'Copy-Item "{src}/*" Packages/one', f'Copy-Item "{src}" Packages/?',
        f'Copy-Item "{src}" $dest', f"$dest = 'Packages/one'; Copy-Item '{src}' $dest",
        f'Copy-Item "{src}" %DEST%', f'Copy-Item "{src}" $(Get-Location)',
        f'Get-ChildItem "{src}" | Copy-Item -Destination Packages/one',
        f'Get-ChildItem "{src}" | Copy-Item "{src}" Packages/one',
        f'robocopy "{src}" Packages/one', f'python tool.py "{src}"',
        f'[IO.File]::Copy("{src}/x", "Packages/x")', f'[IO.File]::WriteAllText("{src}/x", "x")',
        f'& {{ Copy-Item "{src}" Packages/one }}', f'Copy-Item "{src}" .git/config',
        f'Copy-Item "{src}" "{staging}/out"', f'Copy-Item "{src}" Packages/one -ToSession remote',
        f'Copy-Item "{src}" -Filter Packages/one', f'Copy-Item "{src}" -Destination Packages/one -Destination "{other}"',
        f'Copy-Item "{src}" Packages/one > Packages/log', f'Copy-Item "{src}" Packages/one; git push',
        f'sl "{other}"; Copy-Item "{src}" Packages/one', f'Copy-Item "{src}" env:Temp',
    ):
        result = shell.classify({"command": command, "cwd": str(current)}, bound_project_root=current)
        assert result["risk"] == "reject", (command, result)


def test_binding_and_working_directory_are_not_inferred_from_operands(policy, layout):
    shell, _ = policy
    current, other, staging = layout
    copy = f'Copy-Item "{other / "Packages/one"}" "{current / "Packages/one"}"'
    for params, bound in (
        ({"command": copy, "cwd": str(other)}, current),
        ({"command": copy, "cwd": str(staging)}, current),
        ({"command": copy, "cwd": str(current), "projectRoot": str(current)}, None),
        ({"command": "Test-Path Packages", "cwd": str(other), "projectRoot": str(other)}, current),
        ({"command": copy, "cwd": str(current), "projectRoot": str(other)}, current),
    ):
        result = shell.classify(params, bound_project_root=bound)
        assert result["risk"] == "reject" and result["decision"]["rule"] == "shell_project_scope_mismatch"


def test_linked_cwd_source_tree_and_destination_are_rejected(policy, layout):
    shell, _ = policy
    current, other, staging = layout
    link = current / "alias"
    folder = other / "Packages/one"
    try:
        link.symlink_to(other, target_is_directory=True)
        (folder / "link").symlink_to(staging, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Directory links are unavailable: {exc}")
    result = shell.classify({"command": "Test-Path Packages", "cwd": str(link)}, bound_project_root=current)
    assert result["risk"] == "reject" and result["facts"]["linkedWorkingDirectory"]
    for command in (f'Copy-Item "{folder}" Packages/one -Recurse', f'cp "{other / "Packages/two"}" alias/out'):
        assert shell.classify({"command": command, "cwd": str(current)}, bound_project_root=current)["risk"] == "reject"


def test_approved_payload_and_process_input_recheck_scope(policy, layout, monkeypatch):
    shell, approvals = policy
    current, other, _ = layout
    command = f'Copy-Item "{other / "Packages/one"}" Packages/one -Recurse'
    session = {"projectRoot": str(current), "cwd": str(current), "workspaceRoot": str(current)}
    monkeypatch.setattr(shell._sessions, "control", lambda *args, **kwargs: {"session": session})

    def submit(text):
        return shell._guard_process_input({"action": "submit", "text": text, "sessionId": "running"}, owner_id="owner")

    assert submit(f'Test-Path "{other}"') == submit(command) == ""
    with pytest.raises(AgentShellError, match="approval"):
        submit(f'Copy-Item Packages/one "{other}"')
    approvals.mode = "approval"
    with pytest.raises(AgentShellError, match="approval"):
        submit(command)
    with pytest.raises(AgentShellError, match="no longer executable"):
        shell.execute_payload({**session, "command": command})


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "nested_project"])
def test_recursive_merge_cannot_write_through_existing_children(policy, layout, kind):
    shell, _ = policy
    current, other, staging = layout
    source = other / "Packages/one"
    (source / "sub").mkdir()
    (source / "sub/data").write_text("new")
    target = current / "Packages/one/sub"
    target.parent.mkdir()
    if kind == "symlink":
        try:
            target.symlink_to(staging, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"Directory links are unavailable: {exc}")
    elif kind == "hardlink":
        target.mkdir()
        (staging / "data").write_text("old")
        (target / "data").hardlink_to(staging / "data")
    else:
        for member in ("Assets", "Packages", "ProjectSettings"):
            (target / member).mkdir(parents=True)
    command = f'Copy-Item "{source}" Packages -Recurse -Force'
    result = shell.classify({"command": command, "cwd": str(current)}, bound_project_root=current)
    assert result["risk"] == "reject", result
