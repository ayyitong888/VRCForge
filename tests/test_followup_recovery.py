"""Replay queue claims against the real turn engine and its persisted receipts."""
import asyncio
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import HTTPException

from backend.host import composition as host
from backend.transport.http import turns
from dashboard_api_models import AgentRuntimeMessageRequest
from tests.app_turn_fixture import bind_app_turns
from tests.test_native_runtime_continuations import _write_gateway


MESSAGE = "Use the second outfit"
DONE = {"role": "assistant", "content": "Accepted"}


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    gateways = []

    def start(*replies):
        gateway, model = _write_gateway(tmp_path, list(replies), [])
        gateways.append(gateway)
        bind_app_turns(monkeypatch, host, gateway)
        monkeypatch.setattr(host.APP_TURNS, "events", Mock(broadcast=AsyncMock()))
        monkeypatch.setattr(host.APP_TURNS, "notify_foreground", None)
        monkeypatch.setattr(host.CROSS_SESSION, "_service", Mock())
        return gateway, model, gateway.turns.steering

    yield start
    for gateway in gateways:
        gateway.continuations.shutdown_runtime_continuations(5)


def enqueue(queue, tmp_path, *, attachments=None):
    entry = queue.enqueue_runtime_followup({
        "sessionId": "lane", "runtimeSessionId": "s", "chatId": "chat", "clientTurnId": "input",
        "message": MESSAGE, "attachments": attachments or [],
    })
    return AgentRuntimeMessageRequest(
        message=MESSAGE, session_id="s", clientTurnId="input", chatId="chat", projectRoot=str(tmp_path),
        followupLaneId="lane", followupQueueId=entry["queueId"], attachments=attachments or [],
    )


def submit(request):
    return asyncio.run(turns.app_agent_runtime_message(request))


def row(queue):
    return queue.list_runtime_followups(session_id="lane")[0]


def test_exception_before_sampling_preserves_retry_and_removes_unsampled_tail(desktop, tmp_path):
    gateway, model, queue = desktop(DONE)
    request = enqueue(queue, tmp_path)
    with patch.object(gateway.turns.runtime_planner, "begin_catalog_dispatch", side_effect=OSError("catalog offline")):
        with pytest.raises(OSError):
            submit(request)
    assert not model.requests
    assert row(queue)["status"] == "paused"
    assert submit(request)["plan"]["nextStep"] == "done"
    assert sum(item["role"] == "user" and item["content"] == MESSAGE for item in model.requests[0]["messages"]) == 1
    assert row(queue)["status"] == "acked"


@pytest.mark.parametrize("restart", [False, True])
def test_lost_ack_does_not_replay_completed_input(desktop, tmp_path, restart):
    gateway, model, queue = desktop(DONE, DONE)
    request = enqueue(queue, tmp_path)
    with (patch.object(gateway._runtime_followup_queue, "LEASE_SECONDS", 0),
          patch.object(queue, "ack_runtime_followup", side_effect=OSError("interrupted ack"))):
        assert submit(request)["plan"]["nextStep"] == "done"
    assert len(model.requests) == 1
    if restart:
        gateway.continuations.shutdown_runtime_continuations(5)
        gateway, model, queue = desktop(DONE)
    with pytest.raises(HTTPException) as rejected:
        submit(request)
    assert rejected.value.status_code == 409
    assert row(queue)["status"] == "acked"
    assert len(model.requests) == (0 if restart else 1)


def test_next_input_can_claim_after_recovering_the_previous_ack(desktop, tmp_path):
    _, model, queue = desktop(DONE, DONE)
    first = enqueue(queue, tmp_path)
    second = queue.enqueue_runtime_followup({
        "sessionId": "lane", "runtimeSessionId": "s", "chatId": "chat", "clientTurnId": "next", "message": "Next",
    })
    with patch.object(queue, "ack_runtime_followup", side_effect=OSError("interrupted ack")):
        assert submit(first)["plan"]["nextStep"] == "done"
    request = first.model_copy(update={"client_turn_id": "next", "message": "Next", "followup_queue_id": second["queueId"]})
    assert submit(request)["plan"]["nextStep"] == "done"
    assert len(model.requests) == 2
    assert [item["status"] for item in queue.list_runtime_followups(session_id="lane")] == ["acked", "acked"]


def test_expired_claim_cannot_displace_a_running_turn(desktop, tmp_path):
    def during_request(_):
        contenders.extend(queue.claim_runtime_followups(
            session_id="lane", owner_id="app:input", queue_id=request.followup_queue_id,
        ))
        return DONE

    contenders = []
    gateway, model, queue = desktop(during_request)
    request = enqueue(queue, tmp_path)
    with patch.object(gateway._runtime_followup_queue, "LEASE_SECONDS", 0):
        assert submit(request)["plan"]["nextStep"] == "done"
    assert not contenders
    assert row(queue)["status"] == "acked"
    assert len(model.requests) == 1


def test_abandoned_desktop_claim_can_be_cancelled_after_restart(desktop, tmp_path):
    first, _, queue = desktop()
    request = enqueue(queue, tmp_path)
    assert queue.claim_runtime_followups(session_id="lane", owner_id="app:input", queue_id=request.followup_queue_id)
    later = queue.enqueue_runtime_followup({"sessionId": "lane", "clientTurnId": "later", "message": "Later"})
    first.continuations.shutdown_runtime_continuations(5)
    _, _, restored = desktop()
    assert row(restored)["status"] == "paused"
    assert not restored.claim_runtime_followups(session_id="lane", owner_id="automatic")
    assert restored.cancel_runtime_followup(request.followup_queue_id, "lane")
    assert restored.claim_runtime_followups(session_id="lane", owner_id="next")[0]["queueId"] == later["queueId"]


@pytest.mark.parametrize("change", [{"chat_id": "other"}, {"session_id": "other"}, {"message": "Use the original outfit"}])
def test_mismatched_retry_keeps_the_original_paused(desktop, tmp_path, change):
    _, model, queue = desktop(DONE)
    request = enqueue(queue, tmp_path)
    claim, = queue.claim_runtime_followups(session_id="lane", owner_id="desk")
    queue.release_runtime_followup(request.followup_queue_id, "lane", claim["claimToken"])
    with pytest.raises(HTTPException) as conflict:
        submit(request.model_copy(update=change))
    assert conflict.value.status_code == 409
    assert (row(queue)["status"], row(queue)["message"]) == ("paused", MESSAGE)
    assert not model.requests


def test_queued_attachment_cannot_disappear_on_replay(desktop, tmp_path):
    gateway, _, queue = desktop()
    ref = {"id": "first", "name": "reference.txt", "type": "text/plain", "size": 5, "payloadKind": "text", "text": "hello"}
    request = enqueue(queue, tmp_path, attachments=[ref])
    gateway.turns.run_turn = Mock(return_value={"ok": True, "sessionId": "s", "plan": {"nextStep": "done"}})
    with pytest.raises(HTTPException):
        submit(request.model_copy(update={"attachments": []}))
    gateway.turns.run_turn.assert_not_called()
    assert row(queue)["status"] == "pending"
    submit(request.model_copy(update={"message": MESSAGE + "\n\nAttachments:\n- reference.txt"}))
    assert gateway.turns.run_turn.call_args.args[0]["attachments"][0]["text"] == "hello"
