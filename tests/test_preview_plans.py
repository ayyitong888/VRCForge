from pathlib import Path

import pytest

from backend.agent.preview_plans import PreviewPlans
from backend.agent.responses import _note_preview_request
from backend.tools.contracts import PlannerTool


def preview_plans():
    plans = PreviewPlans("session-a", "input-a")
    arguments = {"objectGlobalObjectId": "GlobalObjectId:1", "change": {"x": 2}}
    result = {
        "ok": True,
        "status": "previewed",
        "diff": [{"before": 1, "after": 2}],
        "resource": {"globalObjectId": "GlobalObjectId:1", "resourceVersion": "rev-4"},
    }
    plans.note_request(
        tool_name="vrcforge_preview_edit",
        preview_for="vrcforge_edit",
        arguments=arguments,
        project_root="D:/Project",
        call_id="call-1",
        step_id="preview-step",
    )
    ref = plans.complete(
        tool_name="vrcforge_preview_edit",
        preview=result,
        call_id="call-1",
        step_id="preview-step",
    )
    return plans, arguments, result, ref


def test_plan_ref_returns_immutable_full_preview_and_scope():
    plans, arguments, result, ref = preview_plans()

    tool, apply_arguments, witness = plans.resolve(ref, "D:/Project")

    assert tool == "vrcforge_edit"
    assert apply_arguments == arguments
    assert witness["preview"] == result
    assert witness["sessionId"] == "session-a"
    assert witness["projectRoot"] == "D:/Project"
    assert witness["callId"] == "call-1"
    assert witness["stepId"] == "preview-step"
    plans.validate_witness(witness, "D:/Project")
    apply_arguments["change"]["x"] = 99
    witness["preview"]["diff"][0]["after"] = 99
    assert plans.resolve(ref, "D:/Project")[1] == arguments
    assert plans.resolve(ref, "D:/Project")[2]["preview"] == result


@pytest.mark.parametrize("preview", [
    {"ok": False, "status": "failed"},
    {"ok": True, "status": "partial"},
    {"ok": True, "status": "previewed", "verified": False},
    {"ok": True, "status": "previewed", "preview": False},
    {"ok": True, "status": "previewed", "ambiguous": True},
    {"ok": True, "status": "previewed", "truncated": True},
    {"status": "previewed"},
])
def test_failed_or_unverified_preview_never_mints_plan_ref(preview):
    plans = PreviewPlans("session-a", "input-a")
    plans.note_request(
        tool_name="preview", preview_for="writer", arguments={"x": 1},
        project_root="D:/Project", call_id="call-1",
    )
    assert plans.complete(tool_name="preview", preview=preview, call_id="call-1") == ""


def test_plan_ref_is_bound_to_session_input_and_project():
    plans, _, _, ref = preview_plans()
    witness = plans.resolve(ref, "D:/Project")[2]
    for project in ("D:/Other", ""):
        with pytest.raises(ValueError):
            plans.resolve(ref, project)
        with pytest.raises(ValueError):
            plans.validate_witness(witness, project)

    for other in (PreviewPlans("session-b", "input-a"), PreviewPlans("session-a", "input-b")):
        with pytest.raises(ValueError):
            other.validate_witness(witness, "D:/Project")
        with pytest.raises(ValueError):
            other.resolve(ref, "D:/Project")


def test_plan_ref_compares_bound_project_as_a_path():
    plans, _, _, ref = preview_plans()
    alias = r"d:\Project" if Path("D:/Project").drive else "D:/Project/."
    witness = plans.resolve(ref, alias)[2]
    plans.validate_witness(witness, alias)
    assert witness["projectRoot"] == "D:/Project"


def test_write_recheck_cannot_normalize_away_a_changed_preview_project():
    from backend.approval.group_plan import _check_preview
    from backend.tools.contracts import AgentGatewayError

    plans, arguments, result, ref = preview_plans()
    tool, _, witness = plans.resolve(ref, "D:/Project")
    row = {"id": "edit", "tool": tool, "planWitness": witness}
    task = {"sessionId": "session-a", "turnId": "input-a", "projectRoot": "D:/Project"}
    member = {"request": {**arguments, "projectPath": str(Path(task["projectRoot"]))}, "preview": result}
    _check_preview(row, member, task)
    for invalid in ("D:/Other", "", None):
        witness["arguments"]["projectPath"] = invalid
        with pytest.raises(AgentGatewayError, match="planRef") as error:
            _check_preview(row, member, task)
        assert error.value.status_code == 409


def test_empty_project_cannot_match_an_unbound_preview():
    plans = PreviewPlans("session-a", "input-a")
    plans.note_request(tool_name="preview", preview_for="writer", arguments={}, project_root="", call_id="call")
    ref = plans.complete(tool_name="preview", preview={"ok": True}, call_id="call")
    with pytest.raises(ValueError):
        plans.resolve(ref, "")
    with pytest.raises(ValueError):
        plans.validate_witness({"sessionId": "session-a", "inputVersion": "input-a",
                                "projectRoot": "", "preview": {"ok": True}}, "")


def test_steer_invalidation_clears_pending_and_saved_plans():
    plans, _, _, ref = preview_plans()
    plans.note_request(
        tool_name="preview", preview_for="writer", arguments={"x": 1},
        project_root="D:/Project", call_id="call-2",
    )
    plans.invalidate()
    with pytest.raises(ValueError):
        plans.resolve(ref, "D:/Project")
    assert plans.complete(tool_name="preview", preview={"ok": True}, call_id="call-2") == ""


@pytest.mark.parametrize("has_new_observation", [True, False])
def test_batch_reference_can_be_attached_after_later_steps_finish(has_new_observation):
    plans, _, result, ref = preview_plans()
    assert plans.reference_for("call-1", "preview-step") == ref

    class Step:
        id = "write-step"

    class Batch:
        call_id = "call-1"
        offset = 1
        index = 1
        steps = [None, Step()]
        labels = {0: {"stepId": "preview-step"}}

    class Turn:
        preview_plans = plans
        batch = Batch()

    from backend.agent.preview_plans import complete_observations

    observations = [{"tool": "vrcforge_preview_edit", "result": result}]
    if has_new_observation:
        observations.append({"tool": "vrcforge_edit", "result": {"ok": True}})
    assert complete_observations(Turn(), observations) == {0: ref}


def test_direct_preview_request_records_writer_arguments_and_scope():
    preview = PlannerTool(
        name="vrcforge_preview_edit", runtime_name="vrcforge_preview_edit",
        description="preview", category="plan/preview", write=False,
        preview_for="vrcforge_edit",
    )
    writer = PlannerTool(
        name="vrcforge_edit", runtime_name="vrcforge_edit",
        description="edit", category="write", write=True,
        batch_boundary="",
    )
    operation = PlannerTool(
        name="vrcforge_edit", runtime_name="vrcforge_edit",
        description="combined", category="write", write=True,
        mode_targets=(preview, writer),
    )

    class Turn:
        preview_plans = PreviewPlans("session-a", "input-a")
        batch = None

    turn = Turn()
    args = {"objectGlobalObjectId": "GlobalObjectId:2", "value": 3}
    _note_preview_request(
        turn, {"action": "skill", "skill_tool": preview.name, "skill_params": args},
        [operation], "D:/Project", "call-direct", '{"objectGlobalObjectId":"GlobalObjectId:2","value":2}',
    )
    ref = turn.preview_plans.complete(
        tool_name=preview.name, preview={"ok": True, "status": "ok"},
        call_id="call-direct",
    )
    writer, apply_args, witness = turn.preview_plans.resolve(ref, "D:/Project")
    assert writer == "vrcforge_edit"
    assert apply_args == {**args, "mode": "apply"}
    assert witness["arguments"] == args
    assert witness["rawArguments"] == {"objectGlobalObjectId": "GlobalObjectId:2", "value": 2}


def test_batch_preview_request_binds_step_and_resolved_arguments():
    preview = PlannerTool(
        name="vrcforge_preview_edit", runtime_name="vrcforge_preview_edit",
        description="preview", category="plan/preview", write=False,
        preview_for="vrcforge_edit",
    )

    class Step:
        id = "step-1"
        target = preview
        arguments = {"value": 0}

    class Batch:
        call_id = "call-batch"
        index = 0
        steps = [Step()]
        resolved_arguments = {"step-1": {"objectGlobalObjectId": "GlobalObjectId:3", "value": 4}}

    class Turn:
        preview_plans = PreviewPlans("session-a", "input-a")
        batch = Batch()

    turn = Turn()
    args = turn.batch.resolved_arguments["step-1"]
    _note_preview_request(
        turn, {"action": "skill", "skill_tool": preview.name, "skill_params": args},
        [PlannerTool(
            name="vrcforge_edit", runtime_name="vrcforge_edit",
            description="combined", category="write", write=True,
            batch_boundary="",
            mode_targets=(preview, PlannerTool(
                name="vrcforge_edit", runtime_name="vrcforge_edit",
                description="edit", category="write", write=True,
                    batch_boundary="",
            )),
        )], "D:/Project", "call-batch",
    )
    ref = turn.preview_plans.complete(
        tool_name=preview.name, preview={"ok": True, "status": "ok"},
        call_id="call-batch", step_id="step-1",
    )
    writer, stored, witness = turn.preview_plans.resolve(ref, "D:/Project")
    assert (writer, stored, witness["stepId"]) == ("vrcforge_edit", {**args, "mode": "apply"}, "step-1")
    assert witness["rawArguments"] == {"value": 0}


def test_preview_without_a_live_composable_writer_does_not_mint_reference():
    preview = PlannerTool(
        name="vrcforge_preview_edit", runtime_name="vrcforge_preview_edit",
        description="preview", category="plan/preview", write=False,
        preview_for="vrcforge_edit",
    )

    class Turn:
        preview_plans = PreviewPlans("session-a", "input-a")
        batch = None

    turn = Turn()
    _note_preview_request(turn, {"action": "skill", "skill_tool": preview.name, "skill_params": {"value": 1}},
                          [preview], "D:/Project", "call-no-writer")
    assert turn.preview_plans.complete(
        tool_name=preview.runtime_name, preview={"ok": True, "status": "ok"}, call_id="call-no-writer",
    ) == ""
