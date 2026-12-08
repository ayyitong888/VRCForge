from __future__ import annotations

from copy import deepcopy

import pytest

from backend.host.gateway import AgentGateway
from execution_target import EXECUTION_TARGET_SCHEMA
from outfit_import_planner import IMPORT_PLAN_SCHEMA
from outfit_import_receipt import OUTFIT_IMPORT_PLAN_TOOL, OUTFIT_IMPORT_TOOL


def _target(project_root, scope="avatar"):
    return {
        "schema": EXECUTION_TARGET_SCHEMA,
        "scope": scope,
        "project": {"root": str(project_root)},
        "editor": {"unityPid": 1234, "processStartTime": "1", "coreInstanceId": "fixture-core"},
        "scene": {
            "absolutePath": str(project_root / "Assets" / "Main.unity"),
            "guid": "1" * 32,
            "digest": "2" * 64,
        },
        "avatar": {"globalObjectId": "fixture-avatar", "exactHierarchyPath": "Avatar"},
    }


def _enable_approval_writes(gateway):
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "approval"
    gateway.external_config.save_config(config)


@pytest.fixture
def import_gateway(tmp_path):
    project = tmp_path / "UnityProject"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True, exist_ok=True)
    gateway = AgentGateway(tmp_path / "config" / "agent_gateway.json", tmp_path / "audit")
    _enable_approval_writes(gateway)
    gateway.resources.context.set("runtime:outfit-owner")
    prepared = []

    def prepare(arguments, _preview):
        prepared.append(deepcopy(arguments))
        return arguments, {"ok": True}

    gateway.approval_transactions.register_write_handler(
        OUTFIT_IMPORT_TOOL, "Prepare outfit imports.", "medium",
        lambda _arguments: pytest.fail("Creating approval must not run the import"),
        request_preparer=prepare, requires_approved_execution_context=True,
        approved_execution_plan_builder=lambda arguments: [("vrc_import_unitypackage", {
            "projectPath": arguments["projectPath"], "unityPackagePath": arguments["packagePath"],
        })],
    )
    gateway.register_tool(OUTFIT_IMPORT_PLAN_TOOL, "Preview outfit imports.", "plan/preview", lambda arguments: {
        "ok": True, "preview": True, "schema": IMPORT_PLAN_SCHEMA,
        "plan": {"readyToApply": True, "writeTarget": OUTFIT_IMPORT_TOOL},
    }, write=False)
    arguments = {
        "projectPath": str(project), "packagePath": str(tmp_path / "Outfit.unitypackage"),
        "selectedPrefab": "Assets/Urban/Color 18.prefab", "dependencyMode": "selected_only",
    }
    return gateway, project, arguments, prepared


def test_runtime_import_and_external_import_run_without_execution_target_binding(import_gateway):
    gateway, project, arguments, prepared = import_gateway

    result = gateway.approval_transactions._execute_write_request(OUTFIT_IMPORT_TOOL, arguments, "desktop-agent")

    assert result["status"] == "awaiting_approval"
    approval = gateway._approvals[result["approvalId"]]
    assert approval["status"] == "pending"
    assert "executionTarget" not in prepared[0]
    assert "executionTarget" not in approval["arguments"]

    proposal = gateway.external_tools.call_external_mcp_tool(OUTFIT_IMPORT_TOOL, arguments)
    assert proposal["status"] == "awaiting_approval"
    assert len(prepared) == 2


@pytest.mark.parametrize(
    ("target_tool", "write_arguments", "required_scope"),
    [
        (
            "vrcforge_apply_shader_tuning",
            {"avatarPath": "Avatar", "changes": [{"material_id": "mat_fixture", "semantic_property": "base_color", "after": "#9DDCFF"}]},
            "avatar",
        ),
        (
            "vrcforge_set_renderer_material_slot",
            {"assignments": [{"rendererPath": "Avatar/Body", "rendererComponentId": "a" * 64, "slotIndex": 0, "newMaterialAssetPath": "Assets/New.mat"}]},
            "scene",
        ),
    ],
)
def test_direct_and_omitted_execution_target_reach_common_write_preparer(
    tmp_path, target_tool, write_arguments, required_scope
):
    project = tmp_path / "UnityProject"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True, exist_ok=True)
    gateway = AgentGateway(tmp_path / "config" / "agent_gateway.json", tmp_path / "audit")
    _enable_approval_writes(gateway)
    expanded = _target(project, required_scope)
    passed = []
    gateway.approval_transactions.register_write_handler(
        target_tool,
        "Fixture write.",
        "medium",
        lambda _arguments: pytest.fail("request creation must not execute the write"),
        request_preparer=lambda arguments, _preview: passed.append(deepcopy(arguments)) or (arguments, {"ok": True}),
    )

    result_direct = gateway.approval_transactions.create_apply_request({
        "target_tool": target_tool,
        "arguments": {"projectPath": str(project), **write_arguments},
    })
    assert result_direct["status"] == "pending"
    assert "executionTarget" not in passed[0]

    result_explicit = gateway.approval_transactions.create_apply_request({
        "target_tool": target_tool,
        "arguments": {"projectPath": str(project), **write_arguments, "executionTarget": expanded},
    })
    assert result_explicit["status"] == "pending"
    assert passed[1]["executionTarget"] == expanded
