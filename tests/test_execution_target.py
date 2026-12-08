import copy
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.host.gateway import AgentGateway
from execution_target import (
    EXECUTION_TARGET_SCHEMA,
    ExecutionTargetError,
    canonical_namespace,
    is_execution_target_reference,
    is_lexical_path_within,
    is_untitled_scene_identity,
    same_lexical_path,
    scene_identity_matches,
    standard_identity_metadata,
    validate_execution_target,
)
from tests.execution_target_fixtures import project_identity
from planner_structured_tool_evidence import project_structured_tool_evidence


def _assert_no_project_path(value, project_root):
    normalized = str(project_root).replace("\\", "/").casefold()

    def check(item):
        if isinstance(item, str):
            assert normalized not in item.replace("\\", "/").casefold()
        elif isinstance(item, dict):
            for key, child in item.items():
                check(str(key))
                check(child)
        elif isinstance(item, list):
            for child in item:
                check(child)

    check(value)


def _target(tmp_path: Path, *, scope: str = "component") -> dict:
    root = str(tmp_path.resolve())
    target = {
        "schema": EXECUTION_TARGET_SCHEMA,
        "scope": scope,
        "project": {"root": root, "projectId": project_identity(root)},
        "editor": {"unityPid": 1234, "processStartTime": "2026-09-02T00:00:00Z", "coreInstanceId": "core-1"},
    }
    if scope in {"scene", "avatar", "object", "component"}:
        target["scene"] = {"absolutePath": str(tmp_path / "Assets" / "Main.unity"), "guid": "scene-guid", "revision": "7", "digest": "a" * 64}
    if scope in {"avatar", "object", "component"}:
        target["avatar"] = {"globalObjectId": "avatar-global-id", "exactHierarchyPath": "Root/Avatar"}
    if scope in {"object", "component"}:
        target["object"] = {"globalObjectId": "object-global-id", "exactHierarchyPath": "Root/Avatar/Body"}
    if scope == "component":
        target["component"] = {"globalObjectId": "component-global-id", "type": "SkinnedMeshRenderer"}
    target["namespace"] = canonical_namespace(target)
    return target


def _live_runtime_target(tmp_path: Path) -> dict:
    assets = tmp_path / "Assets"
    assets.mkdir(exist_ok=True)
    scene = assets / "Main.unity"
    scene.write_bytes(b"%YAML 1.1\n--- !u!1 &1\n")
    scene.with_suffix(".unity.meta").write_text(
        "fileFormatVersion: 2\nguid: 0123456789abcdef0123456789abcdef\n",
        encoding="utf-8",
    )
    root = str(tmp_path.resolve())
    start = "2026-01-01T00:00:00Z"
    descriptor_dir = tmp_path / "Library" / "VRCForge"
    descriptor_dir.mkdir(parents=True, exist_ok=True)
    descriptor_dir.joinpath("mcp-core.json").write_text(
        json.dumps(
            {
                "projectPath": root,
                "projectId": project_identity(root),
                "processId": os.getpid(),
                "processStartTime": start,
                "instanceId": "core-live",
            }
        ),
        encoding="utf-8",
    )
    stat = scene.stat()
    target = {
        "schema": EXECUTION_TARGET_SCHEMA,
        "scope": "avatar",
        "project": {"root": root, "projectId": project_identity(root)},
        "editor": {
            "unityPid": os.getpid(),
            "processStartTime": start,
            "coreInstanceId": "core-live",
        },
        "scene": {
            "assetPath": "Assets/Main.unity",
            "absolutePath": str(scene.resolve()),
            "guid": "0123456789abcdef0123456789abcdef",
            "revision": str(621355968000000000 + stat.st_mtime_ns // 100),
            "digest": hashlib.sha256(scene.read_bytes()).hexdigest(),
        },
        "avatar": {
            "globalObjectId": "GlobalObjectId_V1-2-avatar",
            "exactHierarchyPath": "Root/Avatar",
            "name": "Avatar",
        },
        "ambiguous": False,
        "resolutionCandidateCount": 1,
    }
    target["namespace"] = canonical_namespace(target)
    return target


def test_execution_target_accepts_exact_namespace_and_project_scope(tmp_path: Path):
    target = _target(tmp_path)
    target["project"]["projectId"] = "editor-assigned-project-id"
    target["namespace"] = canonical_namespace(target)
    validated = validate_execution_target(
        target,
        project_root=str(tmp_path),
        core_identity={"projectPath": str(tmp_path), "projectId": "editor-assigned-project-id"},
        required_scope="component",
    )
    assert validated["namespace"].startswith("vrcforge://projects/")
    assert is_execution_target_reference(target) is False


@pytest.mark.parametrize(
    "mutator,code",
    [
        (lambda value: value.update({"schema": "wrong.schema"}), "identity_schema_invalid"),
        (lambda value: value.update({"scope": "avatar"}), "identity_scope_insufficient"),
        (lambda value: value["project"].update({"projectId": "wrong-id"}), "project_identity_mismatch"),
        (lambda value: value["project"].update({"root": "C:/OtherProject"}), "project_root_drifted"),
        (lambda value: value["editor"].update({"coreInstanceId": "wrong-instance"}), "core_instance_mismatch"),
    ],
)
def test_execution_target_project_and_scope_drift_fails_closed(tmp_path: Path, mutator, code: str):
    target = _target(tmp_path)
    core_identity = {"projectPath": str(tmp_path), "projectId": target["project"]["projectId"],
                     "instanceId": target["editor"]["coreInstanceId"]}
    mutator(target)
    with pytest.raises(ExecutionTargetError) as exc_info:
        validate_execution_target(
            target,
            project_root=str(tmp_path),
            core_identity=core_identity,
            required_scope="component",
        )
    assert exc_info.value.code == code


def test_identity_metadata_declares_direct_selectors():
    metadata = standard_identity_metadata(scope="object", write=True)
    assert metadata["writeApproval"] == "required"
    assert "gameObjectPath" in metadata["directSelectors"]
    assert "globalObjectId" in metadata["directSelectors"]


def test_standalone_object_target_has_no_fabricated_avatar_requirement(tmp_path: Path):
    target = _target(tmp_path, scope="object")
    target.pop("avatar")
    target["object"]["exactHierarchyPath"] = "GestureManager"
    target["namespace"] = canonical_namespace(target)
    validated = validate_execution_target(target, project_root=str(tmp_path), required_scope="object")
    assert "avatar" not in validated
    assert "/objects/object-global-id" in validated["namespace"]


def test_lexical_path_helpers_and_scene_identity_matching(tmp_path: Path):
    project = tmp_path / "UnityProject"
    scene_file = project / "Assets" / "Main.unity"
    assert is_lexical_path_within(scene_file, project) is True
    assert is_lexical_path_within(tmp_path / "Other" / "Main.unity", project) is False
    assert same_lexical_path(str(scene_file), str(project / "Assets" / "." / "Main.unity")) is True

    untitled = {"guid": "untitled:1", "assetPath": "", "absolutePath": ""}
    assert is_untitled_scene_identity(untitled) is True
    left = {"guid": "g1", "assetPath": "Assets/Main.unity", "revision": "1", "digest": "a" * 64, "dirty": False}
    right = {"guid": "g1", "assetPath": "Assets/Main.unity", "revision": "2", "digest": "b" * 64, "dirty": True}
    assert scene_identity_matches(left, right) is True
    assert scene_identity_matches(left, {**right, "guid": "g2"}) is False


def test_external_mcp_direct_target_passes_through_to_write_handler(tmp_path, monkeypatch):
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "roslyn_full_auto"
    gateway.external_config.save_config(config)
    name = "vrcforge_set_property"
    target = _live_runtime_target(tmp_path)
    gateway._write_handlers[name] = SimpleNamespace(
        name=name,
        effect_declared=True,
        requires_approved_execution_context=False,
    )
    monkeypatch.setattr(gateway.external_tools, "guard_project_scope", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(gateway.external_catalog, "write_handler_block", lambda *_args: True)
    monkeypatch.setattr(gateway.external_catalog, "shared_agent_tool_descriptor", lambda *_args, **_kwargs: {})
    prepared = []
    monkeypatch.setattr(
        type(gateway.approval_transactions),
        "prepare_external_mcp_write",
        lambda _self, _name, args: prepared.append(copy.deepcopy(args)) or {"arguments": copy.deepcopy(args)},
    )
    monkeypatch.setattr(
        type(gateway.approval_transactions),
        "execute_prepared_external_mcp_write",
        lambda *_args, **_kwargs: {"operationId": "fixture-operation"},
    )
    monkeypatch.setattr(gateway.external_tools, "write_result", lambda *_args: {"status": "done", "operationId": "fixture-operation"})
    result = gateway.external_tools.call_external_mcp_tool(
        name,
        {
            "projectPath": str(tmp_path),
            "gameObjectPath": "Root/Avatar/Body",
            "componentType": "SkinnedMeshRenderer",
            "propertyPath": "enabled",
            "value": True,
            "executionTarget": target,
        },
    )
    assert result["status"] == "done"
    assert result["operationId"] == "fixture-operation"
    assert prepared[0]["executionTarget"] == target
    projected = project_structured_tool_evidence(
        {"executionTarget": target},
        sanitize_text=lambda value, limit=None: str(value) if limit is None else str(value)[:limit],
    )
    assert projected["data"]["executionTarget"]["scope"] == target["scope"]
    assert projected["data"]["executionTarget"]["project"]["projectId"] == target["project"]["projectId"]
