"""The short receipt must not imply that a scene save persisted every asset."""
from agent_tool_result_contract import native_success_receipt, normalize_agent_tool_result
from backend.unity import approved_writes, observation


def _native(result):
    outcome = normalize_agent_tool_result(result, write=True)
    return native_success_receipt({"kind": "write", "result": result, "outcome": outcome})


def test_saved_scene_and_still_dirty_assets_are_distinct_in_the_native_summary():
    protected = {"path": "Packages/example/Locked.asset", "reason": "Registry"}
    editable = {"path": "Assets/Settings.asset"}
    payload = {
        "sceneSaved": True, "sceneVerified": True, "changed": True, "commitState": "committed",
        "savedAssets": [{"path": "Assets/Saved.asset", "dirty": False}],
        "remainingDirtyAssets": [editable, protected], "skippedProtectedAssets": [protected],
        "unattemptedAssets": [{"path": "Assets/Other.asset", "status": "not_dirty"}],
    }
    summary = _native(approved_writes._scene_save_receipt({}, payload))["summary"]
    assert "场景已保存并核实" in summary and "已核实保存 1 个资产" in summary
    assert "2 个脏资产" in summary and "1 个受保护资产" in summary
    assert "1 个获批资产未尝试保存" in summary


def test_play_exit_keeps_pre_transition_observation_distinct_from_edit_mode(monkeypatch):
    monkeypatch.setattr(observation, "load_dashboard_settings", lambda _: object(), raising=False)
    monkeypatch.setattr(observation.unity_shaders, "capture_scene_view_status_direct",
                        lambda *_args, **_kwargs: {"isPlayMode": False, "sceneDirty": True})
    result = observation.set_play_mode_finalize(
        {"isPlaying": False, "projectPath": "D:/Project"}, {},
        {"ok": True, "before": True, "transitionScheduled": True, "sceneDirtyBefore": False},
    )
    native = _native(result)
    assert native["readback"]["sceneDirtyBefore"] is False
    assert native["readback"]["sceneDirty"] is True
    assert "未保存" in native["summary"]
