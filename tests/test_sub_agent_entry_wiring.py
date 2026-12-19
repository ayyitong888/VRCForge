"""Exercise the existing HTTP and parent-tool entry points for LLM children."""
from fastapi.testclient import TestClient
from types import SimpleNamespace

from sub_agent_roles import SubAgentRole
from functools import partial
from backend.application.subagents import resolve_model_route
from backend.host import composition as server
from background_goal_runtime import RuntimeLaneBudget
from tests.subagent_execution_fixture import subagent_execution
from sub_agent_collaboration_service import SubAgentCollaborationPorts, SubAgentCollaborationService
from sub_agent_delegate import build_sub_agent_roles, build_sub_agent_role_handlers
from tests.test_sub_agent_runtime_integration import _child_gateway, _finish
from tests.test_native_runtime_gateway import call


def test_http_child_records_configured_route_even_when_worker_fails_before_provider(tmp_path, monkeypatch):
    def resolve(*, provider, model, inherit_reasoning, thinking_level):
        return SimpleNamespace(provider=provider or "custom", model=model or "current-default-model", thinking_level=thinking_level or "")

    def fail(_payload, _cancel):
        raise PermissionError("The read target is outside the authorized roots.")

    monkeypatch.setattr(server.PROVIDER_CONFIGURATION, "current_api_config", lambda: SimpleNamespace(thinking_level=""))
    monkeypatch.setattr(server.PROVIDER_CONFIGURATION, "resolve_session_config", resolve)
    monkeypatch.setattr(server.PROVIDER_CONFIGURATION, "supported_reasoning_efforts", lambda _: ["high"])
    service = SubAgentCollaborationService(SubAgentCollaborationPorts(
        artifact_dir=tmp_path / "children", gateway=object(), lane_budget=RuntimeLaneBudget(),
        build_roles=lambda: [SubAgentRole("llm_readonly", "Read-only research", "Inspect evidence.", handler="llm_readonly")],
        build_handlers=lambda _: {"llm_readonly": fail},
        resolve_model_route=partial(resolve_model_route, server.PROVIDER_CONFIGURATION),
    ))
    monkeypatch.setattr(server.subagent_routes, "queries", service)
    try:
        client = TestClient(server.app)
        for overrides, expected in (({}, "current-default-model"), ({"model": "requested-model", "maxSteps": 21}, "requested-model"),
                ({"params": {"provider": "legacy"}}, "current-default-model"),
                ({"params": {"provider": "legacy"}, "provider": "override", "thinkingLevel": "high"}, "current-default-model")):
            response = client.post("/api/app/sub-agents", json={"parentChatId": "parent", "task": "Inspect notes.", **overrides})
            assert response.status_code == 200, response.text
            created = response.json()["task"]
            assert (created["provider"], created["model"], created["displayName"]) == (
                overrides.get("provider") or overrides.get("params", {}).get("provider") or "custom", expected, "Read-only research",
            )
            assert created["maxSteps"] == overrides.get("maxSteps")
            worker = service._registry._threads.get(created["id"])
            if worker is not None:
                worker.join(3)
            finished = service.get_task(created["id"])["task"]
            assert finished["status"] == "failed"
            assert finished["providerRoute"] == {"provider": created["provider"], "model": expected,
                                                 "thinkingLevel": overrides.get("thinkingLevel", "")}
            assert "authorized roots" in finished["error"]
    finally:
        service.shutdown()


def test_delegate_schema_and_http_accept_optional_explicit_budget_without_twelve_step_cap():
    from dashboard_api_models import SubAgentCreateRequest
    from backend.tools.schemas import build_sub_agent_input_schema

    budget = build_sub_agent_input_schema()["properties"]["maxSteps"]
    assert budget["minimum"] == 1
    assert "maximum" not in budget
    assert SubAgentCreateRequest().max_steps is None
    assert SubAgentCreateRequest(maxSteps=21).max_steps == 21


def test_http_entry_runs_durable_child_with_selected_model_and_materials(tmp_path, monkeypatch):
    gateway, model, _ = _child_gateway(tmp_path, [
        call("read-a", "vrcforge_read_text_file", {"path": "a.txt"}),
        call("read-b", "vrcforge_read_text_file", {"path": "b.txt"}), _finish])
    with gateway.turns.runtime_planner.turn_scope.bind({"model": "fixture-child-model"}):
        binding = gateway.turns.runtime_planner.turn_scope.native_conversation_binding(str(tmp_path))
    gateway.runtime_sessions.begin_native_turn("parent-session", binding=binding,
        turn_id="parent-turn", message="PARENT ENTRY PRIVATE SENTINEL")
    service = SubAgentCollaborationService(SubAgentCollaborationPorts(
        artifact_dir=tmp_path / "children", gateway=subagent_execution(gateway), lane_budget=RuntimeLaneBudget(),
        build_roles=build_sub_agent_roles, build_handlers=build_sub_agent_role_handlers,
        task_finished=lambda _: None))
    monkeypatch.setattr(server.subagent_routes, "queries", service)
    try:
        with TestClient(server.app) as client:
            response = client.post("/api/app/sub-agents", json={
                "role": "llm_readonly", "task": "Review the selected note.",
                "parentChatId": "parent-chat", "parentSessionId": "parent-session",
                "projectPath": str(tmp_path), "model": "fixture-child-model",
                "systemPrompt": "Summarize the selected evidence.", "maxSteps": 3,
                "selectedMaterials": [{"name": "note.txt", "content": {"text": "selected note sentinel"}}],
                "params": {
                    "childSessionId": "parent-session",
                    "_generalReadRoots": ["forged-root"],
                    "_taskSeed": {"_generalReadRoots": ["forged-seed"]},
                },
            })
            assert response.status_code == 200, response.text
            task_id = response.json()["task"]["id"]
            service._registry._threads[task_id].join(3)
            assert not service._registry._threads[task_id].is_alive()
            task = service.get_task(task_id)["task"]
            assert task["status"] == "completed", task.get("error")
            assert task["model"] == "fixture-child-model"
            assert task["maxSteps"] == 3
            assert task["childSessionId"] != "parent-session"
            assert service._registry._tasks[task_id].general_read_roots == (str(tmp_path),)
            assert "forged" not in str(task.get("paramsSummary"))
            bound = gateway.turns.runtime_planner.turn_scope.binding.requests[-1]
            assert bound["session_id"] == task["childSessionId"]
            assert "PARENT ENTRY PRIVATE SENTINEL" not in str(model.requests)
            assert "Summarize the selected evidence." in model.requests[0]["instructions"]
            assert "selected note sentinel" in str(model.requests[0]["messages"])
            assert "note.txt" in str(model.requests[0]["messages"])
            assert (tmp_path / "children" / "results" / (task_id + ".json")).exists()
    finally:
        service.shutdown()


def test_parent_delegate_entry_requires_runtime_link(monkeypatch):
    class RejectUnexpectedDispatch:
        def create_task(self, **kwargs):
            raise AssertionError("unowned dispatch must stop before creating a worker")

        def resume_task(self, *args, **kwargs):
            raise AssertionError("unowned resume must stop before selecting a worker")

    monkeypatch.setattr(server.SUB_AGENT_ACTIONS, "tasks", RejectUnexpectedDispatch())
    assert server.SUB_AGENT_ACTIONS.delegate({"task": "Review."})["ok"] is False
    assert server.SUB_AGENT_ACTIONS.resume({"taskId": "missing", "task": "Review."})["ok"] is False


def test_parent_delegate_entry_forwards_only_declared_llm_options(monkeypatch):
    class Capture:
        def create_task(self, **kwargs):
            self.arguments = kwargs
            return {"task": {"id": "child-task"}}
    capture = Capture()
    monkeypatch.setattr(server.SUB_AGENT_ACTIONS, "tasks", capture)
    seed = {"projectRoot": "parent-project", "parentChatId": "parent-chat"}
    monkeypatch.setattr(server.AGENT_GATEWAY.turns.scope, "consume_runtime_task_link",
                        lambda arguments: (seed, "parent-session"))
    server.SUB_AGENT_ACTIONS.delegate({
        "role": "llm_readonly", "task": "Review.", "model": "fixture-model",
        "systemPrompt": "Check evidence.", "maxSteps": 2,
        "selectedMaterials": [{"text": "selected"}], "parentSessionId": "model-session",
        "projectPath": "model-project",
        "_generalReadRoots": ["forged-argument"],
        "_taskSeed": {"_generalReadRoots": ["forged-seed"]},
        "params": {
            "_generalReadRoots": ["forged-worker-argument"],
            "_taskSeed": {"_generalReadRoots": ["forged-worker-seed"]},
        },
    })
    assert capture.arguments["params"] == {
        "model": "fixture-model", "systemPrompt": "Check evidence.", "maxSteps": 2,
        "selectedMaterials": [{"text": "selected"}],
        "_taskSeed": seed,
    }
    assert capture.arguments["general_read_roots"] == ()
    assert capture.arguments["project_path"] == "parent-project"
    assert capture.arguments["parent_session_id"] == "parent-session"
