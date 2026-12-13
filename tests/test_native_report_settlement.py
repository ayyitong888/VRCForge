"""A native report may disclose an unavailable optional reading without passing a check."""
from unittest.mock import Mock

import pytest

from agent_task_loop import AgentTaskLoop
from backend.application.turn_completion import TurnCompletion
from backend.context import observations
from backend.diagnostics.logs import DashboardLogs
from backend.host.register_workflows import register_vision_audit
from diagnostic_logging import DiagnosticLogManager
from diagnostic_privacy import DiagnosticPrivacy
from tests.test_native_runtime_gateway import call, run, setup_gateway


AUDIT = "vrcforge_vision_audit_multi"
REPORT = "Inspection report. The settings were read. The back view remains unconfirmed."


def _log_rows(tmp_path, payload):
    manager = DiagnosticLogManager(tmp_path / "logs", tmp_path / "config.json", DiagnosticPrivacy(tmp_path))
    logs = DashboardLogs(manager, dict, Mock(), Mock())
    TurnCompletion(Mock(), None, None, logs, Mock()).attach(payload)
    return manager.tail_entries()


def _inspection(tmp_path, monkeypatch, payload, *, control=True):
    final = (call("report", "vrcforge_runtime_action", {"action": "reply", "reply": REPORT})
             if control else {"role": "assistant", "content": REPORT})
    gateway, model, _ = setup_gateway(tmp_path, [
        call("read", "vrcforge_read_text_file", {"path": "settings.txt"}),
        call("visual", AUDIT, {"captureReceipt": "managed-capture"}),
        call("inspect", "vrcforge_read_text_file", {"path": "details.txt"}),
        final,
    ])
    read = Mock(return_value=payload)
    register_vision_audit(gateway.register_tool, read)
    gateway.runtime_sessions.load_internal_tool_block("native-session", "attachments")
    # The shared test catalog defaults to the external visibility lane. This
    # managed tool is only available in the desktop planner's internal lane.
    visible = gateway.external_catalog.tool_available
    monkeypatch.setattr(gateway.external_catalog, "tool_available",
                        lambda tool, config, layer="execution": visible(tool, config, layer, external=False))
    monkeypatch.setattr(observations, "managed_multi_capture_receipt", lambda _: "managed-capture")
    result = run(gateway, tmp_path, message="Give me an inspection report.")
    read.assert_called_once()
    assert len(model.requests) == 4
    controls = [r for r in gateway.audit.recent_audit_logs() if r.get("event") == "runtime_control_receipt"]
    return result, controls


@pytest.mark.parametrize("control", [True, False])
def test_disclosed_optional_audit_failure_stays_in_history_without_failing_report(tmp_path, monkeypatch, control):
    result, controls = _inspection(tmp_path, monkeypatch, {
        "ok": False, "status": "failed", "overallStatus": "failed", "captureEvidenceVerified": True,
        "summary": "Image analysis did not return valid JSON.",
        "error": {"type": "visual_audit_failed", "code": "visual_audit_failed", "retryable": False},
    }, control=control)
    plan = result["plan"]
    assert plan["reply"] == REPORT
    assert plan["nextStep"] == "done" and plan["task"]["status"] == "completed"
    assert not any(plan.get(field) for field in ("error", "hardError", "completionGate", "businessStatus"))
    failed, = [a for a in plan["task"]["actions"] if a["tool"] == AUDIT]
    assert failed["status"] == "failed"
    assert failed["outcome"]["error"]["code"] == "visual_audit_failed"
    assert plan.get("completionClaim", {}).get("satisfied") is not True
    assert [(c["dispatchStarted"], c["status"]) for c in controls] == ([(False, "done")] if control else [])
    assert not _log_rows(tmp_path, result)


def test_failed_visual_verification_is_still_blocking_and_logged_without_report_text(tmp_path, monkeypatch):
    result, _ = _inspection(tmp_path, monkeypatch, {
        "ok": True, "overallStatus": "inconclusive", "captureEvidenceVerified": True,
        "visualVerification": {"summary": "Requested area was obstructed."},
    })
    assert result["plan"]["nextStep"] == "tool_failed"
    row, = _log_rows(tmp_path, result)
    assert row["level"] == "error" and row["data"]["turnId"] == result["turnId"]
    assert row["data"]["code"] == "visual_evidence_inconclusive"
    assert row["data"]["nextStep"] == "tool_failed"
    assert row["data"]["tool"] == AUDIT
    assert REPORT not in str(row) and "managed-capture" not in str(row)


def test_required_audit_without_a_measurement_is_not_optional():
    loop = AgentTaskLoop("Verify the requested visual condition.")
    args = {"captureReceipt": "managed-capture"}
    loop.require_action(kind="skill", tool=AUDIT, arguments=args)
    loop.record_action(
        kind="skill", tool=AUDIT, arguments=args, raw_result={"ok": False},
        outcome={"status": "failed", "error": {"code": "visual_audit_failed"}},
        native_read_observation=True,
    )
    assert loop.gate_terminal({"nextStep": "done", "reply": REPORT})["nextStep"] == "tool_failed"


def test_hard_error_has_a_main_log_entry_without_the_raw_error_body(tmp_path):
    row, = _log_rows(tmp_path, {
        "turnId": "turn-failed", "plan": {"nextStep": "planner_failed",
        "hardError": {"code": "planner_invalid_response", "message": "private error body"}},
    })
    assert row["data"]["code"] == "planner_invalid_response"
    assert "private error body" not in str(row)
