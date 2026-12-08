"""Real registration/identity path with local fixtures; no Unity or provider."""
from backend.unity import observation
from backend.unity import editor as unity_editor
import copy
import json

import pytest

from backend.unity import shaders as unity_shaders
from backend.tools.contracts import AgentGatewayError
from backend.host import composition as ds
from backend.host.gateway import AgentGateway
from execution_target import canonical_namespace
from tests.test_execution_target_reference_equivalence import _live_target


TOOL = "vrcforge_gesture_manager_enter_play_mode"


def _registered_fixture(tmp_path, monkeypatch, tool=TOOL, scope="avatar"):
    registered = ds.AGENT_GATEWAY._write_handlers[tool]
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.execution_mode = "approval"
    gateway.external_config.save_config(config)
    gateway._write_handlers[tool] = registered
    monkeypatch.setattr(gateway.workspace_guard, "execution_target_session_context", lambda: "fixture-session")
    monkeypatch.setattr(ds, "AGENT_GATEWAY", gateway)
    target = _live_target(tmp_path / "Project", scope=scope)
    return gateway, target


@pytest.mark.parametrize("tool,scope", [(TOOL, "avatar"), ("vrcforge_set_play_mode", "project")])
def test_registered_play_request_freezes_reference_before_domain_reload(tmp_path, monkeypatch, tool, scope):
    gateway, target = _registered_fixture(tmp_path, monkeypatch, tool, scope)
    arguments = {"projectPath": target["project"]["root"], "executionTarget": target}
    arguments.update({"avatarPath": "Root/Avatar"} if tool == TOOL else {"isPlaying": True})
    requested = gateway.approval_transactions.create_apply_request({"target_tool": tool, "arguments": arguments})
    prepared = gateway._approvals[requested["approval"]["id"]]["arguments"]
    # Simulate only a Core reload, keeping the project, PID and process lifetime.
    descriptor = tmp_path / "Project/Library/VRCForge/mcp-core.json"
    contents = json.loads(descriptor.read_text())
    contents["instanceId"] = "fixture-reloaded-core"
    descriptor.write_text(json.dumps(contents), encoding="utf-8")
    fresh = copy.deepcopy(target)
    fresh["scope"] = "project"
    fresh.pop("scene", None)
    fresh.pop("avatar", None)
    fresh["editor"]["coreInstanceId"] = contents["instanceId"]
    fresh["namespace"] = canonical_namespace(fresh)
    monkeypatch.setattr(unity_editor, "list_execution_targets_sync", lambda _args: {"ok": True, "targets": [fresh]})
    monkeypatch.setattr(observation, "gesture_manager_status_sync", lambda _args: {
        "ok": True, "isPlayMode": True, "managers": [{"avatarPath": "Root/Avatar", "moduleConnected": True, "managerPath": "GM"}],
    })
    monkeypatch.setattr(observation, "load_dashboard_settings", lambda _args: object())
    monkeypatch.setattr(unity_shaders, "capture_scene_view_status_direct", lambda *_args, **_kwargs: {"isPlayMode": True})
    result = ds.AGENT_GATEWAY._write_handlers[tool].verification_finalize_handler(prepared, {}, {"ok": True})
    assert prepared["executionTarget"] == target
    assert result["identityVerification"]["verified"] is True
    assert result["identityVerification"]["editor"]["coreInstanceId"] == "fixture-reloaded-core"


def test_registered_gm_preparer_rejects_target_for_another_project(tmp_path, monkeypatch):
    from execution_target import ExecutionTargetError

    gateway, target = _registered_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(observation, "gesture_manager_status_sync", lambda _args: pytest.fail("must not poll mismatched project"))
    other = tmp_path / "OtherProject"
    other.mkdir()
    with pytest.raises(ExecutionTargetError, match="does not match"):
        ds.AGENT_GATEWAY._write_handlers[TOOL].verification_finalize_handler(
            {"projectPath": str(other), "avatarPath": "Root/Avatar", "executionTarget": target},
            {},
            {"ok": True},
        )
