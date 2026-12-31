from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from backend.application.external_agent import ExternalAgentConnections
from backend.external.connectors import ExternalConnectors
from backend.tools.contracts import AgentGatewayError
from backend.host.gateway import AgentGateway
from backend.approval.review import review_auto_approval
from tests.external_mcp_approval_support import review_external_proposal


@pytest.mark.parametrize(("initial", "selected"), [("auto", "roslyn_full_auto"), ("roslyn_full_auto", "approval")])
def test_gateway_settings_do_not_undo_a_concurrent_permission_choice(tmp_path, monkeypatch, initial, selected):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    permissions = gateway.approval_transactions
    permissions.update_permission_state(initial)
    store = gateway.external_config
    connections = ExternalAgentConnections(
        ExternalConnectors(store, gateway.skills), None, gateway.checkpoint_recovery, gateway.audit, None,
    )
    monkeypatch.setattr(connections, "external_agent_status_sync", lambda: {})
    read, resume = Event(), Event()
    load = store.ensure_config

    def pause_after_read():
        config = load()
        read.set()
        assert resume.wait(5)
        return config

    monkeypatch.setattr(store, "ensure_config", pause_after_read)
    with ThreadPoolExecutor(max_workers=1) as worker:
        update = worker.submit(connections.update_external_agent_gateway_sync, {"autoCheckpointsEnabled": False})
        try:
            assert read.wait(5)
            # Complete the permission change in the gap, if the gateway left one.
            if gateway._lock.acquire(blocking=False):
                gateway._lock.release()
            else:
                resume.set()
            saved = permissions.update_permission_state(selected)["permission"]
        finally:
            resume.set()
        update.result(timeout=5)

    persisted = load()
    assert persisted.execution_mode == saved["executionMode"] == selected
    assert persisted.auto_checkpoints_enabled is False


@pytest.mark.parametrize(("mode", "risk"), [
    ("approval", "low"), ("approval", "medium"),
    ("approval", "high"), ("approval", "critical"),
    ("auto", "low"), ("auto", "medium"), ("auto", "high"), ("auto", "critical"),
])
def test_prepared_automatic_write_cannot_keep_full_permission_after_downgrade(
    tmp_path: Path, mode: str, risk: str,
) -> None:
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "roslyn_full_auto"
    gateway.external_config.save_config(config)
    executed = []
    gateway.approval_transactions.register_write_handler(
        "vrcforge_permission_probe", "Check permission before applying.", risk,
        lambda arguments: executed.append(arguments) or {"ok": True},
    )
    prepared = gateway.approval_transactions.prepare_external_mcp_write(
        "vrcforge_permission_probe", {"value": 1},
    )
    assert prepared["requiresUserConfirmation"] is False
    gateway.approval_transactions.update_permission_state(mode)
    reloaded = AgentGateway(tmp_path / "config.json", tmp_path / "reload-audit")
    assert reloaded.approval_transactions.permission_state()["executionMode"] == mode

    with pytest.raises(AgentGatewayError, match="[Pp]ermission"):
        gateway.approval_transactions.execute_prepared_external_mcp_write(prepared)
    assert executed == []


@pytest.mark.parametrize("risk", ["low", "medium"])
@pytest.mark.parametrize("mode", ["approval", "auto"])
@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_external_write_obeys_per_action_approval_mode(tmp_path: Path, risk: str, mode: str, decision: str) -> None:
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = mode
    gateway.external_config.save_config(config)
    executed = []
    reviews = []
    gateway.approval_transactions.auto_approval_reviewer = lambda request: reviews.append(request) or "manual"
    gateway.approval_transactions.register_write_handler(
        "vrcforge_permission_probe", "Check per-action approval.", risk,
        lambda arguments: executed.append(arguments) or {"ok": True},
    )
    gateway.external_catalog.register_external_mcp_unity_tool("vrcforge_permission_probe", "avatar")
    assert gateway.approval_transactions.permission_state()["executionMode"] == mode
    if mode == "approval":
        assert gateway.approval_transactions.permission_state()["perActionApproval"] is True
    else:
        assert gateway.approval_transactions.permission_state()["autoApprove"] is True
    result = gateway.external_tools.call_external_mcp_tool("vrcforge_permission_probe", {"value": 1})
    assert result["status"] == "awaiting_approval"
    assert executed == []
    if mode == "auto":
        assert "independent approval reviewer" in result["reason"]
    confirmation = review_external_proposal(gateway, result, decision)
    resolved = gateway.external_tools.call_external_mcp_tool("vrcforge_permission_probe", {"value": 1, "confirmation": confirmation})
    assert resolved["status"] == ("pending" if decision == "approve" else "denied")
    assert executed == ([{"value": 1}] if decision == "approve" else [])
    assert len(reviews) == (1 if mode == "auto" else 0)


@pytest.mark.parametrize(("risk", "decision", "manual_reason", "mode_after_review", "expected"), [
    ("medium", "allow_auto", "", None, "pending"),
    ("high", "allow_auto", "", None, "awaiting_approval"),
    ("medium", "allow_auto", "Requires a manual decision for this exact tool.", None, "awaiting_approval"),
    ("low", "unavailable", "", None, "awaiting_approval"),
    ("medium", "allow_auto", "", "approval", "not_executed"),
    ("medium", "manual", "", "roslyn_full_auto", "not_executed"),
    ("medium", "allow_auto", "", "roslyn_full_auto", "not_executed"),
])
def test_external_auto_uses_only_the_app_review_for_eligible_writes(
    tmp_path, risk, decision, manual_reason, mode_after_review, expected,
):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "auto"
    gateway.external_config.save_config(config)
    name = "vrcforge_permission_probe"
    executed, reviewed = [], []
    gateway.approval_transactions.register_write_handler(
        name, "Check the App's approval mode.", risk,
        lambda args: executed.append(args) or {"ok": True},
        manual_approval_resolver=lambda _args, _preview: manual_reason,
    )
    gateway.external_catalog.register_external_mcp_unity_tool(name, "avatar")

    def app_review(request):
        assert executed == []
        reviewed.append(request)
        if mode_after_review:
            gateway.approval_transactions.update_permission_state(mode_after_review)
        return decision

    gateway.approval_transactions.auto_approval_reviewer = app_review
    result = gateway.external_tools.call_external_mcp_tool(name, {"value": 1})

    assert result["status"] == expected
    assert executed == ([{"value": 1}] if expected == "pending" else [])
    assert [record["arguments"] for record in reviewed] == ([] if risk == "high" or manual_reason else [{"value": 1}])
    if decision == "unavailable":
        assert "review this request manually" in result["reason"]
    if mode_after_review:
        assert "Permission changed after write preparation" in result["error"]


def test_external_auto_without_app_task_context_waits_for_manual_review(tmp_path: Path) -> None:
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "auto"
    gateway.external_config.save_config(config)
    name = "vrcforge_permission_probe"
    gateway.approval_transactions.register_write_handler(
        name, "Check the App's approval mode.", "low",
        lambda _args: pytest.fail("Pending request reached execution"),
    )
    gateway.external_catalog.register_external_mcp_unity_tool(name, "avatar")
    gateway.approval_transactions.auto_approval_reviewer = lambda record: review_auto_approval(
        record, lambda _prompt: pytest.fail("No App task context to review"),
    )

    result = gateway.external_tools.call_external_mcp_tool(name, {"value": 1})
    assert result["status"] == "awaiting_approval"


@pytest.mark.parametrize("mode", ["approval", "auto"])
@pytest.mark.parametrize("decision", [None, "approve", "reject"])
def test_external_confirmation_cannot_survive_switching_away_and_back(tmp_path, mode, decision):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    with gateway.external_config.edit_config() as config:
        config.enabled = True
        config.execution_mode = mode
    service = gateway.approval_transactions
    name = "vrcforge_permission_probe"
    service.register_write_handler(name, "Check pending decisions.", "high",
                                   lambda _: pytest.fail("Stale decision reached the handler"))
    gateway.external_catalog.register_external_mcp_unity_tool(name, "avatar")
    call = gateway.external_tools.call_external_mcp_tool
    proposal = call(name, {"value": 1})
    assert proposal["status"] == "awaiting_approval"
    service.update_permission_state(mode)
    assert gateway.owns_external_mcp_confirmation(proposal["operationId"])
    if decision:
        review_external_proposal(gateway, proposal, decision)
    service.update_permission_state("roslyn_full_auto", acknowledge_roslyn_risk=True)
    service.update_permission_state(mode)
    assert not gateway.list_external_mcp_pending_confirmations()
    result = call(name, {"value": 1, "confirmation": proposal["confirmation"]})
    assert result["reason"] == ("user_rejected" if decision == "reject" else "invalid_confirmation")
    assert result["mutationStarted"] is False and result["committed"] is False
