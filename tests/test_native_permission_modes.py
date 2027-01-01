from __future__ import annotations

from backend.application.approvals import public_approval_http_payload
from backend.unity import approved_writes

import json
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from backend.common import values as backend_values
from backend.tools.contracts import AgentGatewayError
from tests.app_turn_fixture import bind_tool_blocks
from backend.host import composition
from backend.host.gateway import AgentGateway
from agent_question_service import AgentQuestionServiceError
from package_install_workflow_service import PackageInstallWorkflowService
from backend.agent.planner import RuntimePlannerService
from tests.test_native_runtime_continuations import _run, _write_gateway
from tests.test_native_runtime_gateway import NativeModel, NativeTurn, call, finish, run
from tests.test_dashboard_server import _TestRuntimePlannerCatalog, _TestRuntimePlannerDesktop


MODES = ("approval", "auto", "roslyn_full_auto")


@pytest.mark.parametrize("mode", MODES)
def test_native_vpm_install_uses_local_permission_with_external_gateway_disabled(
    tmp_path: Path, monkeypatch, mode: str,
) -> None:
    project = tmp_path / "UnityProject"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True)
    tool_name = "vrcforge_package_install_request"
    model_tool_name = "unity_package_install_request"
    package_id = "com.vrcfury.vrcfury"
    arguments = {"projectPath": str(project), "packageId": package_id, "preferredManager": "vrc-get"}
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    model = NativeModel([
        call("load-package-tool", "load_internal_tool_block", {
            "block": "project_environment/assets_packages", "tools": [model_tool_name],
        }),
        call("request-install", model_tool_name, arguments), finish,
    ])
    original = composition.AGENT_GATEWAY._tools[tool_name]
    loader = composition.AGENT_GATEWAY._tools["vrcforge_load_internal_tool_block"]
    monkeypatch.setattr(composition, "AGENT_GATEWAY", gateway)
    gateway.bind_runtime_planner(RuntimePlannerService(
        catalog=composition.create_runtime_planner_catalog(),
        desktop=_TestRuntimePlannerDesktop(gateway),
        model=model,
        turn=NativeTurn(),
    ))
    bind_tool_blocks(monkeypatch, composition, gateway)
    config = gateway.external_config.ensure_config()
    config.enabled = False
    config.execution_mode = mode
    config.roslyn_risk_acknowledged = mode == "roslyn_full_auto"
    gateway.external_config.save_config(config)
    legacy_config = json.loads(gateway.external_config.path.read_text(encoding="utf-8"))
    legacy_config["allow_write_requests"] = False
    gateway.external_config.path.write_text(json.dumps(legacy_config), encoding="utf-8")
    workflow = PackageInstallWorkflowService(replace(
        composition.PACKAGE_INSTALL_WORKFLOWS._ports,
        create_apply_request=gateway.approval_transactions.create_apply_request,
    ))
    monkeypatch.setattr(workflow, "plan_install", lambda _params: {
        "ok": True, "projectPath": str(project), "packageId": package_id,
        "packageState": {"installed": False}, "canExecuteCommandInstall": True,
    })
    installed = []
    gateway.register_tool(
        tool_name, original.description, original.category,
        workflow.request_install, write=True,
    )
    gateway.register_tool(loader.name, loader.description, loader.category, loader.handler, write=False)
    gateway.approval_transactions.register_write_handler(
        "vrcforge_install_vpm_package", "Install the fixture package.", "medium",
        lambda args: installed.append((args["packageId"], args["preferredManager"])) or {"ok": True},
        pre_write_checkpoint_required=False,
    )
    reviewed = []
    if mode == "auto":
        def allow_review(approval):
            assert not installed
            reviewed.append(approval["targetTool"])
            return "allow_auto"
        gateway.approval_transactions.auto_approval_reviewer = allow_review

    with pytest.raises(AgentGatewayError, match="Agent Gateway is disabled"):
        gateway.external_tools.call_external_mcp_tool(tool_name, arguments, agent_name="internal-runtime")
    assert not installed
    response = run(gateway, tmp_path, projectRoot=str(project), message=f"Install {package_id}.")
    attempts = [step for step in response["steps"] if step["tool"] == tool_name]
    assert len(attempts) == 1, (response["plan"], response["steps"])
    step, = attempts
    if mode == "approval":
        assert step["status"] == "awaiting_approval", step
        assert not installed
        assert gateway.approval_transactions.list_approvals()
    else:
        assert installed == [(package_id, "vrc-get")], step
    if mode == "auto":
        assert reviewed == ["vrcforge_install_vpm_package"]


def _set_mode(gateway: AgentGateway, mode: str) -> None:
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = mode
    config.roslyn_risk_acknowledged = mode == "roslyn_full_auto"
    gateway.external_config.save_config(config)


def _question_gateway(tmp_path: Path, replies: list[object]) -> tuple[AgentGateway, NativeModel]:
    gateway, model = _write_gateway(tmp_path, replies, [])
    gateway.register_tool(
        "vrcforge_ask_user",
        "When to use: ask one bounded user question. When NOT to use: otherwise.",
        "plan/preview",
        gateway.continuations.create_runtime_question,
        effect="session",
    )
    return gateway, model


def _write_gateway_for_mode(
    tmp_path: Path, replies: list[object], *, handler_result: dict | None = None,
) -> tuple[AgentGateway, NativeModel, list[dict]]:
    project = tmp_path / "UnityProject"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True, exist_ok=True)
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    invoked: list[dict] = []

    def handler(arguments: dict) -> dict:
        invoked.append(dict(arguments))
        if handler_result is not None:
            return dict(handler_result)
        target = project / "after.txt"
        value = str(arguments.get("value", ""))
        target.write_text(value, encoding="utf-8")
        stored_value = target.read_text(encoding="utf-8")
        verified = stored_value == value
        return {"ok": verified, "status": "written", "commitState": "complete", "committed": True, "persistedReadback": verified,
                "readback": {"value": stored_value}}

    gateway.register_tool(
        "fixture_write",
        "When to use: write the fixture. When NOT to use: when no write is requested.",
        "write/fixture",
        handler,
        write=True,
    )
    gateway.approval_transactions.register_write_handler(
        "fixture_write", "Write the fixture.", "medium", handler,
    )
    gateway.approval_transactions.checkpoint_prepare_handler = lambda _root: {"ok": True}
    model = NativeModel(replies)
    gateway.bind_runtime_planner(RuntimePlannerService(
        catalog=_TestRuntimePlannerCatalog(gateway),
        desktop=_TestRuntimePlannerDesktop(gateway),
        model=model,
        turn=NativeTurn(),
    ))
    return gateway, model, invoked


def _question_run(gateway: AgentGateway, tmp_path: Path, *, client_turn_id: str) -> dict:
    return gateway.turns.run_turn({
        "message": "ask before continuing",
        "sessionId": "permission-mode-question",
        "clientTurnId": client_turn_id,
        "projectRoot": str(tmp_path),
        "maxAgenticTurns": 5,
    })


@pytest.mark.parametrize("mode", MODES)
def test_native_question_answer_continuation_uses_same_owner_in_all_permission_modes(
    tmp_path: Path, mode: str,
) -> None:
    completed: list[dict] = []
    completed_event = threading.Event()
    gateway, model = _question_gateway(tmp_path, [
        call("question-1", "vrcforge_ask_user", {"question": "Continue?"}),
        {"role": "assistant", "content": "continued"},
    ])
    _set_mode(gateway, mode)
    gateway.turns._runtime_turn_completed = lambda payload: (completed.append(payload), completed_event.set())

    first = _question_run(gateway, tmp_path, client_turn_id=f"question-{mode}")
    assert first["plan"]["nextStep"] == "needs_user_action"
    question = gateway.questions.list(
        session_id="permission-mode-question", project_root=str(tmp_path), include_answered=True,
    )["questions"][0]
    answered = gateway.questions.answer(question["questionId"], {
        "sessionId": "permission-mode-question",
        "projectRoot": str(tmp_path),
        "answer": "yes",
    })

    assert answered["question"]["runtimeContinuationStatus"] in {"queued", "claimed", "delivered"}
    assert completed_event.wait(5)
    assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]
    assert completed and completed[0]["continuationSource"] == "question_answered"
    assert len(model.requests) >= 2


@pytest.mark.parametrize("mode", MODES)
def test_native_runtime_write_uses_real_approval_owner_for_each_permission_mode(
    tmp_path: Path, mode: str,
) -> None:
    gateway, _model, invoked = _write_gateway_for_mode(tmp_path, [
        call("phase-1", "vrcforge_runtime_action", {"action": "enter_execution"}),
        call("write-1", "fixture_write", {"projectRoot": str(tmp_path / "UnityProject"), "value": mode}),
        finish,
    ])
    _set_mode(gateway, mode)
    reviewed = []

    def allow_review(approval):
        assert gateway.approval_transactions.list_approvals() == []
        assert invoked == []
        reviewed.append(approval["targetTool"])
        return "allow_auto"

    gateway.approval_transactions.auto_approval_reviewer = allow_review

    message = f"Write {mode} to the fixture."
    initial = run(gateway, tmp_path / "UnityProject", clientTurnId=f"write-{mode}", message=message)
    if mode == "approval":
        assert initial["write"]["status"] == "awaiting_approval"
        approval_id = initial["approval_id"]
        approval = gateway._approvals[approval_id]
        assert approval["permissionMode"] == "approval"
        gateway.approval_transactions.approve(approval_id)
        applied = gateway.approval_transactions.apply_approved({"approval_id": approval_id})
        assert applied["status"] == "done"
        resumed = gateway.continuations.resume_runtime_task_after_approval(approval, applied)
        assert resumed["plan"]["nextStep"] == "done"
    else:
        assert initial["write"]["status"] == "done"
        assert (tmp_path / "UnityProject" / "after.txt").read_text(encoding="utf-8") == mode
        assert initial["plan"]["nextStep"] == "done"

    assert invoked == [{"projectRoot": str(tmp_path / "UnityProject"), "value": mode}]
    assert reviewed == (["fixture_write"] if mode == "auto" else [])


def test_native_approved_prewrite_failure_resumes_planner_without_replaying_write(tmp_path: Path) -> None:
    failure = {
        "ok": False, "status": "failed", "error": "fixture preflight failure",
        "mutationStarted": False, "saved": False, "safeToRetry": True,
        "committed": False, "commitState": "not_started",
    }
    decision = "The write was rejected before mutation; I can explain the next step."
    gateway, model, invoked = _write_gateway_for_mode(tmp_path, [
        call("phase-1", "vrcforge_runtime_action", {"action": "enter_execution"}),
        call("write-1", "fixture_write", {"projectRoot": str(tmp_path / "UnityProject"), "value": "retry"}),
        call("prewrite-final", "vrcforge_runtime_action", {
            "action": "reply", "reply": decision, "completion_claim": {"satisfied": False},
        }),
    ], handler_result=failure)
    _set_mode(gateway, "approval")

    initial = _run(gateway, tmp_path, clientTurnId="write-approval-recoverable")
    assert initial["write"]["status"] == "awaiting_approval"
    approval_id = initial["approval_id"]
    approval = gateway._approvals[approval_id]
    gateway.approval_transactions.approve(approval_id)
    applied = gateway.approval_transactions.apply_approved({"approval_id": approval_id})
    assert applied["status"] == "not_executed"
    assert applied["error"] == failure["error"]
    assert applied["writeFailure"]["mutationStarted"] is False
    assert applied["writeFailure"]["checkpointRecoveryRequired"] is False
    assert applied["next"]["action"] == "call_tool"
    assert applied["next"]["tool"] != "fixture_write"
    resumed = gateway.continuations.resume_runtime_task_after_approval(approval, applied)

    assert len(model.requests) == 3
    assert invoked == [{"projectRoot": str(tmp_path / "UnityProject"), "value": "retry"}]
    write_messages = [
        row for row in model.requests[-1]["messages"]
        if row["role"] == "tool" and row["tool_call_id"] == "write-1"
    ]
    assert len(write_messages) == 1
    write_observation = json.loads(write_messages[0]["content"])
    assert write_observation["status"] == "failed"
    assert any(failure["error"] in item["observation"] for item in write_observation["observations"])
    assert resumed["plan"]["reply"] == decision
    assert resumed["plan"].get("completionClaim", {}).get("satisfied") is not True


@pytest.mark.parametrize("mode", ["approval", "roslyn_full_auto"])
def test_native_texture_prewrite_rejection_reaches_model_and_app_without_retry(tmp_path, monkeypatch, mode):
    message = "该文件在预览后被修改"
    core_reply = {"isError": True, "structuredContent": {"success": False,
        "code": "texture_import_settings_rejected", "error": message, "data": {
            "failureLayer": "unity_core_tool", "failurePhase": "pre_mutation_validation",
            "toolRoutingStarted": True, "mutationStarted": False, "committed": False,
            "commitState": "not_started", "commitStateKnown": True, "retryable": False,
            "checkpointRecoveryRequired": False, "temporaryCleanupRequired": False,
        }}}
    monkeypatch.setattr(approved_writes, "load_dashboard_settings", lambda _: None)
    core_calls = []

    def invoke(_settings, name, arguments, *, preserve_tool_error):
        assert preserve_tool_error
        core_calls.append((name, arguments))
        return backend_values.McpResult(exit_code=1, stdout="", stderr="", payload=core_reply)

    monkeypatch.setattr(approved_writes, "invoke_unity_mcp", invoke)
    decision = "文件在预览后有变更，我先停在这里。"

    def decide(request):
        tool_messages = [row for row in request["messages"] if row["role"] == "tool"]
        assert any(message in json.dumps(row, ensure_ascii=False) for row in tool_messages)
        return call("texture-rejection-final", "vrcforge_runtime_action", {
            "action": "reply", "reply": decision, "completion_claim": {"satisfied": False},
        })

    project = str(tmp_path / "UnityProject")
    gateway, model, _ = _write_gateway_for_mode(tmp_path, [
        call("enter", "vrcforge_runtime_action", {"action": "enter_execution"}),
        call("write", "fixture_write", {"projectRoot": project, "value": "texture"}),
        decide,
    ])
    _set_mode(gateway, mode)
    gateway.approval_transactions._ports.state.write_handlers["fixture_write"].handler = (
        lambda _: approved_writes.unity_mcp_write_sync({"toolName": "vrc_set_texture_import_settings",
            "projectPath": project, "arguments": {"textureAssetPath": "Assets/Cloth.png"}})
    )
    user_message = "Apply the selected texture edit."
    first = run(gateway, tmp_path / "UnityProject", clientTurnId="texture-file-modified", message=user_message)
    if mode == "approval":
        approval_id = first["approval_id"]
        gateway.approval_transactions.approve(approval_id)
        applied = gateway.approval_transactions.apply_approved({"approval_id": approval_id})
        resumed = gateway.continuations.resume_runtime_task_after_approval(applied["approval"], applied)
    else:
        resumed = first
        applied = first["write"]
    assert applied["error"] == message
    failure = applied.get("writeFailure") or applied.get("result") or {}
    assert failure.get("safeToRetry") is not True
    assert failure.get("checkpointRecoveryRequired") is False, applied
    assert gateway.approval_transactions._ports.checkpoint.active_apply_recoveries() == []

    assert len(model.requests) == 3
    assert len(core_calls) == 1
    assert resumed["plan"]["reply"] == decision
    assert gateway.questions.list(session_id=first["sessionId"])["questions"] == []
    projected = public_approval_http_payload({"ok": True, "execution": applied, "continuation": resumed})
    assert projected["execution"]["error"] == message
    assert projected["continuation"]["plan"]["reply"] == decision


@pytest.mark.parametrize("reviewer_setup", ["missing", "exception", "not_applicable"])
def test_native_auto_unavailable_reviewer_requires_manual_approval(
    tmp_path: Path, reviewer_setup: str,
) -> None:
    gateway, _model, invoked = _write_gateway_for_mode(tmp_path, [
        call("phase-1", "vrcforge_runtime_action", {"action": "enter_execution"}),
        call("write-1", "fixture_write", {"projectRoot": str(tmp_path / "UnityProject"), "value": reviewer_setup}),
    ])
    _set_mode(gateway, "auto")
    if reviewer_setup == "exception":
        def fail_review(_approval):
            raise RuntimeError("reviewer unavailable")
        gateway.approval_transactions.auto_approval_reviewer = fail_review
    elif reviewer_setup == "not_applicable":
        gateway.approval_transactions.auto_approval_reviewer = lambda _approval: "not_applicable"

    result = _run(gateway, tmp_path, clientTurnId=f"write-auto-{reviewer_setup}")

    assert result["write"]["status"] == "awaiting_approval"
    [approval] = gateway.approval_transactions.list_approvals()
    assert approval["id"] == result["approval_id"]
    assert approval["status"] == "pending"
    assert "review" in approval["explicitApprovalReason"]
    assert invoked == []
    gateway.approval_transactions.approve(approval["id"])
    applied = gateway.approval_transactions.apply_approved({"approval_id": approval["id"]})
    assert applied["status"] == "done"
    assert gateway.approval_transactions.apply_approved({"approval_id": approval["id"]}) == applied
    assert invoked == [{"projectRoot": str(tmp_path / "UnityProject"), "value": reviewer_setup}]


def test_native_auto_reviewer_manual_keeps_low_risk_write_pending(tmp_path: Path) -> None:
    gateway, _model, invoked = _write_gateway_for_mode(tmp_path, [
        call("phase-1", "vrcforge_runtime_action", {"action": "enter_execution"}),
        call("write-1", "fixture_write", {"projectRoot": str(tmp_path / "UnityProject"), "value": "review"}),
    ])
    _set_mode(gateway, "auto")
    def deny_review(_approval):
        assert gateway.approval_transactions.list_approvals() == []
        return "manual"

    gateway.approval_transactions.auto_approval_reviewer = deny_review

    initial = _run(gateway, tmp_path, clientTurnId="write-auto-review")

    assert initial["write"]["status"] == "awaiting_approval"
    assert gateway._approvals[next(iter(gateway._approvals))]["permissionMode"] == "auto"
    assert invoked == []


def test_native_auto_still_honors_handler_manual_policy(tmp_path: Path) -> None:
    gateway, _model, invoked = _write_gateway_for_mode(tmp_path, [
        call("phase-1", "vrcforge_runtime_action", {"action": "enter_execution"}),
        call("write-1", "fixture_write", {"projectRoot": str(tmp_path / "UnityProject"), "value": "manual"}),
    ])
    gateway.approval_transactions._ports.state.write_handlers["fixture_write"].manual_approval_resolver = (
        lambda _arguments, _preview: "This fixture always requires manual approval."
    )
    _set_mode(gateway, "auto")

    initial = _run(gateway, tmp_path, clientTurnId="write-full-manual")

    assert initial["write"]["status"] == "awaiting_approval"
    approval = gateway._approvals[next(iter(gateway._approvals))]
    assert approval["explicitApprovalReason"] == "This fixture always requires manual approval."
    assert invoked == []


@pytest.mark.parametrize("mode", ("auto", "roslyn_full_auto"))
def test_native_question_stop_is_exact_and_blocks_only_that_continuation(
    tmp_path: Path, mode: str,
) -> None:
    gateway, _model = _question_gateway(tmp_path, [
        call("question-stop", "vrcforge_ask_user", {"question": "Stop me?"}),
    ])
    _set_mode(gateway, mode)
    client_turn_id = f"stop-{mode}"
    result = _question_run(gateway, tmp_path, client_turn_id=client_turn_id)
    assert result["plan"]["nextStep"] == "needs_user_action"
    question = gateway.questions.list(
        session_id="permission-mode-question", include_answered=True,
    )["questions"][0]

    cancelled = gateway.turns.cancellation.request_runtime_cancel({
        "sessionId": "permission-mode-question",
        "clientTurnId": client_turn_id,
    })
    assert cancelled["status"] == "cancel_requested"
    with pytest.raises(AgentQuestionServiceError, match="stopped"):
        gateway.questions.answer(question["questionId"], {
            "sessionId": "permission-mode-question", "answer": "yes",
        })
    state = gateway.questions.list(include_answered=True)["questions"][0]
    assert state["status"] == "cancelled"


@pytest.mark.parametrize("mode", ["approval", "roslyn_full_auto"])
@pytest.mark.parametrize("evidence,tail", [
    (None, ""), ("invoke", ""), ("inspect", ""),
    (None, "write"), ("inspect", "write"), (None, "dependency"), (None, "first_dependency"), (None, "stop"),
])
def test_confirmed_dispatch_can_observe_the_window_without_claiming_plugin_completion(tmp_path, monkeypatch, mode, evidence, tail):
    from tests.test_native_call_batch import batch
    from tests.test_native_operation_projection import DELTA, create_todo
    from tests.test_native_runtime_continuations import _binding
    from tests.test_native_approval_success import _project

    project = _project(tmp_path)
    menu = "vrcforge_execute_unity_editor_menu"
    inspect = "vrcforge_inspect_editor_capabilities"
    args = {"projectPath": str(project), "menuItemPath": "Window/Test", "selectionGlobalObjectIds": []}
    observe = {"id": "inspect", "tool": inspect, "arguments": {"projectPath": str(project), "kind": "windows"}}
    steps = [{"id": "invoke", "tool": menu, "arguments": args}]
    if tail != "first_dependency":
        steps.append(observe)
    skipped = []
    if tail in {"dependency", "first_dependency"}:
        skipped.extend([
            {**observe, "id": "dependent", "arguments": {**observe["arguments"],
                                                       "kind": {"$from": "invoke", "pointer": "/state"}}},
            {**observe, "id": "later"},
        ])
    if tail:
        skipped.extend([{"id": "edit", "tool": menu, "arguments": {**args, "menuItemPath": "Window/Other"}},
                        {**observe, "id": "after"}])
    proposal = batch(*steps, *skipped, progressDelta={**DELTA, "stepId": evidence} if evidence else DELTA)
    model = NativeModel([proposal, finish])
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    todo = create_todo(gateway, project)
    _set_mode(gateway, mode)
    owner = gateway.approval_transactions
    calls = []

    def invoke(_):
        calls.append("invoke")
        return {"triggered": True, "state": "invoked", "resultVerification": "pending", "menuItemPath": "Window/Test",
                "checkpointRecoveryRequired": False}

    handler = composition.AGENT_GATEWAY._write_handlers[menu]
    owner.register_write_handler(menu, handler.description, "medium", invoke, pre_write_checkpoint_required=False,
        manual_approval_resolver=lambda *_: "Confirm dispatch." if mode == "approval" else "",
        batch_independent=handler.batch_independent)
    def inspect_windows(_):
        calls.append("inspect")
        if tail == "stop":
            gateway.turns.cancellation.request_runtime_cancel({"sessionId": "native-session"})
        return {"items": [{"title": "Test"}]}

    gateway.register_tool(inspect, "Inspect windows.", "read/debug", inspect_windows, write=False)
    monkeypatch.setattr(composition, "AGENT_GATEWAY", gateway)
    gateway.bind_runtime_planner(RuntimePlannerService(catalog=composition.create_runtime_planner_catalog(),
        desktop=_TestRuntimePlannerDesktop(gateway), model=model, turn=NativeTurn()))
    out = run(gateway, project, message="Invoke the menu, then inspect the window.", maxAgenticTurns=2)
    if mode == "approval":
        pending = gateway._approvals[out["approval_id"]]
        owner.approve(pending["id"])
        applied = owner.apply_approved({"approval_id": pending["id"]})
        gateway.continuations.resume_runtime_task_after_approval(pending, applied)
    history = gateway.runtime_sessions.native_conversation("native-session", binding=_binding(project))
    wire, = [json.loads(row["content"]) for row in history["messages"] if row.get("tool_call_id") == "group"]
    assert calls == [step["id"] for step in steps], str(wire)[:480]
    assert len(wire["observations"]) == len(steps)
    assert wire["batch"]["notExecuted"] == [step["id"] for step in skipped]
    if tail:
        assert wire["batch"]["stopped"] == ("cancelled" if tail == "stop" else "pending")
    if tail in {"dependency", "first_dependency"}:
        assert wire["batch"]["sourceReceipt"]["stepId"] == "invoke"
        assert wire["batch"]["blockedInputs"] == [f"steps[{len(steps)}].arguments.kind"]
        assert "failedStepIds" not in wire["batch"]
    assert wire["batch"]["pendingStepIds"] == ["invoke"] and not wire["batch"].get("committedStepIds")
    assert "invoked" in str(wire["observations"]) and "Test" in str(wire["observations"])
    assert todo() == ("completed" if evidence == "inspect" else "pending")


@pytest.mark.parametrize("mode", ["approval", "roslyn_full_auto"])
def test_install_batch_uses_each_new_manifest_and_its_own_approval(tmp_path, monkeypatch, mode):
    from tests.test_native_call_batch import batch
    from tests.test_native_approval_success import _project
    from tests.test_native_runtime_continuations import _binding

    project = _project(tmp_path)
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    _set_mode(gateway, mode)
    owner = gateway.approval_transactions
    packages = ("org.example.first", "org.example.second")
    wrapper = "vrcforge_package_install_request"
    proposed = batch(*({"id": str(index), "tool": "unity_package_install_request",
                        "arguments": {"projectPath": str(project), "packageId": package, "preferredManager": "vrc-get"}}
                       for index, package in enumerate(packages)))
    model = NativeModel([call("load", "load_internal_tool_block", {"block": "project_environment/assets_packages",
                         "tools": ["unity_package_install_request"]}), proposed, finish])
    original = composition.AGENT_GATEWAY._tools[wrapper]
    loader = composition.AGENT_GATEWAY._tools["vrcforge_load_internal_tool_block"]
    registered = composition.AGENT_GATEWAY._write_handlers["vrcforge_install_vpm_package"]
    workflow = PackageInstallWorkflowService(replace(composition.PACKAGE_INSTALL_WORKFLOWS._ports,
                                                      create_apply_request=owner.create_apply_request))
    installed, seen = [], []

    def plan(args):
        seen.append(list(installed))
        return {"ok": True, "projectPath": str(project), "packageId": args["packageId"],
                "packageState": {"installed": False}, "canExecuteCommandInstall": True}

    monkeypatch.setattr(workflow, "plan_install", plan)
    gateway._tools[wrapper] = replace(original, handler=workflow.request_install)
    gateway.register_tool(loader.name, loader.description, loader.category, loader.handler, write=False)
    owner.register_write_handler(registered.name, registered.description, "medium",
        lambda args: installed.append(args["packageId"]) or {"ok": True, "committed": True, "verified": True,
            "readback": {"packageId": args["packageId"], "version": "1.0.0"}},
        pre_write_checkpoint_required=False, batch_independent=registered.batch_independent)
    monkeypatch.setattr(composition, "AGENT_GATEWAY", gateway)
    gateway.bind_runtime_planner(RuntimePlannerService(catalog=composition.create_runtime_planner_catalog(),
        desktop=_TestRuntimePlannerDesktop(gateway), model=model, turn=NativeTurn()))
    bind_tool_blocks(monkeypatch, composition, gateway)
    out = run(gateway, project, message="Install both packages.", maxAgenticTurns=3)
    if mode == "approval":
        for index in range(2):
            assert installed == list(packages[:index])
            pending = gateway._approvals[out["approval_id"]]
            owner.approve(pending["id"])
            applied = owner.apply_approved({"approval_id": pending["id"]})
            out = gateway.continuations.resume_runtime_task_after_approval(pending, applied)
    history = gateway.runtime_sessions.native_conversation("native-session", binding=_binding(project))
    wire, = [json.loads(row["content"]) for row in history["messages"] if row.get("tool_call_id") == "group"]
    assert installed == list(packages) and seen == [[], [packages[0]]], str(wire)[:480]
    assert wire["batch"]["committedStepIds"] == ["0", "1"]
