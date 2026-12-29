"""A scene baseline stays with its approval, including across a public projection."""
import json
from copy import deepcopy

import pytest

from agent_tool_result_reader import bind_tool_result_context
from backend.application.approvals import public_approval_http_payload
from backend.context.assembly import ContextInputs, complete_model_information
from backend.external.catalog import external_mcp_visible_value
from backend.host.composition import AGENT_GATEWAY
from backend.tools.contracts import AgentGatewayError
from backend.unity import transaction
from backend.unity.transaction_contract import NAME, PREVIEW
from chat_display_projection import display_approval
from tests.test_agent_tool_result_reader import read, retained
from tests.test_unity_edit_transaction import MATERIAL


SCENE = {"dirty": False, "path": "Assets/Room.unity", "handle": 4, "digest": "digest"}
PRIVATE = "packed-quaternion-baseline"


@pytest.fixture
def preview():
    return {"ok": True, "scope": {
        "memory": {"scene": {**SCENE, "transformState": PRIVATE}},
        "diff": [{"after": {"values": {"transformState": "user field"}}}],
    }}


def test_pending_card_and_http_keep_the_plan_but_not_its_private_scene_rows(preview):
    plan = {"scope": preview["scope"], "preview": False}
    approval = {"targetTool": NAME, "status": "pending", "preview": preview,
                "arguments": {"_authoring": plan},
                "approvedUnityExecutionPlan": {"calls": [{"arguments": plan}]}}
    payload = {"approval": approval, "execution": {"checkpoint": {"transactionOperation": plan}}}
    original = deepcopy(payload)
    card = display_approval(approval)
    assert PRIVATE not in json.dumps(card)
    assert card["preview"]["scope"]["memory"]["scene"] == SCENE
    assert card["arguments"]["_authoring"]["scope"]["diff"] == original["approval"]["preview"]["scope"]["diff"]
    assert PRIVATE not in json.dumps(public_approval_http_payload(payload))
    assert payload == original


def test_public_preview_and_authoritative_prepare_are_distinct(monkeypatch, preview):
    monkeypatch.setattr(transaction.asset_previews, "_invoke_authoritative_unity_preview", lambda *_: preview)
    args = {"steps": [MATERIAL]}
    shown = AGENT_GATEWAY._tools[PREVIEW].invoke(args)
    assert shown["scope"]["memory"]["scene"] == SCENE
    assert shown["scope"]["diff"] == preview["scope"]["diff"]
    prepared, card = transaction.prepare(args, None)
    assert prepared["_authoring"]["scope"] == card["scope"]
    assert card["scope"]["memory"]["scene"]["transformState"] == PRIVATE


@pytest.mark.parametrize("wrapped", [False, True])
def test_failed_preview_does_not_stringify_recovery_rows(monkeypatch, preview, wrapped):
    failure = {**preview, "ok": False, "error": "stale target"}
    envelope = {"isError": True, "structuredContent": failure,
                "content": [{"type": "text", "text": json.dumps(failure)}]}
    monkeypatch.setattr(transaction.asset_previews, "_invoke_authoritative_unity_preview",
                        lambda *_: envelope if wrapped else failure)
    with pytest.raises(AgentGatewayError, match="stale target") as error:
        transaction.prepare({"steps": [MATERIAL]}, None)
    assert error.value.status_code == 409
    assert PRIVATE not in str(error.value)
    assert "digest" in str(error.value)


@pytest.mark.parametrize("tool,status", [(NAME, "failed"), (PREVIEW, "executed")])
def test_receipt_and_result_pages_hide_only_recovery_data(preview, tool, status):
    result = {"ok": status != "failed", "result": preview}
    step = {"tool": tool, "status": status, "result": result}
    for output in (complete_model_information(None, step), ContextInputs(None, None, "").observe_result(step),
                   external_mcp_visible_value(result)):
        text = json.dumps(output)
        assert PRIVATE not in text and "digest" in text and "user field" in text


def test_raw_result_pointer_cannot_recover_host_evidence(preview):
    step = retained({"result": preview}, tool=PREVIEW)
    with bind_tool_result_context("session", "turn", "project", [step]):
        parent = read(step, jsonPointer="/result/scope/memory/scene")
        assert PRIVATE not in json.dumps(parent) and "digest" in json.dumps(parent)
        page = read(step, jsonPointer="/result/scope/memory/scene/transformState")
        assert page["ok"] is False and PRIVATE not in json.dumps(page)
    assert preview["scope"]["memory"]["scene"]["transformState"] == PRIVATE
