from backend.context import assembly as context_assembly
from backend.context import observations
from backend.host import register_writes
from backend.workspace import connection
from backend.transport.http.skills import build_package_router
from backend.unity import checkpoint_footprint
from backend.unity import core_install, import_jobs
from types import SimpleNamespace
from dataclasses import replace
from unittest.mock import Mock
import json

import pytest
from backend.common.values import McpResult
from backend.host import composition as dashboard
from skill_packages import PackageDisabledError, PackageSecurityError
from backend.host.gateway import AgentGateway
from user_unity_tool_gateway import execution_plan, invoke_user_tool, list_user_tools
from approved_unity_execution import current_approved_unity_execution
from user_unity_tool_service import UserUnityToolService


def _verified_store():
    manifest = {"id": "user.test", "version": "1.0.0", "entrypoints": {"unityTools": "descriptor.json", "source": "Tool.cs"}}
    descriptor = {"schema": "vrcforge.user_unity_tools.v1", "tools": [{
        "toolId": "user.echo", "typeName": "Example.Tool", "source": "Tool.cs",
        "description": "when-to-use: test. when-NOT-to-use: production.", "inputSchema": {},
    }]}
    metadata = {"package_sha256": "digest", "lock_sha256": "lock", "manifest": manifest}
    payloads = {"manifest.json": json.dumps(manifest).encode(), "descriptor.json": json.dumps(descriptor).encode()}
    return SimpleNamespace(verified_installed_entrypoint_bytes=Mock(side_effect=lambda _package, relative: (metadata, payloads[relative])))


def test_install_registration_uses_application_store_and_requires_manual_approval(monkeypatch):
    package_store = object()
    factory = Mock(return_value=SimpleNamespace(prepare_installed=Mock(return_value={
        "installed": {"id": "user.test", "sha256": "digest"},
        "project": "project",
        "files": [{"target": {"targetRelativePath": "Assets/VRCForgeUserTools/user.test/Editor/Tool.cs"}, "sha256": "source-digest"}],
    })))
    monkeypatch.setattr(dashboard.SKILL_PACKAGES, "skill_package_service", lambda: package_store)
    monkeypatch.setattr(register_writes, "UserUnityToolService", factory)
    handler = dashboard.AGENT_GATEWAY._write_handlers["vrcforge_install_user_unity_tools"]
    args, preview = handler.request_preparer({"packageId": "user.test", "projectPath": "project", "preparedPlan": {"forged": True}}, None)
    factory.assert_called_once_with(
        package_store,
        core_tree_identity=core_install._unity_core_tree_identity,
        official_tool_names=factory.call_args.kwargs["official_tool_names"],
    )
    official_names = factory.call_args.kwargs["official_tool_names"]()
    assert "vrcforge_list_directory" in official_names
    assert "vrcforge_invoke_user_unity_tool" in official_names
    with dashboard.AGENT_GATEWAY._lock:
        monkeypatch.setitem(
            dashboard.AGENT_GATEWAY._tools,
            "vrcforge_future_official_tool",
            object(),
        )
    assert "vrcforge_future_official_tool" in factory.call_args.kwargs["official_tool_names"]()
    assert args["preparedPlan"].get("forged") is None
    assert preview["files"][0]["sha256"] == "source-digest"
    assert handler.manual_approval_resolver(args, preview)
    assert handler.pre_write_checkpoint_required is True
    assert handler.requires_approved_execution_context is True
    assert handler.approved_execution_plan_builder({**args, "resolvePackages": True}) == [
        ("vrc_refresh_asset_database", {"projectPath": "project", "resolvePackages": False, "packageResolveTimeoutSeconds": 120})
    ]
    assert handler.checkpoint_prepare_handler is checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync


def test_catalog_uses_compiled_core_state_and_current_governance():
    packages = _verified_store()
    service = UserUnityToolService(packages)
    core = Mock(return_value={"schema": "vrcforge.user-tools.v1", "tools": [{
        "packageId": "user.test", "packageDigest": "digest", "available": False,
        "status": "unavailable", "tools": [{"toolId": "user.test", "available": False, "reason": "pending_compile"}],
    }]})
    result = list_user_tools({"projectPath": "project"}, service, core)
    core.assert_called_once_with("vrc_list_user_tools", {})
    assert result["tools"][0]["available"] is False
    packages.verified_installed_entrypoint_bytes.side_effect = PackageSecurityError("disabled")
    core.return_value["tools"][0]["available"] = True
    result = list_user_tools({"projectPath": "project"}, service, core)
    assert result["tools"][0]["available"] is False
    assert "disabled" in result["tools"][0]["reasons"]


def test_unknown_package_filter_does_not_claim_the_project_catalog_is_empty():
    core = Mock(return_value={"schema": "vrcforge.user-tools.v1", "tools": [
        {"packageId": "user.test", "packageDigest": "digest", "available": True, "tools": []},
    ]})
    service = UserUnityToolService(_verified_store())
    result = list_user_tools({"projectPath": "project", "packageId": "project-scoped"}, service, core)
    assert result["count"] == 0
    assert result["tools"] == []
    assert result["totalPackageCount"] == 1
    assert result["packageIdFilter"] == "project-scoped"
    assert "Omit packageId" in result["summary"]
    observation = dashboard.AGENT_GATEWAY.turns.runtime_planner.projection.observe_result({
        "tool": "vrcforge_list_user_unity_tools", "status": "executed",
        "result": result, "outcome": {"status": "ok"},
    })["observation"]
    assert "0 of 1 project packages" in observation
    assert "project-scoped" in observation
    assert "Omit packageId" in observation
    unfiltered = list_user_tools({"projectPath": "project"}, service, core)
    assert unfiltered["count"] == unfiltered["totalPackageCount"] == 1
    assert unfiltered["packageIdFilter"] == ""
    matched = list_user_tools({"projectPath": "project", "packageId": "user.test"}, service, core)
    assert matched["count"] == 1
    assert matched["tools"][0]["packageId"] == "user.test"
    from unity_tool_schema_projection import canonical_unity_read_tool_input_schema
    schema = canonical_unity_read_tool_input_schema("vrcforge_list_user_unity_tools")
    assert "exact" in schema["properties"]["packageId"]["description"]


def test_package_enablement_owner_survives_model_observation_projection():
    packages = _verified_store()
    packages.verified_installed_entrypoint_bytes.side_effect = PackageDisabledError("disabled")
    core = Mock(return_value={"schema": "vrcforge.user-tools.v1", "tools": [{
        "packageId": "user.test", "packageDigest": "digest", "available": True,
        "enabled": True, "status": "ready",
        "tools": [{"toolId": "user.echo", "available": True, "reason": "ready"}],
    }]})
    result = list_user_tools({"projectPath": "project"}, UserUnityToolService(packages), core)
    step = {"tool": "vrcforge_list_user_unity_tools", "status": "executed",
            "result": result, "outcome": {"status": "ok"}}
    planner = dashboard.AGENT_GATEWAY.turns.runtime_planner
    for observation in (
        planner.projection.observe_result(step)["observation"],
        observations.llm_loop_step_observation(context_assembly.complete_model_information, planner.projection, step),
    ):
        data, _ = json.JSONDecoder().raw_decode(observation.split("structuredEvidence=", 1)[1])
        package = data["data"]["tools"][0]
        assert package["disabledBy"] == "vrcforge_package_store"
        assert package["enabled"] is False
        assert package["coreEnabled"] is True
        assert package["tools"][0]["coreReason"] == "ready"


def test_empty_catalog_exposes_real_disk_baseline_for_authoring(tmp_path):
    root = tmp_path / "Assets/VRCForge"
    root.mkdir(parents=True)
    source = root / "Official.cs"
    source.write_text("// original", encoding="utf-8")
    service = UserUnityToolService(_verified_store(), core_tree_identity=core_install._unity_core_tree_identity)
    core = Mock(return_value={"tools": []})
    first = list_user_tools({"projectPath": str(tmp_path)}, service, core)
    baseline = first["repairBaseline"]
    assert baseline == {
        "available": True, "scope": "disk_source_tree", "sourcePath": "Assets/VRCForge",
        "coreSourceTreeSha256": core_install._unity_core_tree_identity(root)["sha256"],
        "loadedImplementationVerified": False,
    }
    service.validate_repair_baseline([baseline], tmp_path)
    source.write_text("// changed implementation", encoding="utf-8")
    second = list_user_tools({"projectPath": str(tmp_path)}, service, core)
    assert second["repairBaseline"]["coreSourceTreeSha256"] != baseline["coreSourceTreeSha256"]
    with pytest.raises(ValueError, match="baseline mismatch"):
        service.validate_repair_baseline([baseline], tmp_path)


def test_unavailable_disk_baseline_does_not_hide_normal_catalog():
    identity = Mock(side_effect=OSError("source unreadable"))
    service = UserUnityToolService(_verified_store(), core_tree_identity=identity)
    core = Mock(return_value={"tools": [{"packageId": "user.test", "packageDigest": "digest", "available": True, "tools": []}]})
    result = list_user_tools({"projectPath": "project"}, service, core)
    assert result["tools"][0]["available"] is True
    assert result["repairBaseline"]["available"] is False
    assert "coreSourceTreeSha256" not in result["repairBaseline"]
    assert "unavailable" in result["repairBaseline"]["reason"]


def test_disabled_package_cannot_invoke_and_dispatch_plan_is_exact():
    packages = SimpleNamespace(verified_installed_entrypoint_bytes=Mock(side_effect=PackageSecurityError("disabled")))
    invoke = Mock()
    arguments = {"packageId": "user.test", "packageDigest": "digest", "toolId": "echo", "arguments": {"value": "hello"}, "projectPath": "project"}
    with pytest.raises(PackageSecurityError):
        invoke_user_tool(arguments, UserUnityToolService(packages), invoke)
    invoke.assert_not_called()
    assert execution_plan(arguments) == [("vrc_invoke_user_tool", {k: arguments[k] for k in ("packageId", "packageDigest", "toolId", "arguments")})]


def test_install_route_only_queues_supervised_write():
    queue = Mock(return_value={"ok": True, "status": "pending_approval"})
    router = build_package_router(dashboard.SKILL_PACKAGES, request_write=queue)
    install = next(route.endpoint for route in router.routes if route.name == "app_install_unity_user_tools")
    result = install("user.test", {"projectPath": "project", "packageId": "wrong"})
    assert result["status"] == "pending_approval"
    assert queue.call_args.args == ("vrcforge_install_user_unity_tools", {"projectPath": "project", "packageId": "user.test"})


@pytest.mark.parametrize("structured", [
    {"success": True, "message": "User tool completed.", "data": {"echo": "accepted"}},
    {"success": False, "code": "acceptance_failure", "error": "expected failure", "data": {"retryable": False}},
    {"success": True, "_mcp_status": "pending", "_mcp_poll_interval": 2.5, "data": {"jobId": "user-job"}},
])
def test_registered_user_tool_invocation_serializes_real_mcp_result_losslessly(monkeypatch, structured):
    package_store = _verified_store()
    monkeypatch.setattr(dashboard.SKILL_PACKAGES, "skill_package_service", lambda: package_store)
    envelope = {"structuredContent": structured, "isError": structured["success"] is False, "content": []}
    core_result = McpResult(exit_code=0, stdout="", stderr="", payload=envelope)
    core = Mock(return_value=core_result)
    monkeypatch.setattr(register_writes, "invoke_unity_mcp", core)
    monkeypatch.setattr(connection, "load_dashboard_settings", lambda _request, *, api_config: object())
    handler = dashboard.AGENT_GATEWAY._write_handlers["vrcforge_invoke_user_unity_tool"]
    result = handler.handler({"packageId": "user.test", "packageDigest": "digest", "toolId": "user.echo", "arguments": {}, "projectPath": "project"})
    persisted = json.loads(json.dumps(result))
    assert persisted == envelope
    assert core.call_args.args[1] == "vrc_invoke_user_tool"


@pytest.mark.parametrize("successful", [True, False])
def test_registered_user_tool_result_reaches_actual_internal_approval_outcome(tmp_path, monkeypatch, successful):
    gateway = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit")
    service = gateway.approval_transactions
    target = "vrcforge_invoke_user_unity_tool"
    gateway._write_handlers[target] = dashboard.AGENT_GATEWAY._write_handlers[target]
    package_store = _verified_store()
    structured = ({"success": True, "data": {
        "schema": "vrcforge.user_tool_asset_write.v1", "ok": True, "verified": True,
        "mutationStarted": True, "mutationApplied": True, "commitState": "committed",
        "readback": {"assetPath": "Assets/fixture.txt", "text": "persisted"},
    }} if successful else {"success": False, "code": "acceptance_failure", "error": "expected acceptance failure"})
    envelope = {"structuredContent": structured, "isError": not successful, "content": []}
    calls = []

    def invoke(_settings, tool, arguments, **_kwargs):
        plan = current_approved_unity_execution()
        assert plan is not None
        plan.claim(tool, arguments, tmp_path).complete()
        calls.append(tool)
        return McpResult(exit_code=0, stdout="", stderr="", payload=envelope)

    monkeypatch.setattr(dashboard.SKILL_PACKAGES, "skill_package_service", lambda: package_store)
    monkeypatch.setattr(connection, "load_dashboard_settings", lambda _request, *, api_config: object())
    monkeypatch.setattr(register_writes, "invoke_unity_mcp", invoke)
    monkeypatch.setattr(type(service), "_create_pre_write_checkpoint", lambda *_args: {
        "ok": True, "id": "user-result-checkpoint", "projectRoot": str(tmp_path),
    })
    request = service.create_apply_request({"targetTool": target, "arguments": {
        "projectPath": str(tmp_path), "packageId": "user.test", "packageDigest": "digest",
        "toolId": "user.echo", "arguments": {},
    }})
    service.approve(request["approval"]["id"])
    result = service.apply_approved({"approval_id": request["approval"]["id"]})
    json.dumps(result)
    assert calls == ["vrc_invoke_user_tool"]
    assert result["status"] == ("done" if successful else "unknown")
    assert result["outcome"]["status"] == result["status"]
    assert bool(result["outcome"].get("readbackEvidence")) is successful
    if not successful:
        assert "acceptance_failure" in json.dumps(result)
        assert "expected acceptance failure" in json.dumps(result)


def _installation_gateway(tmp_path, events):
    gateway = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "roslyn_full_auto"
    config.roslyn_risk_acknowledged = True
    gateway.external_config.save_config(config)
    target = "vrcforge_install_user_unity_tools"

    def installed(args):
        core_args = {"projectPath": args["projectPath"], "resolvePackages": False, "packageResolveTimeoutSeconds": 120}
        current_approved_unity_execution().claim("vrc_refresh_asset_database", core_args, args["projectPath"]).complete()
        events.append("handler")
        return {"ok": True, "status": "done", "pendingCompile": True, "committed": True, "commitState": "committed",
                "persistedReadback": True, "verified": True, "readback": {"verified": True, "scope": "user_tool_files"}}

    gateway._write_handlers[target] = replace(
        dashboard.AGENT_GATEWAY._write_handlers[target],
        request_preparer=lambda args, _: ({**args, "preparedPlan": {"project": args["projectPath"]}}, None),
        handler=installed,
    )
    project = tmp_path / "project"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True)
    return gateway.approval_transactions, target, {"projectPath": str(project), "packageId": "user.test"}


@pytest.mark.parametrize("channel", ["internal", "external"])
@pytest.mark.parametrize("full", [True, False])
def test_user_code_install_matches_full_or_step_approval(tmp_path, monkeypatch, channel, full):
    events = []
    service, target, args = _installation_gateway(tmp_path, events)
    if not full:
        config = service._ports.ensure_config()
        config.execution_mode = "approval"
        service._ports.save_config(config)
    auto_execute = Mock(return_value={"status": "executed"})
    monkeypatch.setattr(type(service), "_auto_execute_approval", auto_execute)
    if channel == "internal":
        result = service.create_apply_request({"targetTool": target, "arguments": args})
        assert result["status"] == ("executed" if full else "pending")
        if full:
            auto_execute.assert_called_once()
        else:
            assert result["approval"]["requiresExplicitApproval"] is True
            auto_execute.assert_not_called()
    else:
        prepared = service.prepare_external_mcp_write(target, args)
        assert prepared["requiresUserConfirmation"] is not full
        if not full:
            assert "Editor code" in prepared["confirmationReason"]
    assert events == []


@pytest.mark.parametrize("checkpoint_ok", [True, False])
def test_external_user_code_install_checkpoints_before_handler(tmp_path, monkeypatch, checkpoint_ok):
    events = []
    service, target, args = _installation_gateway(tmp_path, events)
    prepared = service.prepare_external_mcp_write(target, args)
    assert prepared["approvedUnityExecutionPlan"] is not None
    monkeypatch.setattr(
        type(service), "_create_pre_write_checkpoint",
        lambda *_args: events.append("checkpoint") or {
            "ok": checkpoint_ok, "id": "user-install-checkpoint", "projectRoot": args["projectPath"],
            "error": "checkpoint failed" if not checkpoint_ok else "",
        },
    )
    result = service.execute_prepared_external_mcp_write(prepared)
    assert events == (["checkpoint", "handler"] if checkpoint_ok else ["checkpoint"])
    assert result["status"] == ("done" if checkpoint_ok else "not_executed")
    if checkpoint_ok:
        assert result["result"]["readback"]["scope"] == "user_tool_files"
        assert result["result"]["pendingCompile"] is True


@pytest.mark.parametrize(("outcome", "expected_pending"), [
    ("passed", False), ("failed", False), ("pending", True), ("unknown", None), ("core_unavailable", None),
])
def test_install_dispatches_frozen_pure_refresh_after_persisting_verified_files(tmp_path, monkeypatch, outcome, expected_pending):
    from tests.test_user_unity_tool_service import _installed

    service, project = _installed(tmp_path)
    (project / "Packages").mkdir()
    (project / "ProjectSettings").mkdir()
    gateway = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "roslyn_full_auto"
    config.roslyn_risk_acknowledged = True
    gateway.external_config.save_config(config)
    name = "vrcforge_install_user_unity_tools"
    gateway._write_handlers[name] = replace(dashboard.AGENT_GATEWAY._write_handlers[name],
        checkpoint_prepare_handler=lambda _project, _args: {"ok": True})
    monkeypatch.setattr(dashboard.SKILL_PACKAGES, "skill_package_service", lambda: service.package_service)
    source = project / "Assets/VRCForgeUserTools/com.example.tool/Editor/Tool.cs"
    calls = []

    def refresh(request, *, wait_for_reload):
        assert source.is_file()
        assert wait_for_reload
        assert request == {"projectPath": str(project.resolve()), "resolvePackages": False}
        calls.append(request)
        if outcome == "core_unavailable":
            raise RuntimeError("Core unavailable")
        active = current_approved_unity_execution()
        active.claim("vrc_refresh_asset_database", {**request, "packageResolveTimeoutSeconds": 120}, project).complete()
        if outcome == "failed":
            return {"ok": False, "status": "failed", "error": {"code": "unity_compile_failed", "message": "Compilation failed."},
                    "verification": {"state": outcome, "compile": {"errors": [{"message": "CS1002"}]}}}
        if outcome == "pending":
            return {"ok": False, "status": "pending", "verification": {"state": outcome},
                    "nextAction": {"tool": "vrcforge_get_refresh_asset_database_status", "arguments": {"jobId": "refresh"}}}
        return {"ok": True, "status": "done", "verification": {"state": outcome}}

    monkeypatch.setattr(import_jobs, "refresh_asset_database_sync", refresh)
    result = gateway.approval_transactions.create_apply_request({"targetTool": name,
        "arguments": {"packageId": "com.example.tool", "projectPath": str(project)}})

    assert len(calls) == 1 and source.exists()
    assert result["status"] == ("done" if outcome == "passed" else "partial"), result
    projection = result["result"]
    assert projection["fileProjectionStatus"] == "done"
    assert projection["readback"]["verified"] is True
    assert projection["pendingCompile"] is expected_pending
    assert projection["catalogVerified"] is False
    assert projection["nextAction"]["tool"] == ("vrcforge_get_refresh_asset_database_status" if outcome == "pending" else "vrcforge_list_user_unity_tools")
    if outcome == "failed":
        assert projection["compilation"]["verification"]["compile"]["errors"] == [{"message": "CS1002"}]
        assert projection["error"]["code"] == "unity_compile_failed"
    if outcome == "core_unavailable":
        assert projection["compilation"]["error"]["message"] == "Core unavailable"
