from backend.unity import observation
from backend.unity import shaders as unity_shaders
from backend.common import values as backend_values
from backend.host import composition as ds
import pytest
from tests.external_mcp_approval_support import review_external_proposal, target_effect_verified


def test_gm_completion_has_independent_receipt(monkeypatch):
    monkeypatch.setattr(observation, "gesture_manager_status_sync", lambda args: {"ok": True, "isPlayMode": True, "managers": [{"avatarPath": "Scene/Avatar", "moduleConnected": True, "managerPath": "Scene/GM"}]})
    result = observation.gesture_manager_enter_play_mode_finalize({"projectPath": "D:/Project", "avatarPath": "Scene/Avatar"}, {}, {"ok": True})
    assert result.get("verified") is True
    assert result["readback"]["avatarPath"] == "Scene/Avatar"


def test_gm_completion_refreshes_project_target_after_play_reload(monkeypatch):
    from contextlib import contextmanager

    old_target = {"scope": "project", "editor": {"coreInstanceId": "old"}}
    fresh_target = {"scope": "project", "editor": {"coreInstanceId": "fresh"}}
    arguments = {"projectPath": "D:/Project", "avatarPath": "Avatar", "executionTarget": old_target}
    refreshed = {**arguments, "executionTarget": fresh_target}
    seen = []

    monkeypatch.setattr(observation, "fresh_play_mode_readback_arguments", lambda current, _discover: refreshed)

    @contextmanager
    def readback(current):
        seen.append(current)
        yield {"verified": True}

    monkeypatch.setattr(observation, "bound_editor_readback", readback)
    monkeypatch.setattr(observation, "gesture_manager_status_sync", lambda _args: {
        "ok": True,
        "isPlayMode": True,
        "managers": [{"avatarPath": "Avatar", "moduleConnected": True, "managerPath": "GestureManager"}],
    })

    result = observation.gesture_manager_enter_play_mode_finalize(arguments, {}, {"ok": True})

    assert result["verified"] is True
    assert seen == [refreshed]
    assert target_effect_verified(result)


def test_set_play_mode_has_independent_finalizer():
    assert callable(getattr(observation, "set_play_mode_finalize", None))


def test_play_mode_waits_for_requested_state(monkeypatch):
    states = iter([{"isPlayMode": False}, {"isPlayMode": True}])
    monkeypatch.setattr(unity_shaders, "capture_scene_view_status_direct", lambda *a, **k: next(states))
    monkeypatch.setattr(observation, "load_dashboard_settings", lambda *a: None)
    monkeypatch.setattr(observation.time, "sleep", lambda seconds: None)
    result = observation.set_play_mode_finalize({"projectPath": "D:/Project", "isPlaying": True}, {}, {"ok": True})
    assert result["verified"] is True
    assert result["readback"] == {"isPlayMode": True, "requested": True}


def test_play_mode_unknown_never_verifies(monkeypatch):
    monkeypatch.setattr(observation, "GESTURE_MANAGER_ENTER_PLAY_MODE_TIMEOUT_SECONDS", -1)
    result = observation.set_play_mode_finalize({"projectPath": "D:/Project", "isPlaying": False}, {}, {"ok": True})
    assert result["ok"] is False
    assert result["persistenceState"] == "unknown"
    assert result.get("verified") is not True
    assert result["retryable"] is False


def test_play_mode_retries_transient_reload_identity_until_fresh_target(monkeypatch):
    from contextlib import contextmanager

    calls = []

    @contextmanager
    def readback(_arguments):
        calls.append(1)
        if len(calls) == 1:
            raise ds.UnityMcpError(
                "Unity MCP Core connection closed unexpectedly during Play Mode reload."
            )
        yield {"verified": True}

    monkeypatch.setattr(observation, "fresh_play_mode_readback_arguments", lambda arguments, _discover: arguments)
    monkeypatch.setattr(observation, "bound_editor_readback", readback)
    monkeypatch.setattr(observation, "load_dashboard_settings", lambda *a: None)
    monkeypatch.setattr(unity_shaders, "capture_scene_view_status_direct", lambda *a, **k: {"ok": True, "isPlayMode": True})
    monkeypatch.setattr(observation.time, "sleep", lambda seconds: None)
    result = observation.set_play_mode_finalize(
        {"projectPath": "D:/Project", "executionTarget": {"scope": "project"}, "isPlaying": True},
        {}, {"ok": True},
    )
    assert result["verified"] is True
    assert len(calls) == 2
    assert result["readback"] == {"isPlayMode": True, "requested": True}
    assert target_effect_verified(result)


def test_play_mode_does_not_retry_permanent_target_drift(monkeypatch):
    from contextlib import contextmanager
    from execution_target import ExecutionTargetError

    @contextmanager
    def readback(_arguments):
        raise ExecutionTargetError("project_root_drifted", "ExecutionTarget project root changed.")
        yield  # pragma: no cover

    monkeypatch.setattr(observation, "fresh_play_mode_readback_arguments", lambda arguments, _discover: arguments)
    monkeypatch.setattr(observation, "bound_editor_readback", readback)
    with pytest.raises(ExecutionTargetError, match="project root changed"):
        observation.set_play_mode_finalize(
            {"projectPath": "D:/Project", "executionTarget": {"scope": "project"}, "isPlaying": True},
            {}, {"ok": True},
        )


def test_bound_read_rejects_wrong_editor_before_poll(monkeypatch):
    import editor_state_completion as domain
    import pytest
    def reject(*args, **kwargs):
        raise ValueError("wrong project/editor PID")
    monkeypatch.setattr(domain, "validate_execution_target", reject)
    monkeypatch.setattr(observation, "gesture_manager_status_sync", lambda args: pytest.fail("must not poll another Editor"))
    with pytest.raises(ValueError, match="wrong project/editor PID"):
        observation.gesture_manager_enter_play_mode_finalize({"executionTarget": {}, "projectPath": "D:/Other", "avatarPath": "Avatar"}, {}, {"ok": True})


def test_bound_read_validates_execution_target_once_before_poll(monkeypatch):
    import editor_state_completion as domain
    calls = []
    def validate(*args, **kwargs):
        calls.append(1)
        return {"editor": {"unityPid": 12}}
    monkeypatch.setattr(domain, "validate_execution_target", validate)
    monkeypatch.setattr(observation, "gesture_manager_status_sync", lambda args: {"ok": True, "isPlayMode": True, "managers": [{"avatarPath": "Avatar", "moduleConnected": True}]})
    receipt = observation.gesture_manager_enter_play_mode_finalize({"executionTarget": {"avatar": {"exactHierarchyPath": "Avatar"}}, "projectPath": "D:/Project", "avatarPath": "Avatar"}, {}, {"ok": True})
    assert calls == [1]
    assert receipt["verified"] is True


def test_bound_read_keeps_exact_transport_target(monkeypatch):
    import editor_state_completion as domain
    from operation_context import current_operation_context
    target = {"avatar": {"exactHierarchyPath": "Avatar"}}
    monkeypatch.setattr(domain, "validate_execution_target", lambda *a, **k: target)
    with domain.bound_editor_readback({"projectPath": "D:/Project", "executionTarget": target, "avatarPath": "Avatar"}):
        assert current_operation_context()["executionTarget"] == target
    assert current_operation_context() is None


def test_gm_delayed_connection_failure_is_preserved(monkeypatch):
    states = iter([{"ok": True, "isPlayMode": False}, {"ok": True, "enterPlayModeErrorCode": "late_failure", "enterPlayModeError": "Module rejected Avatar"}])
    monkeypatch.setattr(observation, "gesture_manager_status_sync", lambda args: next(states))
    monkeypatch.setattr(ds.time, "sleep", lambda seconds: None)
    result = observation.gesture_manager_enter_play_mode_finalize({"projectPath": "D:/Project", "avatarPath": "Avatar"}, {}, {"ok": True})
    assert result["errorCode"] == "late_failure"
    assert result.get("verified") is not True


def test_verified_editor_receipt_passes_external_completion(tmp_path):
    from test_mcp_write_transaction_contract import _gateway
    from editor_state_completion import verified_editor_receipt
    gateway = _gateway(tmp_path)
    name = "vrcforge_contract_editor_transition"
    gateway.approval_transactions.register_write_handler(name, "Editor transition", "high",
        lambda args: {"ok": True, "enterPlayModePending": True},
        verification_finalize_handler=lambda args, baseline, result: verified_editor_receipt({"isPlayMode": True}, result),
        pre_write_checkpoint_required=False)
    gateway.external_catalog.register_external_mcp_unity_tool(name, "avatar")
    proposal = gateway.external_tools.call_external_mcp_tool(name, {})
    result = gateway.external_tools.call_external_mcp_tool(name, {"confirmation": review_external_proposal(gateway, proposal)})
    assert result["status"] == "done"
    assert result["readback"]["isPlayMode"] is True
    assert result["completionVerification"]["committed"] is True

@pytest.mark.parametrize("target_matches", [True, False])
def test_scene_selection_uses_selected_object_readback(monkeypatch, target_matches):
    observed = {"gameObjectPath": "Avatar/Body", "selectedAfter": "Avatar/Body" if target_matches else "Avatar/Other",
                "persistent": False, "committed": True, "commitState": "editor_state_applied"}
    monkeypatch.setattr(observation, "load_dashboard_settings", lambda _args: None)
    monkeypatch.setattr(observation, "invoke_unity_mcp", lambda *a, **kw: backend_values.McpResult(0, "", "", {"data": observed}))
    result = observation.select_scene_object_sync({"gameObjectPath": "Body"})
    assert target_effect_verified(result) is target_matches


@pytest.mark.parametrize("observed_value", [0.1, 1.0])
def test_gm_parameter_uses_observed_target_value(monkeypatch, observed_value):
    raw = {"managerPath": "GM", "avatarPath": "Avatar", "parameterName": "Drive", "requestedValue": 0.1,
           "afterValue": observed_value, "persistent": False, "committed": True, "commitState": "runtime_applied"}
    monkeypatch.setattr(observation, "load_dashboard_settings", lambda _args: None)
    monkeypatch.setattr(observation, "invoke_unity_mcp", lambda *a, **kw: backend_values.McpResult(0, "", "", {"data": raw}))
    result = observation.gesture_manager_set_parameter_sync({"avatarPath": "Avatar", "parameterName": "Drive", "value": 0.1})
    assert target_effect_verified(result) is (observed_value == 0.1)


def test_play_exit_reports_active_scene_dirty_from_fresh_readback(monkeypatch):
    monkeypatch.setattr(observation, "load_dashboard_settings", lambda _: object())
    monkeypatch.setattr(unity_shaders, "capture_scene_view_status_direct", lambda *a, **kw: {
        "isPlayMode": False, "sceneDirty": True,
    })
    result = observation.set_play_mode_finalize(
        {"projectPath": "D:/Project", "isPlaying": False}, {}, {"ok": True, "sceneDirty": False})
    assert result["sceneDirty"] is True
    assert result["readback"]["sceneDirty"] is True



def test_play_cleanup_receipt_keeps_only_the_confirmed_transition(monkeypatch):
    status = {"ok": True, "isPlayMode": True, "playModeTransition": {"id": "prior-entry"},
              "managers": [{"avatarPath": "Avatar", "moduleConnected": True, "managerPath": "Manager"}]}
    monkeypatch.setattr(observation, "gesture_manager_status_sync", lambda _: status)
    args = {"projectPath": "D:/Project", "avatarPath": "Avatar"}
    initial = {"managerPath": "Manager", "entryState": "already_playing",
               "projectPlayCallbacksMayPersistAssets": True, "assetRollbackClaimed": False}
    receipt = observation.gesture_manager_enter_play_mode_finalize(args, {}, initial)
    assert receipt["playModeTransitionId"] == "" and receipt["entryState"] == "already_playing"
    assert receipt["projectPlayCallbacksMayPersistAssets"] and not receipt["assetRollbackClaimed"]
    initial = {"managerPath": "Manager", "playModeTransitionId": "new-entry"}
    monkeypatch.setattr(observation.time, "sleep", lambda _: status.update(playModeTransition={"id": "new-entry"}))
    receipt = observation.gesture_manager_enter_play_mode_finalize(args, {}, initial)
    assert receipt["playModeTransitionId"] == "new-entry"
    assert status["playModeTransition"]["id"] == "new-entry"


def test_conditional_exit_verifies_preserved_play_without_resuming_pause(monkeypatch):
    monkeypatch.setattr(observation, "load_dashboard_settings", lambda *_: None)
    monkeypatch.setattr(unity_shaders, "capture_scene_view_status_direct", lambda *a, **k: {"isPlayMode": True})
    receipt = observation.set_play_mode_finalize({"isPlaying": False, "playModeTransitionId": ""}, {},
        {"before": True, "playModePreserved": True, "mutationStarted": False, "isPaused": True})
    assert receipt["playModePreserved"] and receipt["isPlayMode"] and receipt["pausedAtRequest"]
    assert receipt["commitState"] == "no_change" and receipt["requested"] is False


def test_stop_during_play_reload_preserves_scheduled_entry(monkeypatch):
    monkeypatch.setattr("editor_state_completion.runtime_stop_requested", lambda: True)
    initial = {"enterPlayModePending": True, "playModeTransitionId": "pending"}
    receipt = observation.gesture_manager_enter_play_mode_finalize({"avatarPath": "Avatar"}, {}, initial)
    assert receipt["waitStatus"] == "cancelled" and receipt["enterPlayModePending"] and not receipt["verified"]
