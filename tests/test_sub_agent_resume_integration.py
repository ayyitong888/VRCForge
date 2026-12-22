from __future__ import annotations

import json
import threading
from contextlib import nullcontext

import pytest

from tests.subagent_execution_fixture import subagent_execution

from backend.agent.contracts import PlannerTurnMetadata
from tests.test_native_runtime_gateway import call, runtime_state
from tests.test_sub_agent_runtime_integration import _child_gateway, _finish


class RoutedTurn:
    def __init__(self, context_limit=None):
        self.context_limit = context_limit

    def bind(self, request):
        provider = str(request.get("provider") or "fixture-provider")
        model = str(request.get("model") or "fixture-child-model")
        return nullcontext(PlannerTurnMetadata(
            native_binding=f"{provider}:{model}", provider=provider, model=model,
            verified_context_limit=self.context_limit,
        ))


def _run(gateway, tmp_path, *, task, turn_id, provider="fixture-provider", model="fixture-child-model",
         is_resume=False):
    return gateway.continuations.run_sub_agent_llm(
        task=task,
        child_session_id="resumable-child",
        provider=provider,
        model=model,
        system_prompt="Use the child history and only the allowed read tool.",
        max_steps=4,
        project_path=str(tmp_path),
        selected_materials=[],
        cancel_event=threading.Event(),
        client_turn_id=turn_id,
        is_resume=is_resume,
        allowed_tools=("vrcforge_read_text_file",),
    )


def test_same_child_resumes_two_tool_history_and_role_scope_is_applied(tmp_path):
    gateway, model, invoked = _child_gateway(tmp_path, [
        call("read-a", "vrcforge_read_text_file", {"path": "a.txt"}),
        call("read-b", "vrcforge_read_text_file", {"path": "b.txt"}),
        _finish,
        {"role": "assistant", "content": "The saved reads plus the new question support the answer."},
    ])
    gateway.turns.runtime_planner.turn_scope.binding = RoutedTurn()
    gateway.register_tool("vrcforge_read_other_file", "When to use: read. When NOT to use: write.",
                          "plan/preview", lambda params: {"text": "outside role scope"}, write=False)

    first = _run(gateway, tmp_path, task="Initial child question", turn_id="initial-turn")
    assert first["ok"] is True
    assert first["providerRoute"] == {"provider": "fixture-provider", "model": "fixture-child-model"}
    assert first["resumable"] is True
    assert "_resolvedSubAgentRoute" not in json.dumps(first)
    assert [item.get("path") for item in invoked] == ["a.txt", "b.txt"]
    available = json.loads(model.requests[0]["messages"][-1]["content"].split(": ", 1)[1])["availableToolNames"]
    assert "vrcforge_read_text_file" in available
    assert "vrcforge_read_other_file" not in available

    resumed = _run(gateway, tmp_path, task="Continue from the saved findings", turn_id="resume-turn",
                   is_resume=True)
    assert resumed["ok"] is True
    assert resumed["resumable"] is True
    assert resumed["providerRoute"] == first["providerRoute"]
    assert len(model.requests) == 4
    resumed_messages = json.dumps(model.requests[-1]["messages"])
    assert "Initial child question" in resumed_messages
    assert "Continue from the saved findings" in resumed_messages
    assert "fixture-body" in resumed_messages


@pytest.mark.parametrize(
    ("child_session_id", "requested_project"),
    [("resumable-child", "other-project"), ("missing-child", ".")],
)
def test_resume_rejects_changed_project_or_missing_history_before_provider(
    tmp_path, child_session_id, requested_project,
):
    gateway, model, _invoked = _child_gateway(tmp_path, [_finish])
    gateway.turns.runtime_planner.turn_scope.binding = RoutedTurn()
    if child_session_id == "resumable-child":
        _run(gateway, tmp_path, task="Create history", turn_id="initial-turn")
    with pytest.raises(Exception, match="original child history is unavailable"):
        gateway.continuations.run_sub_agent_llm(
            task="Resume history", child_session_id=child_session_id,
            provider="fixture-provider", model="fixture-child-model",
            system_prompt="Continue.", max_steps=2, project_path=str(tmp_path / requested_project),
            selected_materials=[], cancel_event=threading.Event(),
            client_turn_id="resume-turn", is_resume=True,
            allowed_tools=("vrcforge_read_text_file",),
        )
    expected_count = 1 if child_session_id == "resumable-child" else 0
    assert len(model.requests) == expected_count


def test_fresh_gateway_reloads_native_history_and_resumes_same_child(tmp_path):
    first_gateway, first_model, _invoked = _child_gateway(tmp_path, [
        call("read-a", "vrcforge_read_text_file", {"path": "a.txt"}),
        call("read-b", "vrcforge_read_text_file", {"path": "b.txt"}),
        _finish,
    ])
    first_gateway.turns.runtime_planner.turn_scope.binding = RoutedTurn()
    initial = _run(first_gateway, tmp_path, task="Persisted child question", turn_id="initial-turn")
    assert initial["ok"] is True
    assert initial["resumable"] is True

    reopened_gateway, reopened_model, _invoked = _child_gateway(
        tmp_path, [{"role": "assistant", "content": "Continued after Gateway restart."}],
    )
    reopened_gateway.turns.runtime_planner.turn_scope.binding = RoutedTurn()
    resumed = _run(reopened_gateway, tmp_path, task="Resume after Gateway restart", turn_id="resume-turn",
                   is_resume=True)
    assert resumed["ok"] is True
    assert resumed["resumable"] is True
    assert reopened_model.requests
    history = json.dumps(reopened_model.requests[0]["messages"])
    assert "Persisted child question" in history
    assert "Resume after Gateway restart" in history
    assert "fixture-body" in history


def test_small_window_compaction_records_one_start_and_completion_before_child_reply(tmp_path):
    from tests.test_native_context_compaction import Compactor

    old_report = "Earlier child evidence: " + " historical observation excerpt" * 6400
    gateway, _, invoked = _child_gateway(tmp_path, [
        {"role": "assistant", "content": old_report},
        {"role": "assistant", "content": "Recent settled inspection."},
        {"role": "assistant", "content": "Another settled inspection."},
    ])
    gateway.turns.runtime_planner.turn_scope.binding = RoutedTurn()
    assert _run(gateway, tmp_path, task="Inspect the old evidence", turn_id="first")["ok"]
    assert _run(gateway, tmp_path, task="Inspect the first recent scope", turn_id="recent-1", is_resume=True)["ok"]
    assert _run(gateway, tmp_path, task="Inspect the second recent scope", turn_id="recent-2", is_resume=True)["ok"]

    reopened, model, new_calls = _child_gateway(tmp_path, [
        {"role": "assistant", "content": "Continued with the summary after compaction."},
    ])
    reopened.turns.runtime_planner.turn_scope.binding = RoutedTurn(8000)
    compactor = Compactor("Verified historical observation, retained for the child.")
    reopened.turns.runtime_planner._compactor = compactor
    resumed = _run(reopened, tmp_path, task="Continue from the old evidence", turn_id="second", is_resume=True)
    assert resumed["ok"], resumed.get("error")
    assert len(compactor.calls) == len(model.requests) == 1
    assert not invoked and not new_calls
    assert "Verified historical observation" in json.dumps(model.requests[0]["messages"])
    timeline = reopened.runtime_runs.read_timeline(session_id="resumable-child", client_turn_id="second")["events"]
    markers = [event for event in timeline if event["kind"] == "context_compaction"]
    assert [marker["payload"] for marker in markers] == [{"status": "started"}, {"status": "completed"}]
    assert timeline[-1]["kind"] == "assistant"


def test_registry_resume_retains_authoritative_child_scope_after_compaction(tmp_path):
    from sub_agent_delegate import build_sub_agent_role_handlers, build_sub_agent_roles
    from sub_agent_tasks import SubAgentTaskRegistry
    from tests.test_native_context_compaction import Compactor

    runtime, initial_model, _ = _child_gateway(tmp_path / "runtime", [
        {"role": "assistant", "content": " historical observation excerpt" * 6400},
        {"role": "assistant", "content": "The first recent child turn is complete."},
        {"role": "assistant", "content": "The second recent child turn is complete."},
    ])
    runtime.turns.runtime_planner.turn_scope.binding = RoutedTurn()
    root = tmp_path / "registry"
    roles = build_sub_agent_roles()
    registry = SubAgentTaskRegistry(root, roles, build_sub_agent_role_handlers(subagent_execution(runtime)))
    original = "Recover all EX-menu bindings from the delegated avatar scope."
    source = registry.create_task(role="llm_readonly", task=original, display_name="Reviewer",
                                  parent_session_id="parent", project_path=str(tmp_path / "runtime"))["task"]
    registry._threads[source["id"]].join(5)
    latest = source
    for message in ("Review the first recent case.", "Review the second recent case."):
        latest = registry.resume_task(latest["id"], task=message)["task"]
        registry._threads[latest["id"]].join(5)
    assert len(initial_model.requests) == 3

    reopened, model, _ = _child_gateway(tmp_path / "runtime", [{"role": "assistant", "content": "Continued."}])
    reopened.turns.runtime_planner.turn_scope.binding = RoutedTurn(8000)
    compactor = Compactor("Prior content compressed without the delegated objective.")
    reopened.turns.runtime_planner._compactor = compactor
    restored = SubAgentTaskRegistry(root, roles, build_sub_agent_role_handlers(subagent_execution(reopened)))
    resumed = restored.resume_task(latest["id"], task="Continue using the same scope.")["task"]
    restored._threads[resumed["id"]].join(5)
    assert len(compactor.calls) == len(model.requests) == 1
    messages = json.dumps(model.requests[0]["messages"])
    assert "Prior content compressed" in messages
    assert "Continue using the same scope." in messages
    active_context = [item["content"] for item in model.requests[0]["messages"]
                      if "Historical child scope and status for this resume" in item.get("content", "")]
    first_request = model.requests[0]["messages"]
    assert any(item["role"] == "user" and original in item["content"] for item in first_request)
    state = runtime_state(model.requests[0])
    assert state["projectPath"] == str(tmp_path / "runtime")
    assert "Read-only child" in state["modeConstraint"]
    assert "shellExecutor" not in state
    assert state["allowedRuntimeActions"] == ["reply", "correct"]
    assert "vrcforge_read_text_file" in state["availableToolNames"]
    assert "vrcforge_shell_execute" not in state["availableToolNames"]
    assert len(active_context) == 1
    assert original in active_context[0]
    assert source["id"] in active_context[0]
    assert latest["id"] in active_context[0]
    assert "The first recent child turn is complete." in messages
    assert "The second recent child turn is complete." in messages
    assert "previousStatus" in active_context[0] and "completed" in active_context[0]


def test_registry_resume_keeps_budget_pause_evidence_and_remaining_objective_after_compaction(tmp_path):
    from sub_agent_delegate import build_sub_agent_role_handlers, build_sub_agent_roles
    from sub_agent_tasks import SubAgentTaskRegistry
    from tests.test_native_context_compaction import Compactor

    runtime, _, _ = _child_gateway(tmp_path / "runtime", [
        {"role": "assistant", "content": " earlier child output" * 7500},
        call("read", "vrcforge_read_text_file", {"path": "a.txt"}),
    ])
    runtime.turns.runtime_planner.turn_scope.binding = RoutedTurn()
    root = tmp_path / "registry"
    roles = build_sub_agent_roles()
    registry = SubAgentTaskRegistry(root, roles, build_sub_agent_role_handlers(subagent_execution(runtime)))
    original = "Inspect the delegated fixture and report the evidence."
    source = registry.create_task(role="llm_readonly", task=original, display_name="Reviewer",
                                  parent_session_id="parent", project_path=str(tmp_path / "runtime"),
                                  params={"maxSteps": 1})["task"]
    registry._threads[source["id"]].join(5)
    assert registry.get_task(source["id"])["task"]["status"] == "completed"
    remaining = "Inspect the remaining file and compare it to the previous one."
    paused = registry.resume_task(source["id"], task=remaining)["task"]
    registry._threads[paused["id"]].join(5)
    assert registry.get_task(paused["id"])["task"]["status"] == "paused"

    reopened, model, _ = _child_gateway(tmp_path / "runtime", [{"role": "assistant", "content": "Findings reported."}])
    reopened.turns.runtime_planner.turn_scope.binding = RoutedTurn(8000)
    compactor = Compactor("Prior content compressed without the child handoff details.")
    reopened.turns.runtime_planner._compactor = compactor
    restored = SubAgentTaskRegistry(root, roles, build_sub_agent_role_handlers(subagent_execution(reopened)))
    resumed = restored.resume_task(paused["id"], task="Conclude using the evidence already collected.")["task"]
    restored._threads[resumed["id"]].join(5)
    assert restored.get_task(resumed["id"])["task"]["status"] == "completed"
    assert len(compactor.calls) == len(model.requests) == 1
    context, = [item["content"] for item in model.requests[0]["messages"]
                if "Historical child scope and status for this resume" in item.get("content", "")]
    assert "runtimeContextTurn" in context
    assert original in context and remaining in context
    assert '"previousStatus":"paused"' in context.replace('\\"', '"')
    assert '"previousRemainingObjective"' in context.replace('\\"', '"')
    assert '"successfulReceipts":1' in context.replace('\\"', '"')
