from copy import deepcopy
from types import SimpleNamespace

import pytest

from agent_task_loop import AgentTaskLoop
from backend.agent import scene_save_receipts, settlement
from backend.sessions.runs import AgentRuntimeRunLedger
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


def test_accepted_delivery_reports_the_save_warning_without_settling_the_asset_write():
    loop, plan, context = review()
    prior = deepcopy(loop.pending_receipts())
    assessed = scene_save_receipts.settle_review(loop.gate_terminal(plan), **context)
    assert assessed["nextStep"] == "done"
    assert assessed["completionClaim"] == plan["completionClaim"]
    assert assessed["task"]["actions"][0]["status"] == "partial"
    assert loop.pending_receipts() == prior
    assert assessed["completionGate"]["reason"] == "accepted_with_save_warning"
    assert settlement.terminal_turn_status(assessed)["status"] == "completed"
    status = AgentRuntimeRunLedger.turn_run_status(
        top_plan=assessed, shell_payload=None, skill_payload=None, write_payload={"status": "done"}, approval_id="")
    assert status == "completed"
    ports = SimpleNamespace(summarize_text=lambda text, limit: text[:limit])
    details = AgentRuntimeRunLedger._notification_details(
        SimpleNamespace(_ports=ports), {"status": status, "continuationEvent": {"plan": assessed}})
    assert details["completionReason"] == "accepted_with_save_warning"


@pytest.fixture
def pending_review():
    loop, plan, context = review()
    return loop.gate_terminal(plan), context


def assert_still_waiting(assessment, context):
    expected = deepcopy(assessment)
    assert scene_save_receipts.settle_review(assessment, **context) == expected
    assert expected["nextStep"] == "paused"


def test_review_is_bound_to_the_current_answer(pending_review):
    assessment, context = pending_review
    assert_still_waiting(assessment, {**context, "question_id": "another"})
    context["active_todo"][0]["milestones"][0]["status"] = "invalidated"
    assert_still_waiting(assessment, context)


def test_unfinished_work_still_blocks(pending_review):
    assessment, context = pending_review
    context["active_todo"].append({"status": "in_progress"})
    assert_still_waiting(assessment, context)


@pytest.mark.parametrize("change", [
    {"executionId": "other"}, {"needsUserAttention": True}, {"blockingWrites": True},
])
def test_recovery_must_match_the_write_and_need_no_intervention(pending_review, change):
    assessment, context = pending_review
    assessment["task"]["actions"][1]["outcome"]["recovery"].update(change)
    assert_still_waiting(assessment, context)


@pytest.mark.parametrize("change", [{"guid": "c" * 32}, {"scene": {"dirty": True}}, {"sceneVerified": False}])
def test_same_scene_needs_a_clean_readback(pending_review, change):
    assessment, context = pending_review
    assessment["task"]["actions"][-1]["outcome"]["readback"].update(change)
    assert_still_waiting(assessment, context)


def test_only_historical_incidental_assets_can_be_reported(pending_review):
    assessment, context = pending_review
    early = assessment["task"]["actions"][0]
    assert_still_waiting(assessment, {**context, "steps": context["steps"][:-1]})
    assert_still_waiting(assessment, {**context, "steps": [*context["steps"], {"actionId": early["actionId"]}]})
    cited = [*assessment["completionClaim"]["evidence_action_ids"], early["actionId"]]
    assert_still_waiting({**assessment, "completionClaim": {"satisfied": False, "evidence_action_ids": cited}}, context)
    early["pendingSceneSave"].pop("projectWide")
    assert_still_waiting(assessment, context)


def test_an_unknown_write_or_later_edit_cannot_use_an_earlier_readback(pending_review):
    assessment, context = pending_review
    other = {"kind": "write", "actionId": "other", "status": "unknown", "outcome": {}}
    assessment["task"]["actions"].append(other)
    assert_still_waiting(assessment, context)
    other["status"] = "completed"
    context["steps"].append({"actionId": "other"})
    assert_still_waiting(assessment, context)


def test_asset_save_claim_still_requires_full_proof():
    loop, plan, context = review()
    plan["completionClaim"]["satisfied"] = True
    assessment = loop.gate_terminal(plan)
    assert scene_save_receipts.settle_review(assessment, **context)["nextStep"] == "tool_failed"
