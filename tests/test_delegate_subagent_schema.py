from __future__ import annotations

import jsonschema
import pytest

from backend.host.gateway import AgentGateway
from backend.tools.schemas import bounded_planner_tool_schema
from sub_agent_delegate import build_sub_agent_roles


def test_delegate_subagent_registry_schema_discovers_and_validates_catalog_roles(tmp_path):
    gateway = AgentGateway(tmp_path / "config" / "agent_gateway.json", tmp_path / "audit")
    gateway.register_tool(
        "vrcforge_delegate_subagent",
        "Delegate one bounded read-only task.",
        "plan/preview",
        lambda _params: {"ok": True},
        effect="session",
    )

    entry = next(
        tool
        for tool in gateway.registry_projection.build_tool_registry()["tools"]
        if tool["name"] == "vrcforge_delegate_subagent"
    )
    schema = entry["inputsSchema"]
    expected_role_ids = [role.id for role in build_sub_agent_roles() if role.read_only]

    assert "role" not in schema.get("required", [])
    assert schema["properties"]["role"]["enum"] == expected_role_ids
    assert "parentChatId" not in schema["properties"]
    assert "parent_chat_id" not in schema["properties"]
    assert "researcher" not in expected_role_ids
    jsonschema.validate({}, schema)
    jsonschema.validate(
        {"role": "project_index_review", "projectPath": "D:/Unity", "task": "Review the selected scope."},
        schema,
    )
    # Reproduction from the 2026-10-19 native call: the package path was only
    # mentioned in task text, so it was absent from worker params and reached
    # the role handler as an empty packagePath.
    original_failed_call = {
        "role": "outfit_package_inspection",
        "task": "Inspect the package at E:/.../SampleAvatar_AssetPack_v1.zip",
    }
    jsonschema.validate(original_failed_call, schema)

    corrected_call = {
        **original_failed_call,
        "params": {"packagePath": "E:/.../SampleAvatar_AssetPack_v1.zip"},
    }
    jsonschema.validate(corrected_call, schema)
    params_schema = schema["properties"]["params"]
    assert params_schema["properties"]["packagePath"]["type"] == "string"
    assert params_schema["properties"]["toolName"]["type"] == "string"
    assert not any(key in schema for key in ("anyOf", "oneOf", "allOf", "if", "then", "not"))
    jsonschema.validate({"role": "skill_delegate", "params": {"toolName": "vrcforge_read_text_file"}}, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(
            {"role": "researcher", "task": "Review the selected scope."},
            schema,
        )

    provider_schema = bounded_planner_tool_schema(schema)
    assert provider_schema["properties"]["params"]["properties"]["packagePath"]["type"] == "string"
    assert "Required in params: packagePath" in provider_schema["properties"]["role"]["description"]
    assert not any(key in provider_schema for key in ("anyOf", "oneOf", "allOf", "if", "then", "not"))


def test_delegate_registration_exposes_declared_capabilities(tmp_path):
    gateway = AgentGateway(tmp_path / "config" / "agent_gateway.json", tmp_path / "audit")
    gateway.register_tool(
        "vrcforge_delegate_subagent",
        "Delegate one bounded read-only task.",
        "plan/preview",
        lambda _params: {"ok": True},
        effect="session",
        capabilities=("delegate",),
    )

    entry = next(tool for tool in gateway.registry_projection.build_tool_registry()["tools"]
                 if tool["name"] == "vrcforge_delegate_subagent")
    assert entry["capabilities"] == ["delegate"]


def test_execute_delegation_rejects_execution_role_and_marks_read_only_seed(tmp_path):
    from unittest.mock import Mock
    from backend.application.subagents import SubAgentActions

    tasks, scope = Mock(), Mock()
    scope.consume_runtime_task_link.return_value = ({"agentMode": "execute", "parentChatId": "parent"}, "session")
    scope.runtime_subagent_read_roots.return_value = (str(tmp_path),)
    roles = tuple(build_sub_agent_roles())
    actions = SubAgentActions(tasks, scope, roles)

    denied = actions.delegate({"role": "llm_worker", "task": "Apply the requested changes."})
    assert denied["status"] == "not_executed" and denied["mutationStarted"] is False
    tasks.create_task.assert_not_called()

    tasks.create_task.return_value = {"task": {"id": "readonly-task", "readOnly": True}}
    accepted = actions.delegate({"task": "Inspect the source files.", "keepAlive": True})
    assert accepted["status"] == "running"
    assert tasks.create_task.call_args.kwargs["role"] == "llm_readonly"
    params = tasks.create_task.call_args.kwargs["params"]
    assert params["_taskSeed"]["keepAlive"] is True
    assert params["_taskSeed"]["_backgroundRead"] is True


def test_orchestrator_delegation_keeps_worker_available_without_background_read():
    from unittest.mock import Mock
    from backend.application.subagents import SubAgentActions

    tasks, scope = Mock(), Mock()
    scope.consume_runtime_task_link.return_value = ({"agentMode": "orchestrator", "parentChatId": "parent"}, "session")
    scope.runtime_subagent_read_roots.return_value = ()
    tasks.create_task.return_value = {"task": {"id": "worker-task", "readOnly": False}}
    actions = SubAgentActions(tasks, scope, tuple(build_sub_agent_roles()))

    result = actions.delegate({"role": "llm_worker", "task": "Apply the requested changes."})

    assert result["status"] == "running"
    seed = tasks.create_task.call_args.kwargs["params"]["_taskSeed"]
    assert "_backgroundRead" not in seed


def test_execute_resume_rejects_worker_and_marks_read_only_seed():
    from unittest.mock import Mock
    from backend.application.subagents import SubAgentActions

    tasks, scope = Mock(), Mock()
    scope.consume_runtime_task_link.return_value = ({"agentMode": "execute"}, "session")
    scope.runtime_subagent_read_roots.return_value = ()
    actions = SubAgentActions(tasks, scope, tuple(build_sub_agent_roles()))

    tasks.read_task_metadata.return_value = {"ok": True, "taskId": "worker-task", "readOnly": False}
    denied = actions.resume({"taskId": "worker-task", "task": "Continue."})
    assert denied["status"] == "not_executed" and denied["mutationStarted"] is False
    tasks.resume_task.assert_not_called()

    tasks.read_task_metadata.return_value = {
        "ok": True, "taskId": "readonly-task", "readOnly": True, "status": "completed", "canResume": True,
    }
    tasks.resume_task.return_value = {"ok": True, "task": {"id": "readonly-task"}}
    result = actions.resume({"taskId": "readonly-task", "task": "Continue inspection."})
    assert result["status"] == "running"
    seed = tasks.resume_task.call_args.kwargs["task_seed"]
    assert seed["_backgroundRead"] is True and seed["keepAlive"] is True


def test_execute_resume_rejects_read_only_task_without_explicit_keep_alive():
    from unittest.mock import Mock
    from backend.application.subagents import SubAgentActions

    tasks, scope = Mock(), Mock()
    scope.consume_runtime_task_link.return_value = ({"agentMode": "execute"}, "session")
    scope.runtime_subagent_read_roots.return_value = ()
    tasks.read_task_metadata.return_value = {
        "ok": True, "taskId": "readonly-task", "readOnly": True, "status": "completed", "canResume": False,
    }
    actions = SubAgentActions(tasks, scope, tuple(build_sub_agent_roles()))

    result = actions.resume({"taskId": "readonly-task", "task": "Continue inspection."})

    assert result["status"] == "not_executed" and "not resumable" in result["error"]
    tasks.resume_task.assert_not_called()


@pytest.mark.parametrize("role", ["outfit_package_inspection", "outfit_import_plan_review"])
def test_package_delegation_validates_input_before_worker_creation(role, tmp_path):
    from unittest.mock import Mock
    from backend.application.subagents import SubAgentActions

    tasks, scope = Mock(), Mock()
    scope.consume_runtime_task_link.return_value = ({"parentChatId": "parent"}, "session")
    scope.runtime_subagent_read_roots.return_value = (str(tmp_path),)
    actions = SubAgentActions(tasks, scope, tuple(build_sub_agent_roles()))
    request = {"role": role, "task": "Inspect two packages mentioned in this description"}
    result = actions.delegate(request)
    tasks.create_task.assert_not_called()
    assert result["status"] == "not_executed" and "params.packagePath" in result["error"]
    tasks.create_task.return_value = {"task": {"id": "worker"}}
    package = tmp_path / "_staging" / "fixture.unitypackage"
    package.parent.mkdir()
    package.touch()
    result = actions.delegate({**request, "params": {"packagePath": package.name}})
    assert result["status"] == "not_executed" and result["mutationStarted"] is False
    assert package.name in result["error"] and "find_files" in result["error"]
    tasks.create_task.assert_not_called()
    key = "package_path" if role == "outfit_package_inspection" else "packagePath"
    result = actions.delegate({**request, "params": {key: str(tmp_path.parent)}})
    assert result["status"] == "not_executed" and "authorized root" in result["error"]
    tasks.create_task.assert_not_called()
    result = actions.delegate({**request, "params": {key: str(package)}})
    assert result["taskId"] == "worker"
    tasks.create_task.assert_called_once()
