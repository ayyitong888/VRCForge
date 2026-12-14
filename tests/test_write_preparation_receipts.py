import pytest

from backend.host.gateway import AgentGateway
from backend.host.register_writes import bind_write_handler, register_tuning_writes
from backend.tools.contracts import AgentGatewayError
from unity_execution_plans_tuning import TUNING_EXECUTION_PLAN_TARGETS


@pytest.fixture
def gateway(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    service = gateway.approval_transactions
    targets = TUNING_EXECUTION_PLAN_TARGETS
    register = bind_write_handler(approvals=service, core_write_targets=targets)
    register_tuning_writes(register, pytest.fail, lambda request: {"ok": True, "dryRun": True, "itemCount": len(request.items)})
    return gateway


@pytest.mark.parametrize("external", [False, True])
@pytest.mark.parametrize("explicit", [False, True])
def test_parameter_preview(gateway, tmp_path, external, explicit):
    service = gateway.approval_transactions
    tool = "vrcforge_apply_parameter_optimization"
    args = {"projectPath": str(tmp_path), "avatarPath": "Avatar", "suggestions": [{"name": "Hat"}]}
    if explicit:
        args["dry_run"] = True
    if external:
        prepared = service.prepare_external_mcp_write(tool, args)
        assert not prepared["requiresUserConfirmation"]
        assert not prepared["approvedUnityExecutionPlan"]
        result = gateway._external_mcp_write_result(tool, service.execute_prepared_external_mcp_write(prepared))
    else:
        result = service._execute_write_request(tool, args, "test")
    assert result["status"] == "done"
    assert result["outcome"]["committed"] is False
    assert result["outcome"]["mutationStarted"] is False
    assert result["result"]["dryRun"] is True
    assert result["result"]["appliedCount"] == 0
    assert result["result"]["diff"] == [{"name": "Hat", "from": "Int", "to": "Bool"}]
    assert "Hat" in result["result"]["applyPayload"]
    assert not result.get("approvalId") and not result.get("checkpointId")


@pytest.mark.parametrize("external", [False, True])
@pytest.mark.parametrize("phase", ["request_preparer", "approved_execution_plan_builder", "manual_approval_resolver", "risk_level_resolver"])
@pytest.mark.parametrize("routed", [False, True])
def test_preparation_receipts(gateway, tmp_path, external, phase, routed):
    service = gateway.approval_transactions
    tool = "vrcforge_fixture_write"
    def reject(*args):
        if routed:
            raise AgentGatewayError("ambiguous", tool_routing_started=True, operation_kind="write")
        raise ValueError("ambiguous")
    service.register_write_handler(tool, "fixture", "high", pytest.fail,
        requires_approved_execution_context=True, **{phase: reject})
    args = {"projectPath": str(tmp_path), "dry_run": True}
    if external:
        with pytest.raises(AgentGatewayError) as caught:
            service.prepare_external_mcp_write(tool, args)
        facts = caught.value.external_error
        assert gateway._external_mcp_no_write_error(tool, "write_preparation", caught.value)["status"] == facts["status"]
    else:
        facts = service._execute_write_request(tool, args, "test")["result"]["errorDetails"]
    if routed:
        assert facts["status"] == "unknown"
        assert facts["toolRoutingStarted"] is True
        assert facts["mutationStarted"] is None and facts["committed"] is None
    else:
        assert facts["status"] == "not_executed"
        assert facts["toolRoutingStarted"] is facts["mutationStarted"] is facts["committed"] is False


@pytest.mark.parametrize("snake", [False, True])
def test_clothing_dry_run_prefers_snake_case(gateway, tmp_path, snake):
    from dashboard_api_models import ClothingApplyFxRequest

    args = {"avatarPath": "Avatar", "projectPath": str(tmp_path), "items": [{"name": "Hat"}],
            "dry_run": snake, "dryRun": not snake}
    assert ClothingApplyFxRequest(**args).dry_run is snake
    service = gateway.approval_transactions
    name = "vrcforge_apply_clothing_fx"
    internal = service._execute_write_request(name, dict(args), "test")
    prepared = service.prepare_external_mcp_write(name, args)
    assert prepared["arguments"]["dry_run"] is snake
    assert "dryRun" not in prepared["arguments"]
    if snake:
        assert internal["status"] == "done" and internal["result"]["dryRun"] is True
        assert not prepared["requiresUserConfirmation"] and not prepared["approvedUnityExecutionPlan"]
        preview = service.execute_prepared_external_mcp_write(prepared)
        assert preview["result"]["dryRun"] is True and preview["committed"] is False
        assert not gateway._approvals
    else:
        assert internal["status"] == "awaiting_approval"
        assert prepared["requiresUserConfirmation"]
        assert prepared["approvedUnityExecutionPlan"]["calls"] == [
            {"toolName": "vrc_apply_clothing_fx", "arguments": {"avatarPath": "Avatar", "items": args["items"]}}]
        assert gateway._approvals[internal["approvalId"]]["arguments"] == prepared["arguments"]


def test_parameter_camel_flag_alone_does_not_request_a_write(gateway, tmp_path):
    from dashboard_api_models import ParameterApplyOptimizationRequest

    args = {"avatarPath": "Avatar", "projectPath": str(tmp_path), "suggestions": [{"name": "Hat"}], "dryRun": False}
    assert ParameterApplyOptimizationRequest(**args).dry_run is True
    service = gateway.approval_transactions
    name = "vrcforge_apply_parameter_optimization"
    assert service._execute_write_request(name, args, "test")["result"]["dryRun"] is True
    prepared = service.prepare_external_mcp_write(name, args)
    assert prepared["authoritativePreviewOnly"] and not prepared["approvedUnityExecutionPlan"]
    assert not gateway._approvals


def test_preview_failure_stays_visible(gateway, tmp_path):
    service = gateway.approval_transactions
    register = bind_write_handler(approvals=service, core_write_targets=TUNING_EXECUTION_PLAN_TARGETS)
    register_tuning_writes(register, pytest.fail, lambda request: {"ok": False, "error": "Invalid selection"})
    args = {"avatarPath": "Avatar", "projectPath": str(tmp_path), "items": [{"name": "Hat"}]}
    name = "vrcforge_apply_clothing_fx"
    result = service._execute_write_request(name, args, "test")
    assert result["status"] == "not_executed"
    assert "Invalid selection" in result["error"]
    with pytest.raises(AgentGatewayError, match="Invalid selection"):
        service.prepare_external_mcp_write(name, args)


@pytest.mark.parametrize("external", [False, True])
def test_exact_write_needs_approval(gateway, tmp_path, external):
    service = gateway.approval_transactions
    args = {"projectPath": str(tmp_path), "avatarPath": "Avatar", "suggestions": [{"name": "Hat"}], "dry_run": False}
    name = "vrcforge_apply_parameter_optimization"
    if external:
        prepared = service.prepare_external_mcp_write(name, args)
        assert prepared["requiresUserConfirmation"]
        assert prepared["approvedUnityExecutionPlan"]["calls"] == [
            {"toolName": "vrc_apply_parameter_optimization",
             "arguments": {"avatarPath": "Avatar", "suggestions": args["suggestions"]}}]
    else:
        assert service._execute_write_request(name, args, "test")["status"] == "awaiting_approval"

@pytest.mark.parametrize("external", [False, True])
@pytest.mark.parametrize("source", ["receipt", "commit", "sent"])
def test_preparation_preserves_execution_evidence(gateway, tmp_path, external, source):
    service = gateway.approval_transactions
    tool = "vrcforge_fixture_write"

    def reject(args):
        if source == "commit":
            raise AgentGatewayError("interrupted", operation_kind="write", commit_state="partial")
        if source == "sent":
            raise AgentGatewayError("interrupted", operation_kind="write", details={"requestSent": True})
        error = AgentGatewayError("interrupted")
        error.raw_result = {"mutationStarted": True, "committed": True, "error": "readback failed"}
        raise error

    service.register_write_handler(tool, "fixture", "high", pytest.fail,
        requires_approved_execution_context=True, approved_execution_plan_builder=reject)
    args = {"projectPath": str(tmp_path)}
    if external:
        with pytest.raises(AgentGatewayError) as caught:
            service.prepare_external_mcp_write(tool, args)
        result = gateway._external_mcp_no_write_error(tool, "write_preparation", caught.value)
    else:
        result = service._execute_write_request(tool, args, "test")
    assert result["status"] == ("unknown" if source == "sent" else "partial")
    if source == "receipt":
        assert result["outcome"]["committed"] is True

@pytest.mark.parametrize("external", [False, True])
def test_unavailable_target_is_rejected_before_routing(gateway, external):
    service = gateway.approval_transactions
    with pytest.raises(AgentGatewayError) as caught:
        if external:
            service.prepare_external_mcp_write("missing", {})
        else:
            service.create_apply_request({"targetTool": "missing"})
    facts = caught.value.external_error
    assert facts["status"] == "not_executed"
    assert facts["toolRoutingStarted"] is facts["mutationStarted"] is facts["committed"] is False
