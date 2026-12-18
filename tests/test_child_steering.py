"""Exercise live child steering and retirement against the native turn loop."""
import json
import threading

import pytest

from sub_agent_delegate import build_sub_agent_role_handlers, build_sub_agent_roles
from sub_agent_tasks import SubAgentTaskRegistry
from tests.subagent_execution_fixture import subagent_execution
from tests.test_native_runtime_gateway import call
from tests.test_sub_agent_resume_integration import RoutedTurn
from tests.test_sub_agent_runtime_integration import _child_gateway


@pytest.mark.parametrize("phase", ["active", "retiring", "retired"])
def test_parent_input_reaches_child_once_across_retirement(tmp_path, monkeypatch, phase):
    late = phase != "active"
    entered = threading.Event()
    release = threading.Event()
    events = []

    def first_request(_request):
        if not late:
            entered.set()
            assert release.wait(5)
        return call("read-first", "vrcforge_read_text_file", {"path": "a.txt"})

    gateway, model, _ = _child_gateway(tmp_path, [
        first_request,
        {"role": "assistant", "content": "Initial report."},
        {"role": "assistant", "content": "Continued report."},
    ])
    gateway.turns.runtime_planner.turn_scope.binding = RoutedTurn()
    roles = build_sub_agent_roles()
    handlers = build_sub_agent_role_handlers(subagent_execution(gateway))
    original = handlers["llm_readonly"]
    state = type(gateway.turns.steering._runtime_session_state)
    finish = state.finish_turn

    def finish_turn(owner, **kwargs):
        if phase == "retiring" and not entered.is_set():
            entered.set()
            assert release.wait(5)
        return finish(owner, **kwargs)

    monkeypatch.setattr(state, "finish_turn", finish_turn)

    def handler(payload, cancel):
        result = original(payload, cancel)
        if phase == "retired" and not payload["isResume"]:
            entered.set()
            assert release.wait(5)
        return result

    handlers["llm_readonly"] = handler
    registry = SubAgentTaskRegistry(tmp_path / "tasks", roles, handlers, task_finished=events.append,
                                    child_steering=gateway.turns.steering)
    seed = {"sessionId": "parent", "projectRoot": str(tmp_path), "clientTurnId": "owner"}
    source = registry.create_task(role="llm_readonly", task="Check the fixture.", display_name="Reviewer",
                                  parent_session_id="parent", project_path=str(tmp_path),
                                  params={"_taskSeed": seed, "model": "fixture-child-model"})["task"]
    try:
        assert entered.wait(5)
        for foreign in ({"sessionId": "other"}, {"projectRoot": "other"}):
            assert not registry.resume_task(source["id"], task="Forbidden", task_seed={**seed, **foreign})["ok"]
        result = registry.resume_task(source["id"], task="FOLLOW_UP_SENTINEL", task_seed=seed, thinking_level="high")
        assert result["mode"] == ("followup" if phase == "retired" else "steer")
        assert result["taskId"] == source["id"]
    finally:
        release.set()
        registry._threads[source["id"]].join(5)
    latest = registry.list_tasks()["tasks"][0]
    registry._threads[latest["id"]].join(5)
    assert latest["childSessionId"] == source["childSessionId"]
    assert latest["resumeOf"] == (source["id"] if late else "")
    assert latest["thinkingLevel"] == ("high" if late else source["thinkingLevel"])
    assert len(events) == 1 and events[0]["subAgentTaskId"] == latest["id"]
    assert len(model.requests) == (3 if late else 2)
    messages = json.dumps(model.requests[-1]["messages"])
    assert "FOLLOW_UP_SENTINEL" in messages and "parent_agent" in messages
    assert "Forbidden" not in messages
    assert not gateway.turns.steering.list_runtime_followups(session_id=source["childSessionId"], include_terminal=False)
