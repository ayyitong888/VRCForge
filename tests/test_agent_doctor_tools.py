from __future__ import annotations

from dataclasses import replace
import json

import pytest

from backend.agent.planner import RuntimePlannerService
from backend.diagnostics import doctor
from backend.host import composition as ds
from backend.tools.contracts import AgentGatewayError
from backend.tools.scoped_catalog import CatalogScope
from doctor_service import DoctorRule, DoctorService
from tests.test_dashboard_server import _TestRuntimePlannerDesktop
from tests.test_native_runtime_gateway import NativeModel, NativeTurn, call, finish, run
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


@pytest.mark.parametrize("project", [False, True])
def test_doctor_reports_findings_before_healthy_details_and_keeps_project_scope(tmp_path, monkeypatch, project):
    gateway = _make_gateway(tmp_path)
    calls = []
    checks = [
        doctor._doctor_check("backend.online", "Online", "ok", "Connected", "", "", {"detail": "healthy" * 4000}),
        doctor._doctor_check("unity.plugin", "Plugin", "unknown", "No project selected", "", ""),
        doctor._doctor_check("skills.registry", "Skills", "warning", "Invalid skill manifest", "", ""),
        doctor._doctor_check("checkpoint.backend", "Rollback", "error", "Backend unavailable", "", "Inspect the store",
                             {"detail": "retained for inspection"}, fixable=True),
    ]
    report = {"schema": "vrcforge.doctor.v1", "ok": False, "projectContentInspected": False,
              "summary": doctor._doctor_summary(checks), "checks": checks}

    def read(*, projectPath=None):
        calls.append(projectPath)
        if not projectPath:
            return report
        return {**report, "unityReadiness": {"components": {
            "unityMcpInstance": {"status": "ok", "message": "Unity instance is registered with MCP."},
            "unityMcpBridgeReachable": {"status": "ok"}, "vrcForgeUnityTools": {"status": "ok"},
        }}}

    def send(event, payload):
        assert event == "doctorUnityReadiness" and payload["projectPath"] == str(tmp_path)
        return ds.DIAGNOSTICS.sidebar.acknowledge({
            "requestId": payload["requestId"], "projectPath": payload["projectPath"], "panel": "collapsed",
            "previousNotice": "unavailable", "currentNotice": "none",
        })

    monkeypatch.setattr(ds, "AGENT_GATEWAY", gateway)
    monkeypatch.setattr(ds.DIAGNOSTICS, "read_agentic_app_doctor", read)
    monkeypatch.setattr(ds.DIAGNOSTICS.sidebar, "send", send)
    catalog, scope = ds.create_runtime_planner_catalog(), CatalogScope()
    blocks = replace(ds.INTERNAL_TOOL_BLOCKS, catalog=catalog, scope=scope, sessions=gateway.runtime_sessions,
                     skill_scope=gateway.turns.scope._runtime_skill_scope)
    monkeypatch.setattr(ds, "INTERNAL_TOOL_BLOCKS", blocks)
    ds.register_agent_gateway_tools()
    params = {"tools": [], "projectContextActive": project, "exposureLayer": "planning"}
    matches = blocks.load({**params, "query": "doctor"})["matches"]
    route = next(m["loadCall"] for m in matches if m["loadCall"]["tools"] == ["doctor_report"])
    def read_detail(request):
        receipt = next(m["content"] for m in request["messages"] if m.get("tool_call_id") == "report")
        item, = json.loads(receipt)["observations"]
        return call("detail", "read_tool_result", {"resultRef": item["handoffReceipt"]["resultRef"],
                                                   "jsonPointer": "/checks/3/howToFix", "offset": 0})

    model = NativeModel([call("load", "load_internal_tool_block", route), call("report", "doctor_report", {}),
                         read_detail, finish])
    gateway.bind_runtime_planner(RuntimePlannerService(
        catalog=catalog, catalog_scope=scope, desktop=_TestRuntimePlannerDesktop(gateway), model=model, turn=NativeTurn()))
    run(gateway, tmp_path, projectRoot=str(tmp_path) if project else "", message="看看 Doctor 有啥问题")
    assert calls == [str(tmp_path) if project else None] and not gateway._approvals
    receipt = next(m["content"] for m in model.requests[-1]["messages"] if m.get("tool_call_id") == "report")
    item, = json.loads(receipt)["observations"]
    assert item["outcome"]["status"] == "ok"
    text = item["observation"]
    assert text.index("Backend unavailable") < text.index("Invalid skill manifest") < text.index("No project selected")
    assert "healthyhealthy" not in text and "retained for inspection" not in text
    assert "checkpoint.backend" in text and "read_tool_result" in text and "/checks/3" in text
    detail = next(m["content"] for m in model.requests[-1]["messages"] if m.get("tool_call_id") == "detail")
    assert "Inspect the store" in detail
    assert report["ok"] is False
    if project:
        assert "unitySidebar" in text and "collapsed" in text and "previousNotice" in text
        assert "currentStatus" not in text
    else:
        assert "unitySidebar" not in text
    for query in ("诊断", "体检", "右边未连接"):
        assert route in [m["loadCall"] for m in blocks.load({**params, "query": query})["matches"]]


def test_doctor_collection_failure_is_not_a_successful_diagnosis(tmp_path, monkeypatch):
    gateway = _make_gateway(tmp_path)
    monkeypatch.setattr(ds, "AGENT_GATEWAY", gateway)
    ds.register_agent_gateway_tools()

    def unavailable(*args, **kwargs):
        raise RuntimeError("Cannot collect health data")

    monkeypatch.setattr(type(ds.DIAGNOSTICS.readiness_report), "build_app_doctor_report", unavailable)
    receipt = gateway.runtime_skills.execute("vrcforge_doctor_report", {}, "test")
    assert receipt["status"] == "failed"
    assert "Cannot collect health data" in receipt["summary"]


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
