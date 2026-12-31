from __future__ import annotations

import ast
import copy
import json
import subprocess
import tempfile
from dataclasses import replace
from pathlib import Path

import pytest

from backend.tools.contracts import AgentGatewayError
from backend.approval.transactions import AgentApprovalTransactionService, ApprovalGoalPorts
from backend.host.gateway import AgentGateway
from backend.agent.settlement import explicit_corrective_tool_failure
from agent_shell_service import ShellApprovalRequest


REPO_ROOT = Path(__file__).parents[1]


def _gateway(root: Path) -> AgentGateway:
    return AgentGateway(root / "config.json", root / "audit")


@pytest.mark.parametrize("change", ["", "new_asset", "new_target", "preview_only", "new_operation", "edited", "closed", "revised"])
def test_custom_answer_cannot_extend_an_existing_asset_assignment(tmp_path, change):
    gateway = _gateway(tmp_path)
    service = gateway.approval_transactions
    config = gateway.external_config.ensure_config()
    config.execution_mode = "roslyn_full_auto"
    config.enabled = True
    gateway.external_config.save_config(config)
    writes, reviews = [], []
    service.auto_approval_reviewer = lambda record: reviews.append(record) or "manual"
    service.register_write_handler("fixture_edit", "Edit a project asset.", "low",
                                   lambda args: writes.append(args) or {"ok": True}, pre_write_checkpoint_required=False)
    root = tmp_path.as_posix()
    owner = {"projectPath": root, "objectPath": "A"}
    target = {**owner, "assetPath": "Assets/original.asset"}
    request = {"inputId": "question-answer:q", "questionKind": "decision", "selectedOptionId": "custom",
               "text": "Adjust this one", "question": "Which one?", "assignmentObjective": "Edit the set",
               "assignmentTaskId": "active", "answerTaskId": "active",
               "openWork": [{"progressId": "one", "instanceId": "a", "title": "Adjust", "status": "in_progress"}]}
    completed = {"kind": "write", "status": "completed", "outcome": {"status": "done"}, "target": owner}
    actions = [
        {**completed, "actionId": "create", "tool": "create", "outcome": {
            "status": "done", "verification": {"state": "passed"}, "references": {"assetPath": target["assetPath"]}}},
        {**completed, "actionId": "edit", "tool": "fixture_edit"},
        {**completed, "actionId": "inspect", "kind": "skill", "tool": "preview", "target": target},
    ]
    arguments = {**target, "value": 12}
    if change == "new_asset":
        arguments["assetPath"] = "Assets/other.asset"
        actions[-1]["target"] = {**target, "assetPath": arguments["assetPath"]}
    elif change == "new_target":
        arguments["objectPath"] = "B"
    elif change == "preview_only":
        actions[0]["kind"] = "skill"
    elif change == "new_operation":
        actions[1]["tool"] = "different"
    elif change == "edited":
        request["replacesClientTurnId"] = "earlier"
    elif change == "closed":
        request["openWork"][0]["status"] = "completed"
    elif change == "revised":
        request.update(revisionOf="proposal", requestedRevision={"reason": "Do not edit A. Use B instead."})
    context = {"taskId": "active", "sessionId": "s", "projectRoot": root, "actions": actions,
               "schema": "vrcforge.agent_task_loop.v2", "objective": "Edit the set", "currentWriteRequest": request}
    if change == "revised":
        context["approvalRevisionUsed"] = True
    if change:
        with pytest.raises(AgentGatewayError) as denied:
            service.create_apply_request({"targetTool": "fixture_edit", "arguments": arguments},
                                         task_context=context, internal_runtime=True)
        assert denied.value.status_code == 403
        assert not any(row["status"] == "pending" for row in service.list_approvals())
        assert not writes
    else:
        result = service.create_apply_request({"targetTool": "fixture_edit", "arguments": arguments},
                                              task_context=context, internal_runtime=True)
        assert writes and result["approval"]["status"] == "applied"
    assert bool(reviews) == bool(change)


def test_shell_approval_reads_return_independent_snapshots(tmp_path: Path) -> None:
    approvals = _gateway(tmp_path).shell._ports.approvals
    created = approvals.create(ShellApprovalRequest(
        agent_name="fixture", target_tool="vrcforge_shell_execute",
        arguments={"command": "echo fixture", "env": {"FIXTURE": "original"}},
        reason="fixture", preview={}, risk_level="high", user_constraints=None,
        requires_explicit_approval=True, explicit_approval_reason="fixture", goal_delivery_id="",
    ))
    approval_id = created["id"]
    approvals.update_metadata(approval_id, {"sessionId": "session", "turnId": "turn"})
    assert "turnId" not in created
    assert created["arguments"]["environmentNames"] == ["FIXTURE"]

    pending = approvals.find_pending_shell("session", "turn")
    by_id = approvals.find(approval_id)
    assert pending is not None and by_id is not None
    assert pending == by_id
    pending["arguments"]["env"]["FIXTURE"] = "modified"
    by_id["status"] = "rejected"

    current = approvals.find_pending_shell("session", "turn")
    assert current is not None
    assert current["status"] == "pending"
    assert current["arguments"]["env"] == {"FIXTURE": "original"}


def test_full_permission_history_survives_downgrade_and_restart_without_acknowledgement(tmp_path: Path) -> None:
    gateway = _gateway(tmp_path)
    service = gateway.approval_transactions
    assert service.permission_state()["roslynFullAutoEverEnabled"] is False
    lower = service.update_permission_state("auto", acknowledge_roslyn_risk=True)["permission"]
    assert lower["roslynFullAutoEverEnabled"] is False
    assert lower["roslynRiskAcknowledged"] is False

    full = service.update_permission_state("roslyn_full_auto")["permission"]
    assert full["fullPermission"] is True
    assert full["roslynFullAutoEverEnabled"] is True
    assert full["roslynRiskAcknowledged"] is False
    assert full["allowRoslynAdvanced"] is False
    service.update_permission_state("approval")

    restarted = _gateway(tmp_path)
    readback = restarted.approval_transactions.permission_state()
    assert readback["executionMode"] == "approval"
    assert readback["fullPermission"] is False
    assert readback["roslynFullAutoEverEnabled"] is True
    assert readback["roslynRiskAcknowledged"] is False
    assert restarted.settings.advanced_settings_state()["roslynFullAutoEverEnabled"] is True


@pytest.mark.parametrize(("last_mode", "risk_acknowledged"), [("roslyn_full_auto", False), ("approval", True)])
def test_full_permission_history_uses_positive_evidence_in_legacy_config(
    tmp_path: Path, last_mode: str, risk_acknowledged: bool,
) -> None:
    gateway = _gateway(tmp_path)
    gateway.external_config.ensure_config()
    raw = json.loads(gateway.external_config.path.read_text(encoding="utf-8"))
    raw.pop("roslyn_full_auto_ever_enabled", None)
    raw.update(execution_mode=last_mode, roslyn_risk_acknowledged=risk_acknowledged)
    gateway.external_config.path.write_text(json.dumps(raw), encoding="utf-8")

    service = _gateway(tmp_path).approval_transactions
    readback = service.permission_state()
    assert readback["executionMode"] == last_mode
    assert readback["roslynFullAutoEverEnabled"] is True
    assert readback["roslynRiskAcknowledged"] is risk_acknowledged
    assert service.update_permission_state("approval")["permission"]["fullPermission"] is False
    assert _gateway(tmp_path).approval_transactions.permission_state()["roslynFullAutoEverEnabled"] is True


@pytest.mark.parametrize("error_type", [RuntimeError, AgentGatewayError])
def test_internal_preparation_failure_reaches_native_observation_with_cause(tmp_path: Path, error_type) -> None:
    from test_runtime_planner_service import service as planner_service
    gateway = _gateway(tmp_path)
    def reject(_args, _preview):
        raise error_type("Prepared outfit expected asset path is invalid.")
    gateway.approval_transactions.register_write_handler(
        "vrcforge_import_outfit_package", "Import local clothes", "high",
        lambda _args: pytest.fail("Preparation failure must not invoke the writer"),
        request_preparer=reject,
    )
    result = gateway.approval_transactions._execute_write_request(
        "vrcforge_import_outfit_package", {}, "fixture-native-agent",
    )
    assert result["status"] == "not_executed", result
    assert result["outcome"]["status"] == "not_executed"
    assert result["result"]["writeFailure"]["mutationStarted"] is False
    assert result["result"]["writeFailure"]["committed"] is False
    assert "Prepared outfit expected asset path is invalid." in json.dumps(result)
    observation = planner_service().projection.observe_result({"kind":"write", **result})
    assert observation["outcome"]["status"] == "not_executed"
    assert "Prepared outfit expected asset path is invalid." in json.dumps(observation)
    assert gateway._approvals == {}


def test_internal_write_exception_keeps_unknown_mutation_unknown(tmp_path: Path, monkeypatch) -> None:
    gateway = _gateway(tmp_path)
    def reject(*_args, **_kwargs):
        raise AgentGatewayError("Write outcome unknown after transport failure")
    monkeypatch.setattr(AgentApprovalTransactionService, "create_apply_request", reject)
    gateway.approval_transactions.register_write_handler(
        "vrcforge_fixture_unknown", "Write fixture", "high", lambda _args: {},
    )
    result = gateway.approval_transactions._execute_write_request(
        "vrcforge_fixture_unknown", {}, "fixture-native-agent",
    )
    assert result["outcome"]["status"] == "unknown"
    assert result["result"]["writeFailure"]["mutationStarted"] is None
    assert result["result"]["writeFailure"]["committed"] is None


def test_auto_approved_write_blocked_by_recovery_keeps_no_write_facts(tmp_path: Path) -> None:
    gateway = _gateway(tmp_path)
    project = tmp_path / "UnityProject"
    project.mkdir()
    handler_calls: list[dict] = []
    active_recovery = {
        "id": "recovery-blocked-write",
        "checkpointId": "checkpoint-before-write",
        "projectRoot": str(project),
        "targetTool": "vrcforge_fixture_prior_write",
        "status": "needs_recovery",
        "blockingWrites": True,
    }
    ports = gateway.approval_transactions._ports
    checkpoint_port = replace(
        ports.checkpoint,
        active_apply_recoveries=lambda: [dict(active_recovery)],
    )
    gateway.approval_transactions._ports = replace(
        ports, checkpoint=checkpoint_port,
    )
    gateway.approval_transactions.register_write_handler(
        "vrcforge_fixture_blocked_write",
        "Blocked write fixture.",
        "low",
        lambda arguments: handler_calls.append(arguments) or {"ok": True},
        pre_write_checkpoint_required=False,
    )
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "roslyn_full_auto"
    config.roslyn_risk_acknowledged = True
    config.allow_roslyn_advanced = True
    gateway.external_config.save_config(config)

    result = gateway.approval_transactions._execute_write_request(
        "vrcforge_fixture_blocked_write",
        {"projectRoot": str(project)},
        "fixture-native-agent",
    )

    assert result["status"] == "pending", result
    assert result["outcome"]["status"] == "pending", result
    assert len(handler_calls) == 1
    assert gateway.approval_transactions._ports.checkpoint.active_apply_recoveries()


@pytest.mark.parametrize(
    ("mode", "tool", "expected_status"),
    [
        ("roslyn_full_auto", "vrcforge_toggle_scene_object", "approved"),
        ("approval", "vrcforge_toggle_scene_object", "pending"),
        ("roslyn_full_auto", "vrcforge_install_user_unity_tools", "approved"),
        ("approval", "vrcforge_install_user_unity_tools", "pending"),
    ],
)
def test_first_visible_write_state_matches_approval_policy(
    tmp_path: Path, mode: str, tool: str, expected_status: str,
) -> None:
    gateway = _gateway(tmp_path)
    service = gateway.approval_transactions
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = mode
    config.roslyn_risk_acknowledged = True
    gateway.external_config.save_config(config)
    states_at_creation = []
    handler_calls = []
    ports = service._ports

    def observe_audit(event: dict) -> None:
        if event["event"] in {"approval_requested", "approval_approved"}:
            states_at_creation.append([item["status"] for item in service.list_approvals()])
        ports.append_audit(event)

    def observe_activity(reason: str) -> None:
        if reason == "approval_transition":
            states_at_creation.append([item["status"] for item in service.list_approvals()])
        ports.signal_background_activity(reason)

    service._ports = replace(
        ports, append_audit=observe_audit, signal_background_activity=observe_activity,
    )
    service.register_write_handler(
        tool, "Replay a write approval", "low",
        lambda arguments: handler_calls.append(arguments) or {"ok": True},
        pre_write_checkpoint_required=False,
        manual_approval_resolver=lambda *_: "Editor code requires confirmation.",
    )
    result = service.create_apply_request({"targetTool": tool, "arguments": {}})

    assert states_at_creation
    assert all(states == [expected_status] for states in states_at_creation)
    assert result["status"] == "pending"
    assert service.list_approvals()[0]["status"] == ("applied" if expected_status == "approved" else "pending")
    assert len(handler_calls) == (1 if expected_status == "approved" else 0)


def _class_definition(path: Path, class_name: str) -> ast.ClassDef:
    tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    return next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == class_name
    )


def test_approval_transaction_service_owns_no_second_state_or_runtime_resource() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        gateway = _gateway(Path(temp_dir))
        service = gateway.approval_transactions
        state = service._ports.state

        assert isinstance(service, AgentApprovalTransactionService)
        assert not hasattr(service, "_host")
        assert "__getattr__" not in AgentApprovalTransactionService.__dict__
        assert service._runtime_run_append.__self__ is gateway.runtime_runs
        assert isinstance(service._goal, ApprovalGoalPorts)
        assert service._goal.deny_approval.__self__ is gateway.goal
        assert service._goal.attach_terminal_resolution.__self__ is gateway.goal
        assert service._goal.delivery_for_approval.__self__ is gateway.goal
        assert service._goal.reconcile_missing_approvals.__self__ is gateway.goal
        assert state.approvals is gateway._approvals
        assert state.write_handlers is gateway._write_handlers
        assert state.in_flight_apply_writes is gateway._in_flight_apply_writes
        assert state.shared_state_lock is gateway._lock
        assert state.checkpoint_storage_lock is gateway._checkpoint_storage_lock
        assert service._ports.skills.write_lock is gateway.skills.write_lock


def test_pending_approval_does_not_expire_without_a_user_decision() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        gateway = _gateway(Path(temp_dir))
        gateway._approvals["patched"] = {
            "id": "patched",
            "status": "pending",
            "createdAt": "2026-08-07T00:00:00+00:00",
            "expiresAt": "2026-08-07T00:01:00+00:00",
        }
        approvals = gateway.approval_transactions.list_approvals(include_expired=True)
        assert approvals[0]["id"] == "patched"
        assert approvals[0]["status"] == "pending"
        assert "expiresAt" not in approvals[0]


def test_new_pending_approval_has_no_timeout() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        gateway = _gateway(Path(temp_dir))
        gateway.approval_transactions.register_write_handler(
            "vrcforge_fixture_write",
            "Write a fixture.",
            "medium",
            lambda _arguments: {"ok": True},
        )

        requested = gateway.approval_transactions.create_apply_request(
            {
                "target_tool": "vrcforge_fixture_write",
                "arguments": {"projectRoot": str(Path(temp_dir) / "Project")},
            }
        )

        assert requested["status"] == "pending"
        assert requested["approval"]["status"] == "pending"
        assert "expiresAt" not in requested["approval"]


def test_direct_approved_approval_publishes_native_history_reference_without_mutating_input(tmp_path):
    gateway = _gateway(tmp_path)
    service = gateway.approval_transactions
    task_context = {
        "sessionId": "direct-approved-session",
        "history": [{"role": "assistant", "content": "duplicate"}],
        "_nativeConversation": {
            "binding": "direct-approved-binding",
            "turnId": "direct-approved-turn",
            "messages": [{"role": "assistant", "content": "large native body"}],
        },
    }
    original = copy.deepcopy(task_context)

    approval = service._new_approval(  # noqa: SLF001 - direct approved intake regression
        "fixture-agent", "vrcforge_fixture_write", {"value": "direct"}, "fixture reason", {}, "medium",
        task_context=task_context, initial_status="approved",
    )

    assert task_context == original
    assert "_nativeConversation" not in approval["taskContext"]
    assert approval["taskContext"]["_nativeConversationRef"]["sessionId"] == "direct-approved-session"
    assert "history" not in approval["taskContext"]
    stored = gateway._approvals[approval["id"]]
    assert "_nativeConversation" not in stored["taskContext"]


def test_direct_approved_freeze_failure_reports_unstarted_write(tmp_path):
    from agent_task_loop import TASK_LOOP_SCHEMA

    gateway = _gateway(tmp_path)
    service = gateway.approval_transactions
    config = gateway.external_config.ensure_config()
    config.execution_mode = "roslyn_full_auto"
    gateway.external_config.save_config(config)
    calls = []
    service.register_write_handler("fixture_write", "Write a fixture.", "low", calls.append)
    blocked = tmp_path / "unavailable-store"
    blocked.write_text("occupied", encoding="utf-8")
    gateway._runtime_session_state._ports.native_history_store.directory = blocked

    with pytest.raises(AgentGatewayError) as caught:
        service.create_apply_request({"targetTool": "fixture_write"}, task_context={
            "schema": TASK_LOOP_SCHEMA, "objective": "Write a fixture", "sessionId": "s",
            "_nativeConversation": {"binding": "b", "turnId": "t", "messages": []},
        })

    error = caught.value
    assert error.status_code == 500
    assert isinstance(error.__cause__, OSError)
    assert "approval context" in str(error).lower()
    assert error.failure_phase == "approval_persistence"
    assert error.external_error["toolRoutingStarted"] is False
    assert error.external_error["mutationStarted"] is False
    assert error.external_error["committed"] is False
    assert calls == [] and not gateway._approvals


@pytest.mark.parametrize(("request_change", "mode"), [
    ({}, "roslyn_full_auto"),
    ({"outside": True}, "roslyn_full_auto"),
    ({"selectedOptionId": "skip"}, "roslyn_full_auto"),
    ({"selectedOptionId": "custom"}, "roslyn_full_auto"),
    ({"replacesClientTurnId": "prior"}, "roslyn_full_auto"),
    ({"inputId": "followup"}, "roslyn_full_auto"),
    ({"questionKind": "visual_checkpoint"}, "roslyn_full_auto"),
    ({"selectedOptionId": "unlisted"}, "roslyn_full_auto"),
    ({"assignmentTaskId": "another"}, "roslyn_full_auto"),
    ({"openWork": []}, "roslyn_full_auto"),
    ({"openWork": [{"progressId": "work", "instanceId": "one", "title": "Finish work", "status": "completed"}]}, "roslyn_full_auto"),
    ({}, "auto"),
])
def test_question_choice_alone_never_approves_a_write(tmp_path, request_change, mode):
    gateway = _gateway(tmp_path)
    config = gateway.external_config.ensure_config()
    config.execution_mode = mode
    config.roslyn_risk_acknowledged = True
    config.enabled = True
    gateway.external_config.save_config(config)
    writes, reviews = [], []
    service = gateway.approval_transactions
    service.auto_approval_reviewer = lambda record: reviews.append(record) or "manual"
    service.register_write_handler("fixture_choice_write", "Write fixture.", "low",
                                   lambda args: writes.append(args) or {"ok": True},
                                   pre_write_checkpoint_required=False)
    work = [{"progressId": "work", "instanceId": "one", "title": "Finish work", "status": "pending"}]
    request = {
        "inputId": "question-answer:q", "text": "First choice", "question": "Which option?",
        "answerTaskId": "active", "assignmentTaskId": "active", "assignmentObjective": "Finish the task",
        "questionKind": "decision", "selectedOptionId": "first",
        "questionOptions": [{"id": "first", "label": "First choice"}, {"id": "second", "label": "Second choice"}],
        "openWork": work,
    }
    request_change = dict(request_change)
    outside = request_change.pop("outside", False)
    extra = {"outputPath": str(tmp_path / "other" / "unselected.asset")} if outside else {}
    context = {"taskId": "active", "sessionId": "session", "projectRoot": str(tmp_path / "Project"),
               "schema": "vrcforge.agent_task_loop.v2", "objective": "Finish the task",
               "currentWriteRequest": {**request, **request_change}}
    request = {"targetTool": "fixture_choice_write",
               "arguments": {"projectRoot": context["projectRoot"], **extra}}
    if outside:
        result = service.create_apply_request(request, task_context=context, internal_runtime=True)
        assert not writes and not reviews
        assert result["approval"]["status"] == "pending"
        assert "outside the selected project" in result["approval"]["explicitApprovalReason"]
        assert "Auto Approve mode" not in result["approval"]["explicitApprovalReason"]
    elif mode == "roslyn_full_auto":
        with pytest.raises(AgentGatewayError) as denied:
            service.create_apply_request(request, task_context=context, internal_runtime=True)
        assert denied.value.status_code == 403
        assert not any(row["status"] == "pending" for row in service.list_approvals())
        assert len(reviews) == 1
        assert not writes
    else:
        result = service.create_apply_request(request, task_context=context, internal_runtime=True)
        assert not result.get("autoApproved") and not writes
        assert result["approval"]["status"] == "pending"
        assert len(reviews) == 1


@pytest.mark.parametrize(("mode", "has_code"), [
    ("roslyn_full_auto", False), ("roslyn_full_auto", True), ("auto", True),
])
def test_import_reviews_the_prepared_package_and_limits_each_decision(tmp_path, monkeypatch, mode, has_code):
    from backend.approval.review import AssignmentReview, review_auto_approval
    from tests.test_followup_write_scope import _active_context

    gateway = _gateway(tmp_path)
    config = gateway.external_config.ensure_config()
    config.execution_mode = mode
    config.roslyn_risk_acknowledged = mode == "roslyn_full_auto"
    gateway.external_config.save_config(config)
    service = gateway.approval_transactions
    reviews, executions = [], []
    project = tmp_path / "Project"
    context = _active_context(project, input_id="question-answer:package")
    context["currentWriteRequest"].update(
        answerTaskId=context["taskId"], questionKind="decision", question="Which package?", answerAction="option",
        selectedOptionId="a", text="A.unitypackage", questionOptions=[
            {"id": "a", "label": "A.unitypackage"}, {"id": "b", "label": "B.unitypackage"}],
    )
    scope = AssignmentReview()
    tool = "vrcforge_import_outfit_package"
    reason = "The proposed package was not selected."

    def decide(prompt):
        evidence = json.loads(prompt.splitlines()[-1])
        reviews.append(evidence)
        if Path(evidence["source"]["path"]).name == evidence["currentAnswer"]:
            return '{"decision":"allow_auto"}'
        return json.dumps({"decision": "deny" if mode == "roslyn_full_auto" else "manual", "reason": reason})

    def stop_before_apply(self, params, *, automatic_mode):
        executions.append(automatic_mode)
        return {"status": "done", "result": {"ok": True}}

    monkeypatch.setattr(type(service), "apply_approved", stop_before_apply)
    service.auto_approval_reviewer = lambda record: review_auto_approval(record, decide)
    service.register_write_handler(
        tool, "Import fixture.", "medium", lambda _: pytest.fail("Unexpected apply"),
        risk_level_resolver=lambda _: "high" if has_code else "medium",
        request_preparer=lambda args, _: (args, {
            "plan": {"source": {"path": str(tmp_path), "actualPackagePath": args["packagePath"]}},
            "importSummary": {"targetFolders": ["Assets/Fixture"], "fileCount": 1, "overwriteFiles": [],
                              "codePayloadPaths": ["Assets/Fixture/Editor.cs"] if has_code else []},
        }),
    )

    def request(package, *, initial=False):
        task = {**context, "objective": "Import A.unitypackage"}
        if initial:
            task.pop("currentWriteRequest")
        return service.create_apply_request(
            {"targetTool": tool, "arguments": {"projectRoot": str(project),
                                               "packagePath": str(tmp_path / f"{package}.unitypackage")}},
            task_context=task, internal_runtime=True, assignment_review=scope,
        )

    first, selected = request("A", initial=True), request("A")
    if mode == "auto":
        for result in (first, selected):
            assert result["approval"]["status"] == "pending"
            assert "Auto Approve mode" in result["approval"]["explicitApprovalReason"]
        assert not reviews and not executions
        return

    assert first["autoApproved"] and selected["autoApproved"]
    assert len(reviews) == 1 and executions == [mode, mode]
    with pytest.raises(AgentGatewayError) as denied:
        request("B")
    assert denied.value.status_code == 403 and reason in str(denied.value)
    assert all(row["status"] != "pending" for row in service.list_approvals())
    assert all(row["permissionMode"] == mode for row in reviews)
    assert [Path(row["source"]["path"]).name for row in reviews] == ["A.unitypackage", "B.unitypackage"]
    events = [json.loads(line) for line in gateway.audit.path.read_text(encoding="utf-8").splitlines()]
    event, = [row for row in events if row["event"] == "write_scope_checked"
              and row["targetTool"] == tool and row["reviewerDecision"] == "deny"]
    assert event["permissionMode"] == mode and event["reviewerReason"] == reason
    assert not event["manualPolicyRequired"]

    service.auto_approval_reviewer = lambda _: "resume_task"
    with pytest.raises(AgentGatewayError) as rejected_resume:
        request("B")
    assert rejected_resume.value.status_code == 403
    assert not scope.confirmed and executions == [mode, mode]


@pytest.mark.parametrize("review_result", ["allow_auto", "deny", "unavailable"])
def test_full_permission_preference_answer_does_not_create_manual_import_wait(
    tmp_path: Path, monkeypatch, review_result: str,
) -> None:
    from backend.approval.review import AssignmentReview, review_auto_approval
    from tests.test_followup_write_scope import _active_context

    gateway = _gateway(tmp_path)
    config = gateway.external_config.ensure_config()
    config.execution_mode = "roslyn_full_auto"
    config.auto_checkpoints_enabled = True
    gateway.external_config.save_config(config)
    service = gateway.approval_transactions
    project = tmp_path / "IsolatedAvatarProject"
    objective = "Use the outfit packages supplied with this avatar project and create a switchable wardrobe."
    context = _active_context(project, input_id="question-answer:default-outfit")
    context["objective"] = objective
    context["currentWriteRequest"].update(
        answerTaskId=context["taskId"], assignmentObjective=objective,
        questionKind="decision", question="Which avatar outfit is the default?",
        answerAction="option", selectedOptionId="native-avatar",
        text="Native avatar outfit", questionOptions=[
            {"id": "native-avatar", "label": "Native avatar outfit"},
            {"id": "long-coat", "label": "Long coat"},
        ],
    )
    records, executed = [], []
    package_name = "IncludedLayeredOutfit.unitypackage"
    tool = "vrcforge_import_outfit_package"

    def review_text(prompt: str) -> str:
        records.append(json.loads(prompt.splitlines()[-1]))
        if review_result == "unavailable":
            raise TimeoutError("isolated reviewer failure")
        return json.dumps({
            "decision": review_result,
            **({"reason": "The prepared package is outside the original avatar assignment."}
               if review_result == "deny" else {}),
        })

    def apply(self, params, *, automatic_mode):
        executed.append(params)
        assert automatic_mode == "roslyn_full_auto"
        return {"status": "applied", "result": {"ok": True}}

    monkeypatch.setattr(type(service), "apply_approved", apply)
    service.auto_approval_reviewer = lambda record: review_auto_approval(record, review_text)
    service.register_write_handler(
        tool, "Import the selected avatar outfit and its package dependencies.", "medium",
        lambda _: pytest.fail("Unexpected inline package apply"),
        risk_level_resolver=lambda _: "high",
        request_preparer=lambda args, _: (args, {
            "plan": {"source": {"path": str(tmp_path / "AuthorizedAvatarAssets"),
                                "actualPackagePath": args["packagePath"]}},
            "importSummary": {
                "targetFolders": ["Assets/ImportedOutfit"], "fileCount": 352,
                "overwriteFiles": [],
                "codePayloadPaths": [f"Assets/ImportedOutfit/Editor/{i}.cs" for i in range(28)],
            },
        }),
    )
    request = {
        "targetTool": tool,
        "arguments": {"projectRoot": str(project),
                      "packagePath": str(tmp_path / "AuthorizedAvatarAssets" / package_name)},
    }

    if review_result == "allow_auto":
        result = service.create_apply_request(request, task_context=context, internal_runtime=True,
                                              assignment_review=AssignmentReview())
        assert result["autoApproved"]
        assert len(executed) == 1
        assert not any(row["status"] == "pending" for row in service.list_approvals())
    else:
        with pytest.raises(AgentGatewayError) as denied:
            service.create_apply_request(request, task_context=context, internal_runtime=True,
                                         assignment_review=AssignmentReview())
        assert denied.value.status_code == 403
        assert not executed
        assert not any(row["status"] == "pending" for row in service.list_approvals())

    [review] = records
    assert review["userObjective"] == objective
    assert review["currentAnswer"] == "Native avatar outfit"
    assert review["question"] == "Which avatar outfit is the default?"
    assert review["selectedOptionId"] == "native-avatar"
    assert review["source"]["path"].endswith(package_name)
    assert review["importSummary"]["overwriteFiles"] == []
    assert len(review["importSummary"]["codePayloadPaths"]) == 28
    assert "IsolatedAvatarProject" not in json.dumps(review)
    audit = [json.loads(line) for line in gateway.audit.path.read_text(encoding="utf-8").splitlines()]
    [scope_check] = [row for row in audit if row["event"] == "write_scope_checked"]
    assert scope_check["permissionMode"] == "roslyn_full_auto"
    assert scope_check["targetTool"] == tool
    assert scope_check["reviewerDecision"] == review_result


def test_auto_import_without_summary_waits_for_manual_approval(tmp_path: Path) -> None:
    from backend.approval.review import review_auto_approval

    gateway = _gateway(tmp_path)
    config = gateway.external_config.ensure_config()
    config.execution_mode = "auto"
    gateway.external_config.save_config(config)
    service = gateway.approval_transactions
    reviews, prompts, writes = [], [], []

    def reviewer(approval):
        reviews.append(approval["id"])
        return review_auto_approval(approval, lambda prompt: prompts.append(prompt) or '{"decision":"allow_auto"}')

    service.auto_approval_reviewer = reviewer
    tool = "vrcforge_import_outfit_package"
    service.register_write_handler(
        tool, "Import a fixture.", "medium", writes.append,
        request_preparer=lambda args, _: (args, {"plan": {"expectedAssetPaths": ["Assets/Dress.prefab"]}}),
        pre_write_checkpoint_required=False,
    )
    result = service.create_apply_request({"target_tool": tool, "arguments": {"packagePath": "Dress.unitypackage"}})
    [pending] = service.list_approvals()
    assert result["status"] == pending["status"] == "pending"
    assert reviews == [pending["id"]] and not prompts and not writes


def test_non_runtime_review_failure_waits_for_a_single_manual_decision(tmp_path: Path) -> None:
    gateway = _gateway(tmp_path)
    config = gateway.external_config.ensure_config()
    config.execution_mode = "auto"
    gateway.external_config.save_config(config)
    service = gateway.approval_transactions
    reviews, writes = [], []

    def unavailable(approval):
        reviews.append(approval["id"])
        raise TimeoutError("private provider details")

    service.auto_approval_reviewer = unavailable
    service.register_write_handler(
        "fixture_write", "Write a fixture.", "low",
        lambda args: writes.append(args) or {"ok": True}, pre_write_checkpoint_required=False,
    )
    result = service.create_apply_request({"target_tool": "fixture_write", "arguments": {"value": "exact"}})
    [pending] = service.list_approvals()
    assert result["status"] == pending["status"] == "pending"
    assert "review this request manually" in pending["explicitApprovalReason"]
    assert "private provider details" not in str(result)
    assert not writes
    service.reject(pending["id"])
    assert service.apply_approved({"approval_id": pending["id"]})["status"] == "denied"
    assert reviews == [pending["id"]] and not writes


def test_auto_reviewer_receives_raw_owner_execution_target_while_public_receipt_stays_projected() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        gateway = _gateway(Path(temp_dir))
        config = gateway.external_config.ensure_config()
        config.execution_mode = "auto"
        gateway.external_config.save_config(config)
        reviewed: list[dict[str, object]] = []
        gateway.approval_transactions.auto_approval_reviewer = lambda approval: reviewed.append(approval) or "manual"
        gateway.approval_transactions.register_write_handler(
            "vrcforge_fixture_write",
            "Write a fixture.",
            "medium",
            lambda _arguments: {"ok": True},
        )

        target = {"kind": "unity", "actionId": "create_gameobject",
                  "project": {"root": str(Path(temp_dir) / "Project")}}
        requested = gateway.approval_transactions.create_apply_request(
            {
                "target_tool": "vrcforge_fixture_write",
                "arguments": {
                    "projectRoot": str(Path(temp_dir) / "Project"),
                    "executionTarget": target,
                },
            }
        )

        assert requested["status"] == "pending"
        assert reviewed
        assert reviewed[0]["arguments"]["executionTarget"] == target
        assert requested["approval"]["arguments"]["executionTarget"] == target
        from backend.host.composition import DIAGNOSTICS
        exported = DIAGNOSTICS.archive.redact_support_payload(requested)["approval"]["arguments"]["executionTarget"]
        assert exported["actionId"] == target["actionId"]
        assert exported["project"]["root"] != target["project"]["root"]
        assert exported["project"]["root"].startswith("path_")


def test_internal_unity_preview_request_is_rejected_before_preparer_or_checkpoint() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        gateway = _gateway(Path(temp_dir))
        called = False

        def prepare(_arguments: dict, _preview: object) -> tuple[dict, dict]:
            nonlocal called
            called = True
            return {}, {"ok": True}

        gateway.approval_transactions.register_write_handler(
            "vrcforge_internal_preview_guard",
            "Internal Unity write.",
            "high",
            lambda _arguments: {"ok": True},
            request_preparer=prepare,
            requires_approved_execution_context=True,
            approved_execution_plan_builder=lambda _arguments: [],
        )

        with pytest.raises(AgentGatewayError, match="preview=false|read-only preview"):
            gateway.approval_transactions.create_apply_request(
                {
                    "target_tool": "vrcforge_internal_preview_guard",
                    "arguments": {"projectPath": str(Path(temp_dir) / "Project"), "preview": True},
                }
            )

        assert called is False
        assert gateway._approvals == {}


@pytest.mark.parametrize("preview", [None, False])
def test_internal_unity_apply_request_allows_missing_or_false_preview(preview: bool | None) -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        gateway = _gateway(Path(temp_dir))
        arguments = {"projectPath": str(Path(temp_dir) / "Project")}
        if preview is not None:
            arguments["preview"] = preview
        gateway.approval_transactions.register_write_handler(
            "vrcforge_internal_preview_guard",
            "Internal Unity write.",
            "high",
            lambda _arguments: {"ok": True},
            request_preparer=lambda args, _preview: (dict(args), {"ok": True}),
            requires_approved_execution_context=True,
            approved_execution_plan_builder=lambda args: [("vrcforge_internal_preview_guard", dict(args))],
        )

        requested = gateway.approval_transactions.create_apply_request(
            {"target_tool": "vrcforge_internal_preview_guard", "arguments": arguments}
        )

        assert requested["status"] == "pending"
        assert requested["approval"]["approvedUnityExecutionPlan"]["calls"]


def test_gesture_manager_entry_pending_receipt_is_not_marked_executed(monkeypatch) -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        gateway = _gateway(Path(temp_dir))
        service = gateway.approval_transactions
        service.register_write_handler(
            "vrcforge_gesture_manager_enter_play_mode",
            "Enter Gesture Manager Play Mode.",
            "low",
            lambda _arguments: {"ok": True},
        )
        monkeypatch.setattr(
            type(service),
            "create_apply_request",
            lambda *_args, **_kwargs: {
                "ok": True,
                "result": {
                    "ok": True,
                    "isPlayMode": False,
                    "moduleConnected": False,
                    "enterPlayModePending": True,
                    "mutationStarted": True,
                    "committed": True,
                    "commitState": "enter_play_mode_requested",
                },
            },
        )

        result = service._execute_write_request(
            "vrcforge_gesture_manager_enter_play_mode",
            {"projectPath": "D:/Project"},
            "test-agent",
        )

        assert result["status"] == "pending"
        assert result["result"]["enterPlayModePending"] is True


def test_external_gesture_manager_pending_receipt_skips_connection_finalizer() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        gateway = _gateway(root)
        config = gateway.external_config.ensure_config()
        config.enabled = True
        config.execution_mode = "auto"
        gateway.external_config.save_config(config)
        finalized = False

        def finalize(_arguments, _baseline, _result):
            nonlocal finalized
            finalized = True
            return {
                "ok": True,
                "isPlayMode": True,
                "moduleConnected": True,
                "commitState": "runtime_connected",
                "verified": True,
            }

        gateway.approval_transactions.register_write_handler(
            "vrcforge_gesture_manager_enter_play_mode",
            "Enter Gesture Manager Play Mode.",
            "low",
            lambda _arguments: {
                "ok": True,
                "isPlayMode": False,
                "moduleConnected": False,
                "enterPlayModePending": True,
                "mutationStarted": True,
                "committed": True,
                "commitState": "enter_play_mode_requested",
            },
            verification_prepare_handler=lambda _arguments: {},
            verification_finalize_handler=finalize,
            verification_profile="gesture_manager",
        )
        arguments = {"projectPath": str(root / "Project"), "avatarPath": "Avatar"}
        prepared = gateway.approval_transactions.prepare_external_mcp_write(
            "vrcforge_gesture_manager_enter_play_mode", arguments,
        )
        assert prepared["riskLevel"] == "low"
        assert prepared["requiresUserConfirmation"] is True
        from tests.external_mcp_approval_support import review_external_proposal
        name = "vrcforge_gesture_manager_enter_play_mode"
        gateway.external_catalog.register_external_mcp_unity_tool(name, "avatar")
        proposal = gateway.external_tools.call_external_mcp_tool(name, arguments)
        confirmation = review_external_proposal(gateway, proposal)
        result = gateway.external_tools.call_external_mcp_tool(name, {**arguments, "confirmation": confirmation})

        assert finalized is False
        assert result["status"] == "pending"
        assert result["result"]["enterPlayModePending"] is True
        assert result["result"]["commitState"] == "enter_play_mode_requested"
        assert result["result"]["moduleConnected"] is False
        assert result["persistenceState"] == "pending"
        assert not result["outcome"].get("readbackEvidence")
        assert result["outcome"]["status"] == "pending"
        assert "completionVerification" not in result


@pytest.mark.parametrize("count,size", [(129, 1), (1, 4 * 1024 * 1024 + 1)])
def test_pending_snapshot_roundtrips_every_pending_record(tmp_path, count, size):
    gateway = _gateway(tmp_path)
    service = gateway.approval_transactions
    tool = "vrcforge_fixture_write"
    service.register_write_handler(tool, "Fixture write", "medium", lambda _: {"ok": True})
    def request(value):
        return service.create_apply_request({"target_tool": tool, "arguments": {"value": value}})["approval"]["id"]
    rejected = request("already handled")
    service.reject(rejected)
    ids = [request("v" * size + str(i)) for i in range(count)]
    reopened = _gateway(tmp_path).approval_transactions
    restored = reopened.list_approvals(include_expired=False)
    assert {item["id"] for item in restored} == set(ids)
    assert rejected not in {item["id"] for item in restored}
    for index, key in enumerate(ids):
        assert reopened._ports.state.approvals[key]["arguments"]["value"] == "v" * size + str(index)


def test_pending_approval_survives_gateway_restart_until_user_decides() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        first = _gateway(root)
        first.approval_transactions.register_write_handler(
            "vrcforge_fixture_write",
            "Write a fixture.",
            "medium",
            lambda _arguments: {"ok": True},
        )
        requested = first.approval_transactions.create_apply_request(
            {
                "target_tool": "vrcforge_fixture_write",
                "arguments": {
                    "projectRoot": str(root / "Project"),
                    "value": "exact persisted proposal",
                },
            }
        )
        approval_id = requested["approval"]["id"]

        reopened = _gateway(root)
        restored = reopened.approval_transactions.list_approvals(
            include_expired=False
        )

        assert [item["id"] for item in restored] == [approval_id]
        assert restored[0]["status"] == "pending"
        assert restored[0]["targetTool"] == "vrcforge_fixture_write"
        assert restored[0]["projectRoot"] == str(root / "Project")
        assert "expiresAt" not in restored[0]

        rejected = reopened.approval_transactions.reject(approval_id)
        assert rejected["ok"] is True
        assert rejected["approval"]["status"] == "rejected"

        after_decision = _gateway(root)
        assert after_decision.approval_transactions.list_approvals(
            include_expired=False
        ) == []


def test_legacy_inline_pending_snapshot_is_canonicalized_on_restore(tmp_path):
    audit = tmp_path / "audit"
    audit.mkdir(parents=True)
    approval = {
        "id": "appr_legacy_inline",
        "createdAt": "2026-12-04T00:00:00+00:00",
        "targetTool": "vrcforge_fixture_write",
        "status": "pending",
        "arguments": {"value": "legacy"},
        "taskContext": {
            "sessionId": "legacy-inline-session",
            "history": [{"role": "assistant", "content": "duplicate"}],
            "_nativeConversation": {
                "binding": "legacy-inline-binding",
                "turnId": "legacy-inline-turn",
                "messages": [{"role": "assistant", "content": "legacy body"}],
            },
        },
    }
    (audit / "pending-approvals.json").write_text(
        json.dumps({"schema": "vrcforge.pending-approvals.v1", "approvals": [approval]}),
        encoding="utf-8",
    )

    gateway = _gateway(tmp_path)
    restored = gateway._approvals[approval["id"]]
    context = restored["taskContext"]
    assert "_nativeConversation" not in context
    assert "history" not in context
    assert context["_nativeConversationRef"]["approvalId"] == approval["id"]
    persisted = json.loads((audit / "pending-approvals.json").read_text(encoding="utf-8"))
    assert "_nativeConversation" not in persisted["approvals"][0]["taskContext"]


def test_corrupt_or_terminal_pending_snapshot_never_restores_execution_state() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        audit = root / "audit"
        audit.mkdir(parents=True)
        (audit / "pending-approvals.json").write_text(
            json.dumps(
                {
                    "schema": "vrcforge.pending-approvals.v1",
                    "approvals": [
                        {
                            "id": "appr_tampered",
                            "createdAt": "2026-08-11T00:00:00+00:00",
                            "targetTool": "vrcforge_fixture_write",
                            "status": "pending",
                            "approvedAt": "2026-08-11T00:00:01+00:00",
                            "arguments": {"value": "must-not-restore"},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        reopened = _gateway(root)

        assert reopened.approval_transactions.list_approvals(
            include_expired=False
        ) == []
        audit_events = [
            json.loads(line)
            for line in reopened.audit.path.read_text(encoding="utf-8").splitlines()
        ]
        assert audit_events[-1]["event"] == "pending_approval_snapshot_invalid"


def test_approval_transaction_hooks_remain_late_bound_after_construction() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        gateway = _gateway(Path(temp_dir))

        def observer(_stage: str, _payload: dict[str, object]) -> None:
            return None

        gateway.approval_transactions.apply_lifecycle_observer = observer
        gateway.approval_transactions.auto_approval_reviewer = lambda _approval: "manual"
        gateway.approval_transactions.scoped_approval_reviewer = lambda _approval: "manual"

        assert gateway.approval_transactions.apply_lifecycle_observer is observer
        assert gateway.approval_transactions.auto_approval_reviewer is not None
        assert gateway.approval_transactions.scoped_approval_reviewer is not None


def test_approval_transaction_owner_retires_gateway_facades_and_impl_names() -> None:
    gateway_class = _class_definition(REPO_ROOT / "backend/host/gateway.py", "AgentGateway")
    service_class = _class_definition(
        REPO_ROOT / "backend/approval/transactions.py",
        "AgentApprovalTransactionService",
    )
    gateway_methods = {
        node.name: node
        for node in gateway_class.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    owner_methods = {
        node.name: node
        for node in service_class.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    owned_methods = {
        "_observe_apply_lifecycle", "register_write_handler", "authenticate_approval",
        "auto_approval_enabled", "permission_audit_context", "_auto_approval_block_reason",
        "permission_state", "update_permission_state", "_execute_write_request",
        "create_apply_request", "_auto_execute_approval", "_matching_project_category_allow_rule",
        "_scoped_rule_execute_approval", "apply_approved", "list_approvals", "approve",
        "approve_with_project_category_rule", "reject", "_call_write_handler",
        "_create_pre_write_checkpoint", "_create_pre_write_checkpoint_locked",
        "has_in_flight_project_write", "try_acquire_background_project_read",
        "release_background_project_read", "_apply_recovery_blocks_writes",
        "_start_apply_recovery", "_finish_apply_recovery",
        "_resolve_apply_recoveries_for_checkpoint", "visible_write_targets",
        "_write_handler_rollback_policy", "_inject_user_constraints_for_apply",
        "_write_auto_manual_approval_reason", "_new_approval", "_approval_project_root",
        "_ensure_approval_scope", "_set_approval_status", "request_approval_revision",
        "_refresh_approval_expiry", "_load_approval_from_audit",
        "_reconcile_unrecoverable_linked_approval",
    }

    audit_class = _class_definition(REPO_ROOT / "backend/approval/audit.py", "AuditService")
    assert any(isinstance(node, ast.FunctionDef) and node.name == "recent_audit_logs" for node in audit_class.body)
    assert "recent_audit_logs" not in owner_methods
    assert owned_methods <= owner_methods.keys()
    assert owned_methods.isdisjoint(gateway_methods)
    assert all(not name.startswith("_impl_") for name in owner_methods)


def test_agent_gateway_facade_respects_approval_transaction_size_budget(tmp_path) -> None:
    gateway = _gateway(tmp_path)
    service = gateway.approval_transactions
    assert type(service) is AgentApprovalTransactionService
    assert service is gateway.approval_transactions
    assert not hasattr(gateway, "apply_approved")
    request = service.create_apply_request
    assert request.__self__ is service


def test_ignored_nested_unity_project_uses_archive_checkpoint_without_parent_staging() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)
        project = root / "NestedProject"
        for name in ("Assets", "Packages", "ProjectSettings"):
            (project / name).mkdir(parents=True)
        (project / "Assets" / "fixture.txt").write_text("fixture", encoding="utf-8")
        (root / ".gitignore").write_text("NestedProject/\n", encoding="utf-8")
        subprocess.run(["git", "init", str(root)], check=True, capture_output=True)
        gateway = _gateway(root / "vrcforge")
        service = gateway.approval_transactions
        before = subprocess.run(
            ["git", "-C", str(root), "diff", "--cached", "--name-only"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        checkpoint = service._create_pre_write_checkpoint(
            {"id": "approval_nested_ignored", "targetTool": "vrcforge_fixture_write"},
            {"projectRoot": str(project)},
        )

        assert checkpoint is not None
        assert checkpoint["ok"] is True
        assert checkpoint["strategy"] == "archive"
        assert checkpoint["restoreMode"] == "operation" and "gitRoot" not in checkpoint
        assert Path(checkpoint["archivePath"]).is_file()
        after = subprocess.run(
            ["git", "-C", str(root), "diff", "--cached", "--name-only"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert after == before


@pytest.mark.parametrize("mode", ["approval", "auto", "roslyn_full_auto"])
@pytest.mark.parametrize("tool", ["vrcforge_set_play_mode", "vrcforge_gesture_manager_enter_play_mode",
                                  "vrcforge_gesture_manager_set_parameter", "vrcforge_start_runtime_observation"])
def test_local_play_observation_in_execute(tmp_path, mode, tool):
    gateway = _gateway(tmp_path)
    config = gateway.external_config.ensure_config()
    config.enabled = config.roslyn_risk_acknowledged = config.allow_roslyn_advanced = True
    config.execution_mode = mode
    gateway.external_config.save_config(config)
    service = gateway.approval_transactions
    calls = []
    service.register_write_handler(tool, "Local observation", "low", lambda args: calls.append(args) or {"ok": True},
                                   pre_write_checkpoint_required=False)
    request = {"targetTool": tool, "arguments": {"projectPath": str(tmp_path)}}
    if mode == "approval":
        service.create_apply_request(request)
        service.create_apply_request({**request, "neverAutoApprove": True}, internal_runtime=True)
        assert not calls
    service.create_apply_request(request, internal_runtime=True)
    assert len(calls) == 1


def test_callback_readback_without_recovery(tmp_path):
    service = _gateway(tmp_path).approval_transactions
    job = "a" * 32
    args = {"projectPath": str(tmp_path), "jobId": job}
    raw = {"error": "unitypackage_completed_readback_failed", "failureLayer": "unity_core_job_polling",
           "mutationStarted": True, "commitState": "unknown", "jobId": job,
           "unityJobState": {"importCompletedObserved": True, "readbackFailurePath": "Assets/A.asset"},
           "next": {"arguments": args}}
    result = service._partial_plan_result(
        approval={"id": "approval", "arguments": {"projectPath": str(tmp_path)}}, approval_id="approval",
        execution_id="execution", target_tool="vrcforge_import_outfit_package",
        plan_progress={"completedCount": 1, "totalCount": 2, "stepNames": ["import", "vrc_refresh_asset_database"]},
        checkpoint=None, recovery=None, raw_result=raw, error_message="readback failed", request_trace=None,
        call_trace={}, permission_context={})
    assert result["failedStep"] == "import_asset_readback"
    assert result["outcome"]["next"]["arguments"] == args
    assert not result["resumable"]
