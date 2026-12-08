from __future__ import annotations
from dashboard_api_models import AgentRuntimeMessageRequest
from backend.transport.http import turns as turn_routes

from backend.transport.ws import DashboardEventBus

import asyncio
from pathlib import Path
from unittest.mock import Mock

import pytest

from backend.agent import turn_input
from backend.host import composition as host
from tests.cross_session_fixture import bind_cross_session
from tests.test_native_runtime_gateway import call, setup_gateway


@pytest.mark.parametrize("agent_relay", [False, True], ids=["human", "agent-relay"])
def test_reference_text_does_not_expand_relay_filesystem_scope(tmp_path, monkeypatch, agent_relay):
    workspace = tmp_path / "target-workspace"
    workspace.mkdir()
    reference = tmp_path / "reference-workspace"
    reference.mkdir()
    gateway, _, read_fixture = setup_gateway(tmp_path, [
        call("local-read", "vrcforge_read_text_file", {"path": str(workspace / "glossary.txt")}),
        {"role": "assistant", "content": "Glossary checked."},
    ])
    monkeypatch.setattr(host, "AGENT_GATEWAY", gateway)
    monkeypatch.setattr(host, "RUNTIME_QUEUE_PORT", gateway.turns.steering)
    monkeypatch.setattr(host, "TELEGRAM_SERVICE", Mock())
    monkeypatch.setattr(host, "EVENT_BUS", DashboardEventBus(host.DASHBOARD_LOGS.write_socket_warning))
    bind_cross_session(monkeypatch, host, gateway)
    parse_scope = Mock(wraps=turn_input.extract_explicit_local_roots)
    monkeypatch.setattr(turn_input, "extract_explicit_local_roots", parse_scope)
    message = f"Review the glossary in this workspace. Reference folder: {reference}"
    turn_id = "agent-forward-scope-reference" if agent_relay else "human-scope-reference"
    queue = {}
    if agent_relay:
        entry = gateway.turns.steering.enqueue_runtime_followup({
            "sessionId": "target-chat", "runtimeSessionId": "target-session",
            "clientTurnId": turn_id, "message": message,
        })
        queue = {"followupQueueId": entry["queueId"], "followupLaneId": "target-chat"}
    request = AgentRuntimeMessageRequest(
        message=message, session_id="target-session", chatId="target-chat",
        clientTurnId=turn_id, projectPath=str(workspace), projectType="general", **queue,
    )
    result = asyncio.run(turn_routes.app_agent_runtime_message(request))
    assert read_fixture, result["plan"]
    actual = {Path(path) for path in read_fixture[0]["_generalAllowedRoots"]}
    expected = {workspace} if agent_relay else {workspace, reference}
    assert actual == expected
    if agent_relay:
        parse_scope.assert_not_called()
    else:
        parse_scope.assert_called_once_with(message)
