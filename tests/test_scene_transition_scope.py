from backend.unity import approved_writes, asset_previews, checkpoint_footprint
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.common import values as backend_values
from execution_target import (
    ExecutionTargetError,
    canonical_namespace,
    validate_execution_target,
)
from tests.execution_target_fixtures import project_identity
from mcp_tool_descriptor import identity_scope
from mcp_tool_descriptor import standardize_tool_descriptor
from backend.host import composition
from stage1_atomic_writes import SCENE_TRANSITION_TOOL


def _target(root: Path, scope: str = "project") -> dict:
    normalized = str(root.resolve())
    target = {
        "schema": "vrcforge.execution_target.v1",
        "scope": scope,
        "project": {"root": normalized, "projectId": project_identity(normalized)},
        "editor": {"unityPid": 123, "processStartTime": "1.0", "coreInstanceId": "core"},
        "resolutionCandidateCount": 1,
        "ambiguous": False,
    }
    target["namespace"] = canonical_namespace(target)
    return target


def test_open_single_existing_scene_uses_project_identity_scope() -> None:
    assert identity_scope(
        "vrcforge_scene_transition",
        write=True,
        arguments={"action": "open_single", "scenePath": "Assets/Existing.unity"},
    ) == "project"


def test_other_scene_transition_actions_and_empty_action_remain_scene_scoped() -> None:
    for action in ("open_additive", "new_saved", "set_active", "unload", "reload_saved", ""):
        assert identity_scope(
            "vrcforge_scene_transition", write=True, arguments={"action": action}
        ) == "scene"


def test_project_target_still_validates_project_identity(tmp_path: Path) -> None:
    target = _target(tmp_path)
    core_identity = {"projectPath": str(tmp_path), "projectId": target["project"]["projectId"]}
    validated = validate_execution_target(
        target, project_root=str(tmp_path), core_identity=core_identity, required_scope="project"
    )
    assert validated["scope"] == "project"
    target["project"]["projectId"] = "other-project"
    with pytest.raises(ExecutionTargetError, match="does not match"):
        validate_execution_target(
            target,
            project_root=str(tmp_path),
            core_identity=core_identity,
            required_scope="project",
        )


def test_scene_target_is_still_required_for_other_actions(tmp_path: Path) -> None:
    target = _target(tmp_path, "project")
    with pytest.raises(ExecutionTargetError, match="does not cover"):
        validate_execution_target(target, project_root=str(tmp_path), required_scope="scene")


def test_gateway_dispatch_uses_action_scope_and_descriptor_explains_it() -> None:
    assert identity_scope(
        "vrcforge_scene_transition",
        write=True,
        arguments={"action": "open_single", "scenePath": "Assets/Existing.unity"},
    ) == "project"

    descriptor = standardize_tool_descriptor(
        {"name": "vrcforge_scene_transition", "description": "Open scenes."},
        write=True,
    )
    assert descriptor["requiredIdentity"]["actionAwareScope"] == {
        "when": {"action": "open_single"},
        "minimumScope": "project",
        "otherwise": "scene",
    }


def test_registered_set_active_then_save_replays_stateful_core_without_dropping_dirty_flags(
    monkeypatch, tmp_path: Path
) -> None:
    """Exercise registered prepare, checkpoint callback, and dispatch together."""
    (tmp_path / "Assets").mkdir()
    state = {
        "activeScenePath": "Assets/Before.unity",
        "dirtyScenePaths": ["Assets/Other.unity", "Assets/Dirty.unity"],
        "dirtyAssetPaths": ["Assets/Other.unity", "Assets/Dirty.unity"],
    }

    def result(payload: dict) -> backend_values.McpResult:
        return backend_values.McpResult(0, "", "", payload)

    def fake_invoke(_settings, tool_name, arguments, **_kwargs):
        if tool_name in {SCENE_TRANSITION_TOOL, "vrc_scene_save"} and arguments.get("preview") is True:
            payload = {
                "schema": "vrcforge.scene_transition.v1" if tool_name == SCENE_TRANSITION_TOOL
                else "vrcforge.scene_save.v1",
                "ok": True, "preview": True, "verified": True,
                "mutationStarted": False, "commitState": "not_started",
                "projectPath": str(tmp_path), "previewDigest": "b" * 64,
                "applyBinding": {"expectedFixtureIdentity": "stateful-scene-replay"},
                "operation": "set_active" if tool_name == SCENE_TRANSITION_TOOL else "save",
                "target": {"scenePath": "Assets/Dirty.unity"}, "effect": "editor_state",
            }
            if tool_name == "vrc_scene_save":
                payload["dirtyAssets"] = [
                    {"guid": "other-guid", "path": "Assets/Other.unity"},
                    {"guid": "dirty-guid", "path": "Assets/Dirty.unity"},
                ]
            return result(payload)
        if tool_name == SCENE_TRANSITION_TOOL:
            assert state["dirtyScenePaths"] == ["Assets/Other.unity", "Assets/Dirty.unity"]
            state["activeScenePath"] = arguments["scenePath"]
            return result({"schema": "vrcforge.scene_transition.v1", "ok": True,
                           "preview": False, "verified": True, "commitState": "committed",
                           "mutationStarted": True, "changed": True, "action": "set_active",
                           "activeScenePath": state["activeScenePath"],
                           "dirtyScenePaths": list(state["dirtyScenePaths"]),
                           "readback": {"activeScenePath": state["activeScenePath"],
                                         "dirtyScenePaths": list(state["dirtyScenePaths"])}})
        if tool_name == "vrc_scene_save":
            assert state["activeScenePath"] == "Assets/Dirty.unity"
            state["dirtyScenePaths"] = [path for path in state["dirtyScenePaths"] if path != "Assets/Dirty.unity"]
            state["dirtyAssetPaths"] = [path for path in state["dirtyAssetPaths"] if path != "Assets/Dirty.unity"]
            return result({"schema": "vrcforge.scene_save.v1", "ok": True,
                           "preview": False, "verified": True, "commitState": "committed",
                           "mutationStarted": True, "status": "saved", "changed": True,
                           "remainingDirtyAssets": [{"guid": "other-guid", "path": "Assets/Other.unity"}],
                           "savedAssets": [{"guid": "dirty-guid", "path": "Assets/Dirty.unity"}],
                           "scenePath": "Assets/Dirty.unity",
                           "readback": {"path": "Assets/Dirty.unity",
                                         "dirtyAssets": [{"guid": "other-guid", "path": "Assets/Other.unity"}]}})
        raise AssertionError(f"unexpected Core call: {tool_name}")

    for owner in (asset_previews, approved_writes, checkpoint_footprint):
        monkeypatch.setattr(owner, "invoke_unity_mcp", fake_invoke)
        monkeypatch.setattr(owner, "load_dashboard_settings", lambda _request: SimpleNamespace(
            unity_mcp_timeout_seconds=30, unity_mcp_retries=0,
        ))
    transition_handler = composition.AGENT_GATEWAY._write_handlers["vrcforge_scene_transition"]
    guidance = transition_handler.description
    assert "dirty loaded scene" in guidance and "set_active" in guidance and "vrcforge_scene_save" in guidance
    save_handler = composition.AGENT_GATEWAY._write_handlers["vrcforge_scene_save"]
    transition, _ = transition_handler.request_preparer(
        {"projectPath": str(tmp_path), "arguments": {"action": "set_active", "scenePath": "Assets/Dirty.unity"}},
        None,
    )
    checkpoint = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(
        tmp_path, {**transition, "_checkpointTargetTool": "vrcforge_scene_transition"}
    )
    assert checkpoint["ok"] is True
    assert checkpoint["mode"] == "approved_checkpoint_scope"
    transition_result = transition_handler.handler(transition)
    assert transition_result["ok"] is True, transition_result
    assert state["activeScenePath"] == "Assets/Dirty.unity"
    assert state["dirtyScenePaths"] == ["Assets/Other.unity", "Assets/Dirty.unity"]

    save, _ = save_handler.request_preparer(
        {"projectPath": str(tmp_path), "arguments": {
            "scenePath": "Assets/Dirty.unity", "saveProjectAssets": False,
        }}, None
    )
    save_result = save_handler.handler(save)
    assert save_result["ok"] is True
    assert state == {
        "activeScenePath": "Assets/Dirty.unity",
        "dirtyScenePaths": ["Assets/Other.unity"],
        "dirtyAssetPaths": ["Assets/Other.unity"],
    }
