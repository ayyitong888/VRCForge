"""Current-turn transaction compaction keeps instructions and live authority intact."""
from copy import deepcopy
import json

import pytest

from tests.test_native_context_compaction import Compactor, fixture, plan


def settled_turn():
    compactor = Compactor()
    state, planner, model, turn = fixture(compactor, prior=False, current="Inspect this avatar; do not write assets.")
    state.append_native_assistant("s", binding="b", message={
        "role": "assistant", "content": None, "reasoning_content": "PRIVATE_CURRENT_REASONING",
        "tool_calls": [{"id": call_id, "type": "function", "function": {"name": "read", "arguments": "{}"}}
                       for call_id in ["read-a", "read-b"]],
    })
    for call_id in ["read-a", "read-b"]:
        state.settle_native_call("s", binding="b", call_id=call_id,
                                content=json.dumps({"status": "ok", "data": "observed property " * 3000}))
    for index in range(5):
        call_id = f"recent-{index}"
        state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": None,
            "tool_calls": [{"id": call_id, "type": "function", "function": {"name": "read", "arguments": "{}"}}]})
        state.settle_native_call("s", binding="b", call_id=call_id, content='{"status":"ok"}')
    state.append_native_user("s", binding="b", message="Keep the original materials and report only.")
    return state, planner, model, turn, compactor


def test_single_turn_settled_multicall_compacts_and_keeps_all_user_instructions():
    state, planner, model, turn, compactor = settled_turn()
    before = turn.snapshot()
    result = plan(planner, turn)
    assert result["nextStep"] == "done"
    assert turn.compaction["applied"] is True
    assert len(compactor.calls) == 1
    projected = compactor.calls[0][0]
    transactions = [entry["text"] for entry in projected if "Historical tool transaction" in entry["text"]]
    assert len(transactions) == 6 and all(call_id in transactions[0] for call_id in ["read-a", "read-b"])
    assert "PRIVATE_CURRENT_REASONING" not in str(projected)
    assert [m["content"] for m in turn.messages() if m.get("handoffUser")] == [
        m["content"] for m in before["messages"] if m["role"] == "user"]
    assert not any(m["role"] == "tool" for m in turn.messages())
    assert state._native_pending(turn.snapshot()) == set()
    assert turn.snapshot()["messages"][turn.snapshot()["activeTurnStart"]]["content"] == "Inspect this avatar; do not write assets."
    messages = model.requests[-1]["messages"]
    user_messages = [m for m in messages if m["role"] == "user"]
    assert user_messages[0] == {"role": "user", "content": "[User message ui-current]\nInspect this avatar; do not write assets."}
    assert user_messages[1]["content"].split("\n", 1)[1] == "Keep the original materials and report only."
    assert state._is_native_runtime_state_message(messages[-1])


@pytest.mark.parametrize("status,tool,result", [
    ("pending", "read", {}), ("running", "read", {}),
    ("approval_pending", "write", {}), ("pending_approval", "write", {}),
    ("awaiting_approval", "vrcforge_ask_user", {"questionId": "question-live"}),
])
def test_current_turn_waits_never_enter_compactor(status, tool, result):
    state, planner, model, turn, compactor = settled_turn()
    turn.admit({"role": "assistant", "content": None, "tool_calls": [
        {"id": "waiting", "type": "function", "function": {"name": tool, "arguments": "{}"}}]})
    turn.next_receipt()
    step = {"status": status, "tool": tool, "result": result}
    if tool == "vrcforge_ask_user":
        step["ownsInteraction"] = True
    turn._loop_state.append(step)
    turn.settle()
    before = deepcopy(turn.snapshot())
    from tests.test_native_model_handoff import _request
    with planner.turn_scope.bind({}):
        _candidate, guard = planner.native_compaction.compact(_request(planner, before), turn, force=True)
    assert guard["blocked"] is True
    assert turn.compaction["failureClass"] == "pending_tool_calls"
    assert turn.snapshot() == before and not compactor.calls and not model.requests
    assert state._native_pending(before) == {"waiting"}


@pytest.mark.parametrize("change", ["steering", "pending", "stop"])
def test_current_turn_compaction_race_does_not_overwrite_live_state(change):
    state, planner, model, turn, compactor = settled_turn()
    before = turn.snapshot()
    def race():
        if change == "steering":
            state.append_native_user("s", binding="b", message="New authoritative steering")
        elif change == "pending":
            state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": None,
                "tool_calls": [{"id": "new-pending", "type": "function", "function": {"name": "write", "arguments": "{}"}}]})
        else:
            state.mark_cancel_requested(session_id="s", turn_id="current")
    compactor.hook = race
    plan(planner, turn)
    assert turn.compaction["applied"] is False and len(compactor.calls) == 1
    assert turn.snapshot()["messages"][:len(before["messages"])] == before["messages"]
    assert not model.requests
