from dataclasses import replace
import pytest

from package_install_workflow_service import PackageInstallWorkflowService


@pytest.fixture
def empty_project_service(tmp_path):
    from backend.host import composition as app

    project = tmp_path / "Empty Unity Project"
    for directory in ("Assets", "Packages", "ProjectSettings"):
        (project / directory).mkdir(parents=True)
    (project / "Packages/manifest.json").write_text('{"dependencies":{}}', encoding="utf-8")
    reads = []

    def detect(path, package_ids):
        reads.append(tuple(package_ids))
        return app.PACKAGE_DETECTION.detect(path, package_ids)

    def unavailable(_params):
        raise RuntimeError("Unity Core is unavailable; compile errors cannot be read")

    service = PackageInstallWorkflowService(replace(
        app.PACKAGE_INSTALL_WORKFLOWS._ports,
        selected_project_path=lambda: str(project),
        locate_managers=lambda: [],
        detect_package=detect,
        read_compile_errors=unavailable,
        redact_support=lambda value: value,
    ))
    return service, project, reads


def test_empty_project_reports_sdk_facts_without_requiring_avatar_packages(empty_project_service):
    service, _project, _reads = empty_project_service
    status = service.package_manager_status({})
    assert status["ok"] is True
    for package in ("com.vrchat.avatars", "com.vrchat.base"):
        assert status["packages"][package]["installed"] is False
    diagnosis = service.diagnose_install({})
    assert not any(item["code"] == "missing_package" for item in diagnosis["symptoms"])
    assert not any(item.get("tool") == "vrcforge_package_install_plan" for item in diagnosis["suggestedFixPlans"])


def test_missing_manager_reports_capabilities_without_prescribing_setup(empty_project_service):
    service, _, _ = empty_project_service
    args = {"packageId": "com.example.requested"}
    status = service.package_manager_status(args)
    assert not status["canRequestInstall"] and not status["installPolicy"]["managerPriority"]
    for allowed in (False, True):
        response = service.request_install({**args, "allowAgentManagedDownload": allowed})
        plan = response["installPlan"]
        assert response["status"] == "blocked" and not plan["canExecuteCommandInstall"]
        assert response["error"] == plan["message"] == "No supported package manager was detected."
        assert "afterSetupTool" not in plan["agentManagedDownload"]


@pytest.mark.parametrize("package_id", ["com.vrchat.avatars", "com.example.requested", "nadena.dev.modular-avatar"])
def test_requested_missing_package_explains_unavailable_core_with_exact_plan(empty_project_service, package_id):
    service, project, reads = empty_project_service
    result = service.diagnose_install({"packageId": package_id})
    missing = next(item for item in result["symptoms"] if item["code"] == "missing_package")
    assert missing["packageId"] == package_id
    plan = next(item for item in result["suggestedFixPlans"] if item.get("tool") == "vrcforge_package_install_plan")
    assert plan["arguments"] == {"projectPath": str(project), "packageId": package_id}
    assert "Unity Core is unavailable" in result["compileErrors"]["error"]
    assert any(item["code"] == "compile_reader_unavailable" for item in result["symptoms"])
    assert not any(item.get("tool") == "vrcforge_get_compile_errors" for item in result["suggestedFixPlans"])
    assert reads.count((package_id,)) == 1


def test_installed_requested_package_does_not_become_missing_because_core_is_down(empty_project_service):
    service, project, _reads = empty_project_service
    package = project / "Packages" / "com.vrchat.avatars"
    package.mkdir()
    (package / "package.json").write_text('{"name":"com.vrchat.avatars","version":"3.10.6"}', encoding="utf-8")
    result = service.diagnose_install({"packageId": "com.vrchat.avatars"})
    assert result["packageManager"]["packages"]["com.vrchat.avatars"]["installed"] is True
    assert not any(item["code"] == "missing_package" for item in result["symptoms"])


@pytest.mark.parametrize("declaring_file", ["Packages/manifest.json", "Packages/com.vrchat.base/package.json"])
def test_pending_upm_dependency_is_resolved_by_unity_across_package_tools(empty_project_service, declaring_file):
    service, project, _ = empty_project_service
    target = "com.example.registry-tool"
    manifest = project / declaring_file
    manifest.parent.mkdir(exist_ok=True)
    manifest.write_text('{"dependencies":{"com.example.registry-tool":"1.2.0"}}', encoding="utf-8")
    args = {"packageId": target}
    package = service.package_manager_status(args)["packages"][target]
    assert package["installed"] is None and package["resolution"] == "pending"
    assert package["declaredBy"] == declaring_file and package["requestedVersion"] == "1.2.0"
    plan = service.plan_install(args)
    assert plan["executionStrategy"] == "unity_package_manager"
    assert not plan["canCreateInstallRequest"] and not plan["canExecuteCommandInstall"]
    assert service.request_install(args)["errorCode"] == "unity_package_manager_required"
    diagnosis = service.diagnose_install(args)
    codes = {item["code"] for item in diagnosis["symptoms"]}
    assert "upm_resolution_pending" in codes
    assert not {"missing_package", "no_vpm_cli"} & codes
    assert not any(item.get("id") == "retry_vpm_install_request" for item in diagnosis["suggestedFixPlans"])
    (project / "Packages/packages-lock.json").write_text(
        '{"dependencies":{"com.example.registry-tool":{"version":"1.2.1","source":"registry"}}}', encoding="utf-8",
    )
    resolved = service.plan_install(args)
    assert resolved["compatibilityAction"] == "use_installed" and resolved["installedVersion"] == "1.2.1"


def test_missing_project_manifest_is_unknown_not_an_install_request(empty_project_service):
    service, project, _ = empty_project_service
    (project / "Packages/manifest.json").unlink()
    args = {"packageId": "com.example.unobserved"}
    assert service.plan_install(args)["compatibilityAction"] == "inspect_package_state"
    assert service.request_install(args)["status"] == "blocked"


def test_unlocked_vpm_declaration_can_still_be_installed(empty_project_service):
    service, project, _ = empty_project_service
    (project / "Packages/vpm-manifest.json").write_text('{"dependencies":{"com.example.vpm-tool":{"version":"1.0.0"}}}', encoding="utf-8")
    assert service.plan_install({"packageId": "com.example.vpm-tool"})["compatibilityAction"] == "install_missing"


def test_disabled_upm_lock_does_not_prove_an_indirect_package_is_present_or_missing(empty_project_service):
    service, project, _ = empty_project_service
    (project / "Packages/manifest.json").write_text('{"enableLockFile":false,"dependencies":{}}', encoding="utf-8")
    (project / "Packages/packages-lock.json").write_text('{"dependencies":{"com.example.old":{"version":"1.0.0"}}}', encoding="utf-8")
    for name in ("com.example.old", "com.example.other"):
        state = service.package_manager_status({"packageId": name})["packages"][name]
        assert state["installed"] is None and "disables" in state["warning"]


def test_locked_recovery_preserves_folder_owned_by_another_package(empty_project_service):
    service, project, _ = empty_project_service
    name = "com.example.locked"
    (project / "Packages/vpm-manifest.json").write_text('{"locked":{"com.example.locked":{"version":"1.0.0"}}}', encoding="utf-8")
    folder = project / "Packages" / name
    folder.mkdir()
    (folder / "package.json").write_text('{"name":"com.example.custom","version":"1.0.0"}', encoding="utf-8")
    plan = service.plan_install({"packageId": name})
    assert plan["compatibilityAction"] == "inspect_package_state" and not plan["canCreateInstallRequest"]
    assert "com.example.custom" in plan["packageState"]["readErrors"][0]["error"]


def test_shared_diagnosis_facts_survive_external_mcp_projection(empty_project_service, monkeypatch):
    from backend.host import composition as app
    from agent_mcp_2026 import Mcp2026Router, PROTOCOL_VERSION
    from external_mcp_tool_blocks import EXTERNAL_MCP_READ_TOOL_BLOCKS

    service, project, _reads = empty_project_service
    arguments = {"packageId": "com.vrchat.avatars"}
    name = "vrcforge_diagnose_package_install_errors"
    assert name in EXTERNAL_MCP_READ_TOOL_BLOCKS["project"]
    handler = app.AGENT_GATEWAY._tools[name].handler
    assert handler.__self__ is app.PACKAGE_INSTALL_WORKFLOWS
    monkeypatch.setattr(app.PACKAGE_INSTALL_WORKFLOWS, "_ports", service._ports)
    internal = handler(arguments)
    router = Mcp2026Router(
        lambda _params: [{"name": name}],
        lambda _name, params: handler(params),
    )
    response, status = router.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"_meta": {"io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
                             "io.modelcontextprotocol/clientCapabilities": {}},
                   "name": "vrcforge_diagnose_package_install_errors", "arguments": arguments},
    })
    assert status == 200
    external = response["result"]["structuredContent"]
    for key in ("symptoms", "suggestedFixPlans", "packageManager", "compileErrors"):
        assert external[key] == internal[key]
    assert any(item["code"] == "missing_package" for item in external["symptoms"])
    assert any(item.get("arguments", {}).get("projectPath") == str(project)
               for item in external["suggestedFixPlans"])


@pytest.mark.parametrize("relative", [
    "Packages/manifest.json", "Packages/vpm-manifest.json", "Packages/packages-lock.json",
    "Packages/com.vrchat.avatars/package.json", "Assets/UnknownAddon/package.json",
])
def test_unreadable_package_state_is_unknown_and_points_to_file_not_install(empty_project_service, relative):
    service, project, _reads = empty_project_service
    broken = project / relative
    broken.parent.mkdir(parents=True, exist_ok=True)
    broken.write_text('{"dependencies":', encoding="utf-8")
    result = service.diagnose_install({"packageId": "com.vrchat.avatars"})
    state = result["packageManager"]["packages"]["com.vrchat.avatars"]
    assert state["installed"] is None
    assert state["readErrors"][0]["path"] == str(broken)
    assert state["readErrors"][0]["error"]
    assert any(item["code"] == "package_state_unreadable" for item in result["symptoms"])
    assert not any(item["code"] == "missing_package" for item in result["symptoms"])
    assert not any(item.get("tool") in {"vrcforge_package_install_plan", "vrcforge_install_vpm_package"}
                   for item in result["suggestedFixPlans"])
    read = next(item for item in result["suggestedFixPlans"] if item.get("tool") == "vrcforge_read_text_file")
    assert read["arguments"] == {"projectPath": str(project), "path": str(broken)}
    plan = service.plan_install({"packageId": "com.vrchat.avatars"})
    assert plan["compatibilityAction"] == "inspect_package_state"
    assert plan["canCreateInstallRequest"] is False


def test_valid_package_evidence_survives_another_broken_manifest(empty_project_service):
    service, project, _reads = empty_project_service
    (project / "Packages/vpm-manifest.json").write_text("{broken", encoding="utf-8")
    (project / "Packages/packages-lock.json").write_text('{"dependencies":{"com.vrchat.avatars":{"version":"3.10.6"}}}', encoding="utf-8")
    result = service.diagnose_install({"packageId": "com.vrchat.avatars"})
    state = result["packageManager"]["packages"]["com.vrchat.avatars"]
    assert state["installed"] is True and state["version"] == "3.10.6"
    assert state["readErrors"]
    assert not any(item["code"] == "missing_package" for item in result["symptoms"])


def test_unrelated_invalid_package_does_not_block_confirmed_installed_target(empty_project_service):
    service, project, _reads = empty_project_service
    broken = project / "Assets/UnrelatedTool/package.json"
    broken.parent.mkdir()
    broken.write_text("{broken", encoding="utf-8")
    (project / "Packages/packages-lock.json").write_text('{"dependencies":{"com.example.target":{"version":"1.0.0"}}}', encoding="utf-8")
    plan = service.plan_install({"packageId": "com.example.target"})
    assert plan["packageState"]["readErrors"]
    assert plan["packageState"]["installed"] is True
    assert plan["compatibilityAction"] == "use_installed"
    result = service.request_install({"packageId": "com.example.target"})
    assert result["status"] == "use_installed"
    assert result["approvalCreated"] is False


@pytest.mark.parametrize("contents", ["[]", '{"dependencies":[]}'])
def test_invalid_json_shape_is_not_package_absence(empty_project_service, contents):
    service, project, _reads = empty_project_service
    (project / "Packages/manifest.json").write_text(contents, encoding="utf-8")
    result = service.diagnose_install({"packageId": "com.vrchat.avatars"})
    assert result["packageManager"]["packages"]["com.vrchat.avatars"]["installed"] is None
    assert not any(item["code"] == "missing_package" for item in result["symptoms"])
