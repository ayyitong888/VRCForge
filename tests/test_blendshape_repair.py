from types import SimpleNamespace

import pytest

from backend.unity import blendshape_repair as repair


CONTEXT = SimpleNamespace(settings=SimpleNamespace(unity_project_path="Project"), avatar_path="Avatar")
WRITE = "vrc_apply_blendshapes"
PROBE = "vrc_get_runtime_observation"
ARGS = {"repair": {"jobId": "test-job", "scopeToken": "scope_test"}}


def _engine(status, **values):
    return {"schema": repair.SCHEMA, "jobId": "test-job", "avatarPath": "Avatar", "status": status, **values}


def _transport(payload):
    return SimpleNamespace(payload={"structuredContent": {"success": True, "data": payload}})


def test_repair_switch_restores_ordinary_write(monkeypatch):
    assert not repair.repair_requested({})
    assert repair.repair_requested({"verifyInPlayMode": True})
    monkeypatch.setenv("VRCFORGE_BLENDSHAPE_REPAIR_TRANSACTION", "0")
    assert not repair.repair_requested({"verifyInPlayMode": True})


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
            restarts=0, editReceipt={"before": [{"weight": 10}]}))

    outcome = repair.run_repair(invoke, CONTEXT, {}, WRITE, ARGS, lambda: pytest.fail("terminal receipt was available"))
    assert calls == [WRITE, PROBE]
    assert outcome["ok"] is expected and outcome["readbackVerified"] is expected
    assert outcome["committed"] is True and outcome["readback"]["restarts"] == 0
    assert outcome["readback"]["frames"] == [{"unityFrame": 3, "weight": 55}]
    assert outcome["editReceipt"]["before"] == [{"weight": 10}]
    if not expected:
        assert outcome["errorCode"] == "blendshape_repair_overwritten"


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
    assert result["safeToRetry"] is False
    assert result["currentReadback"] == {"matchesRequestedWeight": True}
    assert result["nextAction"]["arguments"]["jobId"] == "test-job"
