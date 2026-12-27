from __future__ import annotations

from functools import partial

import pytest

from execution_target import project_root_key

from backend.transport.auth import authenticate_agent_request

from backend.tools.contracts import AgentGatewayError
from backend.workspace.guard import bind_runtime_unity_project
from unity_read_input_schemas import UNITY_READ_TOOL_INPUT_SCHEMAS
from unity_tool_schema_projection import canonical_unity_read_tool_input_schema


def test_optional_unity_read_is_bound_to_runtime_project() -> None:
    schema = canonical_unity_read_tool_input_schema("vrcforge_scan_fx_animator")
    bound = bind_runtime_unity_project(schema, {"avatarPath": "Avatar"}, r"D:\Projects\A")
    assert bound["projectPath"] == r"D:\Projects\A"


@pytest.mark.parametrize("supplied", ["", "  ", None])
def test_empty_unity_path_cannot_fall_back_to_global_selection(supplied) -> None:
    schema = canonical_unity_read_tool_input_schema("vrcforge_unity_status")
    bound = bind_runtime_unity_project(schema, {"projectPath": supplied}, r"D:\Projects\A")
    assert bound["projectPath"] == r"D:\Projects\A"


def test_project_root_only_checkpoint_filter_is_bound() -> None:
    schema = canonical_unity_read_tool_input_schema("vrcforge_list_checkpoints")
    bound = bind_runtime_unity_project(schema, {"limit": 1}, r"D:\Projects\A")
    assert bound == {"projectRoot": r"D:\Projects\A", "limit": 1}


@pytest.mark.parametrize("alias", ["project_path", "projectRoot", "project_root"])
def test_explicit_unity_path_alias_cannot_override_the_runtime(alias) -> None:
    schema = canonical_unity_read_tool_input_schema("vrcforge_package_manager_status")
    with pytest.raises(AgentGatewayError, match="does not match"):
        bind_runtime_unity_project(schema, {alias: r"D:\Projects\B"}, r"D:\Projects\A")


def test_explicit_unity_project_mismatch_is_rejected() -> None:
    schema = canonical_unity_read_tool_input_schema("vrcforge_scan_fx_animator")
    with pytest.raises(AgentGatewayError, match="does not match"):
        bind_runtime_unity_project(
            schema,
            {"projectPath": r"D:\Projects\B"},
            r"D:\Projects\A",
        )


def test_non_project_tool_arguments_are_unchanged() -> None:
    schema = {"type": "object", "properties": {"value": {"type": "string"}}}
    arguments = {"value": "kept"}
    assert bind_runtime_unity_project(schema, arguments, r"D:\Projects\A") == arguments


def test_optional_project_read_schemas_are_known_and_project_bindable() -> None:
    optional = [
        name
        for name, schema in UNITY_READ_TOOL_INPUT_SCHEMAS.items()
        if "projectPath" in (schema.get("properties") or {})
        and "projectPath" not in (schema.get("required") or [])
    ]
    expected_optional = {
        'vrcforge_avatar_encryption_plan',
        'vrcforge_avatar_encryption_preview',
        'vrcforge_avatar_encryption_scan',
        'vrcforge_diagnose_package_install_errors',
        'vrcforge_doctor_report',
        'vrcforge_find_assets',
        'vrcforge_find_files',
        'vrcforge_gesture_manager_status',
        'vrcforge_get_asset_info',
        'vrcforge_inspect_modular_avatar_component',
        'vrcforge_inspect_skinned_mesh_bone_usage',
        'vrcforge_list_avatars',
        'vrcforge_list_directory',
        'vrcforge_optimization_aao_hidden_body_cut_plan',
        'vrcforge_optimization_aao_trace_plan',
        'vrcforge_optimization_baseline_scan',
        'vrcforge_optimization_dependency_doctor',
        'vrcforge_optimization_lac_profile_plan',
        'vrcforge_optimization_ma2bt_convertibility_plan',
        'vrcforge_optimization_ma2bt_skipped_reasons',
        'vrcforge_optimization_ma_responsive_layer_audit',
        'vrcforge_optimization_material_slot_audit',
        'vrcforge_optimization_mesh_triangle_audit',
        'vrcforge_optimization_meshia_simplify_plan',
        'vrcforge_optimization_parameter_animator_usage',
        'vrcforge_optimization_parameter_behavior_regression',
        'vrcforge_optimization_parameter_budget_audit',
        'vrcforge_optimization_parameter_compressibility_plan',
        'vrcforge_optimization_parameter_inventory',
        'vrcforge_optimization_parameter_menu_map',
        'vrcforge_optimization_parameter_path_to_skill',
        'vrcforge_optimization_parameter_vrcfury_compressor_plan',
        'vrcforge_optimization_performance_tools_report',
        'vrcforge_optimization_physbone_audit',
        'vrcforge_optimization_physbone_reduce_plan',
        'vrcforge_optimization_plan',
        'vrcforge_optimization_profile_diff',
        'vrcforge_optimization_rollback_verify',
        'vrcforge_optimization_shader_adapter_registry',
        'vrcforge_optimization_texture_vram_audit',
        'vrcforge_optimization_ttt_atlas_plan',
        'vrcforge_get_udonsharp_diagnostics',
        'vrcforge_inspect_udonsharp',
        'vrcforge_optimization_upload_gate_audit',
        'vrcforge_optimization_upload_gate_fix_plan',
        'vrcforge_optimization_visual_regression_plan',
        'vrcforge_optimization_vrcfury_compatibility_report',
        'vrcforge_package_install_plan',
        'vrcforge_package_manager_status',
        'vrcforge_plan_face_tuning',
        'vrcforge_plan_outfit_import',
        'vrcforge_preview_blendshape_apply',
        'vrcforge_preview_bind_udonsharp',
        'vrcforge_preview_compile_udonsharp',
        'vrcforge_preview_ensure_udonsharp_program',
        'vrcforge_preview_execute_transaction',
        'vrcforge_preview_parameter_bit_packing',
        'vrcforge_preview_restore_checkpoint',
        'vrcforge_preview_set_udonsharp_variable',
        'vrcforge_preview_write_udonsharp_source',
        'vrcforge_project_catalog_registration_status',
        'vrcforge_read_local_image',
        'vrcforge_project_create_plan',
        'vrcforge_read_avatar_descriptor',
        'vrcforge_read_text_file',
        'vrcforge_get_property',
        'vrcforge_package_install_request',
        'vrcforge_run_validation_report',
        'vrcforge_scan_animation_bindings',
        'vrcforge_scan_avatar_controls',
        'vrcforge_scan_avatar_items',
        'vrcforge_scan_avatar_reference_diagnostics',
        'vrcforge_scan_blendshapes',
        'vrcforge_scan_fx_animator',
        'vrcforge_scan_inbound_reference_closure',
        'vrcforge_scan_materials',
        'vrcforge_scan_modular_avatar',
        'vrcforge_scan_parameters',
        'vrcforge_scan_project_index',
        'vrcforge_scan_vrcfury',
        'vrcforge_scan_wardrobe',
        'vrcforge_search_text',
        'vrcforge_unity_status',
        'vrcforge_unity_tools',
    }
    assert set(optional) == expected_optional
    for name in optional:
        bound = bind_runtime_unity_project(
            canonical_unity_read_tool_input_schema(name), {}, r"D:\Projects\A"
        )
        assert bound["projectPath"] == r"D:\Projects\A"


def test_external_optional_project_read_fails_closed_after_two_scopes(tmp_path) -> None:
    from backend.host.gateway import AgentGateway

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.external_project_scope.bind(  # noqa: SLF001 - focused policy test
        "vrcforge_scan_fx_animator", {"projectPath": str(tmp_path / "A")}
    )
    gateway.external_project_scope.bind(  # noqa: SLF001
        "vrcforge_scan_fx_animator", {"projectPath": str(tmp_path / "B")}
    )
    with pytest.raises(AgentGatewayError, match="multiple Unity project scopes") as rejected:
        gateway.external_project_scope.bind("vrcforge_list_avatars", {})  # noqa: SLF001
    details = rejected.value.external_error["details"]
    assert details["knownProjectPaths"] == [project_root_key(tmp_path / name) for name in ("A", "B")]
    assert "choose the exact intended projectpath" in details["nextAction"].casefold()
    assert "do not guess" in details["nextAction"].casefold()


@pytest.mark.parametrize("registered_scope_count", [0, 1])
@pytest.mark.parametrize("tool_name", ["vrcforge_scan_blendshapes", "vrcforge_apply_blendshapes"])
def test_external_project_path_is_explicit_even_with_a_single_scope(tmp_path, tool_name, registered_scope_count):
    from backend.host.gateway import AgentGateway

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    project = str(tmp_path / "project")
    if registered_scope_count:
        gateway.workspace_guard.register_runtime_project_scope(project)

    with pytest.raises(AgentGatewayError, match="arguments.projectPath") as rejected:
        gateway.external_project_scope.bind(tool_name, {})

    assert rejected.value.external_error["toolRoutingStarted"] is False
    assert rejected.value.external_error["mutationStarted"] is False
    assert rejected.value.external_error["mutationStarted"] is False and rejected.value.external_error["committed"] is False
    gateway.external_project_scope.bind(tool_name, {"projectPath": project})


def test_external_project_scope_rejects_conflicting_path_aliases(tmp_path):
    from backend.host.gateway import AgentGateway

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    with pytest.raises(AgentGatewayError, match="same project"):
        gateway.external_project_scope.bind(
            "vrcforge_scan_blendshapes", {"projectPath": str(tmp_path / "a"), "project_path": str(tmp_path / "b")},
        )


def test_external_project_scope_preserves_explicit_nested_paths_and_rejects_relative_paths(tmp_path):
    from backend.host.gateway import AgentGateway

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    with pytest.raises(AgentGatewayError, match="absolute projectPath"):
        gateway.external_project_scope.bind("vrcforge_scan_blendshapes", {"projectPath": "Other"})

    arguments = {"arguments": {"projectPath": str(tmp_path)}}
    gateway.external_project_scope.bind("vrcforge_preview_parameter_bit_packing", arguments)
    assert arguments["projectPath"] == str(tmp_path)


@pytest.mark.parametrize(("tool_name", "params"), [
    ("vrcforge_scan_blendshapes", {"scope": "all"}),
    ("vrcforge_request_apply", {"targetTool": "vrcforge_apply_blendshapes", "arguments": {"avatar": "Avatar"}}),
])
def test_legacy_external_tool_endpoint_rejects_missing_project(tmp_path, monkeypatch, tool_name, params):
    from fastapi.testclient import TestClient

    from backend.host.gateway import AgentGateway
    from backend.host import composition

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)
    from dataclasses import replace
    from fastapi import FastAPI
    from backend.transport.http.external_agent import build_external_tools_router

    actions = replace(
        composition.EXTERNAL_AGENT_REQUESTS, calls=gateway.tool_calls,
        transactions=gateway.approval_transactions, guard_project_scope=gateway.external_project_scope.bind,
    )
    app = FastAPI()
    app.include_router(build_external_tools_router(gateway.external_config, actions))
    monkeypatch.setattr(gateway.tool_calls, "call_tool", lambda *_: pytest.fail("External tool dispatched without a project"))
    client = TestClient(app, client=("127.0.0.1", 51234))
    try:
        response = client.post(
            "/api/agent/tool/" + tool_name,
            headers={"Authorization": "Bearer " + config.token},
            json={"agent_name": "test", "params": params},
        )
    finally:
        client.close()

    assert response.status_code == 409, response.text
    assert "arguments.projectPath" in response.text


def test_global_project_catalog_status_bypasses_optional_project_scope_guard(tmp_path) -> None:
    from backend.host.gateway import AgentGateway

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.workspace_guard.register_runtime_project_scope(r"D:\Projects\A")
    gateway.workspace_guard.register_runtime_project_scope(r"D:\Projects\B")

    gateway.external_project_scope.bind(  # noqa: SLF001
        "vrcforge_project_catalog_registration_status", {}
    )


def test_internal_scopes_also_make_external_optional_read_fail_closed(tmp_path) -> None:
    from backend.host.gateway import AgentGateway

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.workspace_guard.register_runtime_project_scope(r"D:\Projects\A")
    gateway.workspace_guard.register_runtime_project_scope(r"D:\Projects\B")
    with pytest.raises(AgentGatewayError, match="multiple Unity project scopes"):
        gateway.external_project_scope.bind("vrcforge_scan_fx_animator", {})  # noqa: SLF001


@pytest.mark.parametrize("conflicting", [False, True])
def test_two_connected_projects_refuse_missing_or_conflicting_paths_with_project_facts(tmp_path, conflicting):
    from backend.host.gateway import AgentGateway

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    roots = [str(tmp_path / name) for name in ("Unity A", "Unity B")]
    gateway.workspace_guard.set_connected_projects_provider(lambda: roots)
    arguments = {"projectPath": roots[0], "project_root": roots[1]} if conflicting else {}
    with pytest.raises(AgentGatewayError) as rejected:
        gateway.external_project_scope.bind("vrcforge_scan_blendshapes", arguments)
    receipt = rejected.value.external_error
    assert receipt["status"] == "not_executed"
    assert receipt["details"]["connectedProjects"] == roots
    assert receipt["toolRoutingStarted"] is False and receipt["mutationStarted"] is False

def test_single_connected_project_supplies_the_missing_project_path(tmp_path):
    from backend.host.gateway import AgentGateway
    from backend.external.gateway_catalog import _external_project_input_schema

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    project = str(tmp_path / "Unity")
    gateway.workspace_guard.set_connected_projects_provider(lambda: [project])
    name = "vrcforge_get_property"
    arguments = {}
    gateway.external_project_scope.bind(name, arguments)
    assert arguments["projectPath"] == project
    schema = _external_project_input_schema(name, canonical_unity_read_tool_input_schema(name))
    assert "projectPath" not in schema.get("required", [])


def test_project_scope_error_preserves_not_executed_over_http_and_stdio(tmp_path, monkeypatch):
    from starlette.testclient import TestClient

    from backend.host.gateway import AgentGateway
    from agent_mcp_2026 import Mcp2026Router, PROTOCOL_VERSION, create_asgi_app
    from agent_mcp_standard import LATEST_PROTOCOL_VERSION, McpStandardRouter
    from tools.vrcforge_agent_mcp_stdio import ExternalHttpBridgeError, VRCForgeBridge

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)
    roots = [str(tmp_path / name) for name in ("Unity A", "Unity B")]
    gateway.workspace_guard.set_connected_projects_provider(lambda: roots)
    name = "vrcforge_scan_blendshapes"
    descriptor = {"name": name, "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}}
    router = Mcp2026Router(lambda _: [descriptor], gateway.external_tools.call_external_mcp_tool)
    bridge = VRCForgeBridge(base_url="http://127.0.0.1:8757", config_path=gateway.external_config.path, timeout_seconds=1, start_runtime=False)
    monkeypatch.delenv("VRCFORGE_AGENT_TOKEN", raising=False)
    monkeypatch.setitem(bridge._listed_tool_effects, name, False)
    stdio = McpStandardRouter(lambda: [descriptor], bridge.call_tool)

    def request(method, params):
        return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}

    stdio.handle(request("initialize", {
        "protocolVersion": LATEST_PROTOCOL_VERSION, "capabilities": {},
        "clientInfo": {"name": "fixture", "version": "1"},
    }))
    with TestClient(create_asgi_app(router)) as client:
        def request_json(method, _path, *, payload, extra_headers, **_kwargs):
            response = client.request(method, "/", json=payload, headers=extra_headers)
            assert response.status_code == 409, response.text
            upstream = response.json()["error"]["data"]
            assert upstream["status"] == "not_executed"
            assert upstream["details"]["connectedProjects"] == roots
            raise ExternalHttpBridgeError(status_code=409, path="/", body=response.text)

        monkeypatch.setattr(bridge, "request_json", request_json)
        wire = stdio.handle(request("tools/call", {"name": name, "arguments": {}}))
    result = wire["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["status"] == "not_executed"
    assert result["structuredContent"]["errorDetails"]["details"]["connectedProjects"] == roots
    assert result["structuredContent"]["mutationStarted"] is False

def test_connected_projects_require_explicit_path_even_for_known_unity_checkpoint(tmp_path):
    from backend.host.gateway import AgentGateway

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    roots = [str(tmp_path / name) for name in ("Unity A", "Unity B")]
    gateway.workspace_guard.set_connected_projects_provider(lambda: roots)
    gateway.checkpoint_recovery._append_checkpoint({
        "id": "unity-checkpoint", "status": "ready", "projectRoot": roots[0],
        "createdAt": "2026-12-06T00:00:00+00:00", "targetTool": "vrcforge_create_project_checkpoint",
    })
    preview = "vrcforge_preview_restore_checkpoint"
    for extra in ({}, {"projectPath": roots[1]}):
        with pytest.raises(AgentGatewayError) as rejected:
            gateway.external_project_scope.bind(preview, {"checkpointId": "unity-checkpoint", **extra})
        assert rejected.value.external_error["status"] == "not_executed"
        assert rejected.value.external_error["details"]["connectedProjects"] == roots
    assert gateway.external_project_scope.bind(
        preview, {"checkpointId": "unity-checkpoint", "projectPath": roots[0]},
    ) == roots[0]
