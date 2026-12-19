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
    expected_role_ids = [role.id for role in build_sub_agent_roles()]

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


@pytest.mark.parametrize("role", ["outfit_package_inspection", "outfit_import_plan_review"])
def test_package_delegation_returns_missing_input_before_worker_creation(role):
    from unittest.mock import Mock
    from backend.application.subagents import SubAgentActions

    tasks, scope = Mock(), Mock()
    scope.consume_runtime_task_link.return_value = ({"parentChatId": "parent"}, "session")
    actions = SubAgentActions(tasks, scope)
    request = {"role": role, "task": "Inspect two packages mentioned in this description"}
    result = actions.delegate(request)
    tasks.create_task.assert_not_called()
    assert result["status"] == "not_executed" and "params.packagePath" in result["error"]
    tasks.create_task.return_value = {"task": {"id": "worker"}}
    result = actions.delegate({**request, "params": {"packagePath": "fixture.unitypackage"}})
    assert result["taskId"] == "worker"
    tasks.create_task.assert_called_once()
