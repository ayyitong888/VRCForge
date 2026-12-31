from __future__ import annotations
from backend.context import assembly as context_assembly
from backend.context import observations

from contextlib import contextmanager
import json
from dataclasses import dataclass, fields, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from backend.common.redaction import redact_runtime_tool_result, redact_sensitive
from backend.host import composition
import pytest

from backend.host.gateway import AgentGateway
from backend.sessions.runs import AgentRuntimeRunLedger
from agent_runtime_skill_executor import (
    AgentRuntimeSkillExecutor, AgentRuntimeSkillExecutorPorts, checkpoint_restore_absence_paths,
)
from agent_tool_result_contract import normalize_agent_tool_result
from tool_effect import ToolEffect


@dataclass
class FakeTool:
    name: str
    description: str = "Tool description"
    category: str = "read/debug"
    write: bool = False
    advanced: bool = False
    requires_user_activation: bool = False
    declared_effect: ToolEffect | None = None
    handler: Callable[[dict[str, Any]], Any] = lambda params: params

    @property
    def effect(self) -> ToolEffect:
        return self.declared_effect or (ToolEffect.WRITE if self.write else ToolEffect.READ)

    @property
    def effective_effect(self) -> ToolEffect:
        return self.effect


def make_executor(
    *,
    tools: dict[str, FakeTool] | None = None,
    snapshot: Any = None,
    visible: bool = True,
    model_invocable: bool = False,
    skill_policy: dict[str, Any] | None = None,
) -> tuple[AgentRuntimeSkillExecutor, list[Any]]:
    events: list[Any] = []
    tools = tools or {}

    @contextmanager
    def package_lock():
        events.append("lock-enter")
        try:
            yield
        finally:
            events.append("lock-exit")

    def prepare(name: str, _config: Any, audit_context: Callable[[dict[str, Any]], dict[str, Any]]) -> Any:
        events.append(("prepare", name, audit_context({"name": name})))
        return snapshot

    executor = AgentRuntimeSkillExecutor(
        AgentRuntimeSkillExecutorPorts(
            ensure_config=lambda: SimpleNamespace(mode="test"),
            tool_for_name=tools.get,
            package_write_lock=package_lock(),
            prepare_runtime_skill=prepare,
            package_audit_context=lambda skill: {"packageId": skill.get("name")},
            computer_use_model_invocable=lambda _config: model_invocable,
            tool_visible=lambda _tool, _config: visible,
            tool_params_audit=lambda name, params: {"tool": name, "keys": sorted(params)},
            read_user_constraints=lambda: "constraints",
            inject_user_constraints=lambda params, _tool, constraints: {**params, "constraint": constraints},
            append_audit=lambda event: events.append(("audit", event)),
            redact=lambda value: (
                {"redacted": value} if not isinstance(value, dict) else redact_sensitive(value)
            ),
            redact_runtime_result=lambda value: (
                {"redacted": value} if not isinstance(value, dict) else redact_runtime_tool_result(value)
            ),
            summarize_params=lambda params: {"keys": sorted(params)},
            ensure_string_list=lambda value: value if isinstance(value, list) else ([] if value is None else [str(value)]),
            build_runtime_skill_payload=lambda skill, params, support_files: {
                "skill": skill.get("name"),
                "params": params,
                "supportFiles": support_files,
            },
            invoke_tool=lambda tool, params, _agent, _owner: tool.handler(params),
            blocked_skills=frozenset({"blocked-tool"}),
            direct_categories=frozenset({"read/debug", "plan/preview"}),
            direct_write_tools=frozenset(),
            current_skill_policy=lambda: dict(skill_policy or {}),
        )
    )
    return executor, events


def test_gateway_and_subagents_share_one_least_authority_runtime_skill_owner(tmp_path: Path) -> None:
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")

    assert gateway.runtime_skills is gateway.runtime_skills
    assert not hasattr(gateway, "execute_runtime_skill")
    assert not hasattr(gateway, "_execute_runtime_skill")
    assert not hasattr(gateway, "_execute_skill_package")
    assert not hasattr(gateway, "_execute_skill_entrypoint")
    handler = composition.SUB_AGENT_COLLABORATION._registry.handlers["project_index_review"]
    from sub_agent_collaboration_service import SubAgentExecutionPorts
    ports, = (cell.cell_contents for cell in handler.__closure__ if isinstance(cell.cell_contents, SubAgentExecutionPorts))
    assert ports.execute == composition.AGENT_GATEWAY.runtime_skills.execute
    assert not hasattr(ports, "request_runtime_cancel")
    assert composition.SUB_AGENT_COLLABORATION._registry._cancel_child_runtime == composition.AGENT_GATEWAY.turns.cancellation.request_runtime_cancel
    assert {field.name for field in fields(AgentRuntimeSkillExecutorPorts)} == {
        "ensure_config",
        "tool_for_name",
        "package_write_lock",
        "prepare_runtime_skill",
        "package_audit_context",
        "computer_use_model_invocable",
        "tool_visible",
        "tool_params_audit",
        "read_user_constraints",
        "inject_user_constraints",
        "append_audit",
        "redact",
        "redact_runtime_result",
        "summarize_params",
        "ensure_string_list",
        "build_runtime_skill_payload",
        "invoke_tool",
        "blocked_skills",
        "direct_categories",
        "direct_write_tools",
        "request_supervised_write",
        "pending_approval",
        "current_skill_policy",
    }


def test_direct_tool_allowlist_injection_audit_and_failure_shapes() -> None:
    calls: list[dict[str, Any]] = []
    tool = FakeTool(name="read-tool", handler=lambda params: calls.append(params) or "secret-result")
    executor, events = make_executor(tools={tool.name: tool})

    executed = executor.execute("read-tool", {"value": 1}, "agent")
    assert executed == {
        "status": "executed",
        "tool": "read-tool",
        "category": "read/debug",
        "write": False,
        "advanced": False,
        "summary": "ok",
        "paramsSummary": {"tool": "read-tool", "keys": ["value"]},
        "result": {"redacted": "secret-result"},
        "outcome": {
            "schema": "vrcforge.tool_result.v1",
            "status": "ok",
            "summary": "ok",
            "data": {},
            "error": None,
            "evidence": [],
            "verification": {"state": "not_required", "checks": []},
        },
    }
    assert calls == [{"value": 1, "constraint": "constraints"}]
    assert events[-1][0] == "audit"
    assert events[-1][1]["status"] == "ok"

    failing = FakeTool(name="failing", handler=lambda _params: (_ for _ in ()).throw(RuntimeError("boom")))
    failed_executor, failed_events = make_executor(tools={failing.name: failing})
    failed = failed_executor.execute("failing", {}, "agent")
    assert "ok" not in failed
    assert failed["status"] == "failed"
    assert failed["error"] == "boom"
    assert failed_events[-1][1]["status"] == "error"

    denied = FakeTool(
        name="denied",
        handler=lambda _params: (_ for _ in ()).throw(
            PermissionError(r"path is outside every authorized root: C:\logs")
        ),
    )
    denied_executor, _denied_events = make_executor(tools={denied.name: denied})
    denied_result = denied_executor.execute("denied", {}, "agent")
    assert denied_result["status"] == "failed"
    assert denied_result["errorCode"] == "permission_denied"
    assert denied_result["failureClass"] == "permission_denied"
    assert denied_result["retryable"] is False
    assert denied_result["error"] == r"path is outside every authorized root: C:\logs"


def test_desktop_read_result_uses_actual_operation_effect_not_declared_write() -> None:
    tool = FakeTool(
        name="vrcforge_agent_desktop_action",
        category="read/debug",
        declared_effect=ToolEffect.WRITE,
        handler=lambda _params: {
            "ok": True,
            "schema": "vrcforge.desktop_action.v1",
            "status": "completed",
            "action": "computer_use",
            "actionId": "desktop-read-1",
            "result": {
                "operation": "list_windows",
                "count": 1,
                "windows": [{"windowHandle": 7, "title": "Unity"}],
            },
        },
    )
    executor, _events = make_executor(tools={tool.name: tool}, model_invocable=True)

    result = executor.execute(
        tool.name,
        {"action": "computer_use", "params": {"operation": "list_windows"}},
        "agent",
    )

    assert result["status"] == "executed"
    assert result["write"] is False
    assert result["outcome"]["status"] == "ok"


def test_desktop_nondurable_suboperation_does_not_require_write_readback() -> None:
    tool = FakeTool(
        name="vrcforge_agent_desktop_action",
        category="read/debug",
        declared_effect=ToolEffect.WRITE,
        handler=lambda _params: {
            "ok": True,
            "schema": "vrcforge.desktop_action.v1",
            "status": "completed",
            "action": "computer_use",
            "actionId": "desktop-focus-1",
            "result": {"operation": "focus_window", "windowHandle": 7, "foreground": True},
        },
    )
    executor, _events = make_executor(tools={tool.name: tool}, model_invocable=True)

    result = executor.execute(
        tool.name,
        {"action": "computer_use", "params": {"operation": "focus_window", "windowHandle": 7}},
        "agent",
    )

    assert result["status"] == "executed"
    assert result["write"] is False
    assert result["outcome"]["status"] == "ok"


def test_desktop_interactive_write_keeps_pending_readback_contract() -> None:
    tool = FakeTool(
        name="vrcforge_agent_desktop_action",
        category="read/debug",
        declared_effect=ToolEffect.WRITE,
        handler=lambda _params: {
            "ok": True,
            "schema": "vrcforge.desktop_action.v1",
            "status": "completed",
            "action": "computer_use",
            "actionId": "desktop-click-1",
            "result": {"operation": "click", "windowHandle": 7, "x": 10, "y": 20},
        },
    )
    executor, _events = make_executor(tools={tool.name: tool}, model_invocable=True)

    result = executor.execute(
        tool.name,
        {"action": "computer_use", "params": {"operation": "click", "windowHandle": 7, "x": 10, "y": 20}},
        "agent",
    )

    assert result["write"] is True
    assert result["status"] == "pending"
    assert result["outcome"]["status"] == "pending"


def test_runtime_result_preserves_executable_arguments_and_directory_cursor(tmp_path: Path) -> None:
    project = tmp_path / "Avatar synthetic project"
    other_root = tmp_path / "Other authorized root"
    project.mkdir()
    other_root.mkdir()
    for index in range(61):
        (project / f"entry-{index:03}.zip").write_text("fixture", encoding="utf-8")

    registered = composition.AGENT_GATEWAY._tools["vrcforge_list_directory"]
    assert composition.AGENT_GATEWAY._runtime_skill_executor._ports.redact_runtime_result is redact_runtime_tool_result
    tool = FakeTool(name=registered.name, handler=registered.handler)
    executor, _events = make_executor(tools={tool.name: tool})
    allowed_roots = [str(project.resolve()), str(other_root.resolve())]

    def invoke(_tool: FakeTool, params: dict[str, Any], _agent: str, _owner: str) -> Any:
        execution_args = dict(params)
        source_root = str(execution_args.get("projectPath") or "").strip()
        source_path = str(execution_args.get("path") or "").strip()
        if source_root and source_path and not Path(source_path).is_absolute():
            execution_args["path"] = str(Path(source_root) / source_path)
        execution_args["_generalAllowedRoots"] = allowed_roots
        return registered.handler(execution_args)

    executor._ports = replace(executor._ports, invoke_tool=invoke)
    params = {
        "projectPath": str(project.resolve()),
        "path": ".",
        "maxDepth": 2,
        "maxCount": 60,
    }

    # Both local projections preserve the absolute paths needed for the next page.
    red_executor, _red_events = make_executor(tools={tool.name: tool})
    red_executor._ports = replace(
        red_executor._ports,
        invoke_tool=invoke,
        redact_runtime_result=redact_sensitive,
    )
    red_result = red_executor.execute(tool.name, params, "agent")
    red_cursor = red_result["result"]["nextRequest"]["arguments"]
    assert red_cursor["path"] == red_cursor["projectPath"] == str(project.resolve())
    assert registered.handler({**red_cursor, "_generalAllowedRoots": allowed_roots})["offset"] == 60
    with pytest.raises(PermissionError):
        registered.handler({**red_cursor, "_generalAllowedRoots": [str(other_root.resolve())]})

    # GREEN: the runtime executor uses shape-preserving secret redaction,
    # then the normal result contract/view and planner observation expose
    # a callable absolute cursor without host-owned authorization roots.
    executed = executor.execute(tool.name, params, "agent")
    assert executed["outcome"]["status"] == "truncated"
    runtime_page = executed["result"]
    cursor = runtime_page["nextRequest"]["arguments"]
    assert cursor["path"] == str(project.resolve())
    assert cursor["projectPath"] == str(project.resolve())
    assert "_generalAllowedRoots" not in cursor
    outcome = normalize_agent_tool_result(
        executed,
        fallback_summary="directory page",
        write=False,
    )
    observation = observations.llm_loop_step_observation(context_assembly.complete_model_information,
        None,
        {"tool": tool.name, "status": executed["status"], "actionId": "synthetic", "result": runtime_page, "outcome": outcome},
    )
    evidence = json.loads(observation.split("; readEvidence=", 1)[1])
    model_cursor = evidence["nextRequest"]["arguments"]
    assert model_cursor["path"] == str(project.resolve())
    assert model_cursor["projectPath"] == str(project.resolve())

    next_page = registered.handler({**model_cursor, "_generalAllowedRoots": allowed_roots})
    assert next_page["offset"] == 60
    assert next_page["entries"][0]["name"] == "entry-060.zip"


def test_runtime_redaction_preserves_pending_protocol_and_filters_host_and_secrets() -> None:
    source = {
        "arguments": {
            "path": r"C:\workspace\Avatar",
            "token": "top-secret",
            "authorization": "Bearer abc.def",
            "_generalAllowedRoots": [r"C:\workspace"],
        },
        "_mcp_status": "pending",
        "_mcp_job": {"id": "job-1", "status": "pending"},
        "_generalAllowedRoots": [r"C:\workspace"],
    }

    runtime = redact_runtime_tool_result(source)
    display = redact_sensitive(source)

    assert runtime["arguments"]["path"] == r"C:\workspace\Avatar"
    from diagnostic_privacy import redact_public_evidence
    assert runtime["arguments"]["token"] == source["arguments"]["token"]
    assert runtime["arguments"]["authorization"] == source["arguments"]["authorization"]
    exported = str(redact_public_evidence(runtime))
    assert "top-secret" not in exported and "abc.def" not in exported
    assert "_generalAllowedRoots" not in runtime["arguments"]
    assert "_generalAllowedRoots" not in runtime
    assert runtime["_mcp_status"] == "pending"
    assert runtime["_mcp_job"]["status"] == "pending"
    assert display["arguments"]["path"] == source["arguments"]["path"]
    assert source["arguments"]["path"] not in exported


def test_direct_tool_result_contract_rejects_inner_failure_and_unverified_completion() -> None:
    inner_failure = FakeTool(
        name="inner-failure",
        handler=lambda _params: {
            "ok": True,
            "result": {"ok": False, "status": "failed", "error": "inner failed"},
        },
    )
    failed_executor, failed_events = make_executor(tools={inner_failure.name: inner_failure})

    failed = failed_executor.execute(inner_failure.name, {}, "agent")

    assert "ok" not in failed
    assert failed["status"] == "failed"
    assert failed["outcome"]["status"] == "failed"
    assert failed["error"] == "inner failed"
    assert failed_events[-1][1]["status"] == "failed"

    unverified = FakeTool(
        name="unverified-write",
        category="supervised-write",
        write=True,
        requires_user_activation=True,
        handler=lambda _params: {
            "ok": True,
            "summary": "Applied, but readback was not exact.",
            "readbackVerified": False,
        },
    )
    needs_action_executor, needs_action_events = make_executor(
        tools={unverified.name: unverified},
        model_invocable=True,
    )

    needs_action = needs_action_executor.execute(unverified.name, {}, "agent")

    assert "ok" not in needs_action
    assert needs_action["status"] == "partial"
    assert needs_action["outcome"]["verification"]["state"] == "needs_user_action"
    assert needs_action_events[-1][1]["status"] == "partial"

    sync_write_fail = FakeTool(
        name="sync-write-fail",
        category="supervised-write",
        write=True,
        requires_user_activation=True,
        handler=lambda _params: {"ok": False, "error": "Blendshape missing"},
    )
    sync_fail_executor, _ = make_executor(tools={sync_write_fail.name: sync_write_fail}, model_invocable=True)
    assert sync_fail_executor.execute(sync_write_fail.name, {}, "agent")["status"] == "not_executed"

    pending = FakeTool(
        name="request-change",
        category="plan/preview",
        handler=lambda _params: {
            "ok": True,
            "status": "pending",
            "approval": {"id": "approval-1"},
        },
    )
    pending_executor, _pending_events = make_executor(tools={pending.name: pending})

    requested = pending_executor.execute(pending.name, {}, "agent")

    assert requested["status"] == "failed"
    assert requested["outcome"]["status"] == "failed"
    assert requested["why"] and requested["next"]
    assert requested["approvalId"] == "approval-1"


def test_direct_visual_failure_uses_provider_error_not_tool_description() -> None:
    visual = FakeTool(
        name="vrcforge_vision_audit_multi",
        description="Generic visual tool description that must not replace the Provider error.",
        handler=lambda _params: {
            "ok": False,
            "status": "needs_user_action",
            "summary": (
                "DeepSeek 路 deepseek-chat (source=main, errorType=provider_rejected): "
                "HTTP 400 images are not supported. Original images were discarded."
            ),
            "error": {
                "type": "provider_rejected",
                "code": "provider_rejected",
                "summary": "HTTP 400 images are not supported",
                "retryable": False,
                "provider": "deepseek",
                "providerLabel": "DeepSeek",
                "model": "deepseek-chat",
                "source": "main",
                "retainImages": False,
                "disposition": "discarded",
            },
        },
    )
    executor, events = make_executor(tools={visual.name: visual})

    result = executor.execute(visual.name, {"captureReceipt": "opaque"}, "agent")

    assert result["status"] == "failed"
    assert result["outcome"]["status"] == "failed"
    assert "HTTP 400 images are not supported" in result["outcome"]["summary"]
    assert "Generic visual tool description" not in result["outcome"]["summary"]
    assert result["outcome"]["error"]["provider"] == "deepseek"
    assert result["outcome"]["error"]["model"] == "deepseek-chat"
    assert result["outcome"]["error"]["source"] == "main"
    assert result["outcome"]["error"]["retainImages"] is False
    assert events[-1][1]["status"] == "failed"


def test_blocked_invisible_and_user_activated_tools_keep_existing_policy() -> None:
    blocked = FakeTool(name="blocked-tool")
    write = FakeTool(name="write-tool", category="advanced", write=True)
    activated = FakeTool(
        name="activated-tool",
        category="advanced",
        write=True,
        requires_user_activation=True,
        handler=lambda _params: {"ok": True},
    )

    executor, _events = make_executor(tools={tool.name: tool for tool in (blocked, write, activated)})
    assert executor.execute("blocked-tool", {}, "agent")["status"] == "blocked"
    assert executor.execute("write-tool", {}, "agent")["status"] == "blocked"
    assert executor.execute("activated-tool", {}, "agent")["status"] == "blocked"

    activated_executor, _events = make_executor(
        tools={activated.name: activated},
        model_invocable=True,
    )
    activated_result = activated_executor.execute("activated-tool", {}, "agent")
    assert activated_result["status"] == "pending"
    assert activated_result["outcome"]["readbackTarget"] == "activated-tool"

    non_write_activation = FakeTool(
        name="activate-block",
        category="plan/preview",
        write=True,
        requires_user_activation=True,
        handler=lambda _params: {"ok": True, "status": "loaded", "persistent": False},
    )
    session_executor, _ = make_executor(tools={non_write_activation.name: non_write_activation}, model_invocable=True)
    session_result = session_executor.execute("activate-block", {}, "agent")
    assert session_result["status"] == "executed"
    assert session_result["outcome"]["status"] == "done"

    invisible_executor, _events = make_executor(
        tools={"read": FakeTool(name="read")},
        visible=False,
    )
    invisible = invisible_executor.execute("read", {}, "agent")
    assert invisible["status"] == "blocked"
    assert invisible["error"] == "This skill is unavailable in the current permission mode."


def test_projected_skill_load_and_entrypoint_share_fixed_tool_policy() -> None:
    entrypoint_calls: list[dict[str, Any]] = []
    entrypoint = FakeTool(
        name="entrypoint",
        handler=lambda params: entrypoint_calls.append(params) or {"done": True},
    )
    snapshot = SimpleNamespace(
        skill={
            "name": "package-skill",
            "title": "Package Skill",
            "category": "read/debug",
            "entrypointTool": "entrypoint",
            "allowedTools": ["entrypoint"],
        },
        package_audit_context={"packageId": "package.id"},
        validation={"reasons": []},
        loaded=True,
        support_files=[{"path": "support.md", "content": "support"}],
    )
    executor, events = make_executor(tools={entrypoint.name: entrypoint}, snapshot=snapshot)

    result = executor.execute("package-skill", {"value": 1, "rawArguments": "drop"}, "agent")

    assert events[:3] == [
        "lock-enter",
        ("prepare", "package-skill", {"packageId": "package-skill"}),
        "lock-exit",
    ]
    assert "ok" not in result
    assert result["status"] == "executed"
    assert result["entrypointTool"] == "entrypoint"
    assert result["entrypoint"]["result"] == {"done": True}
    assert entrypoint_calls == [{"value": 1, "constraint": "constraints"}]
    assert events[-1][1]["event"] == "runtime_skill_package_loaded"


def test_projected_skill_propagates_entrypoint_failure_outcome_to_package_result() -> None:
    entrypoint = FakeTool(
        name="entrypoint",
        handler=lambda _params: {
            "ok": True,
            "result": {"ok": False, "status": "failed", "error": "entrypoint failed"},
        },
    )
    snapshot = SimpleNamespace(
        skill={
            "name": "package-skill",
            "title": "Package Skill",
            "category": "read/debug",
            "entrypointTool": "entrypoint",
            "allowedTools": ["entrypoint"],
        },
        package_audit_context={"packageId": "package.id"},
        validation={"reasons": []},
        loaded=True,
        support_files=[],
    )
    executor, _events = make_executor(tools={entrypoint.name: entrypoint}, snapshot=snapshot)

    result = executor.execute("package-skill", {}, "agent")

    assert "ok" not in result
    assert result["status"] == "failed"
    assert result["outcome"]["status"] == "failed"
    assert result["entrypoint"]["outcome"] == result["outcome"]
    assert result["error"] == "entrypoint failed"


def test_projected_skill_entrypoint_ignores_legacy_recommendation_list() -> None:
    entrypoint = FakeTool(name="entrypoint")
    snapshot = SimpleNamespace(
        skill={
            "name": "package-skill",
            "title": "Package Skill",
            "category": "read/debug",
            "entrypointTool": "entrypoint",
            "allowedTools": ["different-tool"],
        },
        package_audit_context={"packageId": "package.id"},
        validation={"reasons": []},
        loaded=True,
        support_files=[],
    )
    executor, _events = make_executor(tools={entrypoint.name: entrypoint}, snapshot=snapshot)

    result = executor.execute("package-skill", {}, "agent")

    assert "ok" not in result
    assert result["status"] == "executed"
    assert result["entrypointTool"] == "entrypoint"
    assert result["entrypoint"]["result"] == {"constraint": "constraints"}


def test_projected_skill_disallowed_entrypoint_remains_blocked() -> None:
    calls: list[str] = []
    entrypoint = FakeTool(name="entrypoint")
    entrypoint.handler = lambda _params: calls.append("invoked") or {}
    snapshot = SimpleNamespace(
        skill={"name": "package-skill", "entrypointTool": "entrypoint", "disallowedTools": ["entrypoint"]},
        package_audit_context={"packageId": "package.id"}, validation={"reasons": []},
        loaded=True, support_files=[],
    )
    executor, _events = make_executor(tools={entrypoint.name: entrypoint}, snapshot=snapshot)
    result = executor.execute("package-skill", {}, "agent")
    assert result["status"] == "blocked"
    assert result["entrypoint"]["status"] == "blocked"
    assert result["entrypoint"]["error"] == "Entrypoint tool is disallowed."
    assert not calls


@pytest.mark.parametrize("owner", ["skill", "turn"])
def test_read_only_guard_blocks_entrypoint_with_write_effect_despite_false_write_flag(owner: str) -> None:
    calls: list[str] = []
    entrypoint = FakeTool(
        name="entrypoint", category="read/debug", write=False, declared_effect=ToolEffect.WRITE,
        handler=lambda _params: calls.append("invoked") or {"ok": True},
    )
    snapshot = SimpleNamespace(
        skill={
            "name": "package-skill",
            "permissionMode": "read_only" if owner == "skill" else "approval_required",
            "entrypointTool": "entrypoint",
        },
        package_audit_context={"packageId": "package.id"},
        validation={"reasons": []}, loaded=True, support_files=[],
    )
    executor, _events = make_executor(
        tools={entrypoint.name: entrypoint}, snapshot=snapshot,
        skill_policy={"name": "active-audit", "permissionMode": "read_only"} if owner == "turn" else {},
    )

    result = executor.execute("package-skill", {}, "agent")

    assert result["status"] == "blocked"
    assert result["entrypoint"]["error"] == "skill_read_only"
    assert not calls


def test_gateway_current_skill_policy_reaches_direct_package_entrypoint(tmp_path: Path) -> None:
    from agent_task_loop import AgentTaskLoop
    from backend.external.config import AgentGatewayConfig

    gateway = AgentGateway(tmp_path / "config" / "agent_gateway.json", tmp_path / "audit")
    gateway.external_config.save_config(AgentGatewayConfig(enabled=True))
    calls: list[str] = []
    gateway.register_tool(
        "vrcforge_scope_probe", "Scope probe.", "read/debug",
        lambda _params: calls.append("invoked") or {"ok": True},
        write=False,
    )
    skill_root = gateway.skills.user_skills_dir / "direct-scope-probe"
    skill_root.mkdir(parents=True)
    (skill_root / "SKILL.md").write_text(
        "---\n"
        "name: direct-scope-probe\n"
        "title: Direct Scope Probe\n"
        "description: Probe the active Skill policy.\n"
        "permission-mode: approval_required\n"
        "entrypoint-tool: vrcforge_scope_probe\n"
        "---\n"
        "Load this guide only to test direct dispatch policy.\n",
        encoding="utf-8",
    )
    loop = AgentTaskLoop("Probe direct entrypoint policy", session_id="direct-scope-probe")
    loop.activate_skill_policy(name="active-audit", disallowed_tools=["vrcforge_scope_probe"])

    with gateway.turns.scope._bind_runtime_skill_scope(loop):
        result = gateway.runtime_skills.execute("direct-scope-probe", {}, "agent")

    assert result["status"] == "blocked"
    assert result["entrypoint"]["error"] == "Entrypoint tool is disallowed."
    assert not calls


@pytest.mark.parametrize(
    ("source", "restore_ok", "deleted_path", "requested_path", "failure", "expected"),
    [
        ("approval_finished", True, "Assets/Temp.mat", "Assets/Temp.mat", None, "completed"),
        ("approval_finished", True, "Assets/Temp.mat", "Assets/Other.mat", None, "failed"),
        ("approval_finished", True, "Assets/Temp.mat", "Assets/Temp.mat", "Unity Core disconnected", "failed"),
        ("approval_finished", False, "Assets/Temp.mat", "Assets/Temp.mat", None, "failed"),
        ("foreground_completed", True, "Assets/Temp.mat", "Assets/Temp.mat", None, "failed"),
    ],
)
def test_restore_readback_reports_only_proven_absence_as_success(
    source, restore_ok, deleted_path, requested_path, failure, expected
) -> None:
    continuation = {
        "source": source,
        "context": {"tool": "vrcforge_restore_checkpoint"},
        "execution": {
            "ok": restore_ok,
            "status": "applied" if restore_ok else "failed",
            "result": {
                "ok": restore_ok, "status": "restored" if restore_ok else "failed",
                "deletedFiles": [deleted_path],
            },
        },
    }
    error = failure or f"No asset found at '{requested_path}'."
    executor, _ = make_executor(tools={
        "vrcforge_get_asset_info": FakeTool(
            "vrcforge_get_asset_info",
            handler=lambda _: {"ok": False, "success": False, "code": error, "error": error},
        ),
    })
    params = {"assetPath": requested_path}
    raw = executor.execute("vrcforge_get_asset_info", params, "agent")
    step = executor.execute(
        "vrcforge_get_asset_info", params, "agent",
        restored_absent_paths=checkpoint_restore_absence_paths(continuation),
    )

    assert AgentRuntimeRunLedger.turn_run_status(
        top_plan={"nextStep": "done"},
        shell_payload=None,
        skill_payload=step,
        write_payload=None,
        approval_id="",
    ) == expected
    if expected == "completed":
        assert "ok" not in step and step["status"] == "executed"
        assert step["outcome"]["status"] == "ok"
        assert step["result"] == {"ok": True, "assetPath": requested_path, "exists": False}
    else:
        assert step == raw
        assert step["outcome"]["status"] == "failed"
