from __future__ import annotations

from types import SimpleNamespace

import pytest

from backend.tools.contracts import AgentGatewayError
from backend.host import composition as ds
from doctor_service import DoctorRule, DoctorService, DoctorServiceError
from tests.test_phase1_7_interrupted_recovery_settlement import _make_gateway


def test_agent_doctor_report_tool_returns_report_with_optional_project_scope(tmp_path, monkeypatch):
    gateway = _make_gateway(tmp_path)
    calls = []

    def fake_read_doctor(*, projectPath=None):
        calls.append(projectPath)
        return {"ok": True, "schema": "vrcforge.doctor.v1", "checks": [], "projectPath": projectPath}

    monkeypatch.setattr(ds, "AGENT_GATEWAY", gateway)
    monkeypatch.setattr(ds.DIAGNOSTICS, "read_agentic_app_doctor", fake_read_doctor)
    ds.register_agent_gateway_tools()

    tool = gateway._tools["vrcforge_doctor_report"]
    assert tool.write is False and tool.effect == "read"
    default_report = tool.handler({})
    scoped_report = tool.handler({"projectPath": str(tmp_path / "Avatar")})
    assert default_report["ok"] is True
    assert scoped_report["projectPath"] == str(tmp_path / "Avatar")
    assert calls == [None, str(tmp_path / "Avatar")]


def test_agent_doctor_safe_fix_tool_runs_safe_mode_and_respects_approval_modes(tmp_path, monkeypatch):
    gateway = _make_gateway(tmp_path)
    state = {"healthy": False}

    def detect(_ctx):
        return (
            {"status": "ok", "message": "Healthy"}
            if state["healthy"]
            else {"status": "warning", "message": "Needs safe fix"}
        )

    def repair(_ctx, mode, phases):
        assert mode == "safe"
        state["healthy"] = True
        phases.add("safe_repair", "ok", "Repaired safely.")
        return {"status": "repaired", "changed": True}

    service = DoctorService(lambda: {})
    service.register_rule(DoctorRule("checkpoint.backend", "Rollback", "Checkpoint backend", detect, repair))

    monkeypatch.setattr(ds, "AGENT_GATEWAY", gateway)
    monkeypatch.setattr(ds.DIAGNOSTICS, "doctor_service", lambda: service)
    ds.register_agent_gateway_tools()

    policy = gateway.approval_transactions._write_handler_rollback_policy(gateway._write_handlers["vrcforge_doctor_safe_fix"])
    assert policy["kind"] == "doctor_safe_repair"
    assert policy["preWriteCheckpointRequired"] is False

    with pytest.raises(AgentGatewayError) as missing_id:
        ds.DIAGNOSTICS.doctor_safe_fix_for_agent_sync({})
    assert missing_id.value.status_code == 400

    with pytest.raises(AgentGatewayError) as force_denied:
        ds.DIAGNOSTICS.doctor_safe_fix_for_agent_sync({"checkId": "checkpoint.backend", "mode": "force"})
    assert force_denied.value.status_code == 400

    with pytest.raises(AgentGatewayError) as readonly_check:
        ds.DIAGNOSTICS.doctor_safe_fix_for_agent_sync({"checkId": "security.bind_auth"})
    assert readonly_check.value.status_code == 409

    # In manual approval mode, requesting safe fix creates a pending approval first.
    config = gateway.external_config.ensure_config()
    config.execution_mode = "approval"
    gateway.external_config.save_config(config)
    pending = gateway.approval_transactions.create_apply_request(
        {
            "target_tool": "vrcforge_doctor_safe_fix",
            "arguments": {"checkId": "checkpoint.backend"},
            "reason": "Repair checkpoint backend",
        },
        internal_wrapper=True,
    )
    assert pending["status"] == "pending"
    assert state["healthy"] is False

    # In Full Permission mode, the Agent runs the bounded safe repair without manual click-through.
    config.execution_mode = "roslyn_full_auto"
    gateway.external_config.save_config(config)
    auto_req = gateway.approval_transactions.create_apply_request(
        {
            "target_tool": "vrcforge_doctor_safe_fix",
            "arguments": {"checkId": "checkpoint.backend"},
            "reason": "Repair checkpoint backend automatically",
        },
        internal_wrapper=True,
    )
    assert auto_req["status"] == "done"
    assert state["healthy"] is True
    assert auto_req["result"]["doctorStatus"] == "repaired"
    assert auto_req["outcome"]["readback"]["status"] == "repaired"
    assert gateway.checkpoint_recovery._active_apply_recoveries() == []
