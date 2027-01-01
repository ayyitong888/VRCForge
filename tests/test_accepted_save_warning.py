from copy import deepcopy

import pytest

from agent_task_loop import AgentTaskLoop
from backend.agent import scene_save_receipts, settlement
from background_goal_runtime import classify_runtime_plan_outcome
from backend.tasks.todo_milestones import visual_review_fact


def review():
    target = {"projectPath": "Project", "scenePath": "Assets/Main.unity"}
    loop = AgentTaskLoop("Review", project_root="Project")
    earlier = AgentTaskLoop("Save")
    partial = {**target, "schema": "vrcforge.scene_save.v1", "operation": "scene_save_save",
               "sceneSaved": True, "sceneVerified": True,
               "readback": {"path": target["scenePath"], "guid": "a" * 32},
               "assetSaveErrors": [{"guid": "b" * 32}], "unattemptedAssets": []}
    earlier.record_action(kind="write", tool=scene_save_receipts.TOOL, action_id="early",
                          arguments={**target, "saveProjectAssets": True}, raw_result=partial,
                          outcome={"status": "partial", "executionId": "transaction", "errorCode": "asset_save_unverified"})
    loop.resume_pending_task({"receipts": earlier.pending_receipts()})
    recovery = {"executionId": "transaction", "needsUserAttention": False, "blockingWrites": False}
    readback = {"path": target["scenePath"], "guid": "a" * 32, "sceneVerified": True,
                "scene": {"dirty": False}, "remainingDirtyAssets": [{"guid": "b" * 32}]}
    loop.record_action(kind="skill", tool="vrcforge_preview_interrupted_apply_recovery", action_id="check",
                       arguments={}, raw_result={}, outcome={"status": "ok", "recovery": recovery})
    loop.record_action(kind="write", tool=scene_save_receipts.TOOL, action_id="latest", arguments=target,
                       raw_result={}, outcome={"status": "done", "verification": {"state": "passed"},
                                                "changed": False, "readback": readback})
    plan = {"nextStep": "done", "reply": "Scene checked. Asset save incomplete.",
            "completionClaim": {"satisfied": False, "evidence_action_ids": ["latest", "check"]}}
    fact = visual_review_fact(todo_id="item", question_id="review", status="completed",
                              observed_at="2026-01-01T00:00:00Z")
    todo = [{"progressId": "item", "status": "completed", "milestones": [fact]}]
    return loop, plan, {"question_id": "review", "active_todo": todo,
                        "steps": [{"actionId": "check"}, {"actionId": "latest"}]}


@pytest.mark.parametrize("satisfied", [False, True])
def test_completed_visual_review_does_not_discharge_a_partial_save(satisfied):
    loop, plan, context = review()
    assert context["active_todo"][0]["milestones"][0]["status"] == "completed"
    plan["completionClaim"]["satisfied"] = satisfied
    prior = deepcopy(loop.pending_receipts())
    assessed = loop.gate_terminal(plan)
    assert assessed["task"]["actions"][0]["status"] == "partial"
    assert loop.pending_receipts() == prior
    if satisfied:
        assert assessed["nextStep"] == "tool_failed"
        assert classify_runtime_plan_outcome(assessed)[0] == "failed"
    else:
        assert assessed["nextStep"] == "paused"
        assert assessed["completionGate"]["reason"] == "unresolved_write"
        assert settlement.terminal_turn_status(assessed)["status"] == "waiting_user"
        assert classify_runtime_plan_outcome(assessed) == ("parked", "paused")


def test_reported_warning_cannot_turn_an_incomplete_claim_into_a_completed_goal():
    plan = {"nextStep": "done", "task": {"status": "completed"}, "completionClaim": {"satisfied": False},
            "completionGate": {"status": "reported", "reason": "accepted_with_save_warning"}}
    assert classify_runtime_plan_outcome(plan) == ("parked", "incomplete")
    assert settlement.terminal_turn_status(plan)["status"] == "completed"
