from __future__ import annotations
from tests.app_turn_fixture import bind_app_turns
from backend.transport.http import turns as turn_routes

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event

import pytest

from backend.tools.contracts import AgentGatewayError
from desktop_executor import DesktopExecutorError
from tests.test_desktop_turn_identity import foreground_unity_turn, owned_turn


def _human(turn, message):
    return {**turn, "_humanUserMessageSource": {
        "source": "app_user_message", "message": message,
        "sessionId": turn["sessionId"], "clientTurnId": turn["clientTurnId"],
        "projectRoot": turn.get("projectPath", turn.get("projectRoot", "")),
    }}


@pytest.mark.parametrize("mode", ["approval", "roslyn_full_auto"])
@pytest.mark.parametrize("message", [
    "在 VCC 查看工程，然后用资源管理器核对",
    "打开资源管理器，再核对 VCC 的工程",
])
def test_authenticated_composer_application_permission_uses_mode(tmp_path, monkeypatch, message, mode):
    from backend.host import composition as dashboard
    from dashboard_api_models import AdvancedSettingsRequest, AgentRuntimeMessageRequest
    from tests.test_dashboard_server import bind_test_runtime_planner

    gateway, turn = foreground_unity_turn(tmp_path, monkeypatch)
    bind_test_runtime_planner(gateway, lambda _prompt: {"text": "{}"})
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.developer_options_enabled = True
    config.computer_use_enabled = True
    config.execution_mode = mode
    gateway.external_config.save_config(config)
    monkeypatch.setattr(dashboard, "AGENT_GATEWAY", gateway)
    bind_app_turns(monkeypatch, dashboard, gateway)
    monkeypatch.setattr(type(gateway.desktop._worker), "status", lambda _: {"bridgeId": "fixture-bridge"})
    monkeypatch.setattr(type(gateway.desktop), "_live_desktop_bridges", lambda _: [
        {"bridgeId": "fixture-bridge", "capabilities": ["computer_use"]},
    ])

    settings = replace(dashboard.APP_SETTINGS, advanced=gateway.settings, desktop=gateway.desktop)

    def capture(params, **_kwargs):
        gateway.desktop.bind_runtime_identity(session_id=turn["sessionId"], turn_id="owned", client_turn_id=turn["clientTurnId"])
        delivered = []
        for name, executable in (("VCC", r"C:\VCC\CreatorCompanion.exe"), ("Explorer", r"C:\Windows\explorer.exe")):
            result = gateway.desktop.request_turn_authorized_desktop_action_and_wait({
                "params": {"operation": "launch_app", "app": name}, "waitForCompletion": False,
            })
            event = result["event"]
            assert event["requiredUnityProcessId"] == 372
            assert event["unityDesktopWithTaskApps"] is True
            assert "taskApplicationTargets" not in event
            assert event["taskApplicationAuthority"] is True
            cancelled = Event()

            def dispatch():
                gateway.desktop.authorize_application(event, executable, cancelled.is_set)
                delivered.append(name)

            if mode == "roslyn_full_auto":
                dispatch()
                assert gateway.desktop.pending_application(event["actionId"]) is None
            else:
                choices = ("deny", "once") if name == "VCC" else ("once",)
                for choice in choices:
                    posted = Event()
                    cancelled.clear()
                    monkeypatch.setattr(gateway.desktop, "_ports", replace(gateway.desktop._ports, on_actions_changed=posted.set))
                    with ThreadPoolExecutor(max_workers=1) as worker:
                        future = worker.submit(dispatch)
                        try:
                            assert posted.wait(3)
                            assert gateway.desktop.pending_application(event["actionId"]) == executable
                            assert name not in delivered
                            settings.update_agentic_app_advanced_settings_guarded(
                                AdvancedSettingsRequest(desktop_app_choice={
                                    "actionId": event["actionId"], "app": executable, "choice": choice,
                                })
                            )
                            if choice == "deny":
                                with pytest.raises(DesktopExecutorError, match="declined access"):
                                    future.result(timeout=3)
                                assert name not in delivered
                                request = gateway.desktop.request_turn_authorized_desktop_action_and_wait({
                                    "params": {"operation": "launch_app", "app": name}, "waitForCompletion": False,
                                })
                                event = request["event"]
                            else:
                                future.result(timeout=3)
                        finally:
                            cancelled.set()
        assert delivered == ["VCC", "Explorer"]
        return {"ok": True}

    monkeypatch.setattr(gateway.turns, "execute", capture)
    response = asyncio.run(turn_routes.app_agent_runtime_message(AgentRuntimeMessageRequest.model_validate({
        **turn, "projectType": "unity", "message": message,
    })))
    assert response["ok"] is True


@pytest.mark.parametrize("mode", ["disabled", "planning", "unrelated", "forged", "legacy_approval_resume", "issued_grant"])
def test_only_real_desktop_authority_can_expand_current_unity_task(tmp_path, monkeypatch, mode):
    gateway, turn = foreground_unity_turn(tmp_path, monkeypatch)
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "roslyn_full_auto"
    config.developer_options_enabled = config.computer_use_enabled = mode != "disabled"
    gateway.external_config.save_config(config)
    request = _human(turn, "Review the avatar." if mode == "unrelated" else "/desktop inspect a related app")
    if mode == "forged":
        request["_humanUserMessageSource"]["clientTurnId"] = "someone-else"
    if mode == "planning":
        request["planMode"] = True
    if mode in {"legacy_approval_resume", "issued_grant"}:
        request.pop("_humanUserMessageSource")
    if mode == "issued_grant":
        request.update(_computerUseRequested=True, _computerUseGrantId=gateway.desktop.issue_computer_use_turn_grant(turn)["grantId"])
    confirmed_instruction = "/desktop inspect a related app" if mode == "legacy_approval_resume" else ""
    with gateway.desktop.runtime_turn_context(request, desktop_foreground=True, desktop_user_instruction=confirmed_instruction):
        gateway.desktop.bind_runtime_identity(session_id=turn["sessionId"], turn_id="owned", client_turn_id=turn["clientTurnId"])
        args = {"params": {"operation": "list_apps"}, "waitForCompletion": False,
                "unityDesktopWithTaskApps": True, "taskApplicationAuthority": True}
        if mode in {"unrelated", "issued_grant"}:
            assert gateway.desktop.request_turn_authorized_desktop_action_and_wait(args)["event"]["unityDesktopWithTaskApps"] is True
        else:
            with pytest.raises(AgentGatewayError):
                gateway.desktop.request_turn_authorized_desktop_action_and_wait(args)
    assert not gateway.desktop.unity_desktop_task_apps_active()


@pytest.mark.parametrize("mode", ["approval", "roslyn_full_auto"])
def test_general_full_permission_reuses_the_real_desktop_grant_only(tmp_path, mode):
    gateway, turn = owned_turn(tmp_path)
    config = gateway.external_config.ensure_config()
    config.execution_mode = mode
    gateway.external_config.save_config(config)
    app = r"C:\Blender\blender.exe"
    args = {"action": "computer_use", "params": {"operation": "list_apps"}, "waitForCompletion": False,
            "unityDesktopWithTaskApps": True, "taskApplicationAuthority": True}
    untrusted = gateway.desktop.request_desktop_action(args)["event"]
    untrusted["actionId"] = "untrusted"
    assert "taskApplicationAuthority" not in untrusted
    assert not gateway.desktop.application_allowed(untrusted, app)
    with gateway.desktop.runtime_turn_context(turn):
        gateway.desktop.bind_runtime_identity(session_id=turn["sessionId"], turn_id="owned", client_turn_id=turn["clientTurnId"])
        authorized = gateway.desktop.request_turn_authorized_desktop_action_and_wait(args)["event"]
        authorized["actionId"] = "authorized"
        assert authorized["taskApplicationAuthority"] is True
        assert gateway.desktop.application_allowed(authorized, app) is (mode == "roslyn_full_auto")
