"""Typed Shell policy, approval binding, and supervised process lifecycle."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from backend.diagnostics.dispatch_timing import included_cost
from agent_command_safety import (
    is_path_within,
    looks_like_absolute_path,
    strip_quotes,
    tokenize_command,
)
from agent_shell_deny import destructive_shell_denial, irreversible_shell_reason
from agent_shell_powershell import parse_powershell
from backend.desktop.powershell_parser import ParserWorker
from backend.desktop.shell_cross_project import COPY_COMMANDS, checkpoint_copy_segments
from backend.desktop.powershell_readonly import args_are_read_only as _ps_args_are_read_only
from agent_unity_path_guard import normalize_path, path_is_within as lexical_path_is_within
from backend.approval.review import ShellAutoReview, project_review, request_evidence, shell_assignment_scope
from backend.providers.errors import RuntimePlannerProviderCancelledError
from backend.desktop.shell_policy_receipts import ShellDenial, parser_failure, receipt_text, requested_policy_denial
from backend.diagnostics.tool_receipt import diagnostic_receipt
from tool_failure_guidance import instruction as next_instruction
from backend.desktop.agent_shell_process_supervisor import (
    ManagedShellProcess,
    ShellProcessSupervisor,
    ShellSessionError,
    ShellSessionPorts,
    build_shell_environment,
    default_shell_session_ports,
    normalize_shell_environment_overrides,
    shell_control_input_text,
    uses_shell_session,
    shell_failure_guidance,
)


SHELL_RUNNER_NATIVE = "native-win-process"
SHELL_RUNNER_POWERSHELL = "powershell-fallback"
SHELL_INLINE_LIMIT = 4000
_STAGED_IMPORT = (
    "For asset changes, prepare the package in a staging directory outside all Unity projects, "
    "preview its exact packagePath with vrcforge_plan_outfit_import, then request "
    "vrcforge_import_outfit_package for that project with approval and checkpoint."
)
# Match the process transport's UTF-8 decoder without changing file decoding.
_POWERSHELL_UTF8_PREFIX = "$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false);\n"
# PowerShell -Command otherwise maps a failing native exit code to 1.
_POWERSHELL_EXIT = "\nif ($?) { exit 0 }; if ($LASTEXITCODE -is [int] -and $LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; exit 1"
SHELL_NATIVE_BLOCK_PATTERN = re.compile(r"[|;&<>^`$%(){}\[\]#]|@\"|@'")
UNITY_PROJECT_MARKERS = ("Assets", "Packages", "ProjectSettings")
_POWERSHELL_EXECUTABLE_CACHE: str | None = None


class AgentShellError(RuntimeError):
    def __init__(self, detail: str, status_code: int = 400) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


class ShellProcess(Protocol):
    pid: int
    returncode: int | None

    def poll(self) -> int | None: ...

    def communicate(self, *, timeout: float | None = None) -> tuple[str, str]: ...

    def kill(self) -> None: ...


@dataclass(frozen=True, slots=True)
class ShellApprovalRequest:
    agent_name: str
    target_tool: str
    arguments: dict[str, Any]
    reason: str
    preview: dict[str, Any]
    risk_level: str
    user_constraints: Any
    requires_explicit_approval: bool
    explicit_approval_reason: str
    goal_delivery_id: str
    task_context: dict[str, Any] | None = None
    saved_rule_scope: tuple[str, ...] | list[str] = ()


@dataclass(frozen=True, slots=True)
class ShellApprovalPorts:
    """Approval owner operations; pending lookup is shell-only by contract."""

    find_pending_shell: Callable[[str, str], dict[str, Any] | None]
    create: Callable[[ShellApprovalRequest], dict[str, Any]]
    update_metadata: Callable[[str, dict[str, Any]], None]
    find: Callable[[str], dict[str, Any] | None]
    apply: Callable[[str], dict[str, Any]]
    auto_enabled: Callable[[], bool]
    auto_execute: Callable[[dict[str, Any]], dict[str, Any] | None]
    execution_mode: Callable[[], str]
    read_user_constraints: Callable[[], Any]
    redact: Callable[[dict[str, Any]], dict[str, Any]]
    apply_saved_scope: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None


@dataclass(frozen=True, slots=True)
class ShellProcessPorts:
    spawn: Callable[..., ShellProcess]
    terminate_tree: Callable[[ShellProcess], None]
    environment: Callable[[], dict[str, str]]
    monotonic: Callable[[], float]
    utc_now: Callable[[], str]
    sleep: Callable[[float], None]


@dataclass(frozen=True, slots=True)
class AgentShellPorts:
    """Shell owner ports; scan invalidation uses empty project for unknown scope.

    Each attempted spawn pairs starting/finished notifications. The parent
    expires all snapshots at both boundaries and keeps mutation pending between
    them, including while a background session has yielded to its caller.
    """

    approvals: ShellApprovalPorts
    append_audit: Callable[[dict[str, Any]], None]
    permission_audit_context: Callable[[], dict[str, Any]]
    cancellation_requested: Callable[[str, str, str], bool]
    default_workspace_root: Callable[[], Path]
    checkpoint_paths: Callable[[], tuple[Path, ...]]
    is_unity_project_root: Callable[[Path], bool]
    error_factory: Callable[[str, int], Exception] = lambda detail, status: AgentShellError(
        detail,
        status,
    )
    session_finished: Callable[[dict[str, Any]], None] = lambda _event: None
    invalidate_scan_results: Callable[[str, str], None] = lambda _project, _reason: None


@dataclass(frozen=True, slots=True)
class ShellShutdownReport:
    snapshot_count: int
    terminated_count: int
    pending_count: int


def default_shell_process_ports() -> ShellProcessPorts:
    return ShellProcessPorts(
        spawn=subprocess.Popen,
        terminate_tree=kill_process_tree,
        environment=lambda: os.environ.copy(),
        monotonic=time.monotonic,
        utc_now=utc_now_iso,
        sleep=time.sleep,
    )


def _user_requested_irreversible(params: Mapping[str, Any]) -> tuple[bool, str]:
    raw_flag = params.get("userRequestedIrreversible")
    if raw_flag is None:
        raw_flag = params.get("user_requested_irreversible")
    raw_basis = params.get("userRequestBasis")
    if raw_basis is None:
        raw_basis = params.get("user_request_basis")
    basis = str(raw_basis or "").strip()
    return raw_flag is True and bool(basis), basis


class AgentShellService:
    """One owner for Shell classification, approval payloads, and child processes."""

    def __init__(
        self,
        ports: AgentShellPorts,
        *,
        process_ports: ShellProcessPorts | None = None,
        session_ports: ShellSessionPorts | None = None,
    ) -> None:
        self._ports = ports
        self._parser = ParserWorker()
        self._process = process_ports or default_shell_process_ports()
        self._lifecycle_lock = threading.RLock()
        self._active_processes: dict[int, ShellProcess] = {}
        self._process_admissions: dict[int, int] = {}
        self._admitted_workers: set[int] = set()
        self._next_admission_id = 0
        self._thread_admission = threading.local()
        self._accepting = True
        owned_session_ports = session_ports or default_shell_session_ports()
        self._sessions = ShellProcessSupervisor(
            replace(
                owned_session_ports,
                spawn_pipe=lambda argv, cwd, env: self._spawn_session_process(
                    owned_session_ports.spawn_pipe, argv, cwd, env
                ),
                spawn_pty=lambda argv, cwd, env: self._spawn_session_process(
                    owned_session_ports.spawn_pty, argv, cwd, env
                ),
                spawn_transaction_pipe=(
                    lambda argv, cwd, env: self._spawn_session_process(
                        owned_session_ports.spawn_transaction_pipe, argv, cwd, env
                    )
                ) if owned_session_ports.spawn_transaction_pipe is not None else None,
            )
        )
        self._session_input_buffers: dict[str, str] = {}
        self._project_path_guard: Callable[[], Any] | None = None
        self._auto_reviewer: Callable[[dict[str, Any]], ShellAutoReview] | None = None

    def _spawn_session_process(
        self,
        spawn: Callable[[list[str], Path, dict[str, str]], ManagedShellProcess],
        argv: list[str],
        cwd: Path,
        environment: dict[str, str],
    ) -> ManagedShellProcess:
        self._ports.invalidate_scan_results("", "shell:starting")
        self._thread_admission.scan_spawn_attempted = True
        return spawn(argv, cwd, environment)

    def bind_session_finished(self, finished: Callable[[dict[str, Any]], None]) -> None:
        self._ports = replace(self._ports, session_finished=finished)

    def bind_project_path_guard(self, provider: Callable[[], Any]) -> None:
        """Bind the cooperative registered-project guard used by shared Shell."""

        self._project_path_guard = provider

    def bind_auto_reviewer(self, reviewer: Callable[[dict[str, Any]], ShellAutoReview]) -> None:
        self._auto_reviewer = reviewer

    @property
    def active_process_count(self) -> int:
        with self._lifecycle_lock:
            return len(self._active_processes)

    @property
    def default_workspace_root(self) -> Path:
        return self._ports.default_workspace_root().resolve()

    def start(self) -> None:
        with self._lifecycle_lock:
            if not self._accepting:
                self._parser = ParserWorker()
            self._accepting = True
        self._sessions.start()

    def shutdown(self, *, grace_seconds: float = 5.0) -> ShellShutdownReport:
        with self._lifecycle_lock:
            self._accepting = False
            snapshot_count = self._pending_owner_count_locked()
            parser = self._parser
        parser.close()
        deadline = self._process.monotonic() + max(0.0, min(float(grace_seconds), 30.0))
        attempted: set[int] = set()
        terminated = 0
        while True:
            with self._lifecycle_lock:
                active = tuple(self._active_processes.values())
                pending_count = self._pending_owner_count_locked()
            if pending_count == 0:
                break
            for process in active:
                if process.pid in attempted:
                    continue
                attempted.add(process.pid)
                try:
                    if self._request_shutdown_termination(process):
                        terminated += 1
                except BaseException:
                    # One malformed process port must not strand the other owned children.
                    continue
            with self._lifecycle_lock:
                pending_count = self._pending_owner_count_locked()
            if pending_count == 0 or self._process.monotonic() >= deadline:
                break
            self._process.sleep(0.01)
        session_snapshot, session_terminated, session_pending = self._sessions.shutdown(
            grace_seconds=grace_seconds
        )
        return ShellShutdownReport(
            snapshot_count=snapshot_count + session_snapshot,
            terminated_count=terminated + session_terminated,
            pending_count=pending_count + session_pending,
        )

    def _pending_owner_count_locked(self) -> int:
        active_admissions = set(self._process_admissions.values())
        admitted_without_process = self._admitted_workers.difference(active_admissions)
        return len(self._active_processes) + len(admitted_without_process)

    def _request_shutdown_termination(self, process: ShellProcess) -> bool:
        try:
            if process.poll() is not None:
                return False
        except BaseException:
            pass
        try:
            self._process.terminate_tree(process)
            return True
        except BaseException:
            try:
                process.kill()
                return True
            except BaseException:
                return False

    def classify(
        self,
        params: dict[str, Any] | str,
        *,
        unity_project_access: bool = False,
        bound_project_root: str | Path | None = None,
        task_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if isinstance(params, str):
            params = {"command": params}
        command = str(params.get("command") or "").strip()
        workspace_root = self._resolve_workspace_root(params)
        cwd = self._resolve_cwd(params, workspace_root)
        if bound_project_root and not unity_project_access:
            unity_project_access = is_path_within(cwd, Path(bound_project_root).expanduser())

        def rejected(denial: ShellDenial) -> dict[str, Any]:
            receipt = denial.receipt(command, cwd)
            result = self._classification(receipt_text(receipt["facts"]["command"]), cwd, workspace_root, "reject",
                                          [receipt_text(receipt["decision"]["reason"])],
                                          instruction=receipt_text(receipt["decision"]["next"]))
            result.update(receipt)
            return result

        policy_denial = requested_policy_denial(params)
        if policy_denial:
            return rejected(policy_denial)

        if not command:
            return rejected(ShellDenial("shell_empty_command", "Command is empty.",
                                        "Supply a nonempty command for the requested operation."))

        tokens = tokenize_command(command)
        # shlex extracts simple argv; it does not define the PowerShell grammar.
        # Delegate PowerShell expressions, compound commands and file bodies
        # to the actual parser before applying path policy.
        full_auto = self._ports.approvals.execution_mode() == "roslyn_full_auto"
        native_segments = None
        command_segments = [tokens]
        syntax = None
        if (not tokens or len(command) > SHELL_INLINE_LIMIT or "\n" in command or "\r" in command
                or SHELL_NATIVE_BLOCK_PATTERN.search(command)
                or (full_auto and tokens[0].casefold() in COPY_COMMANDS)):
            try:
                with included_cost("powershellParse"):
                    ids = _cancel_ids(params)
                    syntax = parse_powershell(
                        resolve_powershell_executable(), command, cwd, resolve_paths=unity_project_access,
                        worker=self._parser, cancelled=lambda: any(ids) and self._ports.cancellation_requested(*ids),
                    )
            except (OSError, subprocess.SubprocessError, ValueError) as exc:
                return rejected(parser_failure(exc, cwd))
            if syntax.error:
                return rejected(ShellDenial("shell_syntax_error", f"PowerShell syntax error: {syntax.error}",
                                            "Correct the reported PowerShell syntax and retry.",
                                            {"parserError": syntax.error}))
            native_segments = syntax.commands
            command_segments = syntax.expanded_commands if syntax.expanded_commands is not None else syntax.commands
        requested_project_value = str(
            params.get("projectRoot")
            or params.get("project_root")
            or params.get("projectPath")
            or params.get("project_path")
            or ""
        ).strip()
        guard = None
        if self._project_path_guard is not None:
            try:
                guard = self._project_path_guard()
            except Exception as exc:  # noqa: BLE001 - path policy errors fail closed.
                return rejected(ShellDenial("shell_project_guard_unavailable", f"Registered Unity project path guard failed: {exc}",
                                            "Restore the selected project's path guard and retry.",
                                            {"exception": {"type": type(exc).__name__, "message": str(exc)}}))
        project_value = bound_project_root or (guard.current_root if unity_project_access and guard is not None else "")
        if guard is None and not project_value:
            project_value = requested_project_value
        try:
            project = Path(project_value).expanduser().resolve() if project_value else None
        except (OSError, RuntimeError, ValueError) as exc:
            return rejected(ShellDenial("shell_project_root_invalid", "The active Unity project root is invalid.",
                                        "Select an existing Unity project root.", {"projectRoot": str(project_value),
                                        "exception": {"type": type(exc).__name__, "message": str(exc)}}))
        if project is not None and not self._ports.is_unity_project_root(project):
            return rejected(ShellDenial("shell_project_root_invalid", "The active Unity project root is not valid.",
                                        "Select an existing Unity project root.", {"projectRoot": str(project)}))
        environment = self._environment_overrides(params)
        discovered = self._referenced_unity_projects(cwd, command_segments, command, environment)
        referenced = set(discovered) if full_auto or project is not None or guard is None else set()
        if guard is not None:
            referenced.update(guard.shell_project_roots(command, cwd=cwd))
        current = normalize_path(project)
        cwd_requested = workspace_root / str(params.get("cwd") or "")
        linked_cwd = bool(project and lexical_path_is_within(cwd_requested, project) and not is_path_within(cwd, project))
        crossed = bool(referenced - {current}) if guard is not None or project is not None else len(referenced) > 1
        mismatched_selector = bool(requested_project_value and normalize_path(requested_project_value) != current)
        git_argv = self._read_only_git_argv(command, environment)
        irreversible_reason = irreversible_shell_reason(command, segments=native_segments)
        powershell_execution = native_shell_argv(command) is None
        read_pipeline = syntax is not None and syntax.read_pipeline
        read_pipeline_ok = syntax is None or read_pipeline
        reads = [
            self._args_are_read_only(words, environment, powershell_execution=powershell_execution,
                                     read_pipeline=read_pipeline_ok)
            for words in command_segments
        ]
        read_only = not irreversible_reason and (bool(git_argv) or (read_pipeline_ok and bool(reads) and all(reads)))
        blocked = linked_cwd or (mismatched_selector and (unity_project_access or project is not None))
        outside = (crossed or (unity_project_access and current not in referenced)) and not (full_auto and read_only)
        if outside and full_auto and not blocked and powershell_execution and read_pipeline and not irreversible_reason:
            native_segments = checkpoint_copy_segments(
                command_segments, reads, syntax.copy_paths, cwd,
                project if current in referenced and (bound_project_root or guard) else None,
                self._find_unity_project_root,
            )
            outside = native_segments is None
        if blocked or outside:
            instruction = ("Unity writes require a bound project and verifiable write scope." if full_auto else
                           "Select the Unity project for this session if the intended target is elsewhere. "
                           "For inspection, use the selected project's scoped tools. " + _STAGED_IMPORT)
            if full_auto and not blocked and syntax and syntax.copy_issue:
                reason = f"Cross-project Shell could not verify {syntax.copy_issue} within the permitted scope."
            elif referenced and all(lexical_path_is_within(cwd, root) for root in referenced):
                reason = "The effective Shell cwd is inside a Unity project outside the current scope."
            else:
                reason = "The command references a Unity project outside the current scope."
            result = rejected(ShellDenial("shell_project_scope_mismatch", reason, instruction,
                                          {"boundProjectRoot": str(project or ""), "requestedProjectRoot": requested_project_value,
                                           "referencedProjectRoots": sorted(referenced), "linkedWorkingDirectory": linked_cwd}))
            result["recovery"] = {"likelyCauses": [reason], "nextActions": [instruction]}
            return result
        if not cwd.is_dir():
            return rejected(ShellDenial("shell_working_directory_unavailable", f"Working directory is unavailable: {cwd}",
                                        "Choose an existing accessible working directory.", {"cwdIsDirectory": False}))
        protected_project = project if current in referenced or (guard is None and project is not None) else None
        if guard is None and project is None and len(discovered) == 1:
            protected_project = next(iter(discovered.values()))
        warning_items: list[dict] = []
        write_targets = set() if task_context else None
        denial = destructive_shell_denial(
            command, cwd, workspace_root, guard.registered_roots if guard is not None else (),
            self._find_unity_project_root, segments=native_segments, transaction_root=protected_project,
            checkpoint_paths=self._ports.checkpoint_paths(),
            environment=environment, meta_warnings=warning_items, write_targets=write_targets,
        )
        warnings = [item["message"] for item in warning_items]
        if denial:
            if warning_items:
                denial.facts["exceptionItems"] = warning_items
            classification = rejected(denial)
            classification["why"] = f"Shell's destructive-command policy blocked this operation. {classification['why']}"
            classification["errorCode"] = "shell_destructive_command_blocked"
            if warnings:
                classification["metaWarnings"] = warnings
            return classification
        risk = "high" if (protected_project is not None and not read_only) or bool(irreversible_reason) else "low"
        reasons = (
            [irreversible_reason]
            if irreversible_reason
            else [
                "Host shell execution outside a protected Unity project." if protected_project is None else
                "Read-only Unity project inspection command." if read_only else "Command may modify the bound Unity project."
            ]
        )
        result = self._classification(
            command,
            cwd,
            workspace_root,
            risk,
            reasons,
            project_root=protected_project,
            read_only=read_only,
            planned_runner=SHELL_RUNNER_NATIVE if git_argv else None,
        )
        if irreversible_reason:
            user_requested, user_request_basis = _user_requested_irreversible(params)
            result["irreversible"] = True
            result["irreversibleReason"] = irreversible_reason
            result["userRequestedIrreversible"] = user_requested
            if user_request_basis:
                result["userRequestBasis"] = user_request_basis
            result["requiresExplicitApproval"] = not user_requested
        if warnings:
            result["metaWarnings"] = warnings
            result.update(diagnostic_receipt(facts={"exceptionItems": warning_items},
                                             decision={"status": "warning", "rule": "shell_asset_meta_warning"}))
        if git_argv:
            result["gitReadOnlyArgv"] = git_argv
        if task_context and protected_project and not read_only and not irreversible_reason and not params.get("env"):
            result["assignmentScope"] = shell_assignment_scope(task_context, result, command_segments, write_targets)
        return result

    def execute(
        self,
        params: dict[str, Any],
        agent_name: str = "desktop-agent",
        *,
        task_context: dict[str, Any] | None = None,
        assignment_review=None,
        unity_project_access: bool = False,
        poll_on_yield: bool = False,
        bound_project_root: str | Path | None = None,
    ) -> dict[str, Any]:
        with self._execution_admission() as admission_id:
            classification = self.classify(
                params,
                unity_project_access=unity_project_access,
                bound_project_root=bound_project_root,
                task_context=task_context,
            )
            command = classification["command"]
            if classification["risk"] == "reject":
                self._ports.append_audit(
                    {
                        "event": "shell_rejected",
                        "classification": classification,
                        "agent": agent_name,
                        **self._ports.permission_audit_context(),
                    }
                )
                response = {
                    "ok": False,
                    "status": "rejected",
                    "toolRoutingStarted": False, "mutationStarted": False, "committed": False,
                    "classification": classification,
                    "error": "; ".join(classification["reasons"]),
                    **{key: classification[key] for key in ("what", "why", "next", "facts", "decision", "fullOutputPath", "archiveError")
                       if key in classification},
                }
                if classification.get("errorCode"):
                    response["errorCode"] = classification["errorCode"]
                recovery = classification.get("recovery")
                if isinstance(recovery, dict):
                    response["errorDetails"] = {
                        "error": {
                            "type": "permission",
                            "code": "unity_project_shell_scope",
                            "likelyCauses": list(recovery.get("likelyCauses") or [])[:3],
                            "nextActions": list(recovery.get("nextActions") or [])[:3],
                            "retryable": False,
                        }
                    }
                return response
            current_request = (task_context or {}).get("currentWriteRequest")
            mode = self._ports.approvals.execution_mode()
            assignment_scope = classification.pop("assignmentScope", "")
            if mode == "roslyn_full_auto" and current_request and assignment_scope == "outside":
                return self._request_shell_approval(
                    params, classification, agent_name, task_context,
                    review_manual_reason="The command introduces a new output location or executable outside the confirmed scope.",
                )
            scoped = None if classification.get("irreversible") else project_review(
                assignment_review, task_context, mode, classification["projectRoot"])
            if task_context is not None and (mode == "auto" or (
                mode == "roslyn_full_auto" and current_request and not classification["readOnly"]
                and not (assignment_scope == "covered" or scoped and scoped.covers(task_context))
            )):
                params = dict(params)
                environment_overrides = self._environment_overrides(params)
                if "env" in params:
                    params["env"] = environment_overrides
                evidence = {
                    "command": command,
                    "permissionMode": mode,
                    "cwd": classification["cwd"],
                    "workspaceRoot": classification["workspaceRoot"],
                    "protectedProject": classification["projectRoot"],
                    "runner": classification["plannedRunner"],
                    "environmentNames": list(environment_overrides),
                    "timeoutSeconds": self._timeout_seconds(params),
                    "background": bool(params.get("background")),
                    "pty": bool(params.get("pty")),
                    **request_evidence(task_context),
                }
                if scoped and scoped.scope(task_context):
                    evidence["canResumeAssignment"] = True
                review = ShellAutoReview("unavailable", "No independent reviewer is configured.")
                if self._auto_reviewer is not None:
                    try:
                        response = self._auto_reviewer(evidence)
                        if isinstance(response, ShellAutoReview):
                            review = response
                            if review.decision == "resume_task" and scoped and scoped.resume(task_context):
                                review = ShellAutoReview("allow")
                        else:
                            review = ShellAutoReview("unavailable", "The independent reviewer returned no decision.")
                    except RuntimePlannerProviderCancelledError:
                        raise
                    except Exception:
                        review = ShellAutoReview("unavailable", "The independent reviewer failed.")
                self._ports.append_audit({
                    "event": "shell_scope_checked" if mode == "roslyn_full_auto" else "shell_independent_auto_review",
                    "permissionMode": mode,
                    "agent": agent_name,
                    "cwd": classification["cwd"],
                    "reviewerDecision": review.decision,
                    "reason": review.reason,
                })
                if review.decision != "allow":
                    if mode == "auto" and review.decision != "deny":
                        return self._request_shell_approval(
                            params, classification, agent_name, task_context,
                            review_manual_reason=f"Automatic approval review could not complete: {review.reason}",
                        )
                    error = (f"The command did not pass the current task scope check: {review.reason}"
                             if mode == "roslyn_full_auto" else f"Automatic approval review rejected this shell command: {review.reason}")
                    if mode == "auto" and (classification["projectRoot"] or classification["readOnly"] or classification.get("irreversible")):
                        return self._request_shell_approval(
                            params, classification, agent_name, task_context, review_manual_reason=error,
                        )
                    next_step = next_instruction(
                        "Revise the request within the review decision and the user's authorized scope."
                    )
                    code = "shell_outside_task_scope" if mode == "roslyn_full_auto" else "shell_auto_review_denied"
                    receipt = ShellDenial(
                        code, error, next_step["instruction"],
                        {"reviewerDecision": review.decision, "reviewerReason": review.reason},
                    ).receipt(command, Path(classification["cwd"]))
                    error = receipt_text(receipt["decision"]["reason"])
                    return {
                        **receipt,
                        "ok": False,
                        "status": "rejected",
                        "classification": classification,
                        "error": error,
                        "what": "The command was rejected before execution.",
                        "why": error,
                        "next": next_step,
                        "toolRoutingStarted": False, "mutationStarted": False, "committed": False,
                        "errorDetails": {
                            "error": {
                                "type": "permission",
                                "code": code,
                                "likelyCauses": [error],
                                "nextActions": [next_step["instruction"]],
                                "retryable": False,
                            }
                        },
                    }

            if classification["risk"] == "high":
                return self._request_shell_approval(
                    params, classification, agent_name, task_context,
                    poll_on_yield=poll_on_yield and not bool(params.get("background")),
                )

            execution = self._execute_direct(
                params,
                classification,
                admission_id=admission_id,
                owner_id=self._session_owner(params, agent_name),
                task_context=task_context,
                poll_on_yield=poll_on_yield,
            )
            result = execution.get("result")
            if isinstance(result, dict):
                execution.update(shell_failure_guidance(result))
            self._ports.append_audit(
                {
                    "event": "shell_executed",
                    "agent": agent_name,
                    "classification": classification,
                    "result": summarize_shell_result(result) if isinstance(result, dict) else {
                        "status": execution.get("status"),
                        "sessionId": execution.get("sessionId"),
                    },
                    **self._ports.permission_audit_context(),
                }
            )
            execution["classification"] = classification
            return execution

    def process(self, params: dict[str, Any], agent_name: str = "desktop-agent") -> dict[str, Any]:
        try:
            owner_id = self._process_owner(params, agent_name)
            action = str(params.get("action") or "list").strip().lower().replace("-", "_")
            if action in {"write", "paste", "submit", "send_keys"}:
                with self._lifecycle_lock:
                    pending = self._guard_process_input(params, owner_id=owner_id)
                    result = self._sessions.control(params, owner_id=owner_id)
                    session_id = str(params.get("sessionId") or params.get("session_id") or "").strip()
                    if session_id:
                        self._session_input_buffers[session_id] = pending
                    return result
            result = self._sessions.control(params, owner_id=owner_id)
            if action == "remove":
                session_id = str(params.get("sessionId") or params.get("session_id") or "").strip()
                with self._lifecycle_lock:
                    self._session_input_buffers.pop(session_id, None)
            return result
        except ShellSessionError as exc:
            raise self._ports.error_factory(exc.detail, exc.status_code) from exc

    def cancel_owner(self, owner_id: str) -> list[str]:
        return self._sessions.kill_owner(owner_id)

    def stop_checkpoint(self, checkpoint_id: str) -> bool:
        return self._sessions.stop_checkpoint(checkpoint_id)

    def execute_approved(self, params: dict[str, Any]) -> dict[str, Any]:
        with self._execution_admission():
            approval_id = str(params.get("approval_id") or params.get("approvalId") or "").strip()
            if not approval_id:
                self._raise("approval_id is required.")
            approval = self._ports.approvals.find(approval_id)
            if not approval:
                self._raise(f"Approval was not found: {approval_id}", 404)
            if approval.get("targetTool") != "vrcforge_shell_execute":
                self._raise("Approval is not a shell execution approval.")
            return self._ports.approvals.apply(approval_id)

    def execute_payload(
        self,
        params: dict[str, Any],
        *,
        checkpoint_id: str = "",
        on_started: Callable[[str], None] | None = None,
        settle: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        task_context: dict[str, Any] | None = None,
        owner_id: str = "",
    ) -> dict[str, Any]:
        with self._execution_admission() as admission_id:
            return self._execute_payload(
                params, admission_id=admission_id, checkpoint_id=checkpoint_id,
                on_started=on_started, settle=settle, task_context=task_context,
                owner_id=owner_id,
            )

    def _execute_payload(
        self, params: dict[str, Any], *, admission_id: int, checkpoint_id: str,
        on_started: Callable[[str], None] | None,
        settle: Callable[[dict[str, Any]], dict[str, Any]] | None,
        task_context: dict[str, Any] | None,
        owner_id: str,
    ) -> dict[str, Any]:
        project_root_value = str(params.get("projectRoot") or params.get("project_root") or "").strip()
        project_root = str(Path(project_root_value).expanduser().resolve()) if project_root_value else ""
        if project_root and not self._ports.is_unity_project_root(Path(project_root)):
            self._raise("Stored shell approval Unity project root is no longer valid.")
        classification = self.classify(
            params, unity_project_access=bool(project_root), bound_project_root=project_root or None,
        )
        if classification.get("risk") == "reject":
            if classification["decision"]["rule"] == "shell_checkpoint_storage":
                self._raise(classification["decision"]["reason"], 409)
            receipt = {key: classification[key] for key in ("facts", "decision", "fullOutputPath", "archiveError")
                       if key in classification}
            self._raise("Approved shell command is no longer executable: " + json.dumps(receipt, ensure_ascii=False))
        if classification.get("projectRoot") != project_root:
            self._raise("Reclassified shell Unity project root does not match approval.")
        if (not project_root and not classification["readOnly"] and not classification.get("irreversible")
                and (params.get("classification_snapshot") or {}).get("readOnly") is not False):
            self._raise("The approved shell action did not authorize a host write.")
        if project_root and not classification["readOnly"] and (on_started is None or settle is None):
            self._raise("The approved project Shell write has no operation lifecycle owner.", 409)

        execution = self._execute_direct(
            params,
            classification,
            admission_id=admission_id,
            owner_id=owner_id or self._session_owner(params, "approved-shell"),
            task_context=task_context,
            poll_on_yield=vars(self._thread_admission).get("approved_poll_on_yield", False),
            checkpoint_id=checkpoint_id,
            on_started=on_started,
            settle=settle,
        )
        result = execution.get("result")
        if classification.get("irreversible"):
            reason = str(classification.get("irreversibleReason") or "").strip()
            notice = f"该操作不可撤回：{reason}" if reason else "该操作不可撤回。"
            target = result if isinstance(result, dict) else execution
            target["irreversible"] = True
            target["rollbackAvailable"] = False
            target["irreversibleNotice"] = notice
            target["userRequestedIrreversible"] = bool(classification.get("userRequestedIrreversible"))
            if classification.get("userRequestBasis"):
                target["userRequestBasis"] = str(classification["userRequestBasis"])
        if not project_root and classification.get("irreversible") and isinstance(result, dict):
            result.setdefault("status", "done" if result.get("ok") else "failed")
            if result.get("ok"):
                result.setdefault("persistenceState", "not_applicable")
        self._ports.append_audit(
            {
                "event": "shell_approved_executed",
                "sessionId": params.get("session_id") or params.get("sessionId") or "",
                "turnId": params.get("turn_id") or params.get("turnId") or "",
                "cwd": classification["cwd"],
                "workspaceRoot": classification["workspaceRoot"],
                "result": summarize_shell_result(result) if isinstance(result, dict) else {
                    "status": execution.get("status"),
                    "sessionId": execution.get("sessionId"),
                },
                **self._ports.permission_audit_context(),
            }
        )
        if isinstance(result, dict):
            result.update(shell_failure_guidance(result))
            return result
        return execution

    def _execute_direct(
        self,
        params: dict[str, Any],
        classification: dict[str, Any],
        *,
        admission_id: int,
        owner_id: str,
        task_context: dict[str, Any] | None,
        poll_on_yield: bool = False,
        checkpoint_id: str = "",
        on_started: Callable[[str], None] | None = None,
        settle: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        command = str(classification["command"])
        cwd = Path(classification["cwd"])
        timeout_seconds = self._timeout_seconds(params)
        env_overrides = self._environment_overrides(params)
        git_argv = classification.get("gitReadOnlyArgv")
        if settle is not None or uses_shell_session(params, timeout_seconds):
            environment = build_shell_environment(self._process.environment(), env_overrides)
            cancel_ids = _cancel_ids(params)
            completion_lock = threading.Lock()
            pending_completion: dict[str, Any] | None = None
            completion_owner = "undecided"
            scan_mutation_finished = False
            worker_state = vars(self._thread_admission)
            previous_spawn_attempt = worker_state.get("scan_spawn_attempted", False)
            worker_state["scan_spawn_attempted"] = False
            script_path = None
            script_owned_by_session = False

            def finish_scan_mutation() -> None:
                nonlocal scan_mutation_finished
                with completion_lock:
                    if scan_mutation_finished:
                        return
                    scan_mutation_finished = True
                self._ports.invalidate_scan_results("", "shell:finished")

            def persist_session(event: dict[str, Any]) -> dict[str, Any]:
                assert settle is not None
                try:
                    if classification.get("metaWarnings"):
                        event["result"]["metaWarnings"] = list(classification["metaWarnings"])
                    return settle(event)
                finally:
                    finish_scan_mutation()

            def session_finished(event: dict[str, Any]) -> None:
                nonlocal pending_completion
                result = event.get("result")
                if isinstance(result, dict):
                    result.update(shell_failure_guidance(result))
                if str(event.get("status") or "") != "termination_failed":
                    finish_scan_mutation()
                with completion_lock:
                    if completion_owner == "undecided":
                        pending_completion = dict(event)
                        return
                    deliver = completion_owner == "async"
                if deliver:
                    self._ports.session_finished(event)

            def cancel_requested() -> bool:
                return bool(
                    cancel_ids
                    and self._ports.cancellation_requested(
                        cancel_ids[0] if len(cancel_ids) > 0 else "",
                        cancel_ids[1] if len(cancel_ids) > 1 else "",
                        cancel_ids[2] if len(cancel_ids) > 2 else "",
                    )
                )

            try:
                if git_argv:
                    argv = git_argv
                else:
                    argv, script_path = self._prepare_process_argv(
                        command, project_root=classification["projectRoot"], interactive=bool(params.get("pty")),
                    )
                raw_yield = params.get("yieldMs", params.get("yield_ms", 10_000))
                execution = self._sessions.execute(
                    command=command,
                    argv=argv,
                    cwd=cwd,
                    environment=environment,
                    owner_id=owner_id,
                    background=bool(params.get("background")),
                    yield_ms=max(0, min(int(raw_yield if raw_yield is not None else 10_000), 60_000)),
                    timeout_seconds=timeout_seconds,
                    pty=bool(params.get("pty")),
                    cancel_requested=cancel_requested,
                    completion_context={
                        "runtimeSessionId": str(
                            params.get("session_id") or params.get("sessionId") or ""
                        ),
                        "turnId": str(params.get("turn_id") or params.get("turnId") or ""),
                        "clientTurnId": str(
                            params.get("client_turn_id") or params.get("clientTurnId") or ""
                        ),
                        **({} if poll_on_yield else {"taskSeed": dict(task_context or {})}),
                    },
                    on_finished=session_finished,
                    temporary_script=script_path,
                    checkpoint_id=checkpoint_id,
                    project_root=classification["projectRoot"] if settle is not None else "",
                    workspace_root=classification["workspaceRoot"],
                    on_started=on_started,
                    settle=persist_session if settle is not None else None,
                )
                script_owned_by_session = True
                with completion_lock:
                    running = execution.get("status") == "running"
                    completion_owner = "inline"
                    if running:
                        completion_owner = "poll" if poll_on_yield else "async"
                    buffered = pending_completion
                    pending_completion = None
                if running and buffered is not None:
                    # The process finished before the caller received the
                    # supervisor's provisional ``running`` payload.  Treat it
                    # as an inline terminal result: this keeps one owner, one
                    # provider loop, and prevents a terminal callback from
                    # racing ahead of the original HTTP response.
                    terminal_result = (
                        dict(buffered.get("result"))
                        if isinstance(buffered.get("result"), dict)
                        else {}
                    )
                    terminal_session = (
                        dict(execution.get("session"))
                        if isinstance(execution.get("session"), dict)
                        else {}
                    )
                    terminal_session.update(
                        {
                            "status": str(buffered.get("status") or "finished"),
                            "exitCode": buffered.get("exitCode"),
                            "timedOut": bool(buffered.get("timedOut")),
                            "cancelled": bool(buffered.get("cancelled")),
                            "terminationFailed": bool(buffered.get("terminationFailed")),
                            "finishedAt": buffered.get("finishedAt"),
                        }
                    )
                    execution = {
                        **execution,
                        "ok": bool(terminal_result.get("ok")),
                        "status": "executed",
                        "session": terminal_session,
                        "result": terminal_result,
                    }
                elif completion_owner == "poll":
                    execution["pollTarget"] = {"tool": "vrcforge_shell_process", "arguments": {
                        "action": "poll", "sessionId": execution["sessionId"]}}
                return execution
            except ShellSessionError as exc:
                if worker_state["scan_spawn_attempted"]:
                    finish_scan_mutation()
                self._raise(exc.detail, exc.status_code)
            except BaseException:
                if worker_state["scan_spawn_attempted"]:
                    finish_scan_mutation()
                raise
            finally:
                worker_state["scan_spawn_attempted"] = previous_spawn_attempt
                if script_path is not None and not script_owned_by_session:
                    script_path.unlink(missing_ok=True)
        result = self._run_command(
            command,
            cwd,
            admission_id=admission_id,
            timeout_seconds=timeout_seconds,
            cancel_ids=_cancel_ids(params),
            environment_overrides=env_overrides,
            project_root=classification["projectRoot"],
            **({"execution_argv": git_argv} if git_argv else {}),
        )
        return {"ok": result["ok"], "status": "executed", "result": result}

    @staticmethod
    def _session_owner(params: dict[str, Any], agent_name: str) -> str:
        return str(
            params.get("_trusted_owner_id")
            or params.get("_trustedOwnerId")
            or params.get("turn_id")
            or params.get("turnId")
            or params.get("client_turn_id")
            or params.get("clientTurnId")
            or params.get("session_id")
            or params.get("sessionId")
            or params.get("agent_id")
            or params.get("agentId")
            or agent_name
            or "local-user"
        )

    @staticmethod
    def _process_owner(params: dict[str, Any], agent_name: str) -> str:
        return str(
            params.get("_trusted_owner_id")
            or params.get("_trustedOwnerId")
            or params.get("runtime_session_id")
            or params.get("runtimeSessionId")
            or params.get("owner_session_id")
            or params.get("ownerSessionId")
            or params.get("agent_id")
            or params.get("agentId")
            or agent_name
            or "local-user"
        )

    def _guard_process_input(self, params: dict[str, Any], *, owner_id: str) -> str:
        action = str(params.get("action") or "list").strip().lower().replace("-", "_")
        if action not in {"write", "paste", "submit", "send_keys"}:
            return ""
        session_id = str(params.get("sessionId") or params.get("session_id") or "").strip()
        if not session_id:
            return ""
        context = self._sessions.control(
            {
                "action": "poll",
                "sessionId": session_id,
                "limit": 1,
                "controlToken": params.get("controlToken") or params.get("control_token") or "",
            },
            owner_id=owner_id,
        )
        session = context.get("session") or {}
        cwd = str(session.get("cwd") or self.default_workspace_root)
        project_root = str(session.get("projectRoot") or "")
        workspace_root = str(session.get("workspaceRoot") or cwd)
        if action == "write":
            text = str(params.get("data") if "data" in params else params.get("text") or "")
        elif action == "paste":
            text = str(params.get("text") or "")
        elif action == "submit":
            text = str(params.get("text") or "") + "\n"
        else:
            text = shell_control_input_text(params, pty=bool(session.get("pty")))
        combined = (self._session_input_buffers.get(session_id) or "") + text
        normalized = combined.replace("\r\n", "\n").replace("\r", "\n")
        lines = normalized.split("\n")
        candidates = lines[:-1]
        remainder = lines[-1][-16_384:]
        if remainder.strip():
            candidates.append(remainder)
        for command in candidates:
            if not command.strip():
                continue
            classification = self.classify(
                {
                    "command": command,
                    "cwd": cwd,
                    "workspace_root": workspace_root,
                    "projectRoot": project_root,
                },
                unity_project_access=bool(project_root),
                bound_project_root=project_root or None,
            )
            if classification.get("errorCode") == "shell_destructive_command_blocked":
                self._raise("; ".join(classification["reasons"]), 409)
            if classification.get("irreversible"):
                self._raise(
                    str(classification.get("irreversibleReason") or "Irreversible command requires separate confirmation (不可撤回)."),
                    409,
                )
            if classification.get("risk") == "reject" or (
                classification.get("risk") == "high"
                and (not project_root or classification.get("projectRoot") != project_root)
            ):
                self._raise(
                    "Shell process input may target a Unity project. Run it as a new Shell command so approval, checkpoint, and rollback can be applied.",
                    409,
                )
        return remainder

    def _timeout_seconds(self, params: dict[str, Any]) -> int:
        raw = params.get("timeout_seconds")
        if raw is None:
            raw = params.get("timeoutSeconds")
        if raw is None:
            raw = params.get("timeout")
        if raw is None or raw == "":
            return 120
        value = int(raw)
        if value < 0 or value > 86_400:
            self._raise("timeout must be between 0 and 86400 seconds.")
        return value

    def _environment_overrides(self, params: dict[str, Any]) -> dict[str, str]:
        try:
            return normalize_shell_environment_overrides(params.get("env"))
        except ShellSessionError as exc:
            self._raise(exc.detail, exc.status_code)

    @staticmethod
    def _command_argv(command: str, *, interactive: bool = False) -> list[str]:
        native_argv = native_shell_argv(command)
        if native_argv is not None:
            return native_argv
        argv = [
            resolve_powershell_executable(),
            "-NoLogo",
            "-NoProfile",
        ]
        if not interactive:
            argv.append("-NonInteractive")
        return [*argv, "-Command", _POWERSHELL_UTF8_PREFIX + command + _POWERSHELL_EXIT]

    def _prepare_process_argv(
        self, command: str, *, project_root: str, interactive: bool = False,
    ) -> tuple[list[str], Path | None]:
        if len(command) <= SHELL_INLINE_LIMIT:
            return self._command_argv(command, interactive=interactive), None
        # Only materialize the already-reviewed command at the actual spawn.
        # The approved body and cwd remain the binding, not a mutable user file.
        directory = Path(tempfile.gettempdir()).resolve()
        guard = self._project_path_guard() if self._project_path_guard else None
        if ((project_root and is_path_within(directory, Path(project_root)))
                or self._find_unity_project_root(directory)
                or (guard and not guard.is_write_allowed(directory))):
            self._raise("The host temporary directory must be outside Unity projects for a long Shell script.")
        script = tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8-sig", newline="", dir=directory, prefix="vrcforge-", suffix=".ps1", delete=False,
        )
        path = Path(script.name)
        try:
            with script:
                script.write(command + _POWERSHELL_EXIT)
            argv = [resolve_powershell_executable(), "-NoLogo", "-NoProfile"]
            if not interactive:
                argv.append("-NonInteractive")
            return [*argv, "-File", str(path)], path
        except BaseException:
            path.unlink(missing_ok=True)
            raise

    def _raise(self, detail: str, status_code: int = 400) -> None:
        raise self._ports.error_factory(detail, status_code)

    def _resolve_workspace_root(self, params: dict[str, Any]) -> Path:
        raw = str(params.get("workspace_root") or params.get("workspaceRoot") or "").strip()
        if raw:
            return Path(raw).expanduser().resolve()
        return self.default_workspace_root

    @staticmethod
    def _resolve_cwd(params: dict[str, Any], workspace_root: Path) -> Path:
        raw = str(params.get("cwd") or "").strip()
        if raw:
            return (workspace_root / Path(raw).expanduser()).resolve()
        return workspace_root

    def _classification(
        self,
        command: str,
        cwd: Path,
        workspace_root: Path,
        risk: str,
        reasons: list[str],
        *,
        project_root: Path | None = None,
        instruction: str = "Review the reported Shell policy and select a permitted local operation.",
        read_only: bool = False,
        planned_runner: str | None = None,
    ) -> dict[str, Any]:
        resolved_project_root = str(project_root.resolve()) if project_root is not None else ""
        return {
            "ok": risk != "reject",
            **({
                "what": "Shell rejected the command before execution.",
                "why": " ".join(reasons),
                "next": next_instruction(instruction),
            } if risk == "reject" else {}),
            "command": command,
            "risk": risk,
            "reasons": reasons,
            "cwd": str(cwd),
            "workspaceRoot": str(workspace_root),
            "readOnly": read_only,
            "requiresApproval": risk == "high",
            "protectionScope": "unity_project" if resolved_project_root else "host",
            "projectRoot": resolved_project_root,
            "plannedRunner": planned_runner or (
                SHELL_RUNNER_NATIVE if native_shell_argv(command) is not None else SHELL_RUNNER_POWERSHELL
            ),
        }

    def _referenced_unity_projects(
        self, cwd: Path, segments: list[list[str]], command: str, environment: dict[str, str],
    ) -> dict[str, Path]:
        seen: set[Path] = set()
        roots: dict[str, Path] = {}

        def inspect(candidate: Path) -> None:
            if candidate not in seen:
                seen.add(candidate)
                project = self._find_unity_project_root(candidate)
                if project is not None:
                    roots[normalize_path(project)] = project

        def inspect_value(base: Path, value: str) -> None:
            if not value or value.startswith("-") or not (
                looks_like_absolute_path(value) or value.startswith((".", "~")) or "/" in value or "\\" in value
            ):
                return
            try:
                inspect(base / Path(value).expanduser())
            except (OSError, RuntimeError, ValueError):
                pass

        inspect(cwd)
        active_cwd = cwd
        for words in segments:
            if not words:
                continue
            arguments = []
            previous = ""
            for token in words[1:]:
                value = strip_quotes(token.partition(":")[2] if token.startswith("-") and ":" in token else token)
                inspect_value(active_cwd, value)
                if words[0].casefold() in {"git", "git.exe"} and previous in {"-C", "--git-dir", "--work-tree"}:
                    inspect(active_cwd / value)
                previous = token
                arguments.append(value)
            if words[0].casefold() in {"cd", "chdir", "set-location", "sl", "pushd", "push-location"}:
                locations = [value for value in arguments if value and not value.startswith("-")]
                if len(locations) == 1:
                    active_cwd /= locations[0]
                    inspect(active_cwd)
        # Literal paths in nested command text and explicitly supplied variables.
        for value in re.findall(r"(?i)(?:[a-z]:[\\/])[^\s\"'`;|&]+", command):
            inspect_value(cwd, value)
        for name, value in environment.items():
            if re.search(rf"\$env:{re.escape(name)}\b|\$\{{env:{re.escape(name)}\}}|%{re.escape(name)}%",
                         command, flags=re.IGNORECASE):
                inspect_value(cwd, value)
        return roots

    def _find_unity_project_root(self, candidate: Path) -> Path | None:
        try:
            current = candidate.expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            return None
        if current.is_file():
            current = current.parent
        for path in (current, *current.parents):
            try:
                if self._ports.is_unity_project_root(path):
                    return path
            except (OSError, RuntimeError, ValueError):
                return None
        return None

    @staticmethod
    def _args_are_read_only(
        words: list[str],
        environment: dict[str, str],
        *,
        powershell_execution: bool = False,
        read_pipeline: bool = False,
    ) -> bool:
        return _ps_args_are_read_only(
            words, environment,
            powershell_execution=powershell_execution,
            read_pipeline=read_pipeline,
        )

    def manual_approval_reason(self, classification: dict[str, Any]) -> str:
        if classification.get("irreversible"):
            return str(
                classification.get("irreversibleReason")
                or "This irreversible shell command requires separate manual confirmation (不可撤回)."
            )
        if classification.get("projectRoot") and classification.get("readOnly") is not True:
            return "Shell commands that may modify a Unity project require explicit approval."
        return ""

    @staticmethod
    def _read_only_git_argv(command: str, environment: dict[str, str]) -> list[str] | None:
        if not re.match(r"git(?:\.exe)?(?:\s|$)", command, re.I) or any(key.upper().startswith("GIT_") for key in environment):
            return None
        argv = native_shell_argv(command)
        if not argv:
            return None
        executable, *args = argv
        prefix = [executable, "--no-pager", "--no-optional-locks"]
        while args and args[0] in {"--no-pager", "--no-optional-locks", "-C"}:
            if args[0] == "-C":
                if len(args) < 2 or not args[1]:
                    return None
                prefix.extend(args[:2])
                args = args[2:]
            else:
                args = args[1:]
        if not args or args[0] not in {"status", "diff", "log", "show"}:
            return None
        verb, *options = args
        delimiter = options.index("--") if "--" in options else len(options)
        before_paths, paths = options[:delimiter], options[delimiter:]
        if verb == "status":
            if not all(re.fullmatch(r"(?:-s|-b|-sb|-bs|--short|--branch|--show-stash|--long|--porcelain(?:=v?[12])?|--ignored(?:=(?:traditional|matching|no))?|--untracked-files(?:=(?:no|normal|all))?|-u(?:no|normal|all)?|-z)", flag)
                       for flag in before_paths):
                return None
        elif verb == "diff":
            safe_options = {"--stat", "--shortstat", "--numstat", "--name-only", "--name-status", "--summary",
                            "--cached", "--staged", "--check", "--quiet", "--exit-code", "--patch", "-p",
                            "--no-ext-diff", "--no-textconv", "--no-color", "--color=never", "--binary"}
            if not all(flag in safe_options or re.fullmatch(r"[A-Za-z0-9_./^~@{}+-]+", flag) and not flag.startswith("-")
                       for flag in before_paths):
                return None
            before_paths = ["--no-ext-diff", "--no-textconv", *before_paths]
        else:
            if any(flag in {"--ext-diff", "--textconv", "--output"} or flag.startswith("--output=")
                   for flag in before_paths):
                return None
            before_paths = ["--no-ext-diff", "--no-textconv", *before_paths]
        return [*prefix, "-c", "core.fsmonitor=false", verb, *before_paths, *paths]

    def _request_shell_approval(
        self, params: dict[str, Any], classification: dict[str, Any], agent_name: str,
        task_context: dict[str, Any] | None, *, review_manual_reason: str = "", poll_on_yield: bool = False,
    ) -> dict[str, Any]:
        approval = self._create_approval(
            params, classification, agent_name, task_context=task_context,
            review_manual_reason=review_manual_reason,
        )
        irreversible = bool(classification.get("irreversible"))
        irreversible_needs_confirmation = irreversible and not bool(classification.get("userRequestedIrreversible"))
        if not review_manual_reason and not irreversible and approval.get("allowFutureEligible") and self._ports.approvals.apply_saved_scope is not None:
            previous_owner = vars(self._thread_admission).get("approved_poll_on_yield", False)
            self._thread_admission.approved_poll_on_yield = poll_on_yield
            try:
                scoped = self._ports.approvals.apply_saved_scope(approval)
            finally:
                self._thread_admission.approved_poll_on_yield = previous_owner
            if scoped is not None:
                scoped["classification"] = classification
                return scoped
        if not irreversible_needs_confirmation and not review_manual_reason and self._ports.approvals.auto_enabled():
            previous_owner = vars(self._thread_admission).get("approved_poll_on_yield", False)
            self._thread_admission.approved_poll_on_yield = poll_on_yield
            try:
                auto_payload = self._ports.approvals.auto_execute(approval)
            finally:
                self._thread_admission.approved_poll_on_yield = previous_owner
            if auto_payload is not None:
                auto_payload["classification"] = classification
                return auto_payload
        return {
            "ok": True, "status": "pending_approval", "classification": classification,
            "approval": approval, "approval_id": approval["id"], "approvalId": approval["id"],
        }

    def _create_approval(
        self,
        params: dict[str, Any],
        classification: dict[str, Any],
        agent_name: str,
        *,
        task_context: dict[str, Any] | None = None,
        review_manual_reason: str = "",
    ) -> dict[str, Any]:
        session_id = str(params.get("session_id") or params.get("sessionId") or "").strip()
        turn_id = str(params.get("turn_id") or params.get("turnId") or "").strip()
        project_root = str(classification.get("projectRoot") or "").strip()
        irreversible = bool(classification.get("irreversible"))
        irreversible_reason = str(classification.get("irreversibleReason") or "").strip()
        user_requested = bool(classification.get("userRequestedIrreversible"))
        user_request_basis = str(classification.get("userRequestBasis") or "").strip()
        if not project_root and not review_manual_reason and not irreversible:
            self._raise("A protected Unity project root is required for shell approval.")
        arguments = {
            "command": classification["command"],
            "cwd": classification["cwd"],
            "workspace_root": classification["workspaceRoot"],
            "session_id": session_id,
            "turn_id": turn_id,
            "timeout_seconds": self._timeout_seconds(params),
            "projectRoot": project_root,
        }
        if client_turn_id := str(params.get("client_turn_id") or params.get("clientTurnId") or "").strip():
            arguments["client_turn_id"] = client_turn_id
        for key in ("background", "pty"):
            if key in params:
                arguments[key] = bool(params[key])
        if "yieldMs" in params or "yield_ms" in params:
            raw_yield = params.get("yieldMs", params.get("yield_ms"))
            arguments["yieldMs"] = max(0, min(int(raw_yield if raw_yield is not None else 10_000), 60_000))
        if "env" in params:
            arguments["env"] = self._environment_overrides(params)
        if irreversible and user_requested:
            arguments["userRequestedIrreversible"] = True
            arguments["userRequestBasis"] = user_request_basis
        if task_context is None:
            arguments["_shellOwner"] = self._session_owner(params, agent_name)
        existing = self._ports.approvals.find_pending_shell(session_id, turn_id) if turn_id else None
        if existing is not None:
            previous = existing.get("arguments") or {}
            previous_context = existing.get("taskContext") or {}
            options = {"client_turn_id", "background", "pty", "yieldMs", "env", "userRequestedIrreversible", "userRequestBasis"}
            if (str(previous_context.get("taskId") or "") == str((task_context or {}).get("taskId") or "")
                    and all(previous.get(key) == arguments.get(key) for key in arguments.keys() | options)):
                return self._ports.approvals.redact(dict(existing))
        arguments["classification_snapshot"] = {
            "projectRoot": project_root,
            "readOnly": classification["readOnly"],
            **({
                "irreversible": True,
                "irreversibleReason": irreversible_reason,
                "userRequestedIrreversible": user_requested,
                **({"userRequestBasis": user_request_basis} if user_request_basis else {}),
            } if irreversible else {}),
        }
        manual_reason = review_manual_reason or (
            (irreversible_reason or "该操作不可撤回，执行前需要单独确认。")
            if (irreversible and not user_requested)
            else (
                self.manual_approval_reason(classification)
                if self._ports.approvals.execution_mode() == "auto"
                else ""
            )
        )
        saved_rule_scope: tuple[str, ...] = ()
        if (not irreversible and self._ports.approvals.execution_mode() == "approval" and not manual_reason
                and task_context and task_context.get("_interactiveApprovalRules") is True
                and not any(params.get(key) for key in ("env", "pty", "background", "goalDeliveryId", "goal_delivery_id"))):
            saved_rule_scope = tuple(shell_approval_prefix(classification["command"], Path(classification["cwd"])))
        approval_reason = review_manual_reason or (
            (f"不可撤回操作（用户明确要求：{user_request_basis}）：{irreversible_reason}"
             if irreversible_reason else f"不可撤回操作（用户明确要求：{user_request_basis}）。")
            if (irreversible and user_requested)
            else f"不可撤回操作需单独确认：{irreversible_reason}"
            if irreversible and irreversible_reason
            else "不可撤回操作需单独确认。"
            if irreversible
            else str(params.get("reason") or "High-risk shell command requires approval.")
        )
        approval = self._ports.approvals.create(
            ShellApprovalRequest(
                agent_name=agent_name,
                target_tool="vrcforge_shell_execute",
                arguments=arguments,
                reason=approval_reason,
                preview={
                    "command": classification["command"],
                    "cwd": classification["cwd"],
                    "workspaceRoot": classification["workspaceRoot"],
                    "projectRoot": project_root,
                    "riskReasons": classification["reasons"],
                    **({"metaWarnings": classification["metaWarnings"]} if classification.get("metaWarnings") else {}),
                    **({"environmentNames": list(arguments["env"])} if arguments.get("env") else {}),
                    **({
                        "irreversible": True,
                        "rollbackAvailable": False,
                        "irreversibleNotice": f"不可撤回：{irreversible_reason}" if irreversible_reason else "不可撤回",
                        "userRequestedIrreversible": user_requested,
                        **({"userRequestBasis": user_request_basis} if user_request_basis else {}),
                    } if irreversible else {}),
                },
                risk_level="high",
                user_constraints=self._ports.approvals.read_user_constraints(),
                requires_explicit_approval=bool(manual_reason),
                explicit_approval_reason=manual_reason,
                goal_delivery_id=str(
                    params.get("goalDeliveryId") or params.get("goal_delivery_id") or ""
                ).strip(),
                task_context=dict(task_context) if isinstance(task_context, dict) else None,
                saved_rule_scope=saved_rule_scope,
            )
        )
        self._ports.approvals.update_metadata(
            approval["id"],
            {
                "sessionId": session_id,
                "turnId": turn_id,
            },
        )
        self._ports.append_audit(
            {
                "event": "shell_approval_requested",
                "agent": agent_name,
                "approvalId": approval["id"],
                "classification": classification,
            }
        )
        return approval

    def _run_command(
        self,
        command: str,
        cwd: Path,
        *,
        admission_id: int,
        timeout_seconds: int = 120,
        cancel_ids: list[str] | None = None,
        environment_overrides: dict[str, str] | None = None,
        project_root: str = "",
        execution_argv: list[str] | None = None,
    ) -> dict[str, Any]:
        process: ShellProcess | None = None
        communicated = False
        cleanup_complete = False
        scan_spawn_attempted = False
        script_path = None
        try:
            started = self._process.monotonic()
            started_at = self._process.utc_now()
            env = build_shell_environment(
                self._process.environment(),
                environment_overrides,
            )
            env["GIT_PAGER"] = "cat"
            env["GIT_EXTERNAL_DIFF"] = ""
            if execution_argv is not None:
                process_args, runner = execution_argv, SHELL_RUNNER_NATIVE
            else:
                process_args, script_path = self._prepare_process_argv(command, project_root=project_root)
                runner = SHELL_RUNNER_POWERSHELL if script_path or native_shell_argv(command) is None else SHELL_RUNNER_NATIVE
            if runner == SHELL_RUNNER_POWERSHELL and script_path is None:
                process_args[-2:-2] = ["-ExecutionPolicy", "Bypass"]
            if cancel_ids and self._ports.cancellation_requested(
                cancel_ids[0] if len(cancel_ids) > 0 else "",
                cancel_ids[1] if len(cancel_ids) > 1 else "",
                cancel_ids[2] if len(cancel_ids) > 2 else "",
            ):
                self._raise("Shell execution was cancelled before start.", 409)
            creationflags = (
                subprocess.CREATE_NO_WINDOW
                if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW")
                else 0
            )
            self._ports.invalidate_scan_results("", "shell:starting")
            scan_spawn_attempted = True
            process = self._process.spawn(
                process_args,
                cwd=str(cwd),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creationflags,
            )
            accepting = self._register_process(admission_id, process)
            if not accepting:
                cleanup_complete = self._terminate_and_reap(process)
                self._raise("Shell execution is shutting down.", 503)
            timed_out = False
            cancelled = False
            deadline = (
                self._process.monotonic() + timeout_seconds
                if timeout_seconds > 0
                else None
            )
            while True:
                try:
                    stdout, stderr = process.communicate(timeout=0.2)
                    communicated = True
                    break
                except subprocess.TimeoutExpired:
                    if cancel_ids and self._ports.cancellation_requested(
                        cancel_ids[0] if len(cancel_ids) > 0 else "",
                        cancel_ids[1] if len(cancel_ids) > 1 else "",
                        cancel_ids[2] if len(cancel_ids) > 2 else "",
                    ):
                        cancelled = True
                        self._process.terminate_tree(process)
                        stdout, stderr = process.communicate()
                        communicated = True
                        break
                    if deadline is not None and self._process.monotonic() >= deadline:
                        timed_out = True
                        self._process.terminate_tree(process)
                        stdout, stderr = process.communicate()
                        communicated = True
                        break
            duration = self._process.monotonic() - started
            exit_code = process.returncode if process.returncode is not None else -1
            return {
                "ok": exit_code == 0 and not timed_out and not cancelled,
                "command": command,
                "cwd": str(cwd),
                "runner": runner,
                "exitCode": exit_code,
                "timedOut": timed_out,
                "cancelled": cancelled,
                "startedAt": started_at,
                "finishedAt": self._process.utc_now(),
                "durationSeconds": round(duration, 3),
                "stdout": stdout or "",
                "stderr": stderr or "",
                "stdoutTruncated": False,
                "stderrTruncated": False,
            }
        finally:
            if process is not None:
                cleanup_complete = cleanup_complete or (
                    communicated and self._process_has_exited(process)
                )
                if not cleanup_complete:
                    cleanup_complete = self._terminate_and_reap(process)
            self._release_process(admission_id, process, cleanup_complete=cleanup_complete)
            if scan_spawn_attempted and (process is None or cleanup_complete):
                self._ports.invalidate_scan_results("", "shell:finished")
            if script_path is not None:
                script_path.unlink(missing_ok=True)

    @contextmanager
    def _execution_admission(self) -> Iterator[int]:
        thread_state = vars(self._thread_admission)
        existing_id = thread_state.get("admission_id")
        if existing_id is not None:
            self._thread_admission.depth += 1
            try:
                yield existing_id
            finally:
                self._thread_admission.depth -= 1
            return

        admission_id = self._admit_execution()
        self._thread_admission.admission_id = admission_id
        self._thread_admission.depth = 1
        try:
            yield admission_id
        finally:
            del self._thread_admission.admission_id
            del self._thread_admission.depth
            self._release_admission(admission_id)

    def _admit_execution(self) -> int:
        with self._lifecycle_lock:
            if not self._accepting:
                self._raise("Shell execution is shutting down.", 503)
            self._next_admission_id += 1
            admission_id = self._next_admission_id
            self._admitted_workers.add(admission_id)
            return admission_id

    def _register_process(self, admission_id: int, process: ShellProcess) -> bool:
        with self._lifecycle_lock:
            if admission_id not in self._admitted_workers:
                raise RuntimeError("Shell execution admission was released before process registration.")
            self._active_processes[process.pid] = process
            self._process_admissions[process.pid] = admission_id
            return self._accepting

    def _release_process(
        self,
        admission_id: int,
        process: ShellProcess | None,
        *,
        cleanup_complete: bool,
    ) -> None:
        with self._lifecycle_lock:
            if process is not None and cleanup_complete:
                if self._active_processes.get(process.pid) is process:
                    self._active_processes.pop(process.pid, None)
                    self._process_admissions.pop(process.pid, None)

    def _release_admission(self, admission_id: int) -> None:
        with self._lifecycle_lock:
            self._admitted_workers.remove(admission_id)

    @staticmethod
    def _process_has_exited(process: ShellProcess) -> bool:
        try:
            return process.poll() is not None
        except BaseException:
            return False

    def _terminate_and_reap(self, process: ShellProcess) -> bool:
        if not self._process_has_exited(process):
            try:
                self._process.terminate_tree(process)
            except BaseException:
                pass
        if not self._process_has_exited(process):
            try:
                process.kill()
            except BaseException:
                pass
        communicated = False
        try:
            process.communicate()
            communicated = True
        except BaseException:
            if not self._process_has_exited(process):
                try:
                    process.kill()
                except BaseException:
                    pass
            try:
                process.communicate()
                communicated = True
            except BaseException:
                pass
        return communicated and self._process_has_exited(process)


def resolve_powershell_executable() -> str:
    global _POWERSHELL_EXECUTABLE_CACHE
    if _POWERSHELL_EXECUTABLE_CACHE:
        return _POWERSHELL_EXECUTABLE_CACHE
    candidates: list[str] = []
    pwsh_path = shutil.which("pwsh")
    if pwsh_path:
        candidates.append(pwsh_path)
    if os.name == "nt":
        system_root = os.environ.get("SystemRoot") or r"C:\Windows"
        candidates.append(
            str(Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")
        )
    powershell_path = shutil.which("powershell")
    if powershell_path:
        candidates.append(powershell_path)
    for candidate in candidates:
        try:
            if candidate and Path(candidate).is_file():
                _POWERSHELL_EXECUTABLE_CACHE = candidate
                return candidate
        except OSError:
            continue
    _POWERSHELL_EXECUTABLE_CACHE = "powershell"
    return _POWERSHELL_EXECUTABLE_CACHE


def native_shell_argv(command: str) -> list[str] | None:
    if len(command) > SHELL_INLINE_LIMIT or "\n" in command or "\r" in command or SHELL_NATIVE_BLOCK_PATTERN.search(command):
        return None
    tokens = tokenize_command(command)
    if not tokens:
        return None
    argv = [strip_quotes(token) for token in tokens]
    if any('"' in arg or "'" in arg for arg in argv):
        return None
    command_name = argv[0]
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+", command_name):
        return None
    executable = shutil.which(command_name)
    if not executable:
        return None
    if os.name == "nt" and not executable.lower().endswith(".exe"):
        return None
    argv[0] = executable
    return argv


def shell_approval_prefix(command: str, cwd: Path) -> list[str]:
    """Extract literal argument tokens from one simple command, without evaluating it."""
    if (len(command) > SHELL_INLINE_LIMIT or "\n" in command or "\r" in command
            or SHELL_NATIVE_BLOCK_PATTERN.search(command)):
        return []
    tokens = tokenize_command(command)
    if not tokens:
        return []
    native = native_shell_argv(command)
    if native:
        return [os.path.normcase(str(cwd)), SHELL_RUNNER_NATIVE, os.path.normcase(native[0]), *native[1:]]
    return [
        os.path.normcase(str(cwd)),
        SHELL_RUNNER_POWERSHELL,
        os.path.normcase(resolve_powershell_executable()),
        strip_quotes(tokens[0]).casefold(),
        *(strip_quotes(token) for token in tokens[1:]),
    ]


def kill_process_tree(process: ShellProcess) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        creationflags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
                check=False,
            )
        except OSError:
            pass
        if process.poll() is None:
            process.kill()
        return
    process.kill()


def summarize_shell_result(result: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": result.get("ok"),
        "runner": result.get("runner"),
        "exitCode": result.get("exitCode"),
        "timedOut": result.get("timedOut"),
        "durationSeconds": result.get("durationSeconds"),
        "sessionId": result.get("sessionId"),
        "stdoutSummary": _summarize_text(str(result.get("stdout") or "")),
        "stderrSummary": _summarize_text(str(result.get("stderr") or "")),
        **{
            key: result[key] for key in (
                "approvalId", "checkpointId", "processTreeIdle", "changedFiles",
                "metaWarnings", "shellChanges", "changedDirectories", "unityRefresh",
                "gitRefsChanged", "gitIndexChanged", "irreversible", "rollbackAvailable", "irreversibleNotice",
                "userRequestedIrreversible", "userRequestBasis",
            ) if key in result
        },
    }


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _cancel_ids(params: dict[str, Any]) -> list[str]:
    return [
        str(params.get("session_id") or params.get("sessionId") or ""),
        str(params.get("turn_id") or params.get("turnId") or ""),
        str(params.get("client_turn_id") or params.get("clientTurnId") or ""),
    ]


def _ensure_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if value is None:
        return []
    return [value]


def _summarize_text(text: str, limit: int = 240) -> str:
    compact = " ".join(str(text or "").split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1] + "…"
