"""A final report closes the turn. Only established checks can substantiate task completion."""
from __future__ import annotations

from agent_task_loop import AgentTaskLoop


def _record_read(loop: AgentTaskLoop) -> str:
    record = loop.record_action(
        kind="skill",
        tool="vrcforge_read_asset",
        arguments={"path": "Assets/Body.png"},
        raw_result={"ok": True},
        outcome={"status": "ok", "summary": "read"},
    )
    return str(record["actionId"])


def _record_write(loop: AgentTaskLoop) -> str:
    record = loop.record_action(
        kind="write",
        tool="vrcforge_swap_body_texture",
        arguments={"target": "_MainTex"},
        raw_result={"ok": True},
        outcome={"status": "ok", "summary": "swapped"},
    )
    return str(record["actionId"])


def _plan(claim: dict | None) -> dict:
    plan = {"planner": "llm", "nextStep": "done", "reply": "Here are the results."}
    if claim is not None:
        plan["completionClaim"] = claim
    return plan


def test_optional_claim_does_not_decide_either_delivery_or_coverage():
    from background_goal_runtime import classify_runtime_plan_outcome

    loop = AgentTaskLoop("Inspect the requested inputs")
    first = _record_read(loop)
    plans = [_plan(None), _plan({"satisfied": True}), _plan({"evidence_action_ids": [first]}),
             _plan({"satisfied": True, "evidenceActionIds": [first]})]
    for plan in plans:
        final = loop.gate_terminal(plan)
        assert final["reply"] == plan["reply"] and final["nextStep"] == "done"
        assert final["task"]["status"] == "reported"
        assert classify_runtime_plan_outcome(final) == ("reported", "done")
        assert final.get("completionClaim") == plan.get("completionClaim")
        assert not final.get("taskCompletion") and not loop.pending_task(final, "", {})["task_id"]

    loop.require_action(kind="skill", tool="vrcforge_read_asset", action_id=first)
    loop.require_action(kind="skill", tool="vrcforge_read_asset", arguments={"path": "Assets/Other.png"})
    for plan in plans:
        assert loop.gate_terminal(plan)["task"]["status"] == "failed"
    assert len(loop.pending_obligations()) == 1
    loop.record_action(kind="skill", tool="vrcforge_read_asset", arguments={"path": "Assets/Other.png"},
                       raw_result={"ok": True}, outcome={"status": "ok", "summary": "read"})
    for plan in plans:
        final = loop.gate_terminal(plan)
        assert final["task"]["status"] == "completed"
        assert not loop.pending_obligations()


def test_explicit_claim_with_zero_actions_lands_unverified() -> None:
    loop = AgentTaskLoop("swap the body texture")
    gated = loop.gate_terminal(_plan({"satisfied": True}))
    assert gated["nextStep"] == "done"
    assert "taskCompletion" not in gated
    assert "completionGate" not in gated


def test_plain_reply_without_claim_completes_without_receipt() -> None:
    """Q&A shape: zero actions, no claim, done passes with no receipt."""
    loop = AgentTaskLoop("answer a question")
    gated = loop.gate_terminal(_plan(None))
    assert gated["nextStep"] == "done"
    assert "taskCompletion" not in gated


def test_explicit_claim_after_reads_only_without_evidence_lands_unverified() -> None:
    loop = AgentTaskLoop("inspect then claim done")
    _record_read(loop)
    gated = loop.gate_terminal(_plan({"satisfied": True}))
    assert gated["nextStep"] == "done"
    assert "taskCompletion" not in gated


def test_citing_a_read_records_its_evidence_without_certifying_the_assignment() -> None:
    loop = AgentTaskLoop("inspect the project")
    action_id = _record_read(loop)
    gated = loop.gate_terminal(_plan({"satisfied": True, "evidenceActionIds": [action_id]}))
    assert gated["nextStep"] == "done"
    assert gated["task"]["status"] == "reported"
    assert gated["task"]["evidenceActionIds"] == [action_id]
    assert not gated.get("taskCompletion")


def test_explicit_claim_after_completed_write_without_evidence_is_unverified() -> None:
    loop = AgentTaskLoop("swap the body texture")
    _record_write(loop)
    gated = loop.gate_terminal(_plan({"satisfied": True}))
    assert gated["nextStep"] == "done"
    assert "taskCompletion" not in gated


def test_unrelated_completed_shell_action_cannot_ground_an_implicit_claim() -> None:
    loop = AgentTaskLoop("configure the existing project deliverables")
    loop.record_action(kind="shell", tool="vrcforge_execute_shell", arguments={"command": "pwd"},
                       raw_result={"ok": True}, outcome={"status": "ok", "summary": "working directory"})
    gated = loop.gate_terminal(_plan({"satisfied": True}))
    assert gated["nextStep"] == "done"
    assert "taskCompletion" not in gated


def test_receipt_contains_the_cited_evidence_only() -> None:
    loop = AgentTaskLoop("swap the body texture")
    _record_read(loop)
    action_id = _record_write(loop)
    gated = loop.gate_terminal(_plan({"satisfied": True, "evidenceActionIds": [action_id]}))
    assert gated["nextStep"] == "done"
    assert gated["task"]["status"] == "reported"
    assert gated["task"]["evidenceActionIds"] == [action_id]
    assert [item["status"] for item in gated["task"]["actions"]] == ["completed", "completed"]


def test_mixed_references_never_substitute_an_unrelated_success():
    loop = AgentTaskLoop("Inspect the available inputs")
    read = _record_read(loop)
    probe = loop.record_action(kind="skill", tool="inspect", arguments={"path": "unknown"},
                               raw_result={"ok": False}, outcome={"status": "failed"})["actionId"]
    for refs, expected, resolved in (
        ([read, "absent", read], "unconfirmed", [read]),
        ([probe], "unconfirmed", []),
        ([read, probe], "reported", [read]),
    ):
        claim = {"satisfied": True, "evidenceActionIds": refs}
        final = loop.gate_terminal(_plan(claim))
        assert final["nextStep"] == "done" and final["completionClaim"] == claim
        assert "completionGate" not in final and "taskCompletion" not in final
        assert final["task"]["status"] == expected
        assert final["task"]["evidenceActionIds"] == resolved
        assert final["task"].get("unresolvedEvidenceActionIds", []) == [v for v in refs if v == "absent"]
        assert not loop.pending_obligations()


def test_natural_final_after_reads_completes_without_receipt() -> None:
    """Prose mints no receipt: reads ran, the model replies with text only."""
    loop = AgentTaskLoop("inspect the project")
    _record_read(loop)
    gated = loop.gate_terminal(_plan(None))
    assert gated["nextStep"] == "done"
    assert "taskCompletion" not in gated


def test_empty_claim_is_not_a_completion_claim() -> None:
    """Reply action with the claim field omitted: natural-final semantics."""
    loop = AgentTaskLoop("inspect the project")
    _record_read(loop)
    gated = loop.gate_terminal(_plan({}))
    assert gated["nextStep"] == "done"
    assert "taskCompletion" not in gated
