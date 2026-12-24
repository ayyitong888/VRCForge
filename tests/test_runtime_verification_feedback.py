from agent_task_loop import AgentTaskLoop, apply_declared_verification
from agent_tool_result_contract import normalize_agent_tool_result, completion_gate_plan
from agent_visual_capture_evidence import VisualAuditProgress


def test_read_validation_failure_is_not_a_human_request():
    result = normalize_agent_tool_result({"ok": True, "readbackVerified": False}, fallback_summary="read", write=False)
    assert result["status"] == "failed"
    assert result["verification"]["state"] == "failed"
    assert result["error"]["code"] == "verification_failed"


def test_human_request_and_write_uncertainty_remain_blocking():
    partial = normalize_agent_tool_result(
        {"committed": True, "readbackVerified": False}, fallback_summary="write", write=True,
    )
    assert partial["status"] == "partial"
    assert partial["verification"]["checks"] == [{"kind": "readback", "state": "failed"}]
    waiting = normalize_agent_tool_result(
        {"status": "awaiting_approval", "approvalId": "fixture-approval"},
        fallback_summary="pending", write=True,
    )
    assert waiting["status"] == "awaiting_approval"
    assert completion_gate_plan({"nextStep": "done"}, waiting)["nextStep"] == "needs_user_action"


def test_failed_shell_check_does_not_authorize_repeat_side_effects():
    result = apply_declared_verification("shell", {"exitCode": 1}, {"status": "ok"})
    assert result["status"] == "failed"
    assert result["verification"]["state"] == "failed"
    assert result["error"]["retryable"] is False
    assert "exitCode" in result["why"]
    assert "Unity" not in result["summary"]


def test_visual_check_stays_failed_and_requires_real_capture_proof():
    raw = {"visualVerified": False, "coverageComplete": True, "captureEvidenceVerified": True,
           "avatarDigest": "fixture-avatar",
           "results": [{"angle": "left", "status": "clipping",
                        "audit": {"issues": ["one", "two"], "annotations": [{}, {}]}}]}
    outcome = apply_declared_verification("vrcforge_vision_audit_multi", raw, {"status": "ok"})
    assert outcome["status"] == "failed"
    assert outcome["verification"]["state"] == "failed"
    progress = VisualAuditProgress()
    assert progress.record(raw) == ""
    raw["results"][0]["audit"] = {"issues": ["one"], "annotations": [{}]}
    assert progress.record(raw) == ""
    raw["captureEvidenceVerified"] = False
    assert progress.record(raw) == "invalid"


def test_terminal_verification_failure_keeps_structured_reason():
    outcome = {"status": "failed", "error": {"code": "verification_failed"}, "summary": "still clipping"}
    gate = completion_gate_plan({"nextStep": "done"}, outcome)
    assert gate["nextStep"] == "tool_failed"
    assert gate["completionGate"] == {"status": "failed", "reason": "verification_failed"}


def test_write_completion_claim_needs_the_exact_target_readback():
    tool = "vrcforge_manage_fx_animator"
    arguments = {"controllerPath": "Assets/FX.controller", "stateName": "Idle"}
    loop = AgentTaskLoop("Change Idle in the FX controller")
    loop.require_action(kind="write", tool=tool)
    raw = {"ok": True, "committed": True, "commitState": "complete"}

    def record(value):
        outcome = normalize_agent_tool_result(value, fallback_summary="Write returned.", write=True)
        return loop.record_action(kind="write", tool=tool, arguments=arguments, raw_result=value,
                                  outcome=outcome)["actionId"]

    action_id = record(raw)
    plan = {"nextStep": "done", "planner": "llm", "completionClaim": {
        "satisfied": True, "evidenceActionIds": [action_id],
    }}
    unconfirmed = loop.gate_terminal(plan)
    assert unconfirmed["nextStep"] == "done"
    assert unconfirmed["completionClaim"]["evidenceActionIds"] == []
    assert unconfirmed["task"]["unconfirmedActions"] == {action_id: "write"}
    assert not loop.completed_action_ids()
    record({**raw, "verified": True, "readback": {"controllerPath": "Assets/FX.controller", "stateName": "Idle"}})
    verified = loop.gate_terminal(plan)
    assert verified["nextStep"] == "done"
    assert verified["completionClaim"]["evidenceActionIds"] == [action_id]
    assert not verified["task"].get("unconfirmedActions")
