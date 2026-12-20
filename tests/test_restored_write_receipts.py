"""A verified restoration settles a failed attempt, never a requested effect."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from agent_task_loop import AgentTaskLoop
from agent_tool_result_contract import normalize_agent_tool_result
from backend.agent.loop import _restored_actions


PROOF = dict(ok=False, mutationStarted=True, operationState="restored", restored=True,
             cleanupVerified=True, cleanupRequired=False, checkpointRecoveryRequired=False, error="write failed")
OLD = dict(actionId="a", kind="write", tool="vrcforge_set_gameobject_active", status="partial",
           target={"projectPath": "/project"}, outcome=dict(status="partial", mutationStarted=True,
           checkpointRecoveryRequired=False, executionId="exec1", summary="write failed"))
STEP = dict(OLD, result=PROOF)
EVENT = dict(sessionId="session", projectRoot="/project", event="runtime_turn_completed", steps=[STEP])


def resume(events, action=OLD):
    def read_events(*, session_id, contains, **kwargs):
        assert session_id == "session" and contains == "exec1"
        return events
    loop = AgentTaskLoop("continue")
    receipts = _restored_actions([action], "session", None, SimpleNamespace(read_events=read_events))
    loop.resume_pending_task({"receipts": receipts})
    return loop


@pytest.mark.parametrize("legacy", [False, True])
def test_restored_failure_is_history_without_satisfying_obligations(legacy):
    if legacy:
        loop = resume([EVENT])
    else:
        loop = AgentTaskLoop("write")
        loop.record_action(kind="write", action_id="a", tool=OLD["tool"], arguments={},
                           raw_result=STEP, outcome=normalize_agent_tool_result(PROOF, write=True))
    action, = loop.snapshot()["actions"]
    assert action["status"] == action["outcome"]["status"] == "failed"
    assert action["outcome"]["committed"] is False and action["outcome"]["restored"] is True
    assert action["outcome"]["summary"] == "write failed"
    assert not loop.pending_receipts() and not loop.action_blocks_completion("a")
    plan = loop.gate_terminal({"nextStep": "done", "completionClaim": {"satisfied": True}})
    assert plan["nextStep"] == "done" and plan["task"]["status"] == "failed"
    assert not loop.completed_action_ids()
    loop.require_action(kind="write", tool=OLD["tool"], action_id="a")
    assert loop.action_blocks_completion("a") and loop.pending_obligations()
    assert OLD["status"] == "partial"


@pytest.mark.parametrize("change", [
    {"checkpointRecoveryRequired": True}, {"cleanupRequired": True}, {"cleanupVerified": False},
    {"restored": False}, {"committed": True}, {"requestMayHaveCommitted": True},
    {"operationState": "checkpoint_restore_required"}, {"temporaryCleanupRequired": True},
])
def test_conflicting_restore_evidence_never_releases_partial(change):
    assert resume([dict(EVENT, steps=[dict(STEP, result={**PROOF, **change})])]).action_blocks_completion("a")
    action = deepcopy(OLD)
    action["outcome"].update(change)
    assert resume([EVENT], action).action_blocks_completion("a")


@pytest.mark.parametrize("events", [
    [], [dict(EVENT, sessionId="other")], [dict(EVENT, projectRoot="/other")],
    [dict(EVENT, steps=[dict(STEP, actionId="other")])], [dict(EVENT, steps=[dict(STEP, tool="other")])],
    [dict(EVENT, steps=[dict(STEP, outcome=dict(OLD["outcome"], executionId="other"))])],
    [dict(EVENT, steps=[dict(STEP, result={"restored": True})])],
    [dict(EVENT, steps=[dict(STEP, result=dict(PROOF, executionId="other"))])],
    [dict(EVENT, steps=[dict(STEP, target={"projectPath": "/other"})])],
    [EVENT, dict(EVENT, steps=[dict(STEP, result=dict(PROOF, committed=True))])],
])
def test_missing_unowned_or_disputed_proof_stays_pending(events):
    assert resume(events).pending_receipts()[0]["status"] == "partial"


@pytest.mark.parametrize("proof", [{"cleanupVerified": True}, {"commitStateKnown": True}, {}, {"cleanupVerified": False}])
def test_rolled_back_needs_verified_cleanup_or_known_commit_state(proof):
    outcome = dict(OLD["outcome"], status="rolled_back", committed=False)
    old = dict(OLD, status="rolled_back", outcome=outcome)
    raw = dict(ok=False, commitState="rolled_back", committed=False, mutationStarted=True,
               restored=True, checkpointRecoveryRequired=False, **proof)
    step = dict(old, result=raw)
    fresh = AgentTaskLoop("write")
    fresh.record_action(kind="write", action_id="a", tool=OLD["tool"], arguments={}, raw_result=step, outcome=outcome)
    for loop in (fresh, resume([dict(EVENT, steps=[step])], old)):
        assert loop.action_blocks_completion("a") is (True not in proof.values())
        assert not loop.completed_action_ids()
