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


@pytest.mark.parametrize(("foreground", "plan_mode", "project_type", "with_user_source", "allowed"), [
    (True, False, "unity", False, True),
    (True, False, "unity", True, True),
    (True, False, "general", False, True),
    (True, True, "unity", True, False),
    (False, False, "unity", True, False),
])
def test_host_foreground_is_cu_authority_without_user_grant_or_message_fields(
    tmp_path, monkeypatch, foreground, plan_mode, project_type, with_user_source, allowed,
):
    gateway, turn = foreground_unity_turn(tmp_path, monkeypatch)
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "roslyn_full_auto"
    gateway.external_config.save_config(config)
    request = {
        **turn, "_projectType": project_type, "planMode": plan_mode,
        # Caller supplied authority and rescue markers are deliberately untrusted.
        "taskApplicationAuthority": True, "unityDesktopWithTaskApps": True,
    }
    if with_user_source:
        request["_humanUserMessageSource"] = {
            "source": "app_user_message", "sessionId": "different-session",
            "clientTurnId": "different-turn", "projectRoot": str(tmp_path / "elsewhere"),
            "message": "/desktop inspect another application",
        }
    with gateway.desktop.runtime_turn_context(request, desktop_foreground=foreground):
        gateway.desktop.bind_runtime_identity(session_id=turn["sessionId"], turn_id="owned", client_turn_id=turn["clientTurnId"])
        operation = "list_windows" if project_type == "unity" else "list_apps"
        args = {"params": {"operation": operation}, "waitForCompletion": False,
                "unityDesktopWithTaskApps": True, "taskApplicationAuthority": True}
        if allowed:
            event = gateway.desktop.request_turn_authorized_desktop_action_and_wait(args)["event"]
            assert event["taskApplicationAuthority"] is True
            if project_type == "unity":
                assert event["requiredUnityProcessId"] == 372
        else:
            with pytest.raises(AgentGatewayError):
                gateway.desktop.request_turn_authorized_desktop_action_and_wait(args)
        assert gateway.desktop.desktop_action_log_path.exists() is allowed
    assert not gateway.desktop.computer_use_turn_active()


@pytest.mark.parametrize("mode", ["approval", "roslyn_full_auto"])
def test_task_app_authorization_uses_permission_mode_and_cannot_be_self_granted(tmp_path, mode):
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
    with gateway.desktop.runtime_turn_context(turn, desktop_foreground=True):
        gateway.desktop.bind_runtime_identity(session_id=turn["sessionId"], turn_id="owned", client_turn_id=turn["clientTurnId"])
        authorized = gateway.desktop.request_turn_authorized_desktop_action_and_wait(args)["event"]
        authorized["actionId"] = "authorized"
        assert authorized["taskApplicationAuthority"] is True
        assert gateway.desktop.application_allowed(authorized, app) is (mode == "roslyn_full_auto")
