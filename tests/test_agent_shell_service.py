from __future__ import annotations

from dataclasses import replace

import ast
import json
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from backend.tools.contracts import AgentGatewayError
import agent_shell_service


from agent_command_safety import is_path_within, strip_quotes, tokenize_command
from backend.host.gateway import AgentGateway
from agent_shell_service import (
    AgentShellError,
    AgentShellPorts,
    AgentShellService,
    ShellApprovalPorts,
    ShellApprovalRequest,
    ShellProcessPorts,
)
from agent_unity_path_guard import UnityPathGuard


@pytest.mark.parametrize("aliases,expected", [
    (("roslyn_full_auto", "full_auto", "roslyn_auto", "advanced", "full", "full_permission"), "roslyn_full_auto"),
    (("auto", "auto_approve", "auto_approval", "autoapprove"), "auto"),
    (("approval", "unknown", "", None, False, 0, 123), "approval"),
])
def test_gateway_and_shell_share_execution_mode_policy(tmp_path, aliases, expected):
    gateway = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit")
    for value in aliases:
        variants = (value, "  " + value.upper().replace("_", "-") + "  ") if isinstance(value, str) else (value,)
        for variant in variants:
            gateway.external_config.path.write_text(json.dumps({"execution_mode": variant}), encoding="utf-8")
            assert gateway.external_config.ensure_config().execution_mode == expected
            assert gateway.shell._ports.approvals.execution_mode() == expected


@dataclass
class FakeApprovals:
    mode: str = "approval"
    automatic: bool = False
    block_create: bool = False
    approvals: dict[str, dict[str, Any]] = field(default_factory=dict)
    requests: list[ShellApprovalRequest] = field(default_factory=list)
    applied: list[str] = field(default_factory=list)
    create_entered: threading.Event = field(default_factory=threading.Event)
    release_create: threading.Event = field(default_factory=threading.Event)

    def ports(self) -> ShellApprovalPorts:
        return ShellApprovalPorts(
            find_pending_shell=self.find_pending_shell,
            create=self.create,
            update_metadata=self.update_metadata,
            find=lambda approval_id: self.approvals.get(approval_id),
            apply=self.apply,
            auto_enabled=lambda: self.automatic,
            auto_execute=lambda _approval: None,
            execution_mode=lambda: self.mode,
            read_user_constraints=lambda: {"active": True},
            redact=lambda approval: {**approval, "redacted": True},
        )

    def find_pending_shell(self, session_id: str, turn_id: str) -> dict[str, Any] | None:
        return next(
            (
                approval
                for approval in self.approvals.values()
                if approval.get("status") == "pending"
                and approval.get("targetTool") == "vrcforge_shell_execute"
                and approval.get("sessionId") == session_id
                and approval.get("turnId") == turn_id
            ),
            None,
        )

    def create(self, request: ShellApprovalRequest) -> dict[str, Any]:
        self.create_entered.set()
        if self.block_create:
            assert self.release_create.wait(timeout=2)
        self.requests.append(request)
        approval_id = f"approval-{len(self.requests)}"
        approval = {
            "id": approval_id,
            "status": "pending",
            "permissionMode": self.mode,
            "targetTool": request.target_tool,
            "arguments": request.arguments,
        }
        if request.task_context is not None:
            approval["taskContext"] = dict(request.task_context)
        self.approvals[approval_id] = approval
        return approval

    def update_metadata(self, approval_id: str, metadata: dict[str, Any]) -> None:
        self.approvals[approval_id].update(metadata)

    def apply(self, approval_id: str) -> dict[str, Any]:
        self.applied.append(approval_id)
        return {"ok": True, "approvalId": approval_id}


class FakeProcess:
    _next_pid = 9000

    def __init__(self, *, blocking: bool = False, stdout: str = "fixture stdout", stderr: str = "") -> None:
        type(self)._next_pid += 1
        self.pid = type(self)._next_pid
        self.returncode: int | None = None
        self.blocking = blocking
        self.stdout = stdout
        self.stderr = stderr
        self.killed = False
        self.communicate_calls = 0

    def poll(self) -> int | None:
        return self.returncode

    def communicate(self, *, timeout: float | None = None) -> tuple[str, str]:
        self.communicate_calls += 1
        if self.killed:
            self.returncode = -9
            return "", "terminated"
        if self.blocking:
            time.sleep(0.005)
            raise subprocess.TimeoutExpired("fixture", timeout or 0)
        self.returncode = 0
        return self.stdout, self.stderr

    def kill(self) -> None:
        self.killed = True


@dataclass
class FakeProcessOwner:
    blocking: bool = False
    block_spawn: bool = False
    processes: list[FakeProcess] = field(default_factory=list)
    spawned: threading.Event = field(default_factory=threading.Event)
    spawn_entered: threading.Event = field(default_factory=threading.Event)
    release_spawn: threading.Event = field(default_factory=threading.Event)
    environment: dict[str, str] = field(
        default_factory=lambda: {
            "SystemRoot": r"C:\Windows",
            "VRCFORGE_APP_SESSION_TOKEN": "must-not-reach-child",
            "OPENAI_API_KEY": "must-not-reach-child",
        }
    )
    spawn_calls: list[dict[str, Any]] = field(default_factory=list)
    stdout: str = "fixture stdout"
    stderr: str = ""

    def ports(self) -> ShellProcessPorts:
        return ShellProcessPorts(
            spawn=self.spawn,
            terminate_tree=self.terminate,
            environment=lambda: dict(self.environment),
            monotonic=time.monotonic,
            utc_now=lambda: "2026-08-08T00:00:00+00:00",
            sleep=time.sleep,
        )

    def spawn(self, *_args: Any, **_kwargs: Any) -> FakeProcess:
        self.spawn_calls.append(dict(_kwargs))
        self.spawn_entered.set()
        if self.block_spawn:
            assert self.release_spawn.wait(timeout=2)
        process = FakeProcess(blocking=self.blocking, stdout=self.stdout, stderr=self.stderr)
        self.processes.append(process)
        self.spawned.set()
        return process

    @staticmethod
    def terminate(process: FakeProcess) -> None:
        process.kill()


def service(
    root: Path,
    *,
    approvals: FakeApprovals | None = None,
    processes: FakeProcessOwner | None = None,
    cancellation_requested=lambda _session, _turn, _client: False,
    session_finished=lambda _event: None,
) -> tuple[AgentShellService, FakeApprovals, FakeProcessOwner, list[dict[str, Any]]]:
    approval_owner = approvals or FakeApprovals()
    process_owner = processes or FakeProcessOwner()
    audits: list[dict[str, Any]] = []
    shell = AgentShellService(
        AgentShellPorts(
            approvals=approval_owner.ports(),
            append_audit=audits.append,
            permission_audit_context=lambda: {"permissionMode": "approval"},
            cancellation_requested=cancellation_requested,
            default_workspace_root=lambda: root,
            checkpoint_paths=tuple,
            is_unity_project_root=lambda path: all(
                (path / marker).is_dir()
                for marker in ("Assets", "Packages", "ProjectSettings")
            ),
            session_finished=session_finished,
        ),
        process_ports=process_owner.ports(),
    )
    return shell, approval_owner, process_owner, audits


def test_profiled_path_guard_blocks_ordinary_shell_and_scopes_unity_shell(tmp_path: Path) -> None:
    current = tmp_path / "current"
    other = tmp_path / "other"
    outside = tmp_path / "outside"
    for root in (current, other):
        for marker in ("Assets", "Packages", "ProjectSettings"):
            (root / marker).mkdir(parents=True, exist_ok=True)
    outside.mkdir()
    guard = UnityPathGuard([current, other], current_root=current)
    shell, _approvals, _processes, _audits = service(outside)
    shell.bind_project_path_guard(lambda: guard)

    assert shell.classify({"command": "Get-ChildItem", "cwd": str(current)})["risk"] == "reject"
    assert shell.classify(
        {
            "command": "Get-ChildItem",
            "cwd": str(current),
            "unity_project_access": True,
            "_unityProjectAccess": True,
        }
    )["risk"] == "reject"
    assert shell.classify({"command": f'Get-Content "{current / "Assets" / "a.txt"}"', "cwd": str(outside)})["risk"] == "reject"
    assert shell.classify({"command": "Get-ChildItem", "cwd": str(outside)})["risk"] == "low"
    unity = shell.classify(
        {"command": "Set-Content Assets/a.txt ok", "cwd": str(current), "projectRoot": str(current)},
        unity_project_access=True,
    )
    assert unity["risk"] == "high"
    assert unity["protectionScope"] == "unity_project"
    assert shell.classify(
        {"command": "Set-Content Assets/a.txt no", "cwd": str(other), "projectRoot": str(other)},
        unity_project_access=True,
    )["risk"] == "reject"


def test_host_read_with_selected_unity_context_executes_outside_project(tmp_path: Path) -> None:
    current = tmp_path / "UnityProjects" / "Dogfood"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (current / marker).mkdir(parents=True, exist_ok=True)
    package = tmp_path / "package.json"
    package.write_text('{"dependencies":{"react":"19"}}', encoding="utf-8")
    shell, approvals, processes, _audits = service(tmp_path)
    shell.bind_project_path_guard(lambda: UnityPathGuard([current], current_root=current))

    result = shell.execute({
        "command": f'Get-Content -LiteralPath "{package}" -Raw',
        "cwd": str(tmp_path),
        "workspace_root": str(current),
        "projectRoot": str(current),
    }, bound_project_root=current)

    assert result["status"] == "executed"
    assert result["classification"]["readOnly"] is True
    assert result["classification"]["protectionScope"] == "host"
    assert len(processes.spawn_calls) == 1
    assert approvals.requests == []


def test_relative_cwd_uses_the_bound_workspace_root(tmp_path: Path) -> None:
    project = tmp_path / "UnityProjects" / "Avatar"
    internal = project / "internal test"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True, exist_ok=True)
    internal.mkdir()
    shell, _approvals, _processes, _audits = service(tmp_path)

    result = shell.classify(
        {"command": "Get-ChildItem", "cwd": "internal test", "workspace_root": str(project)},
        bound_project_root=project,
    )

    assert result["risk"] == "low", result
    assert Path(result["cwd"]) == internal.resolve()
    assert result["protectionScope"] == "unity_project"


@pytest.mark.parametrize("target_in_command", [False, True])
def test_selected_unity_context_still_rejects_actual_unity_shell_targets(
    tmp_path: Path, target_in_command: bool
) -> None:
    current = tmp_path / "Dogfood"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (current / marker).mkdir(parents=True, exist_ok=True)
    shell, approvals, processes, _audits = service(tmp_path)
    shell.bind_project_path_guard(lambda: UnityPathGuard([current], current_root=current))

    result = shell.execute({
        "command": f'Get-Content "{current / "Assets" / "a.txt"}"' if target_in_command else "Get-ChildItem",
        "cwd": str(tmp_path if target_in_command else current),
        "projectRoot": str(current),
    })

    assert result["status"] == "rejected"
    assert result["errorDetails"]["error"]["code"] == "unity_project_shell_scope"
    assert processes.spawn_calls == []
    assert approvals.requests == []


def test_rejected_unity_cwd_exposes_bounded_planner_recovery_details(tmp_path: Path) -> None:
    current = tmp_path / "current"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (current / marker).mkdir(parents=True, exist_ok=True)
    shell, _approvals, _processes, _audits = service(tmp_path)
    guard = UnityPathGuard([current], current_root=current)
    shell.bind_project_path_guard(lambda: guard)

    result = shell.execute({"command": "Get-ChildItem", "cwd": str(current)})

    assert result["status"] == "rejected"
    assert isinstance(result.get("error"), str)
    details = result["errorDetails"]["error"]
    assert details["code"] == "unity_project_shell_scope"
    assert details["likelyCauses"] == ["The effective Shell cwd is inside a Unity project outside the current scope."]
    assert details["nextActions"] == [result["next"]["instruction"]]
    assert "Select the Unity project for this session" in details["nextActions"][0]
    assert str(current) not in repr(details)


def test_rejected_direct_unity_reference_does_not_claim_cwd_scope(tmp_path: Path) -> None:
    current = tmp_path / "current"
    outside = tmp_path / "outside"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (current / marker).mkdir(parents=True, exist_ok=True)
    outside.mkdir()
    shell, _approvals, _processes, _audits = service(tmp_path)
    guard = UnityPathGuard([current], current_root=current)
    shell.bind_project_path_guard(lambda: guard)

    result = shell.execute({"command": f'Get-ChildItem "{current}"', "cwd": str(outside)})

    details = result["errorDetails"]["error"]
    assert details["likelyCauses"] == ["The command references a Unity project outside the current scope."]
    assert "cwd is inside" not in details["likelyCauses"][0]


@pytest.mark.parametrize(
    "returned_status",
    ["executed", "running"],
)
def test_shell_terminal_callback_has_one_owner_after_the_yield_decision(
    tmp_path: Path,
    returned_status: str,
) -> None:
    callbacks: list[dict[str, Any]] = []
    captured: dict[str, Any] = {}
    shell, _approvals, _processes, _audits = service(
        tmp_path,
        session_finished=callbacks.append,
    )

    class ImmediateSessionOwner:
        def execute(self, **kwargs: Any) -> dict[str, Any]:
            captured.update(kwargs)
            kwargs["on_finished"](
                {
                    **kwargs["completion_context"],
                    "shellSessionId": "shell-race-fixture",
                    "status": "finished",
                    "exitCode": 0,
                    "result": {"ok": True, "exitCode": 0, "stdout": "finished"},
                }
            )
            if returned_status == "running":
                return {
                    "ok": True,
                    "status": "running",
                    "sessionId": "shell-race-fixture",
                    "session": {"sessionId": "shell-race-fixture", "status": "running"},
                }
            return {
                "ok": True,
                "status": "executed",
                "sessionId": "shell-race-fixture",
                "result": {"ok": True, "exitCode": 0},
            }

    shell._sessions = ImmediateSessionOwner()
    task_seed = {"schema": "vrcforge.agent_task_loop.v2", "taskId": "task-race"}

    result = shell.execute(
        {
            "command": "Get-ChildItem",
            "cwd": str(tmp_path),
            "workspace_root": str(tmp_path),
            "yieldMs": 10,
        },
        task_context=task_seed,
    )

    assert result["status"] == "executed"
    assert captured["completion_context"]["taskSeed"] == task_seed
    assert callbacks == []
    assert result["result"]["exitCode"] == 0
    if returned_status == "running":
        assert result["session"]["status"] == "finished"


def approved_payload(root: Path, *, command: str = "Get-ChildItem", timeout: int = 120) -> dict[str, Any]:
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (root / marker).mkdir(parents=True, exist_ok=True)
    resolved = root.resolve()
    return {
        "command": command,
        "cwd": str(resolved),
        "workspace_root": str(resolved),
        "timeout_seconds": timeout,
        "projectRoot": str(resolved),
        "session_id": "session-1",
        "turn_id": "turn-1",
    }


def test_shared_command_and_path_safety_are_conservative(tmp_path: Path) -> None:
    assert tokenize_command('rg "needle value" .') == ["rg", '"needle value"', "."]
    assert strip_quotes('"needle value"') == "needle value"
    assert tokenize_command('"unterminated') == []
    assert is_path_within(tmp_path / "nested" / "file.txt", tmp_path)
    assert not is_path_within(tmp_path.parent / "outside.txt", tmp_path)


@pytest.mark.parametrize("command", [
    'Remove-Item -Recurse -Force .',
    'taskkill /F /IM Unity.exe',
    'robocopy empty Assets /MIR',
])
def test_catastrophic_shell_commands_never_reach_approval_or_spawn(tmp_path: Path, command: str) -> None:
    project = tmp_path / "UnityProject"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True)
    shell, approvals, processes, audits = service(tmp_path)
    shell.bind_project_path_guard(lambda: UnityPathGuard([project], current_root=project))

    result = shell.execute({"command": command, "cwd": str(project)}, unity_project_access=True)

    assert result["status"] == "rejected"
    assert result["classification"]["errorCode"] == "shell_destructive_command_blocked"
    assert result["error"]
    assert approvals.requests == []
    assert processes.spawn_calls == []
    assert audits[-1]["event"] == "shell_rejected"


def test_shell_leaves_current_checkpoint_storage_to_settings(tmp_path: Path) -> None:
    gateway = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit")
    owner = gateway.checkpoint_recovery
    config = gateway.external_config.ensure_config()
    default = owner.checkpoint_store_dir
    scope = {"cwd": str(tmp_path), "workspace_root": str(tmp_path)}
    reason = "blocked by policy: checkpoints can only be managed in Settings."
    try:
        assert gateway.shell.classify({**scope, "command": f'Remove-Item -Recurse "{default}"'})["reasons"] == [reason]
        config.execution_mode = "roslyn_full_auto"
        config.roslyn_risk_acknowledged = True
        store = tmp_path / "moved archives"
        store.mkdir()
        config.checkpoint_archive_dir = str(store)
        gateway.external_config.save_config(config)
        for command in (
            'Set-Content "moved archives/sub/data" value',
            'Remove-Item -Recurse "moved archives/*"',
            'Rename-Item "moved archives" old',
            'Move-Item outside -Destination "moved archives"',
            'Copy-Item outside "moved archives/new"',
            'cpi outside "moved archives/new"',
            'rni "moved archives" gone',
            'Remove-Item "moved arch*/sub/data"',
            f'Write-Output changed >> "{owner.checkpoint_log_path}"',
            f'Remove-Item "{owner.apply_recovery_log_path}"',
            f'Set-Content -LiteralPath "{owner.adjustment_checkpoint_log_path}" wrong',
            'Get-Item -LiteralPath "moved archives/file" | Remove-Item',
            'Get-ChildItem "moved archives" | Move-Item -Destination outside',
            'Set-Content -Path outside,"moved archives/file" wrong',
            'Rename-Item -NewName checkpoints.jsonl -Path audit/temp',
            'cmd /c del "moved archives/file"',
        ):
            result = gateway.shell.execute({**scope, "command": command})
            assert result["status"] == "rejected" and result["error"] == reason, command
        with pytest.raises(AgentGatewayError) as denied:
            gateway.shell.execute_payload({**scope, "command": 'Remove-Item "moved archives/file"'})
        assert str(denied.value) == reason
        download = 'Invoke-WebRequest -Uri https://example.invalid -OutFile "moved archives/file"'
        assert gateway.shell.classify({**scope, "command": download})["reasons"] == [reason]
        for command in (
            f'Get-Content "{owner.checkpoint_log_path}"',
            'Get-Content "moved archives/file" | Set-Content outside',
            'Copy-Item "moved archives/file" outside',
            'Set-Content "moved archives-other/file" value',
            f'Remove-Item "{default}"',
        ):
            assert gateway.shell.classify({**scope, "command": command})["risk"] == "low", command
    finally:
        gateway.shell.shutdown()


def test_host_shell_blocks_deleting_parent_of_registered_project(tmp_path: Path) -> None:
    project = tmp_path / "UnityProjects" / "Project"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True)
    shell, approvals, processes, _audits = service(tmp_path)
    shell.bind_project_path_guard(lambda: UnityPathGuard([project], current_root=project))

    result = shell.execute({"command": "Remove-Item -Recurse -Force UnityProjects"})

    assert result["status"] == "rejected"
    assert approvals.requests == []
    assert processes.spawn_calls == []


def test_host_recursive_cleanup_reports_the_unresolved_path_to_the_agent(tmp_path: Path) -> None:
    from backend.agent.tool_actions import record_shell_observation
    from backend.context import assembly, observations

    shell, approvals, processes, _ = service(tmp_path)
    command = (
        "$tmp = Join-Path $env:TEMP ('inspection_' + [guid]::NewGuid().ToString('N'))\n"
        "New-Item -ItemType Directory -Path $tmp | Out-Null\n"
        "try { Get-ChildItem $tmp } finally { "
        "Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue }"
    )
    try:
        result = shell.execute({"command": command})
    finally:
        shell.shutdown()
    assert result["errorCode"] == "shell_destructive_command_blocked"
    assert not approvals.requests and not processes.spawn_calls
    history = []
    record_shell_observation(history, result, command=command, shell_cwd=str(tmp_path))
    message = observations.native_result_observation(assembly.complete_model_information, None, history[-1])
    receipt = message["toolReceipt"]
    assert receipt["facts"]["target"] == "$tmp" and receipt["facts"]["executionStarted"] is False
    assert receipt["decision"]["rule"] == "shell_removal_target_unresolved"
    assert "$tmp" in receipt["decision"]["reason"]
    assert "literal absolute path" in receipt["decision"]["next"]


def test_host_recursive_cleanup_keeps_unknown_and_protected_paths_blocked(tmp_path: Path) -> None:
    shell, _, _, _ = service(tmp_path)
    child = tmp_path / "inspection"
    child.mkdir()
    try:
        assert shell.classify(f"Remove-Item -LiteralPath '{child}' -Recurse")["risk"] == "low"
        for prefix in ("", f"$dir = '{child}'; $dir = '.'; "):
            result = shell.classify(prefix + "Remove-Item -LiteralPath $dir -Recurse")
            assert result["risk"] == "reject" and result["decision"]["rule"] == "shell_removal_target_unresolved"
        protected = shell.classify("Remove-Item -LiteralPath . -Recurse")
        assert protected["decision"]["rule"] == "shell_protected_removal"
        assert protected["facts"]["target"] == "."
    finally:
        shell.shutdown()


@pytest.mark.parametrize(("command", "blocked_option", "safe_next"), [
    ("taskkill /F /IM Unity.exe", "taskkill", "Shell Process"),
    ("Stop-Process -Name Unity", "stop-process", "Shell Process"),
    ("powershell -EncodedCommand AAAA", "-encodedcommand", "plain text"),
])
def test_process_and_encoded_command_receipts_name_the_policy_and_recovery(
    tmp_path: Path, command: str, blocked_option: str, safe_next: str,
) -> None:
    shell, approvals, processes, _audits = service(tmp_path)
    result = shell.execute({"command": command, "cwd": str(tmp_path)})
    assert result["status"] == "rejected"
    assert blocked_option in result["why"].lower()
    assert safe_next in result["next"]["instruction"]
    assert approvals.requests == [] and processes.spawn_calls == []


@pytest.mark.parametrize("target,rule", [
    ("$backupDir", "shell_write_target_unresolved"),
    ("$stage", "shell_write_target_unresolved"),
    ("../VRCForgeStaging", "shell_write_target_outside_checkpoint"),
])
def test_checkpoint_rejection_preserves_exact_target_and_command(tmp_path, target, rule):
    from backend.agent.tool_actions import record_shell_observation
    from backend.context import assembly, observations

    project = tmp_path / "project"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True)
    shell, approvals, processes, _ = service(project)
    command = f"New-Item -ItemType Directory -Path {target} -Force"
    result = shell.execute({"command": command, "cwd": str(project)}, bound_project_root=project)
    assert result["status"] == "rejected"
    assert result["facts"]["target"] == target
    assert result["facts"]["checkpointRoot"] == str(project)
    assert result["facts"]["command"] == command
    assert result["decision"]["rule"] == rule
    assert "literal" in result["decision"]["next"].lower()
    assert not approvals.requests and not processes.spawn_calls
    history = []
    record_shell_observation(history, result, command=command, shell_cwd=str(project))
    message = observations.native_result_observation(assembly.complete_model_information, None, history[-1])
    assert message["toolReceipt"]["decision"]["rule"] == rule
    assert message["toolReceipt"]["facts"]["target"] == target


def test_long_shell_refusal_keeps_original_command_and_archive_path_in_model_observation(tmp_path, monkeypatch):
    from backend.agent.tool_actions import record_shell_observation
    from backend.context import assembly, observations
    import vrcforge_runtime_paths

    monkeypatch.setattr(vrcforge_runtime_paths, "DATA_DIR", tmp_path / "diagnostics-data")
    shell, approvals, processes, _ = service(tmp_path)
    command = "Get-Item .\n# " + "x" * 10000
    cwd = str(tmp_path / "missing")
    result = shell.execute({"command": command, "cwd": cwd})
    history = []
    record_shell_observation(history, result, command=command, shell_cwd=cwd)
    history[-1].update(modelInformation={"retainedBy": "agent_tool_result_reader", "payload": {"text": "complete"}},
                       modelInformationRead={"source": "owner_model", "page": {"ok": True, "hasMore": True}})
    message = observations.native_result_observation(assembly.complete_model_information, None, history[-1])
    receipt = message["toolReceipt"]
    assert receipt["facts"]["command"]["head"].startswith("Get-Item")
    assert receipt["facts"]["command"]["tail"].endswith("x")
    assert receipt["facts"]["exception"]["message"] == result["facts"]["exception"]["message"]
    assert receipt["decision"]["rule"] == "shell_working_directory_unavailable"
    archived = json.loads(Path(receipt["fullOutputPath"]).read_text(encoding="utf-8"))
    assert archived["facts"]["command"] == command and archived["facts"]["cwd"] == cwd
    assert not approvals.requests and not processes.spawn_calls


def test_missing_parser_workdir_retains_os_error_and_rewrite(tmp_path):
    shell, approvals, processes, _ = service(tmp_path)
    cwd = tmp_path / "missing"
    result = shell.execute({"command": "$path = 'local'\nGet-Item $path", "cwd": str(cwd)})
    assert result["status"] == "rejected"
    assert result["decision"]["rule"] == "shell_working_directory_unavailable"
    assert result["facts"]["cwd"] == str(cwd)
    assert result["facts"]["cwdIsDirectory"] is False
    assert result["facts"]["exception"]["message"]
    assert "existing" in result["decision"]["next"].lower()
    assert not approvals.requests and not processes.spawn_calls


@pytest.mark.parametrize("scenario, rule", [
    ("variable_backup", "shell_write_target_unresolved"),
    ("missing_stage_cwd", "shell_working_directory_unavailable"),
    ("variable_external_stage", "shell_write_target_outside_checkpoint"),
])
def test_shell_denial_rewrite_executes_under_checkpoint(tmp_path, scenario, rule):
    # The two staging requests in the replay used the same script and different cwd.
    project = tmp_path / "UnityProject"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True)
    (project / "ProjectSettings/ProjectVersion.txt").write_text("m_EditorVersion: 2022.3", encoding="utf-8")
    (project / "Packages/manifest.json").write_text("{}", encoding="utf-8")
    source = project / "Assets" / "Patcher.cs"
    source.write_text("original-path", encoding="utf-8")
    external = tmp_path / "MissingStage"
    backup = scenario == "variable_backup"
    variable = "$backupDir" if backup else "$stage"
    original_target = project / "Backup" if backup else external
    requested_cwd = external if scenario == "missing_stage_cwd" else project if backup else tmp_path
    script = (f"{variable} = '{original_target}'\nNew-Item -ItemType Directory -Path {variable} -Force\n"
              f"$dest = Join-Path {variable} 'Patcher.cs'\n"
              f"[IO.File]::WriteAllText($dest, [IO.File]::ReadAllText('{source}').Replace('original','corrected'))")
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "approval"
    gateway.external_config.save_config(config)

    def submit(command, cwd):
        return gateway.shell.execute({"command": command, "cwd": str(cwd), "projectRoot": str(project)},
                                     unity_project_access=True, bound_project_root=project)

    denied = submit(script, requested_cwd)
    assert denied["status"] == "rejected"
    assert denied["decision"]["rule"] == rule
    assert denied["facts"]["executionStarted"] is False and denied["facts"]["command"] == script
    if scenario == "missing_stage_cwd":
        assert denied["facts"]["cwdIsDirectory"] is False and denied["facts"]["exception"]["message"]
    else:
        assert denied["facts"]["target"] == ("$dest" if backup else str(original_target))
    assert not gateway.approval_transactions.list_approvals() and not original_target.exists()
    destination = project / ("Backup" if backup else "Staging")
    corrected = (f"New-Item -ItemType Directory -Path '{destination}' -Force | Out-Null\n"
                 f"$p = '{destination / 'Patcher.cs'}'\n"
                 f"[IO.File]::WriteAllText($p, "
                 f"[IO.File]::ReadAllText('{source}').Replace('original','corrected'))")
    pending = submit(corrected, project)
    assert pending["status"] == "pending_approval" and not destination.exists()
    assert gateway.approval_transactions.approve(pending["approval_id"])["ok"]
    applied = gateway.shell.execute_approved({"approval_id": pending["approval_id"]})
    assert applied["ok"] and applied["checkpoint"]["id"]
    assert (destination / "Patcher.cs").read_text(encoding="utf-8") == "corrected-path"
    assert source.read_text(encoding="utf-8") == "original-path" and not external.exists()


def test_stored_approval_does_not_bypass_shell_denial(tmp_path: Path) -> None:
    shell, _approvals, processes, _audits = service(tmp_path)
    payload = approved_payload(tmp_path, command="Remove-Item -Recurse -Force .")

    with pytest.raises(AgentShellError, match="outside the Unity Shell checkpoint"):
        shell.execute_payload(payload)

    assert processes.spawn_calls == []


def test_classification_preserves_plan_vs_execute_and_workspace_boundaries(tmp_path: Path) -> None:
    shell, _approvals, _processes, _audits = service(tmp_path)

    assert shell.classify({"command": "Get-ChildItem"})["risk"] == "low"
    assert shell.classify({"command": "git --no-pager status --short"})["risk"] == "low"
    assert shell.classify({"command": "git --no-pager clean -nd"})["risk"] == "low"
    assert shell.classify({"command": 'git log -- clean'})["risk"] == "low"
    assert shell.classify({"command": 'Write-Output "taskkill /F /IM Unity.exe"'})["risk"] == "low"
    assert shell.classify({"command": "Remove-Item file.txt"})["risk"] == "low"
    assert shell.classify({"command": "Get-ChildItem; Remove-Item file.txt"})["risk"] == "low"
    assert shell.classify({"command": "Get-ChildItem ../outside"})["risk"] == "low"
    outside = shell.classify({"command": "Get-ChildItem", "cwd": str(tmp_path.parent)})
    assert outside["risk"] == "low"
    assert shell.classify({"command": ""})["risk"] == "reject"

    project = tmp_path / "UnityProject"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True, exist_ok=True)
    project_write = shell.classify(
        {
            "command": "Remove-Item Assets/file.txt",
            "cwd": str(project),
            "workspace_root": str(project),
            "projectRoot": str(project),
        }
    )
    assert project_write["risk"] == "high"
    assert project_write["requiresApproval"] is True
    assert project_write["protectionScope"] == "unity_project"
    assert project_write["projectRoot"] == str(project.resolve())
    project_read = shell.classify(
        {
            "command": "Get-ChildItem Assets",
            "cwd": str(project),
            "workspace_root": str(project),
            "projectRoot": str(project),
        }
    )
    assert project_read["risk"] == "low"
    assert project_read["requiresApproval"] is False


def test_temporary_chat_host_writes_run_without_approval(tmp_path: Path) -> None:
    shell, approvals, processes, audits = service(tmp_path)

    result = shell.execute({"command": "Set-Content note.txt hello"})

    assert result["status"] == "executed"
    assert result["classification"]["protectionScope"] == "host"
    assert approvals.requests == []
    assert len(processes.processes) == 1
    child_environment = processes.spawn_calls[0]["env"]
    assert child_environment["SystemRoot"] == r"C:\Windows"
    assert "VRCFORGE_APP_SESSION_TOKEN" not in child_environment
    assert "OPENAI_API_KEY" not in child_environment
    assert audits[-1]["event"] == "shell_executed"


def test_direct_shell_keeps_complete_collected_output_for_owner_projection(tmp_path: Path) -> None:
    stdout = "stdout-head-" + ("x" * 12_500) + "-stdout-tail"
    stderr = "stderr-head-" + ("y" * 12_500) + "-stderr-tail"
    processes = FakeProcessOwner(stdout=stdout, stderr=stderr)
    shell, _approvals, _processes, _audits = service(tmp_path, processes=processes)

    result = shell.execute({"command": "Get-ChildItem"})

    assert result["status"] == "executed"
    assert result["result"]["stdout"] == stdout
    assert result["result"]["stderr"] == stderr
    assert result["result"]["stdoutTruncated"] is False
    assert result["result"]["stderrTruncated"] is False


def test_environment_path_into_unity_project_is_protected_before_spawn(tmp_path: Path) -> None:
    shell, approvals, processes, _audits = service(tmp_path)
    project = tmp_path / "UnityProject"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True, exist_ok=True)
    target = project / "Assets" / "generated.txt"

    params = {
        "command": "Set-Content $env:TARGET value",
        "cwd": str(tmp_path),
        "env": {"TARGET": str(target)},
    }
    classification = shell.classify(params)
    assert classification["risk"] == "high"
    assert classification["projectRoot"] == str(project.resolve())
    assert shell.execute(params)["status"] == "pending_approval"
    assert approvals.requests[0].arguments["env"] == {"TARGET": str(target)}
    assert processes.processes == []


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({"security": "deny"}, "denied"),
        ({"security": "full"}, "permission settings"),
        ({"ask": "always"}, "permission settings"),
        ({"host": "remote"}, "local host"),
        ({"node": "worker-a"}, "Remote Shell nodes"),
        ({"elevated": True}, "elevation"),
    ],
)
def test_unsupported_per_call_shell_policy_never_executes_silently(
    tmp_path: Path,
    extra: dict[str, Any],
    expected: str,
) -> None:
    shell, approvals, processes, _audits = service(tmp_path)
    result = shell.execute({"command": "Set-Content host.txt value", **extra})
    assert result["status"] == "rejected"
    assert expected.lower() in result["error"].lower()
    assert approvals.requests == []
    assert processes.processes == []


def test_explicit_unity_scope_is_fail_closed_and_opaque_commands_are_protected(tmp_path: Path) -> None:
    shell, approvals, processes, _audits = service(tmp_path)
    invalid = shell.classify(
        {
            "command": "python task.py",
            "projectRoot": str(tmp_path / "missing-project"),
            "cwd": str(tmp_path),
        }
    )
    assert invalid["risk"] == "reject"

    project = tmp_path / "UnityProject"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True, exist_ok=True)
    opaque = shell.execute(
        {
            "command": "python task.py",
            "projectRoot": str(project),
            "cwd": str(tmp_path),
            "workspace_root": str(tmp_path),
        }
    )
    assert opaque["status"] == "pending_approval"
    assert opaque["classification"]["projectRoot"] == str(project.resolve())
    assert len(approvals.requests) == 1
    assert processes.processes == []


@pytest.mark.parametrize(
    "extra",
    [
        {"background": True},
        {"pty": True},
        {"yieldMs": 1},
        {"env": {"TOKEN": "value"}},
        {"timeout_seconds": 0},
    ],
)
def test_unity_shell_approval_retains_options_without_dispatching_before_approval(
    tmp_path: Path,
    extra: dict[str, Any],
) -> None:
    shell, approvals, processes, _audits = service(tmp_path)
    project = tmp_path / "UnityProject"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True, exist_ok=True)
    result = shell.execute({
        "command": "Set-Content Assets/value.txt changed", "projectRoot": str(project),
        "cwd": str(project), "workspace_root": str(project), **extra,
    })
    assert result["status"] == "pending_approval"
    assert {key: approvals.requests[0].arguments[key] for key in extra} == extra
    assert processes.processes == []


@pytest.mark.skipif(not (shutil.which("pwsh") or shutil.which("powershell")), reason="native PowerShell")
def test_native_grammar_drives_scoped_classification(tmp_path: Path) -> None:
    project = tmp_path / "project"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True)
    shell, approvals, processes, _ = service(tmp_path)
    shell.bind_project_path_guard(lambda: UnityPathGuard([project], current_root=project))
    command = "if($true){'name: '+$null}else{$false}"
    assert not tokenize_command(command)
    args = {"command": command, "cwd": str(project), "projectRoot": str(project)}
    pending = shell.execute(args, unity_project_access=True)
    assert pending["status"] == "pending_approval"
    assert pending["classification"]["projectRoot"] == str(project.resolve())
    assert approvals.requests[0].arguments["command"] == command
    assert not processes.processes
    invalid = shell.classify({**args, "command": "'unclosed"}, unity_project_access=True)
    assert "PowerShell syntax error" in invalid["why"]
    assert invalid["next"]["action"] == "follow_instruction"


@pytest.mark.skipif(not (shutil.which("pwsh") or shutil.which("powershell")), reason="native PowerShell")
@pytest.mark.parametrize("session", [False, True])
def test_long_script_runs_from_external_temporary_file_and_is_removed(tmp_path: Path, session: bool) -> None:
    shell, approvals, _, _ = service(tmp_path)
    shell._process = agent_shell_service.default_shell_process_ports()
    command = "# " + "x" * 4100 + "\nWrite-Output $PSCommandPath\nWrite-Output (Get-Location).Path"
    if session:
        expected_cwd = tmp_path
        execution = shell.execute({"command": command, "cwd": str(expected_cwd), "yieldMs": 10000})
        assert execution["status"] == "executed"
        result = execution["result"]
    else:
        expected_cwd = tmp_path / "project"
        for marker in ("Assets", "Packages", "ProjectSettings"):
            (expected_cwd / marker).mkdir(parents=True)
        args = {"command": command, "cwd": str(expected_cwd), "projectRoot": str(expected_cwd)}
        assert shell.execute(args, unity_project_access=True)["status"] == "pending_approval"
        payload = approvals.requests[0].arguments
        assert payload["command"] == command and payload["projectRoot"] == str(expected_cwd)
        result = shell.execute_payload(payload, on_started=lambda _session_id: None, settle=lambda _event: {})
    assert result["ok"], result
    script, cwd = result["stdout"].strip().splitlines()
    assert Path(script).suffix == ".ps1" and not Path(script).is_relative_to(tmp_path)
    assert Path(cwd) == expected_cwd
    assert not Path(script).exists()


def test_high_risk_approval_reuses_the_same_exact_execution_parameters(tmp_path: Path) -> None:
    approvals = FakeApprovals(mode="auto")
    shell, approvals, processes, audits = service(tmp_path, approvals=approvals)
    project = tmp_path / "UnityProject"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True, exist_ok=True)

    result = shell.execute(
        {
            "command": "Remove-Item Assets/file.txt",
            "cwd": str(project),
            "workspace_root": str(project),
            "projectRoot": str(project),
            "session_id": "session-1",
            "turn_id": "turn-1",
            "timeout_seconds": 45,
        },
        agent_name="fixture-agent",
    )

    assert result["status"] == "pending_approval"
    assert processes.processes == []
    request = approvals.requests[0]
    arguments = request.arguments
    assert request.requires_explicit_approval is True
    assert "Unity project" in request.explicit_approval_reason
    assert arguments["command"] == "Remove-Item Assets/file.txt"
    assert arguments["cwd"] == arguments["workspace_root"] == str(project.resolve())
    assert arguments["timeout_seconds"] == 45
    assert arguments["projectRoot"] == str(project.resolve())
    assert not any("hash" in key.lower() for key in arguments)
    assert audits[-1]["event"] == "shell_approval_requested"

    duplicate = shell.execute(
        {
            "command": "Remove-Item Assets/file.txt",
            "cwd": str(project),
            "workspace_root": str(project),
            "projectRoot": str(project),
            "session_id": "session-1",
            "turn_id": "turn-1",
            "timeout_seconds": 45,
        },
        agent_name="fixture-agent",
    )
    assert duplicate["approval"]["redacted"] is True
    assert len(approvals.requests) == 1

    changed = shell.execute(
        {
            "command": "Remove-Item Assets/other.txt",
            "cwd": str(project),
            "workspace_root": str(project),
            "projectRoot": str(project),
            "session_id": "session-1",
            "turn_id": "turn-1",
            "timeout_seconds": 45,
        }
    )
    assert changed["approval_id"] != result["approval_id"]
    assert len(approvals.requests) == 2

    approvals.mode = "approval"
    switched = shell.execute(approved_payload(project, command=arguments["command"], timeout=45),
                             agent_name="fixture-agent")
    assert switched["approval_id"] != result["approval_id"]
    assert switched["approval"]["permissionMode"] == "approval"
    assert len(approvals.requests) == 3 and not processes.spawn_calls


def test_unity_shell_approval_binds_the_trusted_task_without_accepting_param_forgery(
    tmp_path: Path,
) -> None:
    shell, approvals, processes, _audits = service(tmp_path)
    project = tmp_path / "UnityProject"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True, exist_ok=True)
    trusted_task = {
        "schema": "vrcforge.agent_task_loop.v1",
        "taskId": "task-shell-loop",
        "objective": "write the probe and verify the task",
    }

    pending = shell.execute(
        {
            "command": "Set-Content Assets/task-loop.txt ok",
            "cwd": str(project),
            "workspace_root": str(project),
            "projectRoot": str(project),
            "session_id": "shell-loop-session",
            "turn_id": "shell-loop-turn",
            "taskContext": {"taskId": "forged"},
        },
        task_context=trusted_task,
    )

    assert pending["status"] == "pending_approval"
    assert processes.processes == []
    assert approvals.requests[0].task_context == trusted_task
    assert approvals.approvals[pending["approval_id"]]["taskContext"]["taskId"] == "task-shell-loop"


def test_full_permission_keeps_checkpoint_transaction_but_skips_manual_confirmation(tmp_path: Path) -> None:
    approvals = FakeApprovals(mode="roslyn_full_auto")
    shell, approvals, processes, _audits = service(tmp_path, approvals=approvals)
    project = tmp_path / "UnityProject"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True, exist_ok=True)

    pending = shell.execute(
        {
            "command": "Set-Content Assets/full.txt value",
            "cwd": str(project),
            "workspace_root": str(project),
            "projectRoot": str(project),
        }
    )

    assert pending["status"] == "pending_approval"
    assert approvals.requests[0].requires_explicit_approval is False
    assert approvals.requests[0].explicit_approval_reason == ""
    assert processes.processes == []


def test_high_risk_shell_does_not_reuse_other_write_approval(tmp_path: Path) -> None:
    approvals = FakeApprovals(
        approvals={
            "other-write": {
                "id": "other-write",
                "status": "pending",
                "targetTool": "vrcforge_other_write",
                "sessionId": "session-1",
                "turnId": "turn-1",
            }
        }
    )
    shell, approvals, processes, _audits = service(tmp_path, approvals=approvals)
    project = tmp_path / "UnityProject"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True, exist_ok=True)

    result = shell.execute(
        {
            "command": "Remove-Item Assets/file.txt",
            "cwd": str(project),
            "workspace_root": str(project),
            "projectRoot": str(project),
            "session_id": "session-1",
            "turn_id": "turn-1",
        }
    )

    assert result["status"] == "pending_approval"
    assert result["approval_id"] != "other-write"
    assert result["approval"]["targetTool"] == "vrcforge_shell_execute"
    assert len(approvals.requests) == 1
    assert processes.processes == []


@pytest.mark.parametrize(
    ("field", "replacement", "message"),
    [
        ("command", "Set-Content ../outside.txt blocked", "outside the Unity Shell checkpoint"),
        ("cwd", "../outside", "outside the current scope"),
        ("projectRoot", "../not-a-project", "no longer valid"),
        ("timeout_seconds", 86_401, "timeout must be between"),
    ],
)
def test_approved_payload_revalidates_actual_scope_and_limits(
    tmp_path: Path,
    field: str,
    replacement: Any,
    message: str,
) -> None:
    shell, _approvals, processes, _audits = service(tmp_path)
    payload = approved_payload(tmp_path)
    payload[field] = replacement

    with pytest.raises(AgentShellError, match=message):
        shell.execute_payload(payload)
    assert processes.processes == []


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("host", "remote", "local host"),
        ("node", "external-node", "Remote Shell nodes"),
        ("elevated", True, "elevation"),
        ("security", "full", "permission settings"),
        ("ask", "never", "permission settings"),
        ("env", {"PATH": "untrusted"}, "PATH"),
    ],
)
def test_approved_payload_refuses_unsupported_execution_authority(
    tmp_path: Path,
    field: str,
    value: Any,
    message: str,
) -> None:
    shell, _approvals, processes, _audits = service(tmp_path)
    payload = approved_payload(tmp_path)
    payload[field] = value

    with pytest.raises(AgentShellError, match=message):
        shell.execute_payload(payload)
    assert processes.processes == []


def test_approved_project_write_cannot_start_without_an_operation_owner(tmp_path: Path) -> None:
    shell, _approvals, processes, _audits = service(tmp_path)
    payload = approved_payload(tmp_path, command="Set-Content Assets/owner.txt pending")

    with pytest.raises(AgentShellError, match="no operation lifecycle owner"):
        shell.execute_payload(payload)
    assert processes.processes == [] and not (tmp_path / "Assets" / "owner.txt").exists()


def test_approved_script_uses_current_contents_without_a_file_rehash(tmp_path: Path) -> None:
    shell, approvals, _, _audits = service(tmp_path)
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (tmp_path / marker).mkdir(parents=True, exist_ok=True)
    script = tmp_path / "task.py"
    script.write_text("print('approved')\n", encoding="utf-8")
    pending = shell.execute(
        {
            "command": "python task.py",
            "cwd": str(tmp_path),
            "workspace_root": str(tmp_path),
            "projectRoot": str(tmp_path),
        }
    )
    assert pending["status"] == "pending_approval"
    script.write_text("print('changed after approval')\n", encoding="utf-8")

    started = []
    result = shell.execute_payload(dict(approvals.requests[0].arguments), on_started=started.append,
                                   settle=lambda _event: {})
    assert started and result["ok"] and result["stdout"].strip() == "changed after approval"


def test_old_shell_approval_fields_do_not_change_stored_invocation(tmp_path: Path) -> None:
    shell, _approvals, processes, _audits = service(tmp_path)
    payload = {**approved_payload(tmp_path), "command_hash": "historical", "execution_binding_hash": "historical"}
    assert shell.execute_payload(payload)["ok"]
    assert len(processes.spawn_calls) == 1


def test_generic_apply_cannot_forge_shell_classification_snapshot(tmp_path: Path) -> None:
    gateway = AgentGateway(tmp_path / "agent_gateway.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)

    with pytest.raises(AgentGatewayError, match="dedicated VRCForge request tool") as raised:
        gateway.approval_transactions.create_apply_request(
            {
                "target_tool": "vrcforge_shell_execute",
                "arguments": {
                    "command": "Set-Content Assets/forged.txt value",
                    "classification_snapshot": {"readOnly": True},
                },
            }
        )
    assert raised.value.status_code == 403


def test_cancel_request_latched_before_spawn_starts_no_process(tmp_path: Path) -> None:
    process_owner = FakeProcessOwner(blocking=True)
    shell, _approvals, process_owner, _audits = service(
        tmp_path,
        processes=process_owner,
        cancellation_requested=lambda session, turn, client: (session, turn, client)
        == ("session-1", "turn-1", "client-1"),
    )

    with pytest.raises(AgentShellError, match="cancelled before start"):
        shell.execute_payload(
            {
                **approved_payload(tmp_path),
                "client_turn_id": "client-1",
            }
        )
    assert process_owner.processes == []
    assert shell.active_process_count == 0


def test_cancel_callback_failure_fails_before_spawning(tmp_path: Path) -> None:
    process_owner = FakeProcessOwner(blocking=True)

    def fail_cancel_check(_session: str, _turn: str, _client: str) -> bool:
        raise RuntimeError("cancel check failed")

    shell, _approvals, process_owner, _audits = service(
        tmp_path,
        processes=process_owner,
        cancellation_requested=fail_cancel_check,
    )

    with pytest.raises(RuntimeError, match="cancel check failed"):
        shell.execute_payload(approved_payload(tmp_path))

    assert process_owner.processes == []
    assert shell.active_process_count == 0


def test_shutdown_stops_admission_terminates_and_reaps_active_child(tmp_path: Path) -> None:
    process_owner = FakeProcessOwner(blocking=True)
    shell, _approvals, process_owner, _audits = service(tmp_path, processes=process_owner)
    result: dict[str, Any] = {}

    def run() -> None:
        result.update(shell.execute_payload(approved_payload(tmp_path)))

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    assert process_owner.spawned.wait(timeout=1)
    assert shell.active_process_count == 1

    report = shell.shutdown(grace_seconds=1)
    worker.join(timeout=1)

    assert report.snapshot_count == 1
    assert report.terminated_count == 1
    assert report.pending_count == 0
    assert result["ok"] is False
    assert shell.active_process_count == 0
    with pytest.raises(AgentShellError, match="shutting down") as raised:
        shell.execute({"command": "Get-ChildItem"})
    assert raised.value.status_code == 503


def test_shutdown_waits_for_admitted_high_risk_approval_before_returning(tmp_path: Path) -> None:
    approvals = FakeApprovals(block_create=True)
    shell, _approvals, _process_owner, _audits = service(tmp_path, approvals=approvals)
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (tmp_path / marker).mkdir(parents=True, exist_ok=True)
    worker_result: dict[str, Any] = {}
    shutdown_result: dict[str, Any] = {}

    worker = threading.Thread(
        target=lambda: worker_result.update(
            shell.execute(
                {
                    "command": "Remove-Item fixture.txt",
                    "workspace_root": str(tmp_path),
                    "cwd": str(tmp_path),
                    "projectRoot": str(tmp_path),
                }
            )
        ),
        daemon=True,
    )
    worker.start()
    assert approvals.create_entered.wait(timeout=1)

    shutdown_worker = threading.Thread(
        target=lambda: shutdown_result.update(report=shell.shutdown(grace_seconds=1)),
        daemon=True,
    )
    shutdown_worker.start()
    time.sleep(0.05)
    assert shutdown_worker.is_alive()

    approvals.release_create.set()
    worker.join(timeout=1)
    shutdown_worker.join(timeout=1)

    assert worker_result["status"] == "pending_approval"
    assert shutdown_result["report"].snapshot_count == 1
    assert shutdown_result["report"].pending_count == 0


def test_shutdown_waits_for_admitted_worker_blocked_before_spawn(tmp_path: Path) -> None:
    process_owner = FakeProcessOwner(block_spawn=True)
    shell, _approvals, process_owner, _audits = service(tmp_path, processes=process_owner)
    worker_error: dict[str, BaseException] = {}
    shutdown_result: dict[str, Any] = {}

    def run() -> None:
        try:
            shell.execute({"command": "Get-ChildItem", "workspace_root": str(tmp_path)})
        except BaseException as exc:  # test captures the exact shutdown result from the worker.
            worker_error["error"] = exc

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    assert process_owner.spawn_entered.wait(timeout=1)

    shutdown_worker = threading.Thread(
        target=lambda: shutdown_result.update(report=shell.shutdown(grace_seconds=1)),
        daemon=True,
    )
    shutdown_worker.start()
    time.sleep(0.05)
    assert shutdown_worker.is_alive()

    process_owner.release_spawn.set()
    worker.join(timeout=1)
    shutdown_worker.join(timeout=1)

    assert isinstance(worker_error["error"], AgentShellError)
    assert worker_error["error"].status_code == 503
    assert process_owner.processes[0].killed is True
    assert shutdown_result["report"].snapshot_count == 1
    assert shutdown_result["report"].pending_count == 0


def test_shutdown_isolates_one_termination_failure_and_reaps_other_children(
    tmp_path: Path,
) -> None:
    process_owner = FakeProcessOwner(blocking=True)
    base_ports = process_owner.ports()
    termination_calls: list[int] = []

    def terminate(process: FakeProcess) -> None:
        termination_calls.append(process.pid)
        if len(termination_calls) == 1:
            raise RuntimeError("fixture termination failure")
        process.kill()

    ports = ShellProcessPorts(
        spawn=base_ports.spawn,
        terminate_tree=terminate,
        environment=base_ports.environment,
        monotonic=base_ports.monotonic,
        utc_now=base_ports.utc_now,
        sleep=base_ports.sleep,
    )
    approvals = FakeApprovals()
    shell = AgentShellService(
        AgentShellPorts(
            approvals=approvals.ports(),
            append_audit=lambda _event: None,
            permission_audit_context=lambda: {},
            cancellation_requested=lambda _session, _turn, _client: False,
            default_workspace_root=lambda: tmp_path,
            checkpoint_paths=tuple,
            is_unity_project_root=lambda path: all(
                (path / marker).is_dir()
                for marker in ("Assets", "Packages", "ProjectSettings")
            ),
        ),
        process_ports=ports,
    )
    results: list[dict[str, Any]] = []
    workers = [
        threading.Thread(
            target=lambda: results.append(shell.execute_payload(approved_payload(tmp_path))),
            daemon=True,
        )
        for _ in range(2)
    ]
    for worker in workers:
        worker.start()
    deadline = time.monotonic() + 1
    while len(process_owner.processes) < 2 and time.monotonic() < deadline:
        time.sleep(0.005)
    assert len(process_owner.processes) == 2

    report = shell.shutdown(grace_seconds=1)
    for worker in workers:
        worker.join(timeout=1)

    assert len(termination_calls) == 2
    assert all(process.killed for process in process_owner.processes)
    assert report.pending_count == 0
    assert len(results) == 2


def test_service_has_no_dynamic_host_or_compatibility_facade() -> None:
    source_path = Path(__file__).resolve().parents[1] / "agent_shell_service.py"
    source = source_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    assert "_host" not in source
    assert "_impl" not in source
    assert "getattr(" not in source
    assert "agent_gateway" not in source
    assert not any(isinstance(node, ast.FunctionDef) and node.name.startswith("execute_shell") for node in ast.walk(tree))


@pytest.mark.parametrize("decision", ["allow", "deny", "unavailable", "callback_error"])
def test_internal_auto_shell_uses_review_before_host_process(tmp_path: Path, decision: str) -> None:
    from backend.approval.review import review_auto_shell

    process_owner = FakeProcessOwner()
    gateway = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit", shell_process_ports=process_owner.ports())
    config = gateway.external_config.ensure_config()
    config.execution_mode = "auto"
    gateway.external_config.save_config(config)
    project = tmp_path / "Registered"
    project.mkdir()
    cwd = tmp_path / "Host"
    cwd.mkdir()
    gateway.shell.bind_project_path_guard(lambda: UnityPathGuard([str(project)], current_root=str(project)))
    command = 'Get-Content -LiteralPath "reference.txt"'
    reviews = []

    def review_request(prompt):
        assert not process_owner.processes
        assert gateway.approval_transactions.list_approvals() == []
        reviews.append(json.loads(prompt.splitlines()[-1]))
        if decision == "unavailable":
            raise TimeoutError("provider did not reply")
        return json.dumps({"decision": decision, "reason": "Target is outside the requested directory." if decision == "deny" else ""})

    def review(evidence):
        if decision == "callback_error":
            reviews.append(evidence)
            raise RuntimeError("private provider exception")
        return review_auto_shell(evidence, review_request)

    gateway.shell.bind_auto_reviewer(review)
    result = gateway.shell.execute(
        {"command": command, "cwd": str(cwd), "workspace_root": str(project), "projectRoot": str(project)},
        task_context={"objective": f"Read reference.txt under {cwd}"},
    )
    assert len(reviews) == 1
    assert reviews[0]["command"] == command
    assert reviews[0]["cwd"] == str(cwd)
    assert reviews[0]["workspaceRoot"] == str(project)
    assert reviews[0]["userObjective"] == f"Read reference.txt under {cwd}"
    if decision == "allow":
        assert result["status"] == "executed" and len(process_owner.processes) == 1
        assert gateway.approval_transactions.list_approvals() == []
    else:
        assert result["status"] == "pending_approval" and not process_owner.processes
        approval = gateway.approval_transactions.list_approvals()[0]
        assert approval["id"] == result["approval_id"]
        assert approval["status"] == "pending"
        if decision == "deny":
            assert "Target is outside the requested directory." in approval["reason"]
        else:
            assert "review could not complete" in approval["reason"]
            assert "private provider exception" not in approval["reason"]
        assert gateway.approval_transactions.approve(approval["id"])["ok"]
        applied = gateway.shell.execute_approved({"approval_id": approval["id"]})
        assert applied["status"] == "pending", applied
        assert applied["outcome"]["status"] == "pending"
        assert len(process_owner.processes) == 1
        assert len(reviews) == 1


def test_auto_host_write_without_reviewer_requires_exact_manual_approval(tmp_path):
    processes = FakeProcessOwner()
    gateway = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit", shell_process_ports=processes.ports())
    config = gateway.external_config.ensure_config()
    config.execution_mode = "auto"
    gateway.external_config.save_config(config)
    command = "Set-Content note.txt hello"
    result = gateway.shell.execute(
        {"command": command, "cwd": str(tmp_path)},
        task_context={"schema": "vrcforge.agent_task_loop.v1", "objective": command,
                      "projectRoot": str(tmp_path / "SeparateProject")},
    )
    assert result["status"] == "pending_approval" and not processes.processes
    approval = result["approval"]
    assert approval["arguments"]["command"] == command
    assert approval["requiresExplicitApproval"]
    assert gateway.approval_transactions.approve(approval["id"])["ok"]
    applied = gateway.shell.execute_approved({"approval_id": approval["id"]})
    assert applied["approval"]["status"] == "applied", applied
    assert gateway.shell.execute_approved({"approval_id": approval["id"]}) == applied
    assert len(processes.processes) == 1


def test_gateway_composes_shell_owner_and_consumes_the_approved_invocation_once(
    tmp_path: Path,
) -> None:
    from backend.approval.review import ShellAutoReview

    process_owner = FakeProcessOwner()
    gateway = AgentGateway(
        tmp_path / "agent_gateway.json",
        tmp_path / "audit",
        shell_process_ports=process_owner.ports(),
    )
    assert gateway.shell.active_process_count == 0

    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "auto"
    gateway.external_config.save_config(config)
    project = tmp_path / "UnityProject"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True, exist_ok=True)
    (project / "ProjectSettings" / "ProjectVersion.txt").write_text(
        "m_EditorVersion: 2022.3",
        encoding="utf-8",
    )
    target = project / "Assets" / "file.txt"
    target.write_text("fixture", encoding="utf-8")

    reviewed = []
    gateway.shell.bind_auto_reviewer(lambda evidence: reviewed.append(evidence) or ShellAutoReview("allow"))
    pending = gateway.shell.execute(
        {
            "command": "Remove-Item Assets/file.txt",
            "workspace_root": str(project),
            "cwd": str(project),
            "projectRoot": str(project),
            "session_id": "session-1",
            "turn_id": "turn-1",
        },
        task_context={"objective": "Remove Assets/file.txt from the selected project."},
    )
    assert len(reviewed) == 1
    assert reviewed[0]["protectedProject"] == str(project)
    assert pending["status"] == "pending_approval"
    approval = pending["approval"]
    assert approval["requiresExplicitApproval"] is True
    arguments = approval["arguments"]
    assert arguments["command"] == "Remove-Item Assets/file.txt"
    assert arguments["cwd"] == arguments["projectRoot"] == str(project)
    assert not process_owner.processes and target.exists()

    approval_id = pending["approval_id"]
    assert gateway.approval_transactions.approve(approval_id)["ok"] is True
    applied = gateway.shell.execute_approved({"approval_id": approval_id, "command": "Get-ChildItem"})
    assert applied["approval"]["status"] == "applied", applied.get("error")
    assert not target.exists()

    restarted = AgentGateway(
        tmp_path / "agent_gateway.json",
        tmp_path / "audit",
        shell_process_ports=FakeProcessOwner().ports(),
    )
    with pytest.raises(AgentGatewayError, match="Approval was not found") as missing:
        restarted.shell.execute_approved({"approval_id": approval_id})
    assert missing.value.status_code == 404

    report = gateway.shell.shutdown()
    assert report.pending_count == 0
    with pytest.raises(AgentGatewayError, match="shutting down") as stopped:
        gateway.shell.execute({"command": "Get-ChildItem", "workspace_root": str(tmp_path)})
    assert stopped.value.status_code == 503
    gateway.shell.start()
    resumed = gateway.shell.execute({"command": "Get-ChildItem", "workspace_root": str(tmp_path)})
    assert resumed["status"] == "executed"


def test_manual_shell_card_grants_one_project_and_structured_prefix(tmp_path, monkeypatch):
    import asyncio
    from backend.host import composition
    from agent_task_loop import TASK_LOOP_SCHEMA
    from dashboard_api_models import AgentApprovalScopeRequest

    if not shutil.which(agent_shell_service.resolve_powershell_executable()):
        pytest.skip("PowerShell parser is required for Shell prefix approval")
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    decisions = replace(
        composition.APPROVAL_DECISIONS, transactions=gateway.approval_transactions,
        goals=gateway.goal, desktop=gateway.desktop, shell=gateway.shell, continuations=gateway.continuations,
    )
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "approval"
    gateway.external_config.save_config(config)
    applied = []

    def apply(_service, params, *, automatic_mode=""):
        pending = gateway.approval_transactions.get_trusted_task_context(params["approval_id"])
        applied.append(pending)
        if len(applied) == 3:
            return {"status": "running", "sessionId": "owned-shell", "pollTarget": "owned-shell"}
        return {"status": "done", "result": {"ok": True}}

    monkeypatch.setattr(type(gateway.approval_transactions), "apply_approved", apply)
    project = tmp_path / "UnityProject"
    other = tmp_path / "OtherProject"
    for root in (project, other):
        for marker in ("Assets", "Packages", "ProjectSettings"):
            (root / marker).mkdir(parents=True)
        (root / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 2022.3", encoding="utf-8")
        (root / "Packages" / "manifest.json").write_text("{}", encoding="utf-8")

    def propose(command, turn, root=project, interactive=True):
        return gateway.shell.execute({"command": command, "cwd": str(root), "workspace_root": str(root),
            "projectRoot": str(root), "session_id": "session", "turn_id": turn},
            task_context={"schema": TASK_LOOP_SCHEMA, "taskId": turn, "sessionId": "session", "turnId": turn,
              "objective": "Edit an isolated fixture", "projectRoot": str(root), "exposureLayer": "execution",
              "_interactiveApprovalRules": interactive})

    parse_calls = 0
    real_parse = agent_shell_service.parse_powershell

    def count_parse(*args, **kwargs):
        nonlocal parse_calls
        parse_calls += 1
        return real_parse(*args, **kwargs)

    monkeypatch.setattr(agent_shell_service, "parse_powershell", count_parse)
    command = "Set-Content -LiteralPath Assets/sample.txt -Value first"
    first = propose(command, "once")
    assert parse_calls == 0
    assert first["status"] == "pending_approval"
    assert first["approval"]["allowFutureEligible"] is True
    assert len(applied) == 0
    once = AgentApprovalScopeRequest(expectedProjectRoot=str(project), globalOnly=False)
    asyncio.run(decisions.approve(first["approval_id"], once))
    assert len(applied) == 1
    assert not gateway.external_config.ensure_config().project_category_allow_rules

    remembered = propose(command, "remember")
    assert parse_calls == 0
    assert remembered["status"] == "pending_approval"
    future = AgentApprovalScopeRequest(expectedProjectRoot=str(project), globalOnly=False, allowFutureCategory=True)
    asyncio.run(decisions.approve(remembered["approval_id"], future))
    assert len(applied) == 2
    saved_rules = gateway.external_config.ensure_config().project_category_allow_rules
    assert len(saved_rules) == 1
    assert isinstance(saved_rules[0]["prefix"], list)
    assert saved_rules[0]["prefix"][3:] == ["set-content", "-LiteralPath", "Assets/sample.txt", "-Value", "first"]
    matched = propose(command + " -Force", "same")
    assert parse_calls == 0
    assert matched["scopedRuleAutoApproved"] is True
    assert (matched["status"], matched["sessionId"], matched["pollTarget"]) == (
        "running", "owned-shell", "owned-shell",
    )
    assert len(applied) == 3

    for sample in (
        propose(command + "ly", "different-token"),
        propose(command, "different-project", other),
        propose(command, "unattended", interactive=False),
        propose(command + "; Write-Output fixture", "multiple"),
    ):
        assert sample["status"] == "pending_approval"
        assert not sample.get("scopedRuleAutoApproved")
    assert parse_calls == 1
    assert len(applied) == 3


def test_shell_owner_wiring_has_no_gateway_compatibility_surface() -> None:
    from backend.host import gateway as gateway_host

    root = Path(__file__).resolve().parents[1]
    gateway_source = (root / "backend/host/gateway.py").read_text(encoding="utf-8")
    dashboard_source = (root / "backend/host/composition.py").read_text(encoding="utf-8")
    lifecycle_source = (root / "backend/host/lifecycle.py").read_text(encoding="utf-8")
    approval_source = (root / "backend/approval/transactions.py").read_text(encoding="utf-8")

    for method_name in (
        "classify_shell",
        "execute_shell",
        "execute_approved_shell",
        "execute_shell_payload",
        "_run_shell_command",
    ):
        assert f"def {method_name}(" not in gateway_source
    assert "shell=AGENT_GATEWAY.shell," in dashboard_source
    assert "runtime.shell.start()" in lifecycle_source
    assert "asyncio.to_thread(runtime.shell.shutdown)" in lifecycle_source
    assert "AGENT_GATEWAY.shell.execute_payload" in dashboard_source
    assert "self._ports.shell_execute_payload" in approval_source
    assert "self.shell." not in approval_source
    assert "self._ports.shell_manual_approval_reason" in approval_source
    for legacy_global in (
        "summarize_shell_result",
        "normalize_filesystem_path",
        "tokenize_command",
        "strip_quotes",
        "is_path_within",
        "looks_like_absolute_path",
    ):
        assert not hasattr(gateway_host, legacy_global)
