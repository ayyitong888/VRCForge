from __future__ import annotations

from copy import deepcopy
import json
import os
from pathlib import Path

import pytest

from backend.tools.contracts import AgentGatewayError
from backend.approval.transactions import AgentApprovalTransactionService
from backend.host.gateway import AgentGateway
from tests.external_mcp_approval_support import review_external_proposal


TOOL = "vrcforge_checkpoint_choice_fixture"
QUOTE = "这次不用 checkpoints"


def fixture_gateway(tmp_path: Path, *, mode: str = "roslyn_full_auto", fail: bool = False, checkpoint: bool = True):
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = mode
    gateway.external_config.save_config(config)
    project = tmp_path / "Project"
    for name in ("Assets", "Packages", "ProjectSettings"):
        (project / name).mkdir(parents=True)
    target = project / "Assets" / "value.txt"
    target.write_text("before", encoding="utf-8")
    calls = []

    def write(arguments):
        calls.append(dict(arguments))
        staging = target.with_suffix(".pending")
        try:
            staging.write_text(str(arguments["value"]), encoding="utf-8")
            if fail:
                raise ValueError("fixture failure before atomic replace")
            os.replace(staging, target)
        finally:
            staging.unlink(missing_ok=True)
        return {"ok": True, "status": "applied", "schema": "vrcforge.fixture_write.v1",
                "mutationStarted": True, "mutationApplied": True, "committed": True,
                "verified": True, "readback": {"value": target.read_text(encoding="utf-8")}}

    gateway.approval_transactions.register_write_handler(
        TOOL, "Write one isolated fixture.", "medium", write,
        external_mcp_capability="fixture", pre_write_checkpoint_required=checkpoint,
    )
    gateway.external_catalog.register_external_mcp_unity_tool(TOOL, "avatar")
    return gateway, project, target, calls


def arguments(project, **extra):
    return {"projectPath": str(project), "value": "after", **extra}


def call(gateway, args, session="external:first"):
    with gateway.resources.resource_context(session):
        return gateway.external_tools.call_external_mcp_tool(TOOL, args)


def events(gateway):
    return [json.loads(line) for line in gateway.audit.path.read_text(encoding="utf-8").splitlines()]


def test_external_explicit_choice_writes_without_checkpoint_and_records_quote(tmp_path, monkeypatch):
    gateway, project, target, calls = fixture_gateway(tmp_path)
    monkeypatch.setattr(AgentApprovalTransactionService, "_create_pre_write_checkpoint",
                        lambda *_: pytest.fail("explicit user choice must omit checkpoint"))
    args = arguments(project, checkpointChoice={"mode": "skip", "quote": QUOTE})
    original = deepcopy(args)
    result = call(gateway, args)
    assert result["status"] == "done", result
    assert target.read_text(encoding="utf-8") == "after"
    assert calls == [arguments(project)]
    assert args == original
    assert result["checkpointSkipped"] is True
    assert result["sourceQuote"] == QUOTE
    assert result["rollbackAvailable"] is False
    assert "checkpoint" not in result
    skipped = [row for row in events(gateway) if row.get("event") == "external_mcp_checkpoint_skipped_by_user"]
    assert len(skipped) == 1
    assert skipped[0]["checkpointSkipped"] is True
    assert skipped[0]["sourceQuote"] == QUOTE
    assert skipped[0]["source"] == "external_user_instruction"
    assert skipped[0]["sessionId"] == "external:first"


@pytest.mark.parametrize("choice", [None, {}, True, {"mode": "skip"},
    {"mode": "skip", "quote": " "}, {"mode": "skip", "quote": QUOTE, "trusted": True}])
def test_external_choice_requires_explicit_nonempty_user_quote(tmp_path, choice):
    gateway, project, target, calls = fixture_gateway(tmp_path)
    result = call(gateway, arguments(project, checkpointChoice=choice))
    assert result["status"] == "not_executed"
    assert calls == []
    assert target.read_text(encoding="utf-8") == "before"


@pytest.mark.parametrize("field", ["skipCheckpoint", "skip_checkpoint", "checkpointUserPolicy", "checkpointSkipAuthority"])
def test_external_private_skip_flags_are_rejected(tmp_path, field):
    gateway, project, _, calls = fixture_gateway(tmp_path)
    result = call(gateway, arguments(project, **{field: True}))
    assert result["status"] == "not_executed"
    assert calls == []


def test_external_omitted_choice_still_requires_checkpoint(tmp_path, monkeypatch):
    gateway, project, target, calls = fixture_gateway(tmp_path)
    checkpoint_calls = []
    def unavailable(*_):
        checkpoint_calls.append(True)
        return {"ok": False, "error": "fixture checkpoint unavailable"}
    monkeypatch.setattr(AgentApprovalTransactionService, "_create_pre_write_checkpoint", unavailable)
    result = call(gateway, arguments(project))
    assert result["status"] == "not_executed"
    assert checkpoint_calls == [True]
    assert calls == []
    assert target.read_text(encoding="utf-8") == "before"
    assert "checkpointSkipped" not in result


def test_noncheckpointed_write_does_not_claim_checkpoint_was_skipped(tmp_path):
    gateway, project, _, _ = fixture_gateway(tmp_path, checkpoint=False)
    result = call(gateway, arguments(project, checkpointChoice={"mode": "skip", "quote": QUOTE}))
    assert result["status"] == "done", result
    assert "checkpointSkipped" not in result
    assert not any(row.get("event") == "external_mcp_checkpoint_skipped_by_user" for row in events(gateway))


def test_external_confirmation_shows_quote_rejects_other_session_and_consumes_once(tmp_path, monkeypatch):
    gateway, project, target, calls = fixture_gateway(tmp_path, mode="approval")
    monkeypatch.setattr(AgentApprovalTransactionService, "_create_pre_write_checkpoint",
                        lambda *_: pytest.fail("explicit user choice must omit checkpoint"))
    args = arguments(project, checkpointChoice={"mode": "skip", "quote": QUOTE})
    proposal = call(gateway, args)
    assert proposal["status"] == "awaiting_approval", proposal
    assert "No restore point" in proposal["message"] and QUOTE in proposal["message"]
    assert proposal["taskContext"]["checkpointUserPolicy"]["sourceQuote"] == QUOTE
    assert proposal["taskContext"]["checkpointUserPolicy"]["operationId"] == proposal["operationId"]
    assert proposal["rollbackAvailable"] is False
    confirmation = review_external_proposal(gateway, proposal)
    confirmed_args = {**args, "confirmation": confirmation}
    assert call(gateway, confirmed_args, "external:other")["status"] == "denied"
    assert calls == []
    assert call(gateway, confirmed_args)["status"] == "done"
    assert target.read_text(encoding="utf-8") == "after"
    assert call(gateway, confirmed_args)["status"] == "denied"
    assert len(calls) == 1


@pytest.mark.parametrize("change", ["session", "project", "operation"])
def test_external_prepared_skip_stays_bound_to_exact_write(tmp_path, change):
    gateway, project, _, calls = fixture_gateway(tmp_path)
    service = gateway.approval_transactions
    prepared = service.prepare_external_mcp_write(
        TOOL, arguments(project, checkpointChoice={"mode": "skip", "quote": QUOTE}),
        external_session_id="external:first")
    session = "external:first"
    if change == "session":
        session = "external:other"
    else:
        policy_key = {"project": "projectRoot", "operation": "operationId"}[change]
        prepared["checkpointUserPolicy"][policy_key] = "different"
    with pytest.raises(AgentGatewayError, match="does not match"):
        service.execute_prepared_external_mcp_write(prepared, external_session_id=session)
    assert calls == []


def test_external_skip_carries_one_operation_through_verified_file_write(tmp_path):
    gateway, project, target, calls = fixture_gateway(tmp_path)
    service = gateway.approval_transactions
    prepared = service.prepare_external_mcp_write(
        TOOL, arguments(project, checkpointChoice={"mode": "skip", "quote": QUOTE}),
        external_session_id="external:first",
    )
    operation = prepared["_externalOperationId"]
    assert prepared["checkpointUserPolicy"]["operationId"] == operation
    result = service.execute_prepared_external_mcp_write(prepared, external_session_id="external:first")
    assert result["operationId"] == operation
    assert result["checkpointSkipped"] is True
    assert target.read_text(encoding="utf-8") == "after" and len(calls) == 1


def test_skipping_retained_checkpoint_preserves_handler_atomic_failure(tmp_path, monkeypatch):
    gateway, project, target, calls = fixture_gateway(tmp_path, fail=True)
    monkeypatch.setattr(AgentApprovalTransactionService, "_create_pre_write_checkpoint",
                        lambda *_: pytest.fail("explicit user choice must omit checkpoint"))
    result = call(gateway, arguments(project, checkpointChoice={"mode": "skip", "quote": QUOTE}))
    assert result["status"] == "unknown"
    assert len(calls) == 1
    assert target.read_text(encoding="utf-8") == "before"
    assert not target.with_suffix(".pending").exists()
    assert result["checkpointSkipped"] is True
    assert result["sourceQuote"] == QUOTE
    assert any(row.get("event") == "external_mcp_write_failed" and row.get("checkpointSkipped") for row in events(gateway))


def test_session_switch_persists_until_explicit_require_and_new_session_defaults_on(tmp_path):
    gateway, project, target, calls = fixture_gateway(tmp_path)
    first = call(gateway, arguments(project, checkpointChoice={"mode": "skip", "quote": "Turn off checkpoints"}))
    assert first["checkpointSkipped"] is True
    second = call(gateway, arguments(project, value="second"))
    assert second["checkpointSkipped"] is True
    assert second["sourceQuote"] == "Turn off checkpoints"
    fresh = call(gateway, arguments(project, value="fresh"), "external:fresh")
    assert fresh["status"] == "done" and fresh.get("checkpoint"), fresh
    assert "checkpointSkipped" not in fresh
    enabled = call(gateway, arguments(project, checkpointChoice={"mode": "require", "quote": "Turn checkpoints back on"}))
    assert enabled["status"] == "done" and enabled.get("checkpoint"), enabled
    assert "checkpointSkipped" not in enabled
    later = call(gateway, arguments(project, value="later"))
    assert later["status"] == "done" and later.get("checkpoint"), later
    assert "checkpointSkipped" not in later
    assert target.read_text(encoding="utf-8") == "later"
    assert len(calls) == 5


def test_reenable_invalidates_pending_skip_confirmation(tmp_path):
    gateway, project, _, calls = fixture_gateway(tmp_path, mode="approval")
    off_args = arguments(project, checkpointChoice={"mode": "skip", "quote": "Disable checkpoints"})
    off = call(gateway, off_args)
    on = call(gateway, arguments(project, checkpointChoice={"mode": "require", "quote": "Enable checkpoints"}))
    assert on["status"] == "awaiting_approval"
    result = call(gateway, {**off_args, "confirmation": review_external_proposal(gateway, off)})
    assert result["status"] == "denied"
    assert "re-enabled" in str(result)
    assert calls == []


def test_external_wait_is_scoped_visible_and_revocable(tmp_path):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    gateway, project, target, calls = fixture_gateway(tmp_path, mode="approval", checkpoint=False)
    service = gateway.approval_transactions
    args = arguments(project)
    proposal = call(gateway, args)
    args["confirmation"] = review_external_proposal(gateway, proposal, "approve")
    yielded = threading.Event()
    assert service.try_acquire_background_project_read("memory-scan", str(project), yielded)
    with ThreadPoolExecutor(1) as pool:
        work = pool.submit(call, gateway, args)
        try:
            assert yielded.wait(3)
            [queued] = gateway.list_external_mcp_pending_confirmations()
            assert queued["waitingFor"] == ["memory-scan"]
            gateway.decide_external_mcp_confirmation(queued["id"], "reject", expected_project_root=str(project),
                                                     global_only=False)
            assert work.result(timeout=2)["status"] == "denied"
            assert calls == [] and target.read_text() == "before"
        finally:
            service.release_background_project_read("memory-scan", str(project))
