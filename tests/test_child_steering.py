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
                                  parent_session_id="parent", parent_chat_id="parent-chat", project_path=str(tmp_path),
                                  params={"_taskSeed": seed, "model": "fixture-child-model"})["task"]
    try:
        assert entered.wait(5)
        for foreign in ({"sessionId": "other"}, {"projectRoot": "other"}):
            assert not registry.resume_task(source["id"], task="Forbidden", task_seed={**seed, **foreign})["ok"]
        result = registry.resume_task(source["id"], task="FOLLOW_UP_SENTINEL", task_seed=seed, thinking_level="high")
        assert result["ok"], result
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


@pytest.mark.parametrize("boundary", ["claimed", "created", "retired"])
def test_restart_settles_only_the_child_that_owns_the_parent_note(tmp_path, monkeypatch, boundary):
    gateway, _, _ = _child_gateway(tmp_path, [])
    steering = gateway.turns.steering
    dispatched, callbacks = [], []

    def handler(payload, _):
        dispatched.append(payload["task"])
        return {"ok": True, "resumable": True}

    def registry(**kwargs):
        return SubAgentTaskRegistry(tmp_path / "tasks", build_sub_agent_roles(), {"llm_readonly": handler},
                                    task_finished=callbacks.append, child_steering=steering, **kwargs)

    original = registry(wait_parent_idle=lambda *args, **kwargs: False)
    task_id = original.create_task(role="llm_readonly", task="Inspect", parent_session_id="parent",
                                   params={"_taskSeed": {"sessionId": "parent"}})["task"]["id"]
    original._threads[task_id].join(5)
    source = original._tasks[task_id]
    with original._child_input_boundary(), original._lock:
        assert original._steer_child_locked(source, "Recheck", "high")["ok"]

    class Restart(Exception):
        pass

    def interrupt(*args, **kwargs):
        raise Restart

    # Stop at a durable boundary, before the successor can contact its provider.
    with monkeypatch.context() as stage:
        stage.setattr(original, "_run_task", lambda *_: None)
        if boundary == "claimed":
            stage.setattr(original, "_start_child_turn", interrupt)
        elif boundary == "created":
            stage.setattr(original, "_record_parent_delivery_locked", interrupt)
        else:
            stage.setattr(steering, "ack_runtime_followup", interrupt)
        with pytest.raises(Restart):
            original._notify_task_finished(task_id)

    restored = registry()
    for thread in restored._threads.values():
        thread.join(5)
    successor, = (t for t in restored._tasks.values() if t.resume_of == task_id)
    assert successor.task == "Recheck"
    assert dispatched == (["Inspect", "Recheck"] if boundary == "claimed" else ["Inspect"])
    assert [(event["subAgentTaskId"], event["status"]) for event in callbacks] == [
        (successor.id, "completed" if boundary == "claimed" else "interrupted")]
    entry, = steering.list_runtime_followups(session_id=source.child_session_id)
    assert entry["status"] == "acked"
