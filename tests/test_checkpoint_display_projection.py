"""Desktop confirmation and checkpoint routes must leave the restore owner's evidence intact."""
from copy import deepcopy
from functools import partial
from threading import RLock
from unittest.mock import AsyncMock, Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from backend.application.checkpoints import request_restore_checkpoint
from backend.transport.http.checkpoints import build_router
from backend.unity.transaction_contract import NAME
from chat_display_projection import display_approval
from external_mcp_approval import ExternalMcpApproval


@pytest.fixture
def plan():
    return {"scope": {
        "memory": {"scene": {"digest": "scene-id", "dirty": False, "transformState": "host-only"}},
        "diff": [{"after": {"values": {"transformState": "user-edit"}}}],
    }}


def assert_visible_plan(plan):
    assert plan["scope"]["memory"]["scene"] == {"digest": "scene-id", "dirty": False}
    assert plan["scope"]["diff"][0]["after"]["values"]["transformState"] == "user-edit"


def test_external_confirmation_inbox_and_decision_keep_prepared_plan_private(plan):
    owner = ExternalMcpApproval()
    owner._lock = RLock()
    owner._external_mcp_write_confirmations = {}
    owner.audit = Mock()
    owner.approval_transactions = Mock()
    owner.approval_transactions.queued_external_approvals.return_value = []
    prepared = {"targetTool": NAME, "arguments": {"_authoring": plan}, "preview": plan}
    original = deepcopy(prepared)
    proposal = owner._propose_external_mcp_write(prepared)
    pending, = owner.list_external_mcp_pending_confirmations()
    rejected = owner.decide_external_mcp_confirmation(proposal["operationId"], "reject")
    for card in (pending, rejected["approval"]):
        assert_visible_plan(card["preview"])
        assert_visible_plan(card["arguments"]["_authoring"])
    assert owner._external_mcp_write_confirmations[proposal["operationId"]]["prepared"] == original


def test_checkpoint_http_filters_list_preview_and_restore_request_only_at_output(plan):
    checkpoint = {"id": "cp", "transactionOperation": plan}
    original = deepcopy(checkpoint)
    recovery = Mock()
    recovery.preview_restore_checkpoint.return_value = {"ok": True, "checkpoint": checkpoint}
    approval = Mock(side_effect=lambda params: {"approval": {"preview": params["preview"]}})
    request = partial(request_restore_checkpoint, checkpoint_recovery=recovery, create_apply_request=approval,
                      list_approvals=list, display_approval=display_approval, broadcast=AsyncMock())
    app = FastAPI()
    app.include_router(build_router(
        list_checkpoints=lambda params: {"checkpoints": [checkpoint]},
        preview_restore_checkpoint=recovery.preview_restore_checkpoint,
        request_restore_checkpoint=request,
    ))
    with TestClient(app) as client:
        listed = client.get("/api/app/checkpoints").json()["checkpoints"][0]
        preview = client.post("/api/app/checkpoints/cp/preview").json()
        proposed = client.post("/api/app/checkpoints/cp/restore").json()["approval"]["preview"]
    for visible in (listed, preview["checkpoint"], proposed["checkpoint"]):
        assert_visible_plan(visible["transactionOperation"])
    assert checkpoint == original == approval.call_args.args[0]["preview"]["checkpoint"]
