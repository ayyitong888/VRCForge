"""Write plans must have one recovery boundary before any Core call can run."""
import pytest

from approved_unity_execution import build_approved_unity_execution_plan
from backend.tools.contracts import AgentGatewayError
from tests.test_external_mcp_apply_recovery import _gateway, _project


def _service(tmp_path, calls):
    service = _gateway(tmp_path).approval_transactions
    target = "vrcforge_test_prepared_write"

    def execute(_):
        pytest.fail("a plan without a recoverable boundary reached the first write")

    service.register_write_handler(
        target, "prepared operation", "medium", execute, requires_approved_execution_context=True,
        approved_execution_plan_builder=lambda _: calls)
    return service, target, {"projectRoot": str(_project(tmp_path))}


def _imports():
    return [("vrc_import_unitypackage", {"unityPackagePath": "one.unitypackage"}),
            ("vrc_refresh_assets", {}),
            ("vrc_import_unitypackage", {"unityPackagePath": "two.unitypackage"})]


@pytest.mark.parametrize("external", [False, True])
def test_multi_package_plan_is_refused_before_publishing_an_approval(tmp_path, external):
    service, name, args = _service(tmp_path, _imports())
    with pytest.raises(AgentGatewayError) as rejected:
        if external:
            service.prepare_external_mcp_write(name, args)
        else:
            service.create_apply_request({"target_tool": name, "arguments": args})
    assert "package" in str(rejected.value).lower()
    assert not service._ports.state.approvals


@pytest.mark.parametrize("external", [False, True])
def test_previously_approved_multi_package_plan_cannot_resume_without_a_group_baseline(tmp_path, external):
    calls = _imports()
    service, name, args = _service(tmp_path, calls)
    frozen = build_approved_unity_execution_plan(calls)
    writer = service._ports.state.write_handlers[name]
    # A saved approval predating the new policy is still readable for recovery.
    with pytest.raises(AgentGatewayError) as rejected:
        if external:
            service._call_external_mcp_write_handler(writer, name, "external", args, frozen)
        else:
            service._call_write_handler(writer, name, "approval", None, args, "", frozen, {}, {},
                                        checkpoint_required=False, plan_start_index=1)
    assert "package" in str(rejected.value).lower()
    assert rejected.value.external_error["mutationStarted"] is False


def test_one_package_with_refresh_still_gets_a_single_approval(tmp_path):
    calls = _imports()[:2]
    service, name, args = _service(tmp_path, calls)
    request = service.create_apply_request({"target_tool": name, "arguments": args,
                                            "requires_explicit_approval": True})
    assert request["approval"]["approvedUnityExecutionPlan"] == build_approved_unity_execution_plan(calls)
