from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from backend.tools.contracts import AgentGatewayError
import approved_unity_execution
from backend.host.gateway import AgentGateway
from backend.unity.results import confirmed_atomic_rollback_failure
from agent_general_no_progress import LOOP_REMIND_THRESHOLD, LOOP_STOP_THRESHOLD
from agent_visual_capture_evidence import VisualAuditProgress
from approved_unity_execution import current_approved_unity_execution
from unity_mcp_core_client import UnityMcpCoreClient
from tests.test_unity_mcp_core_client import core_files


def create_project(root: Path) -> Path:
    project = root / "UnityProject"
    (project / "Assets").mkdir(parents=True)
    (project / "Packages").mkdir()
    (project / "ProjectSettings").mkdir()
    (project / "Assets" / "baseline.txt").write_text("before", encoding="utf-8")
    (project / "Packages" / "manifest.json").write_text("{}", encoding="utf-8")
    (project / "ProjectSettings" / "ProjectVersion.txt").write_text(
        "m_EditorVersion: 2022.3.22f1\n",
        encoding="utf-8",
    )
    return project


def _visual_findings(verdicts: list[tuple[str, str]], **overrides) -> dict:
    return {
        "visualVerified": False, "coverageComplete": True,
        "captureEvidenceVerified": True, "overallStatus": "clipping", "avatarDigest": "verified-avatar",
        "results": [{"angle": angle, "status": status} for angle, status in verdicts],
        **overrides,
    }


@pytest.mark.parametrize(
    "current,expected",
    [
        ([("front", "pass"), ("side_left", "pass"), ("side_right", "clipping")], ""),
        ([("front", "clipping"), ("side_left", "pass")], "stop"),
        ([("side_left", "pass"), ("side_right", "clipping")], "stop"),
        ([("front", "pass"), ("side_left", "clipping")], ""),
        ([("front", "clipping"), ("front", "pass")], "invalid"),
    ],
    ids=["resolved-angle", "new-receipt-same-failure", "missing-is-not-resolved", "regression", "ambiguous-angle"],
)
def test_visual_progress_requires_evidence_that_a_previously_clipping_view_improved(current, expected) -> None:
    previous = _visual_findings([("front", "clipping"), ("side_left", "pass")])
    progress = VisualAuditProgress()
    actions = [progress.record({
        **previous, "captureEvidenceId": f"capture-{index}", "timestamp": index,
        "screenshotId": f"image-{index}", "receiptId": f"receipt-{index}",
    }) for index in range(LOOP_STOP_THRESHOLD - 1)]
    assert actions[0] == ""
    assert actions[LOOP_REMIND_THRESHOLD - 1] == "remind"
    assert actions.count("remind") == 1
    assert progress.record(_visual_findings(current, captureEvidenceId="next-receipt")) == expected


def test_visual_audit_correction_continues_after_each_partial_improvement() -> None:
    progress = VisualAuditProgress()
    actions = []
    for count in range(8, 0, -1):
        result = _visual_findings([("front", "clipping"), ("back", "clipping")])
        result["results"][0]["audit"] = {"issues": ["issue"] * count, "annotations": [{}] * count}
        actions.append(progress.record(result))
    assert actions == [""] * len(actions)


def test_visual_progress_rejects_subject_changes_and_regaining_the_same_result() -> None:
    progress = VisualAuditProgress()
    before = _visual_findings([("front", "clipping"), ("back", "clipping")])
    after = _visual_findings([("front", "pass"), ("back", "clipping")])
    assert progress.record(before) == ""
    assert progress.record(after) == ""
    no_improvement = [
        {**after, "avatarDigest": "different-avatar"},
        before,
        after,
        before,
        after,
    ]
    assert [progress.record(result) for result in no_improvement][-1] == "stop"


@pytest.mark.parametrize("missing_proof", ["coverageComplete", "captureEvidenceVerified"])
def test_visual_progress_never_bypasses_missing_capture_proof(missing_proof) -> None:
    previous = _visual_findings([("front", "clipping")])
    result = _visual_findings([("front", "pass"), ("side_right", "clipping")])
    result[missing_proof] = False
    progress = VisualAuditProgress()
    assert progress.record(previous) == ""
    assert progress.record(result) == "invalid"


def approved_write(
    gateway: AgentGateway,
    project: Path,
    *,
    handler,
) -> dict[str, object]:
    gateway.approval_transactions.checkpoint_prepare_handler = lambda _path: {"ok": True}
    gateway.approval_transactions.register_write_handler(
        "vrcforge_test_lifecycle_write",
        "Lifecycle write",
        "high",
        handler,
    )
    request = gateway.approval_transactions.create_apply_request(
        {
            "target_tool": "vrcforge_test_lifecycle_write",
            "arguments": {"projectRoot": str(project)},
        }
    )
    approval_id = request["approval"]["id"]
    gateway.approval_transactions.approve(approval_id)
    return gateway.approval_transactions.apply_approved({"approval_id": approval_id})


def test_approved_write_runs_declared_completion_verifier_around_handler(tmp_path: Path) -> None:
    project = create_project(tmp_path)
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    calls: list[str] = []

    def checkpoint(_path):
        calls.append("checkpoint")
        return {"ok": True}

    gateway.approval_transactions.checkpoint_prepare_handler = checkpoint

    def prepare(arguments):
        calls.append("prepare")
        assert arguments["projectRoot"] == str(project)
        return {"diagnosticIds": ["before"]}

    def handler(_arguments):
        calls.append("handler")
        return {"ok": True, "persistedReadback": True, "sceneSaved": True}

    def finalize(_arguments, baseline, result):
        calls.append("finalize")
        assert baseline == {"diagnosticIds": ["before"]}
        return {**result, "consoleVerified": True}

    gateway.approval_transactions.register_write_handler(
        "vrcforge_test_verified_write",
        "Verified write",
        "high",
        handler,
        verification_profile="persisted_scene_write_console",
        verification_prepare_handler=prepare,
        verification_finalize_handler=finalize,
    )
    request = gateway.approval_transactions.create_apply_request(
        {
            "target_tool": "vrcforge_test_verified_write",
            "arguments": {"projectRoot": str(project)},
        }
    )
    approval_id = request["approval"]["id"]
    gateway.approval_transactions.approve(approval_id)

    execution = gateway.approval_transactions.apply_approved({"approval_id": approval_id})

    assert calls == ["prepare", "checkpoint", "handler", "finalize"]
    assert execution["result"]["consoleVerified"] is True


def test_failed_verification_baseline_never_starts_handler_or_recovery(tmp_path: Path) -> None:
    project = create_project(tmp_path)
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    calls: list[str] = []

    def checkpoint(_path):
        calls.append("checkpoint")
        return {"ok": True}

    gateway.approval_transactions.checkpoint_prepare_handler = checkpoint

    def prepare(_arguments):
        calls.append("prepare")
        raise RuntimeError("Unity diagnostics are still compiling")

    def handler(_arguments):
        calls.append("handler")
        return {"ok": True, "persistedReadback": True, "sceneSaved": True}

    gateway.approval_transactions.register_write_handler(
        "vrcforge_test_baseline_failure",
        "Verified write",
        "high",
        handler,
        verification_profile="persisted_scene_write_console",
        verification_prepare_handler=prepare,
        verification_finalize_handler=lambda _arguments, _baseline, result: result,
    )
    request = gateway.approval_transactions.create_apply_request(
        {
            "target_tool": "vrcforge_test_baseline_failure",
            "arguments": {"projectRoot": str(project)},
        }
    )
    approval_id = request["approval"]["id"]
    gateway.approval_transactions.approve(approval_id)

    execution = gateway.approval_transactions.apply_approved({"approval_id": approval_id})

    assert execution["status"] == "not_executed"
    assert execution["outcome"]["status"] == "not_executed"
    assert execution["error"] == "Unity diagnostics are still compiling"
    assert execution["approval"]["status"] == "failed"
    assert "checkpoint" not in execution and "rollbackScope" not in execution
    assert calls == ["prepare"]
    assert gateway.checkpoint_recovery._active_apply_recoveries() == []


def test_resume_preparation_failure_preserves_the_existing_checkpoint(tmp_path: Path, monkeypatch) -> None:
    project = create_project(tmp_path)
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    service = gateway.approval_transactions
    service.register_write_handler(
        "vrcforge_test_resume", "Resume write", "high", lambda _args: pytest.fail("writer started"),
    )
    request = service.create_apply_request(
        {"target_tool": "vrcforge_test_resume", "arguments": {"projectRoot": str(project)}}
    )
    approval_id = request["approval"]["id"]
    checkpoint = {
        "id": "existing", "ok": True, "strategy": "scene_precision", "status": "ready", "projectRoot": str(project),
    }
    service._ports.state.approvals[approval_id].update(status="partial", checkpoint=checkpoint)

    def fail_preparation(_self, _params, _snapshot):
        raise RuntimeError("Cannot prepare constraints")

    def unexpected_capture(_self, _checkpoint, _result, *, extra_sources):
        pytest.fail("previous checkpoint recaptured")

    monkeypatch.setattr(type(service), "_inject_user_constraints_for_apply", fail_preparation)
    monkeypatch.setattr(type(service), "_finish_operation_checkpoint", unexpected_capture)
    execution = service.apply_approved({"approval_id": approval_id})

    assert execution["error"] == "Cannot prepare constraints"
    assert execution["approval"]["status"] == "failed"
    assert execution["checkpoint"] == checkpoint


def test_confirmed_no_write_failure_is_retryable_and_carries_console_evidence(
    tmp_path: Path,
) -> None:
    project = create_project(tmp_path)
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    calls = 0
    baseline = {
        "schema": "vrcforge.unity_console_baseline.v1",
        "diagnostics": [{"severity": "warning", "message": "existing warning"}],
        "diagnosticIds": ["before-warning"],
    }

    gateway.approval_transactions.checkpoint_prepare_handler = lambda _path: {"ok": True}

    def handler(_arguments):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {
                "ok": False,
                "mutationStarted": False,
                "committed": False,
                "commitState": "not_started",
                "checkpointRecoveryRequired": False,
                "error": "Unity was busy before the write started.",
            }
        return {"ok": True, "persistedReadback": True, "sceneSaved": True}

    def finalize(_arguments, observed_baseline, result):
        assert observed_baseline == baseline
        return {
            **result,
            "consoleVerified": result.get("ok") is True,
            "consoleVerification": {
                "status": "passed" if result.get("ok") is True else "failed",
                "code": "unity_console_busy" if result.get("ok") is False else "",
                "summary": "Unity Console remained readable.",
                "newErrors": [],
                "newWarnings": [],
            },
        }

    gateway.approval_transactions.register_write_handler(
        "vrcforge_retryable_no_write",
        "Retryable no-write fixture.",
        "high",
        handler,
        verification_profile="persisted_scene_write_console",
        verification_prepare_handler=lambda _arguments: baseline,
        verification_finalize_handler=finalize,
    )

    def apply_once() -> dict[str, object]:
        request = gateway.approval_transactions.create_apply_request(
            {
                "target_tool": "vrcforge_retryable_no_write",
                "arguments": {"projectRoot": str(project)},
            }
        )
        approval_id = str(request["approval"]["id"])
        gateway.approval_transactions.approve(approval_id)
        return gateway.approval_transactions.apply_approved({"approval_id": approval_id})

    failed = apply_once()

    assert failed["status"] == "not_executed"
    assert failed["result"]["commitState"] == "not_started"
    assert failed["writeFailure"]["failureLayer"] == "write_handler"
    assert failed["writeFailure"]["mutationStarted"] is False
    assert failed["writeFailure"]["committed"] is False
    assert failed["writeFailure"]["status"] == "not_executed"
    assert "commitStateKnown" not in failed["writeFailure"]
    assert failed["writeFailure"]["checkpointRecoveryRequired"] is False
    assert failed["writeFailure"]["console"] == {
        "before": baseline,
        "after": failed["result"]["consoleVerification"],
    }
    assert "retryDisposition" not in failed["writeFailure"]
    assert failed["writeFailure"]["safeToRetry"] is False
    assert "continueTask" not in failed["writeFailure"]
    assert "projectRollbackEligible" not in failed["writeFailure"]
    assert gateway.checkpoint_recovery.list_interrupted_apply_recoveries()["activeCount"] == 0

    retried = apply_once()

    assert retried["status"] == "done"
    assert calls == 2


def test_atomic_cleanup_reports_rolled_back_as_known_commit_state(tmp_path: Path) -> None:
    project = create_project(tmp_path)
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")

    result = approved_write(
        gateway,
        project,
        handler=lambda _arguments: {
            "ok": False,
            "mutationStarted": True,
            "committed": False,
            "commitState": "rolled_back",
            "checkpointRecoveryRequired": False,
            "error": "Write failed after mutation; atomic cleanup restored the exact baseline.",
        },
    )

    assert result["status"] == "rolled_back"
    assert result["writeFailure"]["mutationStarted"] is True
    assert result["writeFailure"]["committed"] is False
    assert result["writeFailure"]["status"] == "rolled_back"
    assert "commitStateKnown" not in result["writeFailure"]
    assert result["writeFailure"]["checkpointRecoveryRequired"] is False


def test_nested_mcp_atomic_rollback_facts_are_confirmed() -> None:
    facts = {
        "commitState": "rolled_back",
        "committed": False,
        "checkpointRecoveryRequired": False,
        "commitStateKnown": True,
    }
    envelope = {
        "commitState": "rolled_back",
        "committed": False,
        "errorDetails": {"commitStateKnown": True},
        "outcome": {"data": {**facts, "restored": True}},
        "result": {"structuredContent": {"data": {**facts, "restored": True}}},
    }

    assert confirmed_atomic_rollback_failure(envelope, facts) is True


def test_nested_mcp_atomic_rollback_conflict_is_not_confirmed() -> None:
    envelope = {
        "commitState": "rolled_back",
        "committed": False,
        "commitStateKnown": True,
        "checkpointRecoveryRequired": False,
        "outcome": {
            "data": {
                "commitState": "rolled_back",
                "restored": False,
                "committed": False,
                "checkpointRecoveryRequired": False,
            }
        },
    }

    assert confirmed_atomic_rollback_failure(envelope) is False


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("checkpointRecoveryRequired", True),
        ("cleanupRequired", True),
        ("requestMayHaveCommitted", True),
    ],
)
def test_nested_mcp_atomic_rollback_safety_flags_block_confirmation(
    field: str, value: bool,
) -> None:
    envelope = {
        "outcome": {
            "data": {
                "commitState": "rolled_back",
                "restored": True,
                "commitStateKnown": True,
                "committed": False,
                "checkpointRecoveryRequired": False,
                field: value,
            }
        }
    }

    assert confirmed_atomic_rollback_failure(envelope) is False


def test_nested_mcp_atomic_rollback_outer_restored_conflict_blocks_confirmation() -> None:
    envelope = {
        "restored": False,
        "outcome": {
            "data": {
                "commitState": "rolled_back",
                "restored": True,
                "commitStateKnown": True,
                "committed": False,
                "checkpointRecoveryRequired": False,
            }
        },
    }

    assert confirmed_atomic_rollback_failure(envelope) is False


def test_unrecognized_payload_restored_flag_does_not_confirm_rollback() -> None:
    envelope = {
        "commitState": "rolled_back",
        "committed": False,
        "commitStateKnown": True,
        "checkpointRecoveryRequired": False,
        "diagnostics": {"restored": True},
    }

    assert confirmed_atomic_rollback_failure(envelope) is False


def test_completed_write_with_temporary_cleanup_failure_never_requests_project_rollback(
    tmp_path: Path,
) -> None:
    project = create_project(tmp_path)
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")

    result = approved_write(
        gateway,
        project,
        handler=lambda _arguments: {
            "ok": False,
            "mutationStarted": True,
            "committed": True,
            "commitState": "complete",
            "checkpointRecoveryRequired": False,
            "temporaryCleanupRequired": True,
            "error": "Imported assets are complete; temporary package cleanup failed.",
        },
    )

    assert result["status"] == "partial"
    assert result["writeFailure"]["failureLayer"] == "write_handler"
    assert result["writeFailure"]["mutationStarted"] is True
    assert result["writeFailure"]["committed"] is True
    assert result["writeFailure"]["status"] == "partial"
    assert result["result"]["committed"] is True
    assert result["writeFailure"]["checkpointRecoveryRequired"] is False
    assert result["writeFailure"]["temporaryCleanupRequired"] is True
    assert "retryDisposition" not in result["writeFailure"]
    assert gateway.checkpoint_recovery.list_interrupted_apply_recoveries()["activeCount"] == 0


def test_committed_commit_state_alias_is_reported_as_complete(tmp_path: Path) -> None:
    project = create_project(tmp_path)
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")

    result = approved_write(
        gateway,
        project,
        handler=lambda _arguments: {
            "ok": False,
            "mutationStarted": True,
            "committed": True,
            "commitState": "committed",
            "checkpointRecoveryRequired": False,
            "temporaryCleanupRequired": True,
            "error": "The committed write completed; temporary cleanup failed.",
        },
    )

    assert result["writeFailure"]["committed"] is True
    assert "commitStateKnown" not in result["writeFailure"]
    assert result["writeFailure"]["checkpointRecoveryRequired"] is False
    assert gateway.checkpoint_recovery.list_interrupted_apply_recoveries()["activeCount"] == 0


def test_unknown_commit_failure_blocks_write_replay_but_keeps_task_continuable(
    tmp_path: Path,
) -> None:
    project = create_project(tmp_path)
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")

    result = approved_write(
        gateway,
        project,
        handler=lambda _arguments: {
            "ok": False,
            "mutationStarted": True,
            "committed": True,
            "commitState": "unknown",
            "checkpointRecoveryRequired": True,
            "error": "Unity domain reload interrupted the receipt readback.",
        },
    )

    assert result["status"] == "partial"
    assert result["writeFailure"]["failureLayer"] == "write_handler"
    assert result["writeFailure"]["mutationStarted"] is True
    assert result["writeFailure"]["committed"] is True
    assert result["writeFailure"]["status"] == "partial"
    assert "readback" not in result["writeFailure"]
    assert result["writeFailure"]["checkpointRecoveryRequired"] is True
    assert "nextActions" not in result["writeFailure"]
    recoveries = gateway.checkpoint_recovery.list_interrupted_apply_recoveries()
    assert recoveries["blockingWrites"] is False
    assert recoveries["activeCount"] == 1


def test_declared_completion_verifier_requires_finalize_handler(tmp_path: Path) -> None:
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    with pytest.raises(ValueError, match="requires a finalize handler"):
        gateway.approval_transactions.register_write_handler(
            "vrcforge_test_invalid_verifier",
            "Invalid verifier",
            "high",
            lambda _arguments: {"ok": True},
            verification_profile="persisted_scene_write_console",
            verification_prepare_handler=lambda _arguments: {},
        )


def _core_result(*, pending: bool = False) -> dict[str, object]:
    structured: dict[str, object] = {"success": True}
    if pending:
        structured["_mcp_status"] = "pending"
    return {
        "resultType": "complete",
        "content": [{"type": "text", "text": "ok"}],
        "structuredContent": structured,
        "isError": False,
    }


def _approved_trace_write(gateway: AgentGateway, project: Path, handler) -> dict[str, object]:
    gateway.approval_transactions.checkpoint_prepare_handler = lambda _path: {"ok": True}
    gateway.approval_transactions.register_write_handler(
        "vrcforge_trace_write",
        (
            "When to use: Run the approved trace fixture.\n"
            "When NOT to use: Do not use for unrelated project operations.\n"
            "Negative example: Do not use for a read-only request."
        ),
        "high",
        handler,
    )
    request = gateway.approval_transactions.create_apply_request(
        {"target_tool": "vrcforge_trace_write", "arguments": {"projectRoot": str(project)}}
    )
    approval_id = str(request["approval"]["id"])
    gateway.approval_transactions.approve(approval_id)
    return gateway.approval_transactions.apply_approved({"approval_id": approval_id})


@pytest.fixture
def trace_client(core_files):
    project, descriptor_path, descriptor = core_files
    for folder in ("Assets", "Packages", "ProjectSettings"):
        (project / folder).mkdir()
    descriptor_path.write_text(json.dumps(descriptor), encoding="utf-8")
    return project, UnityMcpCoreClient(project)


def test_approved_handler_trace_survives_stripped_core_meta(tmp_path: Path, monkeypatch, trace_client) -> None:
    project, client = trace_client
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    monkeypatch.setattr(client, "_request", lambda *_args, **_kwargs: _core_result())

    def handler(_arguments):
        result = client.call_tool("vrc_create_gameobject", {"name": "trace-secret"})
        return {"ok": result["structuredContent"]["success"]}

    execution = _approved_trace_write(gateway, project, handler)

    assert execution["status"] == "pending"
    trace = execution["requestTrace"]
    assert trace["approvalId"] == execution["approval"]["id"]
    assert trace["targetTool"] == "vrcforge_trace_write"
    assert trace["executionId"].startswith("exec_")
    assert [audit["toolName"] for audit in trace["unityCoreCallAudits"]] == ["vrc_create_gameobject"]
    assert "trace-secret" not in json.dumps(trace)
    applied = next(item for item in gateway.audit.recent_audit_logs(100) if item.get("event") == "approval_applied")
    assert applied["requestTrace"] == trace


def test_approved_handler_failure_keeps_core_error_trace(tmp_path: Path, monkeypatch, trace_client) -> None:
    project, client = trace_client
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")

    def fail(*_args, **_kwargs):
        raise TimeoutError("fixture timeout")

    monkeypatch.setattr(client, "_request", fail)
    execution = _approved_trace_write(
        gateway,
        project,
        lambda _arguments: client.call_tool("vrc_create_gameobject", {"name": "trace-secret"}),
    )

    assert execution["status"] == "unknown"
    trace = execution["requestTrace"]
    assert len(trace["unityCoreCallAudits"]) == 1
    assert trace["unityCoreCallAudits"][0]["resultSummary"] == "error"
    assert trace["unityCoreCallAudits"][0]["errorClass"] == "TimeoutError"
    failed = next(item for item in gateway.audit.recent_audit_logs(100) if item.get("event") == "approval_failed")
    assert failed["requestTrace"] == trace


def test_approved_handler_preserves_ordered_unique_multi_core_trace_with_pending(
    tmp_path: Path, monkeypatch, trace_client
) -> None:
    project, client = trace_client
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    responses = iter([_core_result(), _core_result(pending=True)])
    monkeypatch.setattr(client, "_request", lambda *_args, **_kwargs: next(responses))

    def handler(_arguments):
        client.call_tool("vrc_import_unitypackage", {"path": "fixture"})
        pending = client.call_tool("vrc_refresh_asset_database", {})
        return {"ok": True, "pending": pending["structuredContent"]["_mcp_status"] == "pending"}

    execution = _approved_trace_write(gateway, project, handler)

    audits = execution["requestTrace"]["unityCoreCallAudits"]
    assert [audit["toolName"] for audit in audits] == [
        "vrc_import_unitypackage",
        "vrc_refresh_asset_database",
    ]
    assert len({audit["requestId"] for audit in audits}) == 2
    assert [audit["resultSummary"] for audit in audits] == ["complete", "pending"]


def test_approved_write_rejects_nested_failure_instead_of_marking_it_applied(
    tmp_path: Path,
) -> None:
    project = create_project(tmp_path)
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")

    execution = approved_write(
        gateway,
        project,
        handler=lambda _arguments: {
            "ok": True,
            "result": {"ok": False, "status": "failed", "error": "exact readback failed"},
        },
    )

    assert execution["status"] == "unknown"
    assert execution["writeFailure"]["mutationStarted"] is None
    assert execution["approval"]["status"] == "failed"
    assert "exact readback failed" in execution["error"]


def test_approved_write_keeps_commit_applied_but_requires_action_when_readback_is_unverified(
    tmp_path: Path,
) -> None:
    project = create_project(tmp_path)
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")

    execution = approved_write(
        gateway,
        project,
        handler=lambda _arguments: {
            "ok": True,
            "committed": True,
            "readbackVerified": False,
        },
    )

    assert execution["status"] == "partial"
    assert execution["result"]["readbackVerified"] is False
    assert execution["approval"]["status"] == "applied"
    assert execution["outcome"]["status"] == "partial"
    assert execution["approval"]["completionOutcome"] == execution["outcome"]
    runtime_event = next(
        event
        for event in reversed(gateway.runtime_runs.read_events())
        if event.get("event") == "approval_applied"
    )
    assert runtime_event["status"] == "partial"
    assert runtime_event["transactionStatus"] == "applied"
    assert runtime_event["completionStatus"] == execution["outcome"]["status"]


def test_unverified_approved_write_cannot_complete_linked_background_goal(
    tmp_path: Path,
) -> None:
    project = create_project(tmp_path)
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    gateway.approval_transactions.checkpoint_prepare_handler = lambda _path: {"ok": True}
    gateway.approval_transactions.register_write_handler(
        "vrcforge_test_goal_write",
        "Goal-linked write.",
        "high",
        lambda _arguments: {"ok": True, "committed": True, "readbackVerified": False},
    )
    goal = gateway.goal.create_agent_goal(
        {
            "title": "Verify approved write",
            "chatId": "goal-chat",
            "wakeAt": "2026-01-01T00:00:00+00:00",
        }
    )["goal"]
    delivery = gateway.goal.wake_agent_goal(goal["goalId"], {"chatId": "goal-chat"})["delivery"]
    gateway.goal.begin_agent_goal_delivery(
        delivery["deliveryId"],
        {"clientTurnId": delivery["clientTurnId"]},
    )
    request = gateway.approval_transactions.create_apply_request(
        {
            "target_tool": "vrcforge_test_goal_write",
            "arguments": {"projectRoot": str(project)},
            "goalDeliveryId": delivery["deliveryId"],
        }
    )
    approval_id = request["approval"]["id"]
    gateway.goal.block_agent_goal_delivery(
        delivery["deliveryId"],
        kind="approval",
        reference=approval_id,
        response={"turnId": "pending"},
    )
    gateway.approval_transactions.approve(approval_id)

    execution = gateway.approval_transactions.apply_approved({"approval_id": approval_id})

    assert execution["status"] == "partial"
    assert execution["approval"]["status"] == "applied"
    assert execution["goalDelivery"]["delivery"]["status"] == "failed"
    assert execution["goalDelivery"]["delivery"]["failureClass"] == "apply_failed"


def test_approved_write_does_not_require_deferred_visual_proof_unless_declared(
    tmp_path: Path,
) -> None:
    project = create_project(tmp_path)
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")

    execution = approved_write(
        gateway,
        project,
        handler=lambda _arguments: {
            "ok": True,
            "readbackVerified": True,
            "visualProof": {"status": "unavailable", "reason": "captured later"},
        },
    )

    assert execution["status"] == "done"
    assert execution["approval"]["status"] == "applied"
    assert execution["outcome"]["status"] == "done"


def test_argument_digest_requires_internal_opt_in(tmp_path: Path) -> None:
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    gateway.approval_transactions.register_write_handler(
        "vrcforge_test_argument_binding",
        "Argument binding test.",
        "high",
        lambda _arguments: {"ok": True},
    )
    arguments = {
        "projectRoot": str(tmp_path / "UnityProject"),
        "references": {"mergeTarget": "FixtureAvatar/Armature"},
    }

    ordinary = gateway.approval_transactions.create_apply_request(
        {
            "target_tool": "vrcforge_test_argument_binding",
            "arguments": arguments,
        }
    )
    bound = gateway.approval_transactions.create_apply_request(
        {
            "target_tool": "vrcforge_test_argument_binding",
            "arguments": arguments,
        },
        include_arguments_digest=True,
    )

    expected = hashlib.sha256(
        json.dumps(
            arguments,
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    assert "argumentsDigest" not in ordinary["approval"]
    assert bound["approval"]["argumentsDigest"] == expected


def test_lifecycle_observer_runs_at_authoritative_write_boundaries(tmp_path: Path) -> None:
    project = create_project(tmp_path)
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    events: list[str] = []
    gateway.approval_transactions.apply_lifecycle_observer = (
        lambda stage, _payload: events.append(stage)
    )

    def handler(_arguments: dict[str, object]) -> dict[str, object]:
        events.append("write_handler")
        return {"ok": True, "sceneSaved": True}

    result = approved_write(gateway, project, handler=handler)

    assert result["status"] == "pending"
    assert events == [
        "approval_started",
        "checkpoint_created",
        "handler_starting",
        "write_handler",
        "handler_returned",
    ]


def test_core_write_handler_receives_one_use_context_only_after_checkpoint(tmp_path: Path, monkeypatch) -> None:
    project = create_project(tmp_path)
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    gateway.approval_transactions.checkpoint_prepare_handler = lambda _path: {"ok": True}
    observed: dict[str, object] = {}
    observed_context: dict[str, object] = {}
    observed_claim: dict[str, object] = {}

    def handler(arguments: dict[str, object]) -> dict[str, object]:
        observed.update(arguments)
        plan = current_approved_unity_execution()
        assert plan is not None
        observed_context.update(plan.diagnostic_context())
        tool_name = str(arguments["toolName"])
        tool_arguments = dict(arguments["arguments"])
        claim = plan.claim(tool_name, tool_arguments, project)
        observed_claim.update(claim.execution_context)
        claim.complete()
        return {"ok": True}

    gateway.approval_transactions.register_write_handler(
        "vrcforge_unity_mcp_write",
        "Core write context test.",
        "high",
        handler,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=lambda arguments: [
            (str(arguments["toolName"]), dict(arguments["arguments"]))
        ],
    )
    request = gateway.approval_transactions.create_apply_request(
        {
            "target_tool": "vrcforge_unity_mcp_write",
            "arguments": {
                "projectRoot": str(project),
                "toolName": "vrc_create_gameobject",
                "arguments": {"name": "CreatedByVRCForge"},
            },
        }
    )
    approval_id = str(request["approval"]["id"])
    assert request["approval"]["approvedUnityExecutionPlan"]["calls"][0]["toolName"] == "vrc_create_gameobject"
    gateway.approval_transactions.approve(approval_id)
    result = gateway.approval_transactions.apply_approved({"approval_id": approval_id})

    assert result["status"] == "pending"
    context = observed_context
    assert "_vrcforge_approved_execution" not in observed
    assert context["lane"] == "approved_write"
    assert context["approvalId"] == approval_id
    assert context["checkpointId"] == result["checkpoint"]["id"]
    assert context["targetTool"] == "vrcforge_unity_mcp_write"
    assert "issuedAtUnixMs" not in context
    assert "expiresAtUnixMs" not in context
    assert "argumentsSha256" not in observed_claim
    assert "planDigest" not in observed_claim
    assert len(context["executionId"]) >= 24
    assert observed_claim["targetTool"] == "vrc_create_gameobject"
    assert observed_claim["gatewayTargetTool"] == "vrcforge_unity_mcp_write"
    assert observed_claim["executionId"] == context["executionId"]
    assert current_approved_unity_execution() is None


def test_core_write_handler_without_exact_plan_fails_before_approval(tmp_path: Path) -> None:
    project = create_project(tmp_path)
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    gateway.approval_transactions.register_write_handler(
        "vrcforge_unplanned_core_write",
        "Unplanned Core write.",
        "high",
        lambda _arguments: {"ok": True},
        requires_approved_execution_context=True,
    )

    with pytest.raises(AgentGatewayError, match="exact Core execution plan"):
        gateway.approval_transactions.create_apply_request(
            {
                "target_tool": "vrcforge_unplanned_core_write",
                "arguments": {"projectRoot": str(project)},
            }
        )


def test_core_write_executes_stored_plan_without_rebuilding_after_approval(tmp_path: Path) -> None:
    project = create_project(tmp_path)
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    gateway.approval_transactions.checkpoint_prepare_handler = lambda _path: {"ok": True}
    handler_calls: list[str] = []

    def handler(arguments: dict[str, object]) -> dict[str, object]:
        del arguments
        plan = current_approved_unity_execution()
        assert plan is not None
        with pytest.raises(approved_unity_execution.ApprovedUnityExecutionClaimError, match="arguments"):
            plan.claim("vrc_create_gameobject", {"name": "after"}, project)
        claim = plan.claim("vrc_create_gameobject", {"name": "before"}, project)
        claim.complete()
        handler_calls.append("before")
        return {"status": "done", "readbackVerified": True, "readback": {"name": "before"}}

    gateway.approval_transactions.register_write_handler(
        "vrcforge_planned_core_write",
        "Planned Core write.",
        "high",
        handler,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=lambda _arguments: [("vrc_create_gameobject", {"name": "before"})],
    )
    request = gateway.approval_transactions.create_apply_request(
        {
            "target_tool": "vrcforge_planned_core_write",
            "arguments": {"projectRoot": str(project)},
        }
    )
    approval_id = str(request["approval"]["id"])
    gateway._write_handlers["vrcforge_planned_core_write"].approved_execution_plan_builder = (  # noqa: SLF001
        lambda _arguments: [("vrc_create_gameobject", {"name": "after"})]
    )
    gateway.approval_transactions.approve(approval_id)

    result = gateway.approval_transactions.apply_approved({"approval_id": approval_id})

    assert result["status"] == "done"
    assert handler_calls == ["before"]


def test_core_write_handler_must_consume_the_whole_frozen_plan(tmp_path: Path) -> None:
    project = create_project(tmp_path)
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    gateway.approval_transactions.checkpoint_prepare_handler = lambda _path: {"ok": True}
    gateway.approval_transactions.register_write_handler(
        "vrcforge_incomplete_core_write",
        "Incomplete Core write.",
        "high",
        lambda _arguments: {"ok": True},
        requires_approved_execution_context=True,
        approved_execution_plan_builder=lambda _arguments: [("vrc_create_gameobject", {"name": "never-called"})],
    )
    request = gateway.approval_transactions.create_apply_request(
        {
            "target_tool": "vrcforge_incomplete_core_write",
            "arguments": {"projectRoot": str(project)},
        }
    )
    approval_id = str(request["approval"]["id"])
    gateway.approval_transactions.approve(approval_id)

    result = gateway.approval_transactions.apply_approved({"approval_id": approval_id})

    assert result["status"] == "unknown"
    assert "not consumed exactly" in result["error"]


def test_archive_preparation_failure_is_not_counted_as_a_completed_import_step(tmp_path: Path) -> None:
    project = create_project(tmp_path)
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    service = gateway.approval_transactions
    service.checkpoint_prepare_handler = lambda _path: {"ok": True}
    calls = [("vrc_import_unitypackage", {"projectPath": str(project)}),
             ("vrc_refresh_asset_database", {"projectPath": str(project)})]

    def handler(_arguments):
        # The response consumed the one-use RPC claim, but Core declined staging.
        plan = current_approved_unity_execution()
        assert plan is not None
        plan.claim(*calls[0], project).complete()
        return {"ok": False, "failureLayer": "unitypackage_archive_preparation", "mutationStarted": False,
                "committed": False, "commitState": "not_started", "checkpointRecoveryRequired": False,
                "unityImports": [], "errorCode": "unitypackage_archive_preparation_failed", "error": "Archive scope changed."}

    target = "vrcforge_import_outfit_package"
    service.register_write_handler(target, "Approved package import.", "high", handler,
                                   requires_approved_execution_context=True,
                                   approved_execution_plan_builder=lambda _arguments: calls)
    request = service.create_apply_request({"target_tool": target, "arguments": {"projectRoot": str(project)}})
    approval_id = str(request["approval"]["id"])
    service.approve(approval_id)
    result = service.apply_approved({"approval_id": approval_id})

    assert result["status"] != "partial"
    assert result["error"] == "Archive scope changed."
    assert result["outcome"]["error"]["code"] == "unitypackage_archive_preparation_failed"


def test_failed_core_write_result_preserves_recovery_error_when_plan_remains(
    tmp_path: Path,
) -> None:
    project = create_project(tmp_path)
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    gateway.approval_transactions.checkpoint_prepare_handler = lambda _path: {"ok": True}
    gateway.approval_transactions.register_write_handler(
        "vrcforge_failed_planned_core_write",
        "Failed planned Core write.",
        "high",
        lambda _arguments: {
            "ok": False,
            "checkpointRecoveryRequired": True,
            "error": "unity_core_starting",
        },
        requires_approved_execution_context=True,
        approved_execution_plan_builder=lambda _arguments: [
            ("vrc_refresh_asset_database", {"projectPath": str(project)})
        ],
    )
    request = gateway.approval_transactions.create_apply_request(
        {
            "target_tool": "vrcforge_failed_planned_core_write",
            "arguments": {"projectRoot": str(project)},
        }
    )
    approval_id = str(request["approval"]["id"])
    gateway.approval_transactions.approve(approval_id)

    result = gateway.approval_transactions.apply_approved({"approval_id": approval_id})

    assert result["status"] == "unknown"
    assert result["error"] == "unity_core_starting"
    assert "not consumed exactly" not in result["error"]


def test_failed_handler_does_not_leak_contextvar_and_leaves_plan_unconsumed(tmp_path: Path) -> None:
    project = create_project(tmp_path)
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    gateway.approval_transactions.checkpoint_prepare_handler = lambda _path: {"ok": True}
    leaked = []

    def handler(_arguments: dict[str, object]) -> dict[str, object]:
        plan = current_approved_unity_execution()
        assert plan is not None
        leaked.append(plan)
        raise RuntimeError("handler failed")

    gateway.approval_transactions.register_write_handler(
        "vrcforge_failed_core_write",
        "Failed Core write.",
        "high",
        handler,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=lambda _arguments: [
            ("vrc_create_gameobject", {"name": "must-not-run"})
        ],
    )
    request = gateway.approval_transactions.create_apply_request(
        {
            "target_tool": "vrcforge_failed_core_write",
            "arguments": {"projectRoot": str(project)},
        }
    )
    approval_id = str(request["approval"]["id"])
    gateway.approval_transactions.approve(approval_id)
    result = gateway.approval_transactions.apply_approved({"approval_id": approval_id})

    assert result["status"] in {"not_executed", "unknown", "failed"}
    assert len(leaked) == 1
    assert leaked[0].consumed is False
    assert current_approved_unity_execution() is None


def test_checkpoint_observer_failure_aborts_before_write(tmp_path: Path) -> None:
    project = create_project(tmp_path)
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    handler_calls = 0

    def observer(stage: str, _payload: dict[str, object]) -> None:
        if stage == "checkpoint_created":
            raise RuntimeError("observer rejected checkpoint")

    def handler(_arguments: dict[str, object]) -> dict[str, object]:
        nonlocal handler_calls
        handler_calls += 1
        return {"ok": True, "sceneSaved": True}

    gateway.approval_transactions.apply_lifecycle_observer = observer
    result = approved_write(gateway, project, handler=handler)

    assert result["status"] == "not_executed"
    assert result["writeFailure"]["mutationStarted"] is False
    assert result["checkpoint"]["ok"] is True
    assert handler_calls == 0
    assert gateway.checkpoint_recovery.list_interrupted_apply_recoveries()["activeCount"] == 0


def test_post_write_observer_failure_enters_checkpoint_recovery(tmp_path: Path) -> None:
    project = create_project(tmp_path)
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    handler_calls = 0

    def observer(stage: str, _payload: dict[str, object]) -> None:
        if stage == "handler_returned":
            raise RuntimeError("observer rejected result")

    def handler(arguments: dict[str, object]) -> dict[str, object]:
        nonlocal handler_calls
        handler_calls += 1
        Path(str(arguments["projectRoot"]), "Assets", "generated.txt").write_text(
            "after",
            encoding="utf-8",
        )
        return {"ok": True, "sceneSaved": True, "committed": True, "mutationStarted": True}

    gateway.approval_transactions.apply_lifecycle_observer = observer
    result = approved_write(gateway, project, handler=handler)

    assert result["status"] == "partial"
    assert (project / "Assets/generated.txt").read_text(encoding="utf-8") == "after"
    assert result["checkpoint"]["ok"] is True
    assert handler_calls == 1
    recoveries = gateway.checkpoint_recovery.list_interrupted_apply_recoveries()
    assert recoveries["blockingWrites"] is False
    assert recoveries["activeCount"] == 1
    assert recoveries["recoveries"][0]["checkpointId"] == result["checkpoint"]["id"]


def test_recovery_incident_kind_is_preserved_through_completion_and_manual_resolution(
    tmp_path: Path,
) -> None:
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    recovery = {
        "id": "recovery_incident_kind",
        "incidentKind": "unity_timeout_or_hang",
        "approvalId": "approval_incident_kind",
        "targetTool": "vrcforge_test_write",
        "projectRoot": str(tmp_path),
        "checkpointId": "checkpoint_incident_kind",
        "checkpoint": {"id": "checkpoint_incident_kind"},
    }

    completed = gateway.approval_transactions._finish_apply_recovery(  # noqa: SLF001
        recovery,
        status="needs_recovery",
        resolution="write_failed_after_checkpoint",
        error="write completed but cleanup timed out",
    )
    assert completed["incidentKind"] == "unity_timeout_or_hang"

    resolved = gateway.approval_transactions._finish_apply_recovery(  # noqa: SLF001
        completed,
        status="resolved",
        resolution="manual_confirmed",
        note="User confirmed the project was handled manually.",
    )
    assert resolved["incidentKind"] == "unity_timeout_or_hang"


def test_handler_starting_observer_failure_aborts_before_write(tmp_path: Path) -> None:
    project = create_project(tmp_path)
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    handler_calls = 0

    def observer(stage: str, _payload: dict[str, object]) -> None:
        if stage == "handler_starting":
            raise RuntimeError("observer rejected write boundary")

    def handler(_arguments: dict[str, object]) -> dict[str, object]:
        nonlocal handler_calls
        handler_calls += 1
        return {"ok": True, "sceneSaved": True}

    gateway.approval_transactions.apply_lifecycle_observer = observer
    result = approved_write(gateway, project, handler=handler)

    assert result["status"] == "not_executed"
    assert result["writeFailure"]["mutationStarted"] is False
    assert result["checkpoint"]["ok"] is True
    assert handler_calls == 0
    assert gateway.checkpoint_recovery.list_interrupted_apply_recoveries()["activeCount"] == 0


def test_final_handler_arguments_are_bound_after_constraint_refresh(
    tmp_path: Path,
) -> None:
    project = create_project(tmp_path)
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    gateway.approval_transactions.checkpoint_prepare_handler = lambda _path: {"ok": True}
    handler_calls = 0
    observed_digest = ""

    def handler(_arguments: dict[str, object]) -> dict[str, object]:
        nonlocal handler_calls
        handler_calls += 1
        return {"ok": True, "sceneSaved": True}

    gateway.approval_transactions.register_write_handler(
        "vrcforge_test_constraint_binding",
        "Constraint binding test.",
        "high",
        handler,
    )
    request = gateway.approval_transactions.create_apply_request(
        {
            "target_tool": "vrcforge_test_constraint_binding",
            "arguments": {"projectRoot": str(project)},
        },
        include_arguments_digest=True,
    )
    expected_digest = str(request["approval"]["argumentsDigest"])
    gateway.instructions.path.write_text(
        "Keep generated assets inside the project.\n",
        encoding="utf-8",
    )

    def observer(stage: str, payload: dict[str, object]) -> None:
        nonlocal observed_digest
        if stage != "handler_starting":
            return
        observed_digest = str(payload.get("argumentsDigest") or "")
        if observed_digest != expected_digest:
            raise RuntimeError("final handler arguments changed")

    gateway.approval_transactions.apply_lifecycle_observer = observer
    approval_id = str(request["approval"]["id"])
    gateway.approval_transactions.approve(approval_id)
    result = gateway.approval_transactions.apply_approved({"approval_id": approval_id})

    assert result["status"] == "not_executed"
    assert observed_digest and observed_digest != expected_digest
    assert handler_calls == 0


def test_mixed_approval_and_rejection_are_isolated_and_auditable(tmp_path: Path) -> None:
    """One pending write may apply while a sibling rejection remains side-effect free."""
    project = create_project(tmp_path)
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    gateway.approval_transactions.checkpoint_prepare_handler = lambda _path: {"ok": True}
    calls: list[str] = []

    def approved_handler(_arguments: dict[str, object]) -> dict[str, object]:
        calls.append("approved")
        return {"ok": True, "sceneSaved": True}

    def rejected_handler(_arguments: dict[str, object]) -> dict[str, object]:
        calls.append("rejected")
        return {"ok": True, "sceneSaved": True}

    gateway.approval_transactions.register_write_handler(
        "vrcforge_test_mixed_approved", "Mixed approved", "high", approved_handler
    )
    gateway.approval_transactions.register_write_handler(
        "vrcforge_test_mixed_rejected", "Mixed rejected", "high", rejected_handler
    )
    approved_request = gateway.approval_transactions.create_apply_request(
        {"target_tool": "vrcforge_test_mixed_approved", "arguments": {"projectRoot": str(project)}}
    )["approval"]
    rejected_request = gateway.approval_transactions.create_apply_request(
        {"target_tool": "vrcforge_test_mixed_rejected", "arguments": {"projectRoot": str(project)}}
    )["approval"]
    approved_id = str(approved_request["id"])
    rejected_id = str(rejected_request["id"])

    assert approved_id != rejected_id
    assert approved_request["status"] == rejected_request["status"] == "pending"
    assert approved_request["createdAt"] and rejected_request["createdAt"]

    assert gateway.approval_transactions.approve(approved_id)["ok"] is True
    applied = gateway.approval_transactions.apply_approved({"approval_id": approved_id})
    assert applied["status"] == "pending"
    assert applied["outcome"]["status"] == "pending"
    assert applied["checkpoint"]["ok"] is True
    assert applied["checkpoint"]["id"]
    assert calls == ["approved"]

    rejected = gateway.approval_transactions.reject(rejected_id)
    assert rejected["ok"] is True
    assert rejected["approval"]["status"] == "rejected"
    rejected_apply = gateway.approval_transactions.apply_approved({"approval_id": rejected_id})
    assert rejected_apply["status"] == "denied"
    assert rejected_apply["approval"]["status"] == "rejected"
    assert calls == ["approved"]

    approvals = {item["id"]: item for item in gateway.approval_transactions.list_approvals(include_expired=True)}
    assert approvals[approved_id]["status"] == "applied"
    assert approvals[approved_id]["appliedAt"]
    assert approvals[approved_id]["checkpoint"]["id"] == applied["checkpoint"]["id"]
    assert approvals[rejected_id]["status"] == "rejected"
    assert approvals[rejected_id]["rejectedAt"]
    assert "checkpoint" not in approvals[rejected_id]

    audit = gateway.audit.recent_audit_logs(limit=100)
    assert any(
        item.get("event") == "approval_applied"
        and item.get("approval", {}).get("id") == approved_id
        and item.get("approval", {}).get("checkpoint", {}).get("id") == applied["checkpoint"]["id"]
        for item in audit
    )
    assert any(
        item.get("event") == "approval_rejected"
        and item.get("approval", {}).get("id") == rejected_id
        and item.get("approval", {}).get("rejectedAt")
        for item in audit
    )
