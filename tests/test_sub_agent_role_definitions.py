from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest

from sub_agent_roles import load_sub_agent_roles, SubAgentRole
from backend.tools.schemas import build_sub_agent_input_schema
import sub_agent_delegate
from sub_agent_delegate import build_sub_agent_role_handlers, build_sub_agent_roles


def _write_role(directory, filename, payload):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_packaged_roles_preserve_existing_readonly_order_and_append_execution_worker(caplog):
    roles = build_sub_agent_roles(data_dir=None)
    assert not [record for record in caplog.records if record.name == "sub_agent_roles"]
    assert [role.id for role in roles] == [
        "project_index_review",
        "outfit_package_inspection",
        "validation_triage",
        "selected_context_review",
        "package_install_diagnosis",
        "outfit_import_plan_review",
        "skill_delegate",
        "llm_readonly",
        "llm_worker",
    ]
    assert all(role.read_only for role in roles[:-1])
    assert not roles[-1].read_only
    assert roles[-1].tool_profile == "execution"
    assert roles[0].handler == "project_index_review"
    assert roles[6].handler == "skill_delegate"
    assert roles[7].handler == "llm_readonly"
    # The built-in role retains the existing planning read-only pool. Custom
    # declarations may narrow it; shipping declarations must not drop paths.
    assert roles[7].tools is None


def test_delegate_schema_uses_injected_role_snapshot_without_reloading(monkeypatch):
    roles = [SubAgentRole("fixture_role", "Fixture role", "Use the fixture role snapshot.")]
    loader = Mock(side_effect=AssertionError("must use injected roles"))
    monkeypatch.setattr(sub_agent_delegate, "load_sub_agent_roles", loader)

    schema = build_sub_agent_input_schema(roles)
    role_property = schema["properties"]["role"]
    assert role_property["enum"] == ["fixture_role"]
    assert "fixture_role (single-run inspector, Fixture role): Use the fixture role snapshot." in role_property["description"]
    loader.assert_not_called()


def test_delegate_schema_can_scope_legacy_plan_to_read_only_role_metadata():
    roles = [
        SubAgentRole("safe_role", "Safe role", "Read only.", read_only=True),
        SubAgentRole("writer_role", "Writer role", "Not exposed to Plan.", read_only=False),
    ]

    schema = build_sub_agent_input_schema(roles, read_only_roles_only=True)

    assert schema["properties"]["role"]["enum"] == ["safe_role"]


def test_delegate_schema_exposes_keep_alive_only_as_optional_boolean():
    schema = build_sub_agent_input_schema([])

    assert schema["properties"]["keepAlive"] == {
        "type": "boolean",
        "description": "Optional. Keep a completed read-only task resumable for explicit follow-up.",
    }
    assert "keepAlive" not in schema.get("required", [])


def test_user_role_files_add_generic_readonly_agent_with_declared_defaults(tmp_path):
    role_dir = tmp_path / "sub-agents" / "roles"
    _write_role(role_dir, "shader_research.json", {
        "id": "shader_research", "name": "Shader research",
        "description": "Inspect shader references and report evidence.",
        "model": "configured-light-model", "systemPrompt": "Cite observed values.",
        "maxSteps": 5, "tools": ["vrcforge_read_text_file", "vrcforge_search_text"],
    })
    roles = load_sub_agent_roles(data_dir=tmp_path)
    role = next(role for role in roles if role.id == "shader_research")
    assert role.handler == "llm_readonly"
    assert role.tool_profile == "read-only" and role.read_only is True
    assert role.model == "configured-light-model"
    assert role.system_prompt == "Cite observed values."
    assert role.max_steps == 5
    assert role.tools == ("vrcforge_read_text_file", "vrcforge_search_text")
    assert "shader_research" in build_sub_agent_role_handlers(object(), roles)


def test_custom_role_handler_uses_generic_runner_and_forwards_declared_tool_allowlist(tmp_path):
    role_dir = tmp_path / "sub-agents" / "roles"
    _write_role(role_dir, "shader_research.json", {
        "id": "shader_research", "title": "Shader research",
        "description": "Inspect shader references.", "tools": ["vrcforge_read_text_file"],
    })
    roles = build_sub_agent_roles(data_dir=tmp_path)

    class Gateway:
        def __init__(self):
            self.call = None

        def run_sub_agent_llm(self, **kwargs):
            self.call = kwargs
            return {
                "ok": True,
                "finalReport": "Reviewed selected shader docs.",
                "stepCount": 2,
                "providerRoute": {"provider": "fixture-provider", "model": "resolved-model", "apiKey": "must-not-pass"},
            }

    gateway = Gateway()
    handlers = build_sub_agent_role_handlers(gateway, roles)
    result = handlers["shader_research"]({
        "task": "Inspect the shader settings.", "childSessionId": "child-1",
        "taskId": "task-1", "isResume": False, "provider": "fixture-provider", "model": "fixture-model",
        "systemPrompt": "Report sources.", "maxSteps": 4,
        "tools": ["vrcforge_read_text_file"], "selectedMaterials": [],
    }, threading.Event())

    assert gateway.call["allowed_tools"] == ["vrcforge_read_text_file"]
    assert gateway.call["provider"] == "fixture-provider"
    assert gateway.call["model"] == "fixture-model"
    assert result["role"] == "shader_research"
    assert result["finalReport"] == "Reviewed selected shader docs."
    assert result["providerRoute"] == {"provider": "fixture-provider", "model": "resolved-model"}


def test_omitted_tools_inherit_readonly_profile_and_explicit_empty_list_means_no_tools(tmp_path):
    role_dir = tmp_path / "sub-agents" / "roles"
    _write_role(role_dir, "inherit.json", {"id": "inherit_tools", "title": "Inherit", "description": "Use safe read tools."})
    _write_role(role_dir, "none.json", {"id": "no_tools", "title": "No tools", "description": "Reason only.", "tools": []})
    roles = {role.id: role for role in load_sub_agent_roles(data_dir=tmp_path)}
    assert roles["inherit_tools"].tools is None
    assert roles["no_tools"].tools == ()


def test_invalid_and_duplicate_user_files_are_skipped_with_path_and_reason_logged(tmp_path, caplog):
    role_dir = tmp_path / "sub-agents" / "roles"
    valid_path = _write_role(role_dir, "valid.json", {
        "id": "evidence_reader", "title": "Evidence reader", "description": "Read only."
    })
    duplicate_path = _write_role(role_dir, "duplicate.json", {
        "id": "llm_readonly", "title": "Replacement", "description": "Must not replace packaged role."
    })
    invalid_path = role_dir / "malformed.json"
    invalid_path.write_text("{broken", encoding="utf-8")
    caplog.set_level(logging.WARNING, logger="sub_agent_roles")
    roles = load_sub_agent_roles(data_dir=tmp_path)
    ids = {role.id for role in roles}
    assert "evidence_reader" in ids
    assert len([role for role in roles if role.id == "llm_readonly"]) == 1
    assert str(duplicate_path) in caplog.text
    assert "duplicate role id" in caplog.text
    assert str(invalid_path) in caplog.text
    assert str(valid_path) not in caplog.text


@pytest.mark.parametrize("payload", [
    {"id": "unsafe_custom", "title": "Unsafe", "description": "No", "handler": "skill_delegate"},
    {"id": "unsafe_custom", "title": "Unsafe", "description": "No", "toolProfile": "plan-only"},
    {"id": "unsafe_custom", "title": "Unsafe", "description": "No", "tools": [" "]},
    {"id": "unsafe_custom", "title": "Unsafe", "description": "No", "maxSteps": True},
])
def test_custom_role_cannot_select_legacy_handler_profile_or_invalid_metadata(tmp_path, caplog, payload):
    role_dir = tmp_path / "sub-agents" / "roles"
    role_path = _write_role(role_dir, "bad.json", payload)
    caplog.set_level(logging.WARNING, logger="sub_agent_roles")
    roles = load_sub_agent_roles(data_dir=tmp_path)
    assert "unsafe_custom" not in {role.id for role in roles}
    assert str(role_path) in caplog.text
    assert "Skipping invalid sub-agent role file" in caplog.text


def test_builtin_display_metadata_and_invalid_tool_scope_are_isolated(tmp_path, monkeypatch, caplog):
    read_text = Path.read_text

    def read_role(path, *args, **kwargs):
        text = read_text(path, *args, **kwargs)
        if path.parent.name == "sub-agents":
            if path.name == "llm_readonly.json":
                return json.dumps({**json.loads(text), "displayColor": "blue"})
            if path.name == "llm_worker.json":
                return json.dumps({**json.loads(text), "tools": "invalid"})
        return text

    monkeypatch.setattr(Path, "read_text", read_role)
    _write_role(tmp_path / "sub-agents" / "roles", "replacement.json", {
        "id": "llm_worker", "title": "Replacement", "description": "Unavailable built-in ID."
    })
    roles = {role.id: role for role in load_sub_agent_roles(data_dir=tmp_path)}
    assert roles["llm_readonly"].read_only
    assert "llm_worker" not in roles
    assert "llm_worker.json" in caplog.text and "tools must" in caplog.text
    assert "duplicate role id: llm_worker" in caplog.text
