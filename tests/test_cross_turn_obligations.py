"""Cross-turn obligation carryover: turn N's unmet work constrains turn N+1.

Codex keeps failed tool calls as durable history the model physically sees in
every later provider request; VRCForge's native history already does that for
the model side. This covers the gate side: the per-turn task loop is rebuilt
fresh, so without carryover a later turn could claim completion while the owed
write never happened. Unmet obligations are re-seeded as inherited
requirements. Repeated pauses do not establish completion.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from agent_task_loop import AgentTaskLoop


def _record_outcome(loop: AgentTaskLoop, *, kind: str, tool: str, status: str) -> str:
    record = loop.record_action(
        kind=kind,
        tool=tool,
        arguments={"target": "fixture"},
        raw_result={"ok": status == "ok"},
        outcome={"status": status, "summary": "fixture outcome"},
    )
    return str(record["actionId"])


def test_failed_write_exports_next_turn_obligation() -> None:
    first = AgentTaskLoop("swap the texture")
    _record_outcome(first, kind="write", tool="vrcforge_swap_body_texture", status="failed")
    obligations = first.pending_obligations()
    assert obligations == [{
        "kind": "write",
        "tool": "vrcforge_swap_body_texture",
        "verificationProfile": "",
        "generation": 0,
        "target": {"target": "fixture"},
    }]


def test_seeded_obligation_blocks_done_until_the_write_completes() -> None:
    second = AgentTaskLoop("continue the task")
    second.require_action(
        kind="write", tool="vrcforge_swap_body_texture", inherited=True, generation=0,
    )
    gated = second.gate_terminal({
        "planner": "llm", "nextStep": "done",
        "completionClaim": {"satisfied": True},
    })
    assert gated["nextStep"] == "done"
    assert second.pending_obligations()[0]["tool"] == "vrcforge_swap_body_texture"

    _record_outcome(second, kind="write", tool="vrcforge_swap_body_texture", status="ok")
    gated = second.gate_terminal({
        "planner": "llm", "nextStep": "done",
        "completionClaim": {"satisfied": True},
    })
    assert gated["nextStep"] == "done"
    assert second.pending_obligations() == []


def test_inherited_unmet_obligations_bump_generation() -> None:
    loop = AgentTaskLoop("continue the task")
    loop.require_action(
        kind="write", tool="vrcforge_swap_body_texture", inherited=True, generation=1,
    )
    obligations = loop.pending_obligations()
    assert obligations and obligations[0]["generation"] == 2


@pytest.mark.parametrize("tool", ["vrcforge_ask_user", "vrcforge_call_user"])
def test_delivered_question_stays_on_its_card_without_owing_another_ask(tool: str) -> None:
    loop = AgentTaskLoop("Choose a palette and label")
    arguments = {"question": "Which palette should we use?"}
    loop.require_action(kind="skill", tool=tool, arguments=arguments)
    loop.record_action(
        kind="skill", tool=tool, arguments=arguments,
        raw_result={"question": {"questionId": "palette-choice", **arguments}},
        outcome={"status": "needs_user_action"},
    )
    gate = loop.gate_terminal({"nextStep": "done"})
    assert gate["nextStep"] == "needs_user_action"
    assert gate["businessStatus"]["questionId"] == "palette-choice"
    assert loop.pending_obligations() == []

    loop.require_action(kind="skill", tool=tool, arguments={"question": "Which label should we use?"})
    assert [item["tool"] for item in loop.pending_obligations()] == [tool]


def test_matched_requirements_and_completed_turns_export_nothing() -> None:
    loop = AgentTaskLoop("swap the texture")
    loop.require_action(kind="write", tool="vrcforge_swap_body_texture")
    _record_outcome(loop, kind="write", tool="vrcforge_swap_body_texture", status="ok")
    assert loop.pending_obligations() == []


def test_session_state_round_trip_and_clear() -> None:
    import threading

    from agent_runtime_session_state import (
        AgentRuntimeSessionState,
        AgentRuntimeSessionStatePorts,
    )

    state = AgentRuntimeSessionState(
        AgentRuntimeSessionStatePorts(shared_state_lock=threading.RLock())
    )
    state.set_pending_obligations("s1", [{"kind": "write", "tool": "t", "verificationProfile": "", "generation": 0}])
    assert state.pending_task("s1", "")["obligations"] == [
        {"kind": "write", "tool": "t", "verificationProfile": "", "generation": 0}
    ]
    state.set_pending_obligations("s1", [])
    assert state.pending_task("s1", "") == {}


def test_gateway_carries_failed_write_into_next_turn(tmp_path: Path) -> None:
    from tests.test_native_permission_modes import _set_mode, _write_gateway_for_mode
    from tests.test_native_runtime_gateway import call

    results: list[dict] = [
        {"ok": False, "status": "failed", "error": "unity rejected the write",
         "mutationStarted": False, "saved": False, "safeToRetry": True,
         "committed": False, "commitState": "not_started"},
        {"ok": True, "status": "completed", "committed": True, "commitState": "complete",
         "checkpointRecoveryRequired": False, "readbackVerified": True, "readback": {"value": "a"}},
    ]
    calls = iter(results)

    def handler(_arguments: dict) -> dict:
        return dict(next(calls))

    gateway, model, _invoked = _write_gateway_for_mode(tmp_path, [
        call("enter", "vrcforge_runtime_action", {"action": "enter_execution"}),
        call("write-fail", "fixture_write", {"projectRoot": str(tmp_path / "UnityProject"), "value": "a"}),
        # Reconsideration round after the failed write: honest natural final.
        {"role": "assistant", "content": "写入被 Unity 拒绝,任务尚未完成。"},
        # Turn 2: blind done claim with zero actions.
        call("claim", "vrcforge_runtime_action", {
            "action": "reply", "reply": "已完成替换。", "completion_claim": {"satisfied": True}}),
        # Turn 3: retry the owed write, then claim with grounding.
        call("write-ok", "fixture_write", {"projectRoot": str(tmp_path / "UnityProject"), "value": "a"}),
        call("final", "vrcforge_runtime_action", {
            "action": "reply", "reply": "这次真的写入了。", "completion_claim": {"satisfied": True}}),
    ])
    gateway._tools["fixture_write"].handler = handler  # noqa: SLF001
    gateway.approval_transactions.register_write_handler(  # noqa: SLF001
        "fixture_write", "Write the fixture.", "medium", handler)
    _set_mode(gateway, "full_auto")
    session = "carry-session"

    args = {"projectRoot": str(tmp_path / "UnityProject"), "value": "a"}
    task = AgentTaskLoop("replace", session_id=session)
    task.require_action(kind="write", tool="fixture_write", arguments=args)
    gateway.runtime_sessions.set_pending_obligations(
        session, task.pending_obligations(), project_root=str(tmp_path), task_id=task.task_id)
    first = gateway.turns.run_turn({
        "message": "替换贴图", "sessionId": session, "clientTurnId": "carry-1",
        "projectRoot": str(tmp_path), "maxAgenticTurns": 5,
    })
    assert first["task"]["status"] == "tool_failed"
    carried = gateway.runtime_sessions.pending_task(session, str(tmp_path))["obligations"]
    assert carried and carried[0]["kind"] == "write" and carried[0]["tool"] == "fixture_write"

    second = gateway.turns.run_turn({
        "message": "继续", "sessionId": session, "clientTurnId": "carry-2",
        "projectRoot": str(tmp_path), "maxAgenticTurns": 1,
    })
    second_plan = second.get("plan") or {}
    assert second_plan["nextStep"] == "paused"
    assert second["task"]["taskId"] == first["task"]["taskId"]
    assert gateway.runtime_sessions.pending_task(session, str(tmp_path))["obligations"]

    third = gateway.turns.run_turn({
        "message": "重试写入", "sessionId": session, "clientTurnId": "carry-3",
        "projectRoot": str(tmp_path), "maxAgenticTurns": 5,
    })
    assert str((third.get("plan") or {}).get("nextStep")) == "done"
    assert third["write"]["outcome"]["verification"]["state"] == "passed"
    assert not gateway.runtime_sessions.pending_task(session, str(tmp_path))


def test_pending_work_survives_cold_session_and_clear(tmp_path):
    from threading import RLock
    from agent_native_history_store import NativeHistoryStore
    from agent_runtime_session_state import AgentRuntimeSessionState, AgentRuntimeSessionStatePorts

    def reopen():
        return AgentRuntimeSessionState(AgentRuntimeSessionStatePorts(
            shared_state_lock=RLock(), native_history_store=NativeHistoryStore(tmp_path)))

    first = AgentTaskLoop("read job A")
    first.require_action(kind="skill", tool="get_status", arguments={"jobId": "A"})
    original = first.pending_obligations()
    reopen().set_pending_obligations("s", original, project_root=str(tmp_path))
    second = reopen()
    assert second.pending_task("s", str(tmp_path))["obligations"] == original
    assert second.pending_task("other", str(tmp_path)) == {}
    second.set_pending_obligations("s", [], project_root=str(tmp_path))
    assert reopen().pending_task("s", str(tmp_path)) == {}
    second.set_pending_obligations("s", original, project_root=str(tmp_path))
    second.discard_session("s")
    assert reopen().pending_task("s", str(tmp_path)) == {}


def test_two_required_calls_to_same_tool_keep_distinct_identities():
    first = AgentTaskLoop("read both jobs")
    for job in ("A", "B"):
        first.require_action(kind="skill", tool="read_job", arguments={"projectPath": "P", "jobId": job})
    assert len(first.pending_obligations()) == 2


def test_cold_job_resume_uses_only_the_owned_receipt(tmp_path):
    from backend.host.gateway import AgentGateway
    from agent_tool_result_contract import normalize_agent_tool_result

    def reopen():
        return AgentGateway(tmp_path / "config.json", tmp_path / "audit").runtime_sessions

    def save(loop):
        reopen().set_pending_obligations("s", loop.pending_obligations(), project_root="Project",
                                         task_id=loop.task_id, receipts=loop.pending_receipts())

    first = AgentTaskLoop("start", session_id="s")
    first.require_action(kind="write", tool="start", arguments={})
    raw = {"ok": True, "status": "queued", "jobId": "A",
           "nextAction": {"tool": "poll", "arguments": {"jobId": "A"}}}
    first.record_action(kind="write", tool="start", arguments={}, raw_result=raw,
                        outcome=normalize_agent_tool_result(raw, fallback_summary="started", write=True))
    save(first)
    assert not reopen().pending_task("s", "Other")
    for job in ("B", "A"):
        saved = reopen().pending_task("s", "Project")
        loop = AgentTaskLoop("continue", task_id=saved["taskId"], session_id="s")
        loop.resume_pending_task(saved)
        assert loop.gate_terminal({"nextStep": "done"})["completionGate"]["pollTarget"] == raw["nextAction"]
        loop.record_action(kind="skill", tool="poll", arguments={"jobId": job},
                           raw_result={"jobId": job, "status": "completed"}, outcome={"status": "ok"})
        assert bool(loop.pending_receipts()) == bool(loop.pending_obligations()) == (job == "B")
        save(loop)


def test_resume_required_native_read_matches_semantics_across_call_ids():
    first = AgentTaskLoop("inspect")
    args = {"projectPath": "P", "jobId": "A"}
    first.require_action(kind="skill", tool="inspect", arguments=args, action_id="old")
    first.record_action(kind="skill", tool="inspect", arguments=args, action_id="old",
                        raw_result={}, outcome={"status": "failed"}, native_read_identity=("job-A", "old"))
    loop = AgentTaskLoop("continue")
    loop.resume_pending_task({"obligations": first.pending_obligations()})
    for job in ("B", "A"):
        loop.record_action(kind="skill", tool="inspect", arguments={**args, "jobId": job}, action_id=job,
                           raw_result={"ok": True}, outcome={"status": "ok"}, native_read_identity=("job-" + job, job))
        assert loop.has_unmet_requirements() == (job == "B")


@pytest.mark.parametrize("recovery", [False, True])
def test_finished_uncommitted_job_is_not_a_live_transaction(recovery):
    loop = AgentTaskLoop("sample")
    result = {"status": "failed", "jobId": "A", "mutationStarted": True,
              "committed": False, "checkpointRecoveryRequired": recovery}
    for kind, tool in (("write", "start"), ("skill", "poll")):
        loop.record_action(kind=kind, tool=tool, arguments={}, raw_result=result, outcome=result)
    assert all(loop.action_blocks_completion(a["actionId"]) == recovery for a in loop.snapshot()["actions"])
    assert bool(loop.pending_receipts()) == recovery
    assert bool(loop.pending_obligations()) == recovery
    # An explicit requirement has its own lifetime, even for a known failure.
    required = loop.require_action(kind="write", tool="start", arguments={})
    assert loop.pending_obligations()[0]["actionId"] == required["actionId"]
