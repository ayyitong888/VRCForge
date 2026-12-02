from __future__ import annotations

import asyncio

import pytest

from agent_browser_service import browser_url_identity, explicitly_requested_browser_urls
from agent_gateway import AgentGatewayError
from desktop_executor import DesktopExecutorError
from tests.test_desktop_turn_identity import foreground_unity_turn, owned_turn


def _human(turn, message):
    return {**turn, "_humanUserMessageSource": {
        "source": "app_user_message", "message": message,
        "sessionId": turn["sessionId"], "clientTurnId": turn["clientTurnId"],
        "projectRoot": turn.get("projectPath", turn.get("projectRoot", "")),
    }}


@pytest.mark.parametrize(("message", "targets"), [
    ("/desktop inspect the model", []),
    ("用桌面打开 Blender", []),
    ("Use Blender to inspect the model", ["blender"]),
    ("在 VCC 查看工程", ["creatorcompanion"]),
    ("打开文件管理器", ["explorer"]),
])
def test_authenticated_composer_desktop_scope_keeps_the_unity_process_and_named_apps(tmp_path, monkeypatch, message, targets):
    import dashboard_server as dashboard
    from dashboard_api_models import AgentRuntimeMessageRequest
    from tests.test_dashboard_server import bind_test_runtime_planner

    gateway, turn = foreground_unity_turn(tmp_path, monkeypatch)
    bind_test_runtime_planner(gateway, lambda _prompt: {"text": "{}"})
    config = gateway.ensure_config()
    config.enabled = True
    config.developer_options_enabled = True
    config.computer_use_enabled = True
    config.execution_mode = "roslyn_full_auto"
    gateway.save_config(config)
    monkeypatch.setattr(dashboard, "AGENT_GATEWAY", gateway)

    def capture(params, **_kwargs):
        gateway.desktop.bind_runtime_identity(session_id=turn["sessionId"], turn_id="owned", client_turn_id=turn["clientTurnId"])
        result = gateway.desktop.request_turn_authorized_desktop_action_and_wait({
            "params": {"operation": "list_apps"}, "waitForCompletion": False,
        })
        event = result["event"]
        assert event["requiredUnityProcessId"] == 372
        assert event["unityDesktopWithTaskApps"] is True
        assert event.get("taskApplicationTargets", []) == targets
        assert event["taskApplicationAuthority"] is True
        expected_app = {"creatorcompanion": r"C:\VCC\CreatorCompanion.exe", "explorer": r"C:\Windows\explorer.exe"}.get(
            targets[0] if targets else "", r"C:\Blender\blender.exe",
        )
        event["actionId"] = "test-action"
        assert gateway.desktop.application_allowed(event, expected_app)
        if targets:
            assert not gateway.desktop.application_allowed(event, r"C:\Edge\msedge.exe")
            with pytest.raises(DesktopExecutorError, match="outside the user-authorized"):
                gateway.desktop.authorize_application(event, r"C:\Edge\msedge.exe", lambda: False)
        if message.startswith("/desktop "):
            assert params["message"] == message.removeprefix("/desktop ")
        return {"ok": True}

    monkeypatch.setattr(gateway, "_runtime_message_impl", capture)
    response = asyncio.run(dashboard.app_agent_runtime_message(AgentRuntimeMessageRequest.model_validate({
        **turn, "projectType": "unity", "message": message,
    })))
    assert response["ok"] is True


@pytest.mark.parametrize("mode", ["disabled", "planning", "unrelated", "forged", "legacy_approval_resume", "issued_grant"])
def test_only_real_desktop_authority_can_expand_current_unity_task(tmp_path, monkeypatch, mode):
    gateway, turn = foreground_unity_turn(tmp_path, monkeypatch)
    config = gateway.ensure_config()
    config.enabled = True
    config.execution_mode = "roslyn_full_auto"
    config.developer_options_enabled = config.computer_use_enabled = mode != "disabled"
    gateway.save_config(config)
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
        if mode in {"legacy_approval_resume", "issued_grant"}:
            assert gateway.desktop.request_turn_authorized_desktop_action_and_wait(args)["event"]["unityDesktopWithTaskApps"] is True
        else:
            with pytest.raises(AgentGatewayError):
                gateway.desktop.request_turn_authorized_desktop_action_and_wait(args)
    assert not gateway.desktop.unity_desktop_task_apps_active()


@pytest.mark.parametrize("mode", ["approval", "roslyn_full_auto"])
def test_general_full_permission_reuses_the_real_desktop_grant_only(tmp_path, mode):
    gateway, turn = owned_turn(tmp_path)
    config = gateway.ensure_config()
    config.execution_mode = mode
    gateway.save_config(config)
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


@pytest.mark.parametrize(("message", "authorized"), [
    ("Open https://example.test/guide and do not click the cookie prompt.", True),
    ("请打开 https://example.test/guide 看说明。", True),
    ("Do not open https://example.test/guide.", False),
    ("Here is a reference: https://example.test/guide.", False),
    ("> Open https://example.test/guide", False),
    ("```\nOpen https://example.test/guide\n```", False),
])
def test_natural_browser_authority_requires_the_exact_explicit_url(message, authorized):
    scope = explicitly_requested_browser_urls(message)
    assert (browser_url_identity("https://EXAMPLE.test:443/guide") in scope) is authorized
    assert browser_url_identity("https://example.test/logout") not in scope
