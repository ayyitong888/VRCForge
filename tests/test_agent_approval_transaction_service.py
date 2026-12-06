from __future__ import annotations

import ast
import copy
import json
import subprocess
import tempfile
from dataclasses import replace
from pathlib import Path

import pytest

from agent_approval_transactions import AgentApprovalTransactionService, ApprovalGoalPorts
from agent_gateway import AgentGateway, AgentGatewayError, explicit_corrective_tool_failure


REPO_ROOT = Path(__file__).parents[1]


def _gateway(root: Path) -> AgentGateway:
    return AgentGateway(root / "config.json", root / "audit")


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
    assert restarted.advanced_settings_state()["roslynFullAutoEverEnabled"] is True


@pytest.mark.parametrize(("last_mode", "risk_acknowledged"), [("roslyn_full_auto", False), ("approval", True)])
def test_full_permission_history_uses_positive_evidence_in_legacy_config(
    tmp_path: Path, last_mode: str, risk_acknowledged: bool,
) -> None:
    gateway = _gateway(tmp_path)
    gateway.ensure_config()
    raw = json.loads(gateway.config_path.read_text(encoding="utf-8"))
    raw.pop("roslyn_full_auto_ever_enabled", None)
    raw.update(execution_mode=last_mode, roslyn_risk_acknowledged=risk_acknowledged)
    gateway.config_path.write_text(json.dumps(raw), encoding="utf-8")

    service = _gateway(tmp_path).approval_transactions
    readback = service.permission_state()
    assert readback["executionMode"] == last_mode
    assert readback["roslynFullAutoEverEnabled"] is True
    assert readback["roslynRiskAcknowledged"] is risk_acknowledged
    assert service.update_permission_state("approval")["permission"]["fullPermission"] is False
    assert _gateway(tmp_path).approval_transactions.permission_state()["roslynFullAutoEverEnabled"] is True


@pytest.mark.parametrize(("target", "held"), [
    ("vrcforge_scene_save", True),
    ("vrcforge_scene_save", False),
    ("vrcforge_fixture_checkpoint_write", True),
    ("vrcforge_fixture_checkpoint_write", False),
    ("vrcforge_fixture_other_write", True),
])
def test_full_permission_scene_persistence_hold_requires_one_time_approval(
    tmp_path: Path, target: str, held: bool,
) -> None:
    gateway = _gateway(tmp_path)
    service = gateway.approval_transactions
    service.update_permission_state("roslyn_full_auto")
    project = tmp_path / "UnityProject"
    (project / "Assets").mkdir(parents=True)
    (project / "ProjectSettings").mkdir()
    (project / "Packages").mkdir()
    events: list[str] = []
    legacy = target == "vrcforge_fixture_checkpoint_write"
    explicit = target == "vrcforge_scene_save"
    reason = "The current visual result is still under review. Confirm this scene save once."

    def persist(_project, _name):
        events.append("persist")
        return {"ok": True, "saved": True, "savedScenes": []}

    def write(_arguments):
        events.append("write")
        result = {"ok": True, "status": "done", "committed": True}
        if explicit:
            result["sceneSaved"] = True
        return result

    def hold():
        events.append("evaluate")
        return reason if held else ""

    service.checkpoint_scene_persist_handler = persist
    service.register_write_handler(target, "Write fixture", "medium", write,
                                   pre_write_checkpoint_required=legacy)
    result = service._execute_write_request(
        target, {"projectRoot": str(project)}, "fixture-native-agent", scene_persistence_hold=hold,
    )
    save_effect = explicit or legacy
    if held and save_effect:
        assert result["status"] == "awaiting_approval", result
        approval = result["result"]["approval"]
        assert approval["status"] == "pending"
        assert approval["explicitApprovalReason"].startswith(reason)
        assert approval.get("allowFutureEligible") is not True
        assert events == ["evaluate"]
        assert service._auto_execute_approval(approval) is None
        assert events == ["evaluate"]
        approval_id = approval["id"]
        assert service.approve(approval_id)["ok"]
        result = service.apply_approved({"approval_id": approval_id})

    evaluations = ["evaluate"] if save_effect else []
    if legacy and not held:
        evaluations.append("evaluate")  # Re-read before the implicit save under automatic approval.
    assert events == evaluations + (["persist"] if legacy else []) + ["write"]
    assert result["result"].get("sceneSaved", False) is explicit


@pytest.mark.parametrize("scope_changed", [False, True])
def test_scene_persistence_hold_tracks_legacy_checkpoint_scope_at_apply(
    tmp_path: Path, scope_changed: bool,
) -> None:
    gateway = _gateway(tmp_path)
    service = gateway.approval_transactions
    service.update_permission_state("roslyn_full_auto")
    project = tmp_path / "UnityProject"
    for directory in ("Assets", "Packages", "ProjectSettings"):
        (project / directory).mkdir(parents=True)
    material = project / "Assets" / "Example.mat"
    material.write_text("material", encoding="utf-8")
    material.with_suffix(".mat.meta").write_text("meta", encoding="utf-8")
    events: list[str] = []

    def apply_lifecycle(stage, _payload):
        if stage == "approval_started" and scope_changed:
            material.unlink()

    def hold():
        events.append("evaluate")
        return "The current scene must stay unsaved."

    service.apply_lifecycle_observer = apply_lifecycle
    service.checkpoint_scene_persist_handler = lambda *_: pytest.fail("Unexpected open-scene save.")
    service.register_write_handler(
        "vrcforge_set_material_texture", "Write fixture", "medium",
        lambda _arguments: events.append("write") or {
            "ok": True, "status": "done", "committed": True, "readbackVerified": True,
            "readback": {"materialAssetPath": "Assets/Example.mat"},
        },
    )
    result = service._execute_write_request(
        "vrcforge_set_material_texture", {"projectRoot": str(project), "materialAssetPath": "Assets/Example.mat"},
        "fixture-native-agent", scene_persistence_hold=hold,
    )

    if scope_changed:
        assert "scene_persistence_confirmation_required" in json.dumps(result)
        assert events == ["evaluate"]
    else:
        assert result["status"] == "done", result
        assert events == ["write"]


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
    observation = planner_service().native_result_observation({"kind":"write", **result})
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
    config = gateway.ensure_config()
    config.enabled = True
    config.execution_mode = "roslyn_full_auto"
    config.roslyn_risk_acknowledged = True
    config.allow_roslyn_advanced = True
    gateway.save_config(config)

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
    config = gateway.ensure_config()
    config.enabled = True
    config.execution_mode = mode
    config.roslyn_risk_acknowledged = True
    gateway.save_config(config)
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
    config = gateway.ensure_config()
    config.execution_mode = "roslyn_full_auto"
    gateway.save_config(config)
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


def test_auto_reviewer_receives_raw_owner_execution_target_while_public_receipt_stays_projected() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        gateway = _gateway(Path(temp_dir))
        config = gateway.ensure_config()
        config.execution_mode = "auto"
        gateway.save_config(config)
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
        from dashboard_server import redact_support_payload
        exported = redact_support_payload(requested)["approval"]["arguments"]["executionTarget"]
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
        config = gateway.ensure_config()
        config.enabled = True
        config.execution_mode = "auto"
        gateway.save_config(config)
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
        gateway.register_external_mcp_unity_tool(name, "avatar")
        proposal = gateway.call_external_mcp_tool(name, arguments)
        confirmation = review_external_proposal(gateway, proposal)
        result = gateway.call_external_mcp_tool(name, {**arguments, "confirmation": confirmation})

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
            for line in reopened.audit_log_path.read_text(encoding="utf-8").splitlines()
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
    gateway_class = _class_definition(REPO_ROOT / "agent_gateway.py", "AgentGateway")
    service_class = _class_definition(
        REPO_ROOT / "agent_approval_transactions.py",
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
        "approve_with_project_category_rule", "reject", "recent_audit_logs", "_call_write_handler",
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
        assert checkpoint["gitFallbackReason"] == "project_path_ignored_by_enclosing_repository"
        assert Path(checkpoint["archivePath"]).is_file()
        after = subprocess.run(
            ["git", "-C", str(root), "diff", "--cached", "--name-only"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert after == before
