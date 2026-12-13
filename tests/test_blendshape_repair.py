from types import SimpleNamespace

import pytest

from backend.unity import blendshape_repair as repair


CONTEXT = SimpleNamespace(settings=SimpleNamespace(unity_project_path="Project"), avatar_path="Avatar")
WRITE = "vrc_apply_blendshapes"
PROBE = "vrc_get_runtime_observation"
ARGS = {"repair": {"jobId": "test-job", "scopeToken": "scope_test"}}
EDIT = {
    "readbackVerified": True,
    "applied": [{"previousWeight": 100, "targetWeight": 0, "currentWeight": 0}],
    "before": [{"weight": 100}],
    "after": [{"weight": 0}],
}


def _engine(status, **values):
    return {"schema": repair.SCHEMA, "jobId": "test-job", "avatarPath": "Avatar", "status": status, **values}


def _transport(payload):
    return SimpleNamespace(payload={"structuredContent": {"success": True, "data": payload}})


def test_explicit_play_verification_prepares_one_bound_repair(tmp_path):
    from prepared_unity_execution import prepared_call, prepared_evidence
    from test_prepared_blendshape_writes import _arguments, _prepared_service

    service, _, _, live = _prepared_service(tmp_path)
    live["unity_result"] = _transport({"verified": True, "token": "scope_test"})
    prepared, _ = service.prepare_manual_apply({**_arguments(), "verifyInPlayMode": True}, None)
    tool, arguments = prepared_call(prepared)
    assert [call[1] for call in live["unity_calls"]] == ["vrc_capture_scan_scope"]
    assert tool == WRITE and arguments["repair"] == prepared_evidence(prepared)["repair"]
    assert arguments["repair"]["scopeToken"] == "scope_test" and arguments["repair"]["jobId"]


def test_captured_scope_is_required_to_prepare_play_verification():
    def invoke(settings, tool, arguments):
        assert tool == "vrc_capture_scan_scope"
        assert arguments == {"blendshapeRepair": {"avatarPath": "Avatar", "adjustments": []}}
        return _transport({"verified": False, "reason": "scene too broad"})

    with pytest.raises(RuntimeError, match="scene too broad"):
        repair.prepare_repair(invoke, CONTEXT, [])


@pytest.mark.parametrize(("finding", "expected"), [("stable", True), ("overwritten", False)])
def test_play_result_accepts_stable_weight_and_keeps_overwrite_frames(finding, expected):
    calls = []
    initial = _engine("pending", ok=True, mutationStarted=False, commitState="not_started")

    def invoke(settings, tool, arguments):
        calls.append(tool)
        if tool == WRITE:
            return _transport(initial)
        assert arguments == {"jobId": "test-job", "avatarPath": "Avatar", "detailPage": 0}
        return _transport(_engine("completed" if expected else "failed", initialEditSucceeded=True,
            runtimeFinding=finding, returnedToEdit=True, frames=[{"unityFrame": 3, "weight": 55}],
            restarts=0, editReceipt=EDIT))

    outcome = repair.run_repair(invoke, CONTEXT, {}, WRITE, ARGS, lambda: pytest.fail("terminal receipt was available"))
    assert calls == [WRITE, PROBE]
    assert outcome["ok"] is expected and outcome["readbackVerified"] is expected
    assert outcome["committed"] is True and outcome["readback"]["restarts"] == 0
    assert outcome["readback"]["frames"] == [{"unityFrame": 3, "weight": 55}]
    assert outcome["editReceipt"]["before"] == [{"weight": 100}]
    assert outcome["editOutcome"] == "confirmed"
    if not expected:
        assert outcome["errorCode"] == "blendshape_repair_overwritten"
        assert "未改住" in outcome["playMessage"]


def test_write_transport_timeout_polls_original_job_without_reissuing():
    calls = []

    def invoke(settings, tool, arguments):
        calls.append(tool)
        if tool == WRITE:
            raise TimeoutError("write response lost")
        return _transport(_engine("failed", initialEditSucceeded=False, restarts=2,
            mutationStarted=False, committed=False, commitState="not_started", errorCode="scope_conflict_restart_limit"))

    result = repair.run_repair(invoke, CONTEXT, {}, WRITE, ARGS, lambda: None)
    assert calls == [WRITE, PROBE]
    assert not result["ok"] and result["commitState"] == "not_started"
    assert result["errorCode"] == "scope_conflict_restart_limit"
    assert result["initialReceipt"]["error"] == "write response lost"
    assert result["readback"]["restarts"] == 2


def test_matching_current_weights_without_a_receipt_remain_unknown(monkeypatch):
    monkeypatch.setattr(repair, "_STATUS_TIMEOUT_SECONDS", 0)
    calls = []

    def invoke(settings, tool, arguments):
        calls.append(tool)
        raise TimeoutError("write response lost")

    result = repair.run_repair(invoke, CONTEXT, {}, WRITE, ARGS, lambda: {"matchesRequestedWeight": True})
    assert calls == [WRITE]
    assert result["commitState"] == "unknown" and result["committed"] is None
    assert result["editOutcome"] == "unconfirmed" and not result["ok"]
    assert result["safeToRetry"] is False
    assert result["currentReadback"] == {"matchesRequestedWeight": True}
    assert result["nextAction"]["arguments"]["jobId"] == "test-job"


def test_timeout_keeps_original_edit_proof_separate_from_play(monkeypatch):
    monkeypatch.setattr(repair, "_STATUS_TIMEOUT_SECONDS", 0)
    calls = []

    def invoke(settings, tool, arguments):
        calls.append(tool)
        return _transport(_engine("pending", initialEditSucceeded=True, editReceipt=EDIT))

    result = repair.run_repair(invoke, CONTEXT, {}, WRITE, ARGS, lambda: [{"actualWeight": 0}])
    assert calls == [WRITE] and result["safeToRetry"] is False
    assert result["committed"] is True and result["commitState"] == "complete"
    assert result["editReceipt"]["after"] == [{"weight": 0}]
    assert not result["ok"] and not result["readbackVerified"]
    assert result["status"] == "partial" and result["editMessage"] == "超时但已确认写入"
    assert result["errorCode"] == "blendshape_repair_timeout_edit_confirmed"
    assert result["playMessage"] == "播放验证尚无最终回执"


def test_timeout_then_original_terminal_receipt_reports_write_and_overwrite_separately():
    calls = []

    def invoke(settings, tool, arguments):
        calls.append(tool)
        if tool == WRITE:
            raise TimeoutError("write response lost")
        return _transport(_engine("failed", initialEditSucceeded=True, editReceipt=EDIT,
                                  runtimeFinding="overwritten", frames=[{"weight": 100}]))

    result = repair.run_repair(invoke, CONTEXT, {}, WRITE, ARGS, lambda: pytest.fail("terminal receipt exists"))
    assert calls == [WRITE, PROBE] and result["safeToRetry"] is False
    assert result["editMessage"] == "超时但已确认写入" and "未改住" in result["playMessage"]
    assert result["status"] == "failed" and result["readback"]["frames"] == [{"weight": 100}]


def test_timeout_with_only_the_original_success_flag_is_not_write_proof(monkeypatch):
    monkeypatch.setattr(repair, "_STATUS_TIMEOUT_SECONDS", 0)

    def invoke(settings, tool, arguments):
        assert tool == WRITE
        return _transport(_engine("pending", initialEditSucceeded=True))

    result = repair.run_repair(invoke, CONTEXT, {}, WRITE, ARGS, lambda: [{"actualWeight": 0}])
    assert result["status"] == "unknown" and result["committed"] is None
    assert result["editOutcome"] == "unconfirmed" and result["safeToRetry"] is False


def test_terminal_play_result_cannot_replace_original_write_proof():
    def invoke(settings, tool, arguments):
        if tool == WRITE:
            raise TimeoutError("write response lost")
        return _transport(_engine("completed", initialEditSucceeded=True, runtimeFinding="stable",
                                  returnedToEdit=True, committed=True, commitState="complete"))

    result = repair.run_repair(invoke, CONTEXT, {}, WRITE, ARGS, lambda: pytest.fail("terminal receipt exists"))
    assert result["status"] == "unknown" and result["committed"] is None
    assert result["editOutcome"] == "unconfirmed" and not result["ok"] and not result["readbackVerified"]
