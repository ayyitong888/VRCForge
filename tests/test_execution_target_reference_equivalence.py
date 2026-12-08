"""Regression coverage for direct internal Agent calls without ExecutionTarget refs."""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.unity import animation, inspection, shaders as unity_shaders
from backend.host import composition
import backend.unity.tuning as tuning
import backend.unity.results as unity_results
from backend.host.gateway import AgentGateway
from execution_target import (
    EXECUTION_TARGET_SCHEMA,
    canonical_namespace,
    is_execution_target_reference,
)
from tests.execution_target_fixtures import project_identity
from tests.test_execution_target import _assert_no_project_path


_REGISTERED_TOOL_NAMES = (
    "vrcforge_scan_materials",
    "vrcforge_scan_fx_animator",
    "vrcforge_preview_manage_fx_animator",
    "vrcforge_scan_animation_bindings",
    "vrcforge_get_property",
)


def _live_target(project_root: Path, *, scope: str) -> dict:
    project_root.mkdir(parents=True, exist_ok=True)
    assets = project_root / "Assets"
    assets.mkdir(exist_ok=True)
    scene = assets / "Main.unity"
    scene.write_bytes(b"%YAML 1.1\n--- !u!1 &1\n")
    guid = "0123456789abcdef0123456789abcdef"
    scene.with_suffix(".unity.meta").write_text(
        f"fileFormatVersion: 2\nguid: {guid}\n", encoding="utf-8"
    )
    root = str(project_root.resolve())
    start = "2026-01-01T00:00:00Z"
    descriptor_dir = project_root / "Library" / "VRCForge"
    descriptor_dir.mkdir(parents=True, exist_ok=True)
    (descriptor_dir / "mcp-core.json").write_text(
        json.dumps({
            "projectPath": root,
            "projectId": project_identity(root),
            "processId": os.getpid(),
            "processStartTime": start,
            "instanceId": "fixture-core",
        }),
        encoding="utf-8",
    )
    target = {
        "schema": EXECUTION_TARGET_SCHEMA,
        "scope": scope,
        "project": {"root": root, "projectId": project_identity(root)},
        "editor": {
            "unityPid": os.getpid(),
            "processStartTime": start,
            "coreInstanceId": "fixture-core",
        },
    }
    if scope in {"scene", "avatar", "object", "component"}:
        stat = scene.stat()
        target["scene"] = {
            "assetPath": "Assets/Main.unity",
            "absolutePath": str(scene.resolve()),
            "guid": guid,
            "revision": str(621355968000000000 + stat.st_mtime_ns // 100),
            "digest": hashlib.sha256(scene.read_bytes()).hexdigest(),
        }
    if scope in {"avatar", "object", "component"}:
        target["avatar"] = {
            "globalObjectId": "GlobalObjectId_V1-2-avatar",
            "exactHierarchyPath": "Root/Avatar",
        }
    target["namespace"] = canonical_namespace(target)
    return target


def _gateway_with_registered_handlers(tmp_path: Path, monkeypatch) -> AgentGateway:
    source = composition.AGENT_GATEWAY
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    for name in _REGISTERED_TOOL_NAMES:
        registered = source._tools[name]
        gateway.register_tool(
            registered.name,
            registered.description,
            registered.category,
            registered.handler,
            write=registered.write,
            advanced=registered.advanced,
            requires_user_activation=registered.requires_user_activation,
        )
        assert gateway._tools[name].handler is registered.handler
    monkeypatch.setattr(composition, "AGENT_GATEWAY", gateway)
    monkeypatch.setattr(gateway.external_config, "ensure_config", lambda: SimpleNamespace())
    return gateway


def _patch_dashboard_io(monkeypatch, tmp_path: Path, unity_calls: list[tuple]) -> None:
    settings = SimpleNamespace(unity_mcp_timeout_seconds=30)
    for owner in (animation, inspection):
        monkeypatch.setattr(owner, "build_agent_connection_request", lambda params: params)
        monkeypatch.setattr(owner, "load_dashboard_settings", lambda _request: settings)
    monkeypatch.setattr(unity_shaders, "load_dashboard_settings", lambda _request: settings)
    monkeypatch.setattr(
        unity_results,
        "build_dashboard_artifact_path",
        lambda prefix, _avatar_path, suffix: tmp_path / f"{prefix}.{suffix}",
    )
    monkeypatch.setattr(unity_results, "write_dashboard_json_artifact", lambda *_args: None)
    monkeypatch.setattr(composition.DASHBOARD_LOGS, "emit_log", lambda *_args, **_kwargs: None)

    def invoke(_settings, tool_name, arguments, execution_context=None, **_kwargs):
        unity_calls.append((
            tool_name,
            copy.deepcopy(arguments),
            copy.deepcopy(execution_context),
        ))
        return SimpleNamespace(payload={
            "structuredContent": {
                "success": True,
                "data": {"ok": True, "status": "ok", "layers": [], "clips": []},
            },
        })

    for owner in (animation, inspection):
        monkeypatch.setattr(owner, "invoke_unity_mcp", invoke)


def _call_as_runtime(gateway: AgentGateway, tool_name: str, arguments: dict) -> dict:
    return gateway.runtime_skills.execute(
        tool_name,
        arguments,
        "reference-equivalence-fixture",
        owner_id="fixture-owner",
    )


def test_is_execution_target_reference_always_false():
    assert is_execution_target_reference({"schema": "vrcforge.execution_target.v1"}) is False
    assert is_execution_target_reference({"ref": "vrcforge-target-1"}) is False


@pytest.mark.parametrize("explicit_avatar_path", [False, True])
def test_internal_material_index_direct_call_matches_envelope(
    tmp_path: Path, monkeypatch, explicit_avatar_path: bool
) -> None:
    project_root = tmp_path / "unity-project"
    target = _live_target(project_root, scope="avatar")
    unity_calls: list[tuple] = []
    domain_calls: list[tuple] = []
    _patch_dashboard_io(monkeypatch, tmp_path, unity_calls)
    monkeypatch.setattr(
        tuning,
        "DASHBOARD_RUNTIME",
        SimpleNamespace(current_avatar_path="Root/Avatar"),
    )

    def scan_domain(_settings, avatar_path, **kwargs):
        domain_calls.append((avatar_path, copy.deepcopy(kwargs)))
        return {
            "materials": [{
                "material_id": "material-fixture",
                "material_name": "FixtureMaterial",
                "renderer_path": "Root/Avatar/Body",
                "shader_name": "Fixture/Shader",
            }],
            "summary": {"materialCount": 1},
        }

    monkeypatch.setattr(unity_shaders, "scan_shader_materials_direct", scan_domain)
    gateway = _gateway_with_registered_handlers(tmp_path, monkeypatch)
    arguments = {
        "projectPath": str(project_root),
        "indexOnly": True,
        **({"avatarPath": "Root/Avatar"} if explicit_avatar_path else {}),
    }

    with gateway.resources.resource_context(f"runtime:material-{explicit_avatar_path}"):
        direct_result = _call_as_runtime(gateway, "vrcforge_scan_materials", copy.deepcopy(arguments))
        envelope_result = _call_as_runtime(
            gateway,
            "vrcforge_scan_materials",
            {**copy.deepcopy(arguments), "executionTarget": copy.deepcopy(target)},
        )

    assert direct_result["status"] in {"done", "ok", "executed"}, direct_result
    assert envelope_result["status"] in {"done", "ok", "executed"}, envelope_result
    assert len(domain_calls) == 2
    assert domain_calls[0] == domain_calls[1] == ("Root/Avatar", {"material_ids": None, "include_textures": True})
    assert unity_calls == []


@pytest.mark.parametrize(
    ("tool_name", "arguments", "core_tool", "expected_core_arguments", "expected_context"),
    [
        (
            "vrcforge_scan_fx_animator",
            {"controllerPath": "Assets/FX/Detached.controller"},
            "vrc_scan_fx_animator",
            {
                "avatarPath": "",
                "outputPath": "",
                "controllerPath": "Assets/FX/Detached.controller",
                "refreshAssets": False,
            },
            None,
        ),
        (
            "vrcforge_preview_manage_fx_animator",
            {
                "controllerPath": "Assets/FX/Detached.controller",
                "action": "update_state",
                "layerName": "FX",
                "stateName": "Idle",
                "preview": True,
            },
            "vrc_manage_fx_animator",
            {
                "controllerPath": "Assets/FX/Detached.controller",
                "action": "update_state",
                "layerName": "FX",
                "stateName": "Idle",
                "preview": True,
            },
            {"lane": "app_preview"},
        ),
        (
            "vrcforge_scan_animation_bindings",
            {
                "controllerPath": "Assets/FX/Detached.controller",
                "clipPaths": ["Assets/FX/Idle.anim"],
            },
            "vrc_scan_animation_bindings",
            {
                "avatarPath": "",
                "outputPath": "",
                "controllerPath": "Assets/FX/Detached.controller",
                "clipPaths": ["Assets/FX/Idle.anim"],
                "includeAllProjectClips": False,
                "maxClips": 300,
                "includeBindingDetails": False,
                "maxKeysPerBinding": 256,
                "refreshAssets": False,
            },
            None,
        ),
    ],
)
def test_internal_project_asset_direct_call_matches_envelope(
    tmp_path: Path,
    monkeypatch,
    tool_name: str,
    arguments: dict,
    core_tool: str,
    expected_core_arguments: dict,
    expected_context: dict | None,
) -> None:
    project_root = tmp_path / "unity-project"
    target = _live_target(project_root, scope="project")
    unity_calls: list[tuple] = []
    _patch_dashboard_io(monkeypatch, tmp_path, unity_calls)
    gateway = _gateway_with_registered_handlers(tmp_path, monkeypatch)

    with gateway.resources.resource_context(f"runtime:asset-{tool_name}"):
        direct_result = _call_as_runtime(
            gateway,
            tool_name,
            {"projectPath": str(project_root), **copy.deepcopy(arguments)},
        )
        envelope_result = _call_as_runtime(
            gateway,
            tool_name,
            {"projectPath": str(project_root), **copy.deepcopy(arguments), "executionTarget": copy.deepcopy(target)},
        )

    assert direct_result["status"] in {"done", "ok", "executed"}, direct_result
    assert envelope_result["status"] in {"done", "ok", "executed"}, envelope_result
    expected_call = (core_tool, expected_core_arguments, expected_context)
    assert unity_calls == [expected_call, expected_call]


def test_resource_snapshot_keeps_paths_private(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / "unity-project"
    target = _live_target(project_root, scope="avatar")
    gateway = _gateway_with_registered_handlers(tmp_path, monkeypatch)
    with gateway.resources.resource_context("runtime:resource-avatar"):
        resource_result = {
            "ok": True,
            "status": "ok",
            "requestId": "resource-avatar-operation",
            "executionTarget": copy.deepcopy(target),
            "result": {"materials": []},
        }
        gateway.resources.publish_mcp_tool_result_resource(
            "vrcforge_scan_materials",
            {"projectPath": str(project_root)},
            resource_result,
            source_mode="internal_agent",
        )
        resources = gateway.list_mcp_resources()["resources"]
        snapshot = next(item for item in resources if item["_meta"]["resourceType"] == "unity_snapshot")
        snapshot_content = gateway.resources.read_mcp_resource(snapshot["uri"])["structuredContent"]

    assert snapshot["uri"].startswith("vrcforge://snapshot/avatar/")
    assert snapshot_content["identity"]["avatarGlobalObjectId"] == "GlobalObjectId_V1-2-avatar"
