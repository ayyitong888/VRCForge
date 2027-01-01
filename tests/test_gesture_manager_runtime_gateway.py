from __future__ import annotations

from backend.unity import observation
from types import SimpleNamespace
import pytest

from backend.common import values as backend_values
from backend.host import composition
from backend.approval.transactions import _gesture_manager_entry_is_pending


def test_gesture_status_keeps_spaced_and_plain_avatar_bindings_distinct(monkeypatch):
    paths = ["Scene/Avatar ", "Scene/Avatar"]
    calls = []
    monkeypatch.setattr(observation, "load_dashboard_settings", lambda *_: SimpleNamespace())
    monkeypatch.setattr(observation, "invoke_unity_mcp", lambda settings, tool, arguments, **kwargs:
        calls.append(arguments) or {"gestureManager": {"managers": [{"avatarPath": path} for path in paths]}})
    monkeypatch.setattr(backend_values, "extract_tool_result_payload", lambda value: value)
    for path in paths:
        result = observation.gesture_manager_status_sync({"avatarPath": path})
        assert calls[-1]["avatarPath"] == path
        assert result["managerCount"] == 1
        assert result["managers"][0]["avatarPath"] == path


@pytest.mark.parametrize("manager_path", ["Scene/Avatar ", "Scene/Avatar"])
def test_pending_recovery_requires_exact_spaced_avatar_path(manager_path):
    from backend.approval.transactions import AgentApprovalTransactionService
    reads = []
    owner = SimpleNamespace(
        _project_lock_key=lambda value: value,
        _ports=SimpleNamespace(checkpoint=SimpleNamespace(
            active_apply_recoveries=lambda: reads.append(True) or [])),
    )
    result = AgentApprovalTransactionService.reconcile_gesture_manager_pending_recovery(owner,
        {"projectPath": "D:/Project", "avatarPath": "Scene/Avatar "},
        {"ok": True, "isPlayMode": True, "enterPlayModePending": False,
         "managers": [{"avatarPath": manager_path, "moduleConnected": True}]})
    assert result == []
    assert reads == ([True] if manager_path == "Scene/Avatar " else [])


def test_gesture_manager_status_forwards_bounded_parameter_selection(monkeypatch) -> None:
    calls: list[tuple[str, dict, dict]] = []

    def invoke(_settings, tool_name: str, arguments: dict, **kwargs):
        calls.append((tool_name, arguments, kwargs))
        return backend_values.McpResult(
            exit_code=0,
            stdout="",
            stderr="",
            payload={
                "data": {
                    "gestureManager": {
                        "isPlayMode": True,
                        "managerCount": 1,
                        "managers": [
                            {
                                "avatarPath": "Scene/FinalAvatar",
                                "runtimeParameterCount": 341,
                                "returnedRuntimeParameterCount": 2,
                                "menuTree": {"name": "Menu"},
                                "runtimeParameters": [
                                    {"name": "VelocityX", "value": 0.0},
                                    {"name": "VelocityZ", "value": 1.0},
                                ],
                            }
                        ],
                    }
                }
            },
        )

    monkeypatch.setattr(observation, "load_dashboard_settings", lambda _request: SimpleNamespace())
    monkeypatch.setattr(observation, "invoke_unity_mcp", invoke)

    result = observation.gesture_manager_status_sync(
        {
            "projectPath": "D:/Project",
            "avatarPath": "Scene/FinalAvatar",
            "includeParameters": True,
            "parameterNames": ["VelocityZ"],
        }
    )

    assert result["ok"] is True
    assert result["managers"][0]["runtimeParameterCount"] == 341
    assert result["managers"][0]["returnedRuntimeParameterCount"] == 2
    manager = result["managers"][0]
    assert next(iter(manager)) == "runtimeParameters"
    assert [row["name"] for row in manager["runtimeParameters"]] == ["VelocityZ", "VelocityX"]
    assert manager["menuTree"] == {"name": "Menu"}
    assert calls == [
        (
            "vrc_capture_scene_view",
            {
                "statusOnly": True,
                "requirePlayMode": False,
                "avatarPath": "Scene/FinalAvatar",
                "includeGestureManagerParameters": True,
                "gestureManagerParameterNames": ["VelocityZ"],
                "gestureManagerParameterPrefix": "",
            },
            {"preserve_tool_error": True},
        )
    ]


def test_gesture_manager_status_rejects_non_array_parameter_names_before_routing(monkeypatch) -> None:
    invoked = False

    def invoke(*_args, **_kwargs):
        nonlocal invoked
        invoked = True
        raise AssertionError("Unity must not be called for invalid external arguments")

    monkeypatch.setattr(observation, "invoke_unity_mcp", invoke)
    result = observation.gesture_manager_status_sync({"parameterNames": "VelocityZ"})

    assert result["ok"] is False
    assert result["errorCode"] == "gesture_manager_parameter_names_invalid"
    assert result["toolRoutingStarted"] is False
    assert result["mutationStarted"] is False
    assert result["commitState"] == "not_started"
    assert invoked is False


def test_gesture_manager_enter_play_mode_routes_one_exact_core_atom(monkeypatch) -> None:
    calls: list[tuple[str, dict, dict]] = []

    def invoke(_settings, tool_name: str, arguments: dict, **kwargs):
        calls.append((tool_name, arguments, kwargs))
        return backend_values.McpResult(
            exit_code=0,
            stdout="",
            stderr="",
            payload={
                "data": {
                    "managerPath": "Scene/GestureManager",
                    "avatarPath": "Scene/FinalAvatar",
                    "enterPlayModePending": True,
                    "mutationStarted": True,
                    "committed": True,
                    "commitState": "enter_play_mode_requested",
                }
            },
        )

    monkeypatch.setattr(observation, "load_dashboard_settings", lambda _request: SimpleNamespace())
    monkeypatch.setattr(observation, "invoke_unity_mcp", invoke)

    result = observation.gesture_manager_enter_play_mode_sync(
        {"projectPath": "D:/Project", "avatarPath": "Scene/FinalAvatar"}
    )

    assert result["ok"] is True
    assert result["enterPlayModePending"] is True
    assert calls == [
        (
            "vrc_gesture_manager_enter_play_mode",
            {"avatarPath": "Scene/FinalAvatar"},
            {"preserve_tool_error": True},
        )
    ]


def test_gesture_manager_pending_core_receipt_is_not_executed() -> None:
    result = {
        "ok": True,
        "isPlayMode": False,
        "moduleConnected": False,
        "enterPlayModePending": True,
        "commitState": "enter_play_mode_requested",
    }

    assert _gesture_manager_entry_is_pending(
        "vrcforge_gesture_manager_enter_play_mode", {"result": result}
    ) is True
    assert _gesture_manager_entry_is_pending("other_tool", {"result": result}) is False
    assert _gesture_manager_entry_is_pending(
        "vrcforge_gesture_manager_enter_play_mode",
        {"result": {**result, "moduleConnected": True, "isPlayMode": True}},
    ) is False


def test_gesture_manager_pending_real_mcp_envelope_keeps_scheduled_commit_state() -> None:
    envelope = {
        "structuredContent": {
            "ok": True,
            "status": "executed",
            "result": {
                "isPlayMode": False,
                "moduleConnected": False,
                "enterPlayModePending": True,
                "mutationStarted": True,
                "committed": True,
                "commitState": "enter_play_mode_requested",
            },
        }
    }

    assert _gesture_manager_entry_is_pending(
        "vrcforge_gesture_manager_enter_play_mode", envelope
    ) is True


@pytest.mark.parametrize("avatar_path", ["Scene/FinalAvatar", "Scene/FinalAvatar "])
def test_gesture_manager_enter_play_mode_finalizer_returns_only_connection_identity(monkeypatch, avatar_path) -> None:
    monkeypatch.setattr(
        observation,
        "gesture_manager_status_sync",
        lambda _arguments: {
            "ok": True,
            "isPlayMode": True,
            "packageDetected": True,
            "packageVersion": "3.9.9",
            "managerCount": 1,
            "managers": [
                {
                    "managerPath": "Scene/GestureManager",
                    "avatarPath": avatar_path,
                    "moduleConnected": True,
                    "moduleType": "BlackStartX.GestureManager.Editor.Modules.Vrc3Module",
                    "menuTree": {"name": "must-not-leak"},
                    "runtimeParameters": [{"name": "must-not-leak"}],
                }
            ],
        },
    )

    result = observation.gesture_manager_enter_play_mode_finalize(
        {"projectPath": "D:/Project", "avatarPath": avatar_path},
        {},
        {"ok": True, "avatarPath": avatar_path},
    )

    expected = {
        "ok": True,
        "isPlayMode": True,
        "entryState": "unconfirmed",
        "playModeTransitionId": "",
        "packageDetected": True,
        "packageVersion": "3.9.9",
        "managerCount": 1,
        "managerPath": "Scene/GestureManager",
        "avatarPath": avatar_path,
        "moduleConnected": True,
        "moduleType": "BlackStartX.GestureManager.Editor.Modules.Vrc3Module",
        "persistent": False,
        "mutationStarted": True,
        "committed": True,
        "commitState": "complete",
    }
    assert result == {**expected, "schema": "vrcforge.editor_state_completion.v1", "verified": True,
                      "operationStatus": "success", "readbackVerified": True,
                      "transitionScheduled": False, "verificationRequired": False,
                      "identityVerification": {"verified": False, "status": "not_bound"},
                      "readback": {key: value for key, value in expected.items() if key not in {"persistent", "mutationStarted", "committed", "commitState"}}}
    assert "menuTree" not in result
    assert "runtimeParameters" not in result
    assert "task_continuation" not in result


def test_gesture_manager_enter_play_mode_finalizer_preserves_exact_connection_failure(monkeypatch) -> None:
    monkeypatch.setattr(
        observation,
        "gesture_manager_status_sync",
        lambda _arguments: {
            "ok": True,
            "isPlayMode": True,
            "enterPlayModeErrorCode": "gesture_manager_module_connection_failed",
            "enterPlayModeError": "Gesture Manager rejected the selected avatar.",
            "managers": [],
        },
    )

    result = observation.gesture_manager_enter_play_mode_finalize(
        {"projectPath": "D:/Project", "avatarPath": "Scene/FinalAvatar"},
        {},
        {"ok": True, "avatarPath": "Scene/FinalAvatar"},
    )

    assert result["schema"] == "vrcforge.external_tool_error.v1"
    assert result["errorCode"] == "gesture_manager_module_connection_failed"
    assert result["error"] == "Gesture Manager rejected the selected avatar."
    assert result["failureLayer"] == "unity_core_gesture_manager"
    assert result["mutationStarted"] is True
    assert result["status"] == "partial"

def test_menu_activation_shares_approved_arguments_and_requires_the_selected_control(monkeypatch, tmp_path):
    from jsonschema import Draft202012Validator

    gateway = composition.AGENT_GATEWAY
    name = "vrcforge_gesture_manager_set_parameter"
    writer = gateway._write_handlers[name]
    schema = next(tool["inputSchema"] for tool in gateway.build_external_mcp_tools("execution", ["*"])
                  if tool["name"] == name)
    validate = Draft202012Validator(schema)
    choice = {"avatarPath": "Avatar", "menuPath": ["Actions", "Tap"]}
    args = {"projectPath": str(tmp_path), **choice}
    direct = {"projectPath": str(tmp_path), "parameterName": "Drive", "value": 2}
    validate.validate(args)
    validate.validate(direct)
    assert not validate.is_valid({**direct, **choice})
    assert not validate.is_valid({"projectPath": str(tmp_path), "menuPath": []})
    assert not validate.is_valid({"projectPath": str(tmp_path), "parameterName": "Drive"})
    calls = []
    receipt = {**choice, "managerPath": "GM", "readbackVerified": True, "committed": True,
               "persistent": False, "controlType": "Button", "parameterName": "Drive", "controlValue": 2,
               "beforeValue": 0, "pressedValue": 2, "releasedValue": 0, "afterValue": 0}

    def invoke(_settings, tool, arguments, **_kwargs):
        calls.append((tool, arguments))
        return backend_values.McpResult(exit_code=0, stdout="", stderr="", payload={"data": dict(receipt)})

    monkeypatch.setattr(observation, "load_dashboard_settings", lambda *_: SimpleNamespace())
    monkeypatch.setattr(observation, "invoke_unity_mcp", invoke)
    result = writer.handler(args)
    assert calls == writer.approved_execution_plan_builder(args) == [("vrc_gesture_manager_set_parameter", choice)]
    assert result["readback"]["pressedValue"] == 2 and result["readback"]["releasedValue"] == 0
    assert result["readbackVerified"] and result["operationStatus"] == "success"
    receipt["menuPath"] = ["Other", "Tap"]
    assert writer.handler(args)["readbackVerified"] is False
