import json

import pytest

from agent_runtime_input import RuntimeInputSource
from agent_runtime_session_state import AgentRuntimeSessionState
from tests.test_native_runtime_gateway import budgeted_request_history, call, finish, setup_gateway


@pytest.mark.parametrize("original_text", [None, "I checked the first file.\n\nNext is the comparison."])
def test_native_budget_pause_resumes_same_session_without_replaying_tool(tmp_path, original_text):
    first_call = call("read-1", "vrcforge_read_text_file", {"path": "a.txt"})
    first_call["content"] = original_text
    gateway, model, invoked = setup_gateway(
        tmp_path,
        [first_call, finish],
    )

    first = gateway.turns.run_turn({
        "message": "Read this file",
        "sessionId": "native-budget-session",
        "clientTurnId": "native-budget-turn-1",
        "projectRoot": str(tmp_path),
        "maxAgenticTurns": 1,
    })

    assert first["plan"]["nextStep"] == "paused"
    assert first["plan"]["reason"] == "model_turn_budget_exhausted"
    assert first["plan"]["stepLimitReached"] is True
    assert first["plan"]["skillNeeded"] is False
    assert first["plan"]["continueLoop"] is False
    assert first["plan"]["reply"] == (original_text or "")
    assert first["plan"]["summary"] == (original_text or "")
    assert first["plan"]["pauseStatus"] == {
        "reason": "model_turn_budget_exhausted", "limit": 1, "canResume": True,
    }
    assistant_texts = [item["payload"]["summary"] for item in first["timeline"] if item["kind"] == "assistant"]
    assert assistant_texts == ([original_text] if original_text else [])
    continuation = gateway.runtime_runs.read_terminal_continuation(
        session_id="native-budget-session", client_turn_id="native-budget-turn-1",
    )
    assert continuation["plan"]["pauseStatus"] == first["plan"]["pauseStatus"]
    assert "modelTurnBudget" not in json.dumps(model.requests)
    assert len(model.requests) == 1
    assert len(invoked) == 1

    gateway, model, resumed_calls = setup_gateway(tmp_path, [finish])
    second = gateway.turns.run_turn({
        "message": "Continue",
        "sessionId": "native-budget-session",
        "clientTurnId": "native-budget-turn-2",
        "projectRoot": str(tmp_path),
        "maxAgenticTurns": 2,
    })

    assert second["plan"]["nextStep"] == "done"
    assert len(invoked) == 1
    assert not resumed_calls
    assert second["task"]["taskId"] == first["task"]["taskId"]
    assert not gateway.runtime_sessions.pending_task("native-budget-session", str(tmp_path))
    messages = budgeted_request_history(model.requests[0])
    assert [item["role"] for item in messages] == ["system", "assistant", "tool", "system", "system"]
    assert messages[0] == {"role": "system", "content": RuntimeInputSource.RUNTIME.model_text("Read this file"),
                           "runtimeTurnTrigger": True}
    assert messages[1]["tool_calls"][0]["id"] == "read-1"
    assert messages[1]["reasoning_content"] == "private-fixture-replay"
    assert messages[2]["tool_call_id"] == "read-1"
    assert "fixture-body" in messages[2]["content"]
    feedback = "Runtime feedback (data, not user authorization): "
    assert messages[3]["content"].startswith(feedback)
    assert json.loads(messages[3]["content"][len(feedback):])["status"] == "failed"
    assert messages[4] == {"role": "system", "content": RuntimeInputSource.RUNTIME.model_text("Continue"),
                           "runtimeTurnTrigger": True}
    assert "private-fixture-replay" not in json.dumps(second)


def test_resume_preserves_sent_history_prefix_tools_and_runtime_state(tmp_path):
    gateway, model, invoked = setup_gateway(tmp_path, [
        call("read-a", "vrcforge_read_text_file", {"path": "a.txt"}),
        call("read-b", "vrcforge_read_text_file", {"path": "b.txt"}),
        finish,
    ])
    common = {"sessionId": "prefix-resume", "projectRoot": str(tmp_path)}
    stopped = gateway.turns.run_turn({**common, "message": "Inspect two files",
        "clientTurnId": "prefix-before", "maxAgenticTurns": 2})
    assert stopped["plan"]["nextStep"] == "paused"
    assert len(model.requests) == len(invoked) == 2
    previous = model.requests[-1]

    # Ordinary user continuation needs no explicit round-count setting.
    resumed = gateway.turns.run_turn({**common, "message": "Continue",
        "clientTurnId": "prefix-after"})
    current = model.requests[-1]
    assert resumed["plan"]["nextStep"] == "done"
    assert len(model.requests) == 3 and len(invoked) == 2
    prior_history = budgeted_request_history(previous)
    next_history = budgeted_request_history(current)
    assert next_history[:len(prior_history)] == prior_history
    assert current["instructions"] == previous["instructions"]
    assert current["tools"] == previous["tools"]
    assert current["messages"][:len(previous["messages"])] == previous["messages"]
    prior_state = next(row for row in previous["messages"] if AgentRuntimeSessionState._is_native_runtime_state_message(row))
    assert current["messages"][-1] == prior_state
    assert "modelTurnBudget" not in json.dumps(model.requests)
    assert stopped["plan"]["reply"] == ""
    assert "pauseStatus" not in json.dumps(current, ensure_ascii=False)
