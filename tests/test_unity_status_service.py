from __future__ import annotations

from backend.unity import write_contract
from backend.workspace import readiness as workspace_readiness
import ast
import json
from pathlib import Path
from types import SimpleNamespace

from backend.workspace import projects as workspace_projects
from backend.workspace import selection as workspace_selection
from backend.host import composition
from backend.transport.errors import to_http_exception
import pytest
import unity_status_service
from unity_mcp_core_client import UnityMcpCoreError
from unity_mcp_tool_contract import CORE_CONTRACT_UNKNOWN_CAUSE, CORE_UPDATE_REQUIRED_CAUSE, TOOL_CONTRACT_VERSION
from unity_status_service import UnityStatusPorts, UnityStatusService


ROOT = Path(__file__).parents[1]
METHODS = {
    "readiness",
    "build_unity_tools_snapshot",
    "build_unity_status_snapshot",
    "build_vrcforge_mcp_core_unavailable_status",
    "build_vrcforge_mcp_core_status",
}


def make_service(
    *,
    selected_project: str = "",
    core_installed=lambda _project: True,
    dependency_preflight=None,
) -> UnityStatusService:
    return UnityStatusService(
        UnityStatusPorts(
            load_settings=lambda: SimpleNamespace(unity_mcp_timeout_seconds=10),
            selected_project_path=lambda: selected_project,
            normalize_path=lambda value: str(Path(value)).replace("\\", "/") if value else "",
            core_installed=core_installed,
            required_tools=("vrc_alpha", "vrc_beta"),
            dependency_preflight=dependency_preflight,
        )
    )


def test_missing_bridge_propagates_to_bootstrap_without_claiming_connected(monkeypatch, tmp_path):
    status = make_service(selected_project=str(tmp_path)).build_unity_status_snapshot()
    assert status["connected"] is False
    assert status["readiness"]["ready"] is False
    assert status["readiness"]["blockerCode"] == "unity_core_unavailable"
    monkeypatch.setattr(workspace_selection.DASHBOARD_STATE, "selected_project_path", str(tmp_path))
    monkeypatch.setattr(workspace_readiness, "CURRENT_UNITY_STATUS", status)
    monkeypatch.setattr(composition.WORKSPACE, "providers", SimpleNamespace(serialize_app_api_config=lambda: {}))
    monkeypatch.setattr(workspace_selection, "PROJECT_SNAPSHOT_SELECTION", SimpleNamespace(project_snapshot_payload=lambda **_: {}))
    monkeypatch.setattr(workspace_selection, "serialize_dashboard_state", lambda *_: {})
    monkeypatch.setattr(composition.WORKSPACE, "build_external_agent_connection_component", lambda: {"status": "unknown"})
    components = composition.WORKSPACE.build_bootstrap_app_health(agent_health={})["components"]
    assert components["vrcForgeUnityTools"]["message"] == "VRCForge Unity tools are not ready."
    assert components["unityMcpInstance"]["message"] == "Selected Unity project is not connected."
    assert components["unityMcpBridgeReachable"]["status"] == "warning"

    monkeypatch.setattr(workspace_selection.DASHBOARD_STATE, "selected_project_path", str(tmp_path / "other"))
    pending = composition.WORKSPACE.build_bootstrap_app_health(agent_health={})
    assert pending["unityStatus"] is None
    assert pending["components"]["vrcForgeUnityTools"]["status"] == "unknown"


def test_missing_project_dependencies_explain_a_failed_core_connection(monkeypatch, tmp_path):
    packages = tmp_path / "Packages"
    packages.mkdir()
    (packages / "manifest.json").write_text('{"dependencies": {}}', encoding="utf-8")
    calls = []

    def fake_core_installed(_project):
        calls.append("core_installed")
        return False

    class OfflineCoreClient:
        def __init__(self, *_args, **_kwargs):
            calls.append("connect")
            raise UnityMcpCoreError("Core is offline")

    monkeypatch.setattr(unity_status_service, "UnityMcpCoreClient", OfflineCoreClient)

    status = make_service(
        core_installed=fake_core_installed,
        dependency_preflight=lambda _project: {
            "ready": False,
            "status": "error",
            "blockerCode": "unity_vrchat_sdk_missing",
            "missing": ["vrchat_sdk", "newtonsoft"],
            "message": "Install the VRChat Avatar SDK and Unity Newtonsoft Json before connecting.",
        },
    ).build_unity_status_snapshot(
        SimpleNamespace(unity_mcp_timeout_seconds=5), tmp_path
    )

    assert calls == ["connect", "core_installed"]
    assert status["connected"] is False
    assert status["blockerCode"] == "unity_vrchat_sdk_missing"
    assert status["dependencyPreflight"]["missing"] == ["vrchat_sdk", "newtonsoft"]


def test_dashboard_unity_status_reports_missing_dependencies_for_offline_project(tmp_path):
    packages = tmp_path / "Packages"
    packages.mkdir()
    (packages / "manifest.json").write_text('{"dependencies": {}}', encoding="utf-8")

    status = composition.UNITY_STATUS.build_unity_status_snapshot(
        SimpleNamespace(unity_mcp_timeout_seconds=5), tmp_path
    )

    assert status["blockerCode"] == "unity_core_package_incomplete"
    assert status["dependencyPreflight"]["missing"] == []


def test_scoped_readiness_uses_connected_core_without_source_or_dependency_probes(monkeypatch, tmp_path):
    calls = []
    for folder in ("Assets", "Packages", "ProjectSettings"):
        (tmp_path / folder).mkdir()
    (tmp_path / "ProjectSettings" / "ProjectVersion.txt").touch()

    class FakeCoreClient:
        def __init__(self, *_args, **_kwargs):
            pass

        def core_info(self):
            calls.append("core_info")
            return {"coreVersion": "1.8.8", "toolContractVersion": TOOL_CONTRACT_VERSION}

    def unexpected_probe(_project):
        pytest.fail("Live Core already established project identity and package availability")

    monkeypatch.setattr(unity_status_service, "UnityMcpCoreClient", FakeCoreClient)
    monkeypatch.setattr(workspace_projects, "vrcforge_mcp_core_installed", unexpected_probe)
    monkeypatch.setattr(composition, "build_unity_dependency_preflight", unexpected_probe)
    components = composition.WORKSPACE.build_scoped_unity_readiness(tmp_path)["components"]

    assert calls == ["core_info"]
    assert components["vrcForgeUnityTools"]["status"] == "ok"
    assert components["mcpPackageConfigured"]["status"] == "ok"


def test_core_failure_promotes_dependency_blocker_when_core_files_are_present(monkeypatch, tmp_path):
    class FailingCoreClient:
        def __init__(self, *_args, **_kwargs):
            pass

        def core_info(self):
            raise UnityMcpCoreError("compile failed")

    monkeypatch.setattr(unity_status_service, "UnityMcpCoreClient", FailingCoreClient)
    status = make_service(
        dependency_preflight=lambda _project: {
            "ready": False,
            "status": "error",
            "blockerCode": "unity_newtonsoft_missing",
            "missing": ["newtonsoft"],
            "message": "Required package metadata was not detected: Unity Newtonsoft Json.",
        },
    ).build_unity_status_snapshot(
        SimpleNamespace(unity_mcp_timeout_seconds=5), tmp_path
    )

    assert status["connected"] is False
    assert status["blockerCode"] == "unity_newtonsoft_missing"
    assert status["readiness"]["blockerCode"] == "unity_newtonsoft_missing"
    assert status["causeCode"] == "unity_newtonsoft_missing"


def test_bootstrap_surfaces_dependency_blocker_instead_of_bridge_only_message(monkeypatch):
    monkeypatch.setattr(
        workspace_readiness,
        "CURRENT_UNITY_STATUS",
        {
            "connected": False,
            "executionReady": False,
            "blockerCode": "unity_vrchat_sdk_missing",
            "error": "Required package metadata was not detected: VRChat Avatar SDK, Unity Newtonsoft Json.",
            "readiness": {"ready": False, "blockerCode": "unity_vrchat_sdk_missing"},
            "dependencyPreflight": {
                "ready": False,
                "status": "error",
                "blockerCode": "unity_vrchat_sdk_missing",
                "missing": ["vrchat_sdk", "newtonsoft"],
                "message": "Required package metadata was not detected: VRChat Avatar SDK, Unity Newtonsoft Json.",
            },
            "tools": {},
        },
    )
    monkeypatch.setattr(composition.WORKSPACE, "providers", SimpleNamespace(serialize_app_api_config=lambda: {}))
    monkeypatch.setattr(workspace_selection, "PROJECT_SNAPSHOT_SELECTION", SimpleNamespace(project_snapshot_payload=lambda **_: {}))
    monkeypatch.setattr(workspace_selection, "serialize_dashboard_state", lambda *_: {})
    monkeypatch.setattr(composition.WORKSPACE, "build_external_agent_connection_component", lambda: {"status": "unknown"})

    components = composition.WORKSPACE.build_bootstrap_app_health(agent_health={})["components"]

    assert components["unityMcpBridgeReachable"]["status"] == "error"
    assert "VRChat Avatar SDK" in components["unityMcpBridgeReachable"]["message"]
    assert components["vrcForgeUnityTools"]["detail"]["dependencyPreflight"]["blockerCode"] == "unity_vrchat_sdk_missing"


def test_dependency_preflight_does_not_call_missing_package_metadata_missing(tmp_path):
    project = tmp_path / "Project"
    (project / "Packages").mkdir(parents=True)

    result = composition.build_unity_dependency_preflight(project)

    assert result["status"] == "unknown"
    assert result["ready"] is None
    assert result["blockerCode"] == ""
    assert result["missing"] == []
    assert result["unknown"] == ["base", "vrchat_sdk", "worlds", "newtonsoft", "udonSharp", "clientSim"]


def test_dependency_preflight_does_not_call_unreadable_manifest_missing(tmp_path):
    project = tmp_path / "Project"
    packages = project / "Packages"
    packages.mkdir(parents=True)
    (packages / "manifest.json").write_text("{broken", encoding="utf-8")

    result = composition.build_unity_dependency_preflight(project)

    assert result["status"] == "unknown"
    assert result["missing"] == []
    assert result["unknown"] == ["base", "vrchat_sdk", "worlds", "newtonsoft", "udonSharp", "clientSim"]


def test_dependency_preflight_reports_known_missing_packages_and_dashboard_message(tmp_path):
    project = tmp_path / "Project"
    packages = project / "Packages"
    packages.mkdir(parents=True)
    (packages / "manifest.json").write_text('{"dependencies": {"com.unity.ugui": "1.0.0"}}', encoding="utf-8")

    result = composition.build_unity_dependency_preflight(project)

    assert result["status"] == "ok"
    assert result["ready"] is True
    assert result["blockerCode"] == ""
    assert result["missing"] == []
    assert result["checks"]["vrchatSdk"]["status"] == "missing"
    assert result["checks"]["newtonsoft"]["status"] == "missing"


def test_dependency_preflight_allows_private_json_when_sdk_is_present(tmp_path):
    project = tmp_path / "Project"
    packages = project / "Packages"
    packages.mkdir(parents=True)
    (packages / "packages-lock.json").write_text(
        '{"dependencies": {"com.vrchat.avatars": {"version":"3.7.0"}, "com.vrchat.base": {"version":"3.7.0"}}}',
        encoding="utf-8",
    )

    result = composition.build_unity_dependency_preflight(project)

    assert result["blockerCode"] == ""
    assert result["missing"] == []
    assert result["checks"]["vrchatSdk"]["status"] == "installed"


def test_dependency_preflight_requires_base_with_avatar_sdk_before_ready(tmp_path):
    project = tmp_path / "Project"
    packages = project / "Packages"
    packages.mkdir(parents=True)
    manifest = {
        "dependencies": {
            "com.vrchat.avatars": {"version": "3.7.0"},
            "com.unity.nuget.newtonsoft-json": {"version": "3.0.2"},
        }
    }
    manifest_path = packages / "packages-lock.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    before = composition.build_unity_dependency_preflight(project)
    assert before["status"] == "ok"
    assert before["ready"] is True
    assert before["blockerCode"] == ""
    assert before["missing"] == []
    assert before["checks"]["vrchatSdk"]["installed"] is False

    manifest["dependencies"]["com.vrchat.base"] = {"version": "3.7.0"}
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    after = composition.build_unity_dependency_preflight(project)
    assert after["status"] == "ok"
    assert after["ready"] is True
    assert after["blockerCode"] == ""
    assert after["missing"] == []
    assert after["checks"]["vrchatSdk"]["installed"] is True


def test_dependency_preflight_reports_optional_avatar_when_only_base_sdk_is_present(tmp_path):
    project = tmp_path / "Project"
    packages = project / "Packages"
    packages.mkdir(parents=True)
    manifest = {
        "dependencies": {
            "com.vrchat.base": {"version": "3.7.0"},
            "com.unity.nuget.newtonsoft-json": {"version": "3.0.2"},
        }
    }
    manifest_path = packages / "packages-lock.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    result = composition.build_unity_dependency_preflight(project)
    assert result["status"] == "ok"
    assert result["ready"] is True
    assert result["blockerCode"] == ""
    assert result["checks"]["vrchatSdk"]["status"] == "missing"

    manifest["dependencies"]["com.vrchat.avatars"] = {"version": "3.7.0"}
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    recovered = composition.build_unity_dependency_preflight(project)
    assert recovered["status"] == "ok"
    assert recovered["ready"] is True
    assert recovered["checks"]["vrchatSdk"]["status"] == "installed"


def test_core_inventory_is_diagnostic_not_an_agent_callable_catalog(monkeypatch, tmp_path):
    names = ["vrc_create_gameobject", *[f"vrc_diagnostic_{index}" for index in range(96)]]

    class FakeCoreClient:
        def __init__(self, *_args, **_kwargs):
            pass

        def list_tools(self, *, exposure_layer):
            assert exposure_layer == "execution"
            return [{"name": name} for name in names]

    monkeypatch.setattr(unity_status_service, "UnityMcpCoreClient", FakeCoreClient)
    monkeypatch.setattr(UnityStatusService, "build_unity_status_snapshot", lambda *_args: {
        "connected": True, "projectPath": str(tmp_path), "tools": {"ok": True},
    })
    result = make_service().build_unity_tools_snapshot()
    assert result["vrcForgeToolNames"] == names
    assert result["toolNameNamespace"] == "unity_core"
    assert result["agentCallable"] is False
    observation = composition.RUNTIME_PLANNER.projection.observe_result({
        "tool": "vrcforge_unity_tools", "kind": "skill", "status": "executed", "result": result,
    })
    assert '"toolNameNamespace":"unity_core"' in observation["observation"]
    assert '"agentCallable":false' in observation["observation"]


def test_unity_status_service_has_explicit_read_only_ports_and_no_root_facades() -> None:
    service_source = (ROOT / "unity_status_service.py").read_text(encoding="utf-8")
    dashboard_source = (ROOT / "backend/host/composition.py").read_text(encoding="utf-8")
    service = next(node for node in ast.parse(service_source).body if isinstance(node, ast.ClassDef) and node.name == "UnityStatusService")
    implementation_names = {node.name for node in service.body if isinstance(node, ast.FunctionDef) and node.name != "__init__"}
    assert implementation_names == METHODS
    assert "dashboard_server import" not in service_source
    assert "sys.modules" not in service_source
    assert "_host" not in service_source
    assert "__getattr__" not in service_source
    assert UnityStatusService.__slots__ == ("_ports",)
    assert "Thread(" not in service_source
    assert "Lock(" not in service_source

    tree = ast.parse(dashboard_source)
    assert not any(
        isinstance(node, ast.FunctionDef) and node.name in METHODS
        for node in tree.body
    )
    assert not any(
        (
            isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "_UNITY_STATUS"
                for target in node.targets
            )
        )
        or (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "_UNITY_STATUS"
        )
        for node in tree.body
    )
    assert "STOPGAP: Migration-only owner for the three root compatibility facades below." not in dashboard_source


def test_unity_status_service_projects_existing_core_schema_with_fake_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[tuple[Path, int]] = []

    class FakeCoreClient:
        def __init__(self, project_root: Path, *, timeout_seconds: int) -> None:
            self.project_root = project_root
            self.timeout_seconds = timeout_seconds

        def core_info(self) -> dict[str, str]:
            calls.append((self.project_root, self.timeout_seconds))
            return {
                "schema": "vrcforge.core_info.v1",
                "coreIdentity": "vrcforge.unity-core",
                "coreVersion": "1.7.10",
                "toolContractVersion": TOOL_CONTRACT_VERSION,
                "instanceId": "instance-a",
                "projectId": "project-a",
            }

    monkeypatch.setattr(unity_status_service, "UnityMcpCoreClient", FakeCoreClient)
    project = tmp_path / "Project"
    status = make_service().build_unity_status_snapshot(
        SimpleNamespace(unity_mcp_timeout_seconds=99),
        project,
    )

    assert calls == [(project, 10)]
    assert status == {
        "connected": True,
        "executionReady": True,
        "blockerCode": "",
        "mcpServerReachable": True,
        "unityInstanceRegistered": True,
        "selectedInstanceMatched": True,
        "host": "127.0.0.1",
        "port": 0,
        "instance": "project-scoped",
        "projectPath": str(project).replace("\\", "/"),
        "activeInstance": {
            "projectPath": str(project.resolve()),
            "transport": "vrcforge-mcp-core",
            "cliSelectorStable": True,
            "cliInstanceId": "project-scoped",
        },
        "instances": [{
            "projectPath": str(project.resolve()),
            "transport": "vrcforge-mcp-core",
            "cliSelectorStable": True,
            "cliInstanceId": "project-scoped",
        }],
        "activeInstanceCount": 1,
        "tools": {
            "ok": True,
            "reachable": True,
            "connected": True,
            "host": "127.0.0.1",
            "port": 0,
            "instance": "project-scoped",
            "totalTools": 0,
            "defaultToolsCount": 0,
            "vrcForgeToolsCount": 0,
            "toolNames": [],
            "vrcForgeToolNames": [],
            "missingRequiredVrcForgeTools": [],
            "inspectionMode": "core_version_only",
            "inspectionSkipped": True,
            "onlyDefaultTools": False,
            "output": "",
            "parsed": None,
            "error": "",
        },
        "mcpHealth": {
            "ok": True,
            "protocolVersion": "2026-07-28",
            "transport": "vrcforge-mcp-core",
            "version": "1.7.10",
        },
        "unityMcpPackageVersion": "vrcforge-core-2026-07-28",
        "coreVersion": "1.7.10",
        "toolContractVersion": TOOL_CONTRACT_VERSION,
        "coreVersionMatched": "1.7.10" == unity_status_service.PRODUCT_VERSION,
        "vrcForgeToolsRegistered": True,
        "missingRequiredVrcForgeTools": [],
        "readiness": {
            "ready": True,
            "blockerCode": "",
            "inspectionMode": "core_version_only",
            "inspectionSkipped": True,
        },
        "output": "",
        "parsed": None,
        "error": "",
    }


def test_unity_status_binds_core_version_without_listing_tools(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: list[tuple[str, Path, int]] = []

    class FakeCoreClient:
        def __init__(self, project_root: Path, *, timeout_seconds: int) -> None:
            self.project_root = project_root
            self.timeout_seconds = timeout_seconds

        def core_info(self) -> dict[str, object]:
            calls.append(("core_info", self.project_root, self.timeout_seconds))
            return {
                "schema": "vrcforge.core_info.v1",
                "coreIdentity": "vrcforge.unity-core",
                "coreVersion": "1.7.10",
                "toolContractVersion": TOOL_CONTRACT_VERSION,
                "instanceId": "instance-version-only",
                "projectId": "project-version-only",
            }

        def list_tools(self, *, exposure_layer: str) -> list[dict[str, str]]:
            raise AssertionError(f"connection status must not inspect tools ({exposure_layer})")

    monkeypatch.setattr(unity_status_service, "UnityMcpCoreClient", FakeCoreClient)
    project = tmp_path / "Project"
    status = make_service().build_unity_status_snapshot(
        SimpleNamespace(unity_mcp_timeout_seconds=8),
        project,
    )

    assert calls == [("core_info", project, 8)]
    assert status["connected"] is True
    assert status["executionReady"] is True
    assert status["coreVersion"] == "1.7.10"
    assert status["coreVersionMatched"] is ("1.7.10" == unity_status_service.PRODUCT_VERSION)
    assert status["tools"]["inspectionMode"] == "core_version_only"
    assert status["tools"]["inspectionSkipped"] is True
    assert status["missingRequiredVrcForgeTools"] == []


def test_old_tool_contract_offers_existing_project_upgrade_without_listing_tools(monkeypatch, tmp_path):
    class OldCoreClient:
        def __init__(self, *_args, **_kwargs):
            pass

        def core_info(self):
            return {"coreVersion": unity_status_service.PRODUCT_VERSION, "toolContractVersion": "198", "toolCount": 109}

        def list_tools(self, **_kwargs):
            pytest.fail("An outdated contract must not be diagnosed by enumerating tools")

    monkeypatch.setattr(unity_status_service, "UnityMcpCoreClient", OldCoreClient)
    service = make_service(selected_project=str(tmp_path))
    status = service.build_unity_status_snapshot()
    tools = service.build_unity_tools_snapshot()
    action = {"tool": "unity_install_unity_core", "arguments": {"projectPath": tmp_path.as_posix()}}

    assert status["connected"] is True
    assert status["readiness"]["ready"] is False
    assert status["readiness"]["blockerCode"] == "unity_core_version_mismatch"
    assert status["readiness"]["versionMismatch"]["toolContractVersion"] == "198"
    assert status["readiness"]["versionMismatch"]["requiredToolContractVersion"] == TOOL_CONTRACT_VERSION
    assert not tools["ok"] and tools["inspectionSkipped"]
    for receipt in (status, tools):
        assert receipt["causeCode"] == CORE_UPDATE_REQUIRED_CAUSE
        assert receipt["error"] == "这是破坏性升级。请同步更新 Unity 插件，导入与当前 App 配套的 VRCForge.unitypackage。"
        assert receipt["nextAction"] == action
        assert receipt["missingRequiredVrcForgeTools"] == []


@pytest.mark.parametrize("missing", [[], ["vrc_beta"]])
def test_current_tool_inventory_reports_only_genuinely_missing_tools(monkeypatch, tmp_path, missing):
    class CurrentCoreClient:
        def __init__(self, *_args, **_kwargs):
            pass

        def core_info(self):
            return {"coreVersion": unity_status_service.PRODUCT_VERSION, "toolContractVersion": TOOL_CONTRACT_VERSION}

        def list_tools(self, *, exposure_layer):
            assert exposure_layer == "execution"
            return [{"name": name} for name in ("vrc_alpha", "vrc_beta") if name not in missing]

    monkeypatch.setattr(unity_status_service, "UnityMcpCoreClient", CurrentCoreClient)
    tools = make_service(selected_project=str(tmp_path)).build_unity_tools_snapshot()
    assert tools["ok"] is (not missing)
    assert tools["missingRequiredVrcForgeTools"] == missing
    assert tools["error"] == ("Missing required VRCForge Unity tools: vrc_beta" if missing else "")
    assert "nextAction" not in tools


def test_unity_status_blocks_execution_when_core_reports_compile_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class FakeCoreClient:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def core_info(self) -> dict[str, object]:
            return {
                "schema": "vrcforge.core_info.v1",
                "coreIdentity": "vrcforge.unity-core",
                "coreVersion": "1.8.0",
                "compileSnapshot": {
                    "isCompiling": False,
                    "captureComplete": True,
                    "hasErrors": True,
                    "hasWarnings": True,
                    "errorCount": 1,
                    "warningCount": 3,
                    "source": "compilation_pipeline",
                    "capturedAt": "2026-09-23T21:57:41.4491432Z",
                },
            }

    monkeypatch.setattr(unity_status_service, "UnityMcpCoreClient", FakeCoreClient)
    status = make_service().build_unity_status_snapshot(
        SimpleNamespace(unity_mcp_timeout_seconds=8), tmp_path / "Project"
    )

    assert status["connected"] is True
    assert status["executionReady"] is False
    assert status["blockerCode"] == "unity_compile_errors"
    assert status["readiness"]["ready"] is False
    assert status["readiness"]["blockerCode"] == "unity_compile_errors"


@pytest.mark.parametrize(
    "compile_snapshot",
    [
        {
            "isCompiling": False,
            "captureComplete": True,
            "hasErrors": False,
            "errorCount": 0,
            "warningCount": 3,
            "source": "compilation_pipeline",
            "capturedAt": "2026-09-23T21:57:41.4491432Z",
        },
        {"hasErrors": True, "errorCount": 1},
    ],
)
def test_unity_status_keeps_warnings_and_unknown_compile_snapshot_semantics(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    compile_snapshot: dict[str, object],
) -> None:
    class FakeCoreClient:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def core_info(self) -> dict[str, object]:
            return {"coreVersion": "1.8.0", "toolContractVersion": TOOL_CONTRACT_VERSION,
                    "compileSnapshot": compile_snapshot}

    monkeypatch.setattr(unity_status_service, "UnityMcpCoreClient", FakeCoreClient)
    status = make_service().build_unity_status_snapshot(
        SimpleNamespace(unity_mcp_timeout_seconds=8), tmp_path / "Project"
    )

    assert status["executionReady"] is True
    assert status["readiness"]["ready"] is True


def test_unity_status_service_preserves_core_error_and_missing_project_contract(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class OfflineCoreClient:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def core_info(self) -> dict[str, str]:
            raise UnityMcpCoreError("offline")

    monkeypatch.setattr(unity_status_service, "UnityMcpCoreClient", OfflineCoreClient)
    project = tmp_path / "Project"
    offline = make_service().build_unity_status_snapshot(SimpleNamespace(unity_mcp_timeout_seconds=5), project)
    missing = make_service(selected_project="", core_installed=lambda _project: False).build_unity_status_snapshot()

    assert offline["error"] == "offline"
    assert offline["executionReady"] is False
    assert offline["blockerCode"] == "unity_core_contract_invalid"
    assert offline["causeCode"] == "unity_core_contract_invalid"
    assert offline["tools"] == {
        "ok": False,
        "reachable": False,
        "totalTools": 0,
        "vrcForgeToolsCount": 0,
        "missingRequiredVrcForgeTools": ["vrc_alpha", "vrc_beta"],
        "error": "offline",
    }
    assert missing["error"] == "No Unity project is selected."
    assert missing["causeCode"] == "unity_project_not_selected"
    assert missing["executionReady"] is False
    assert missing["blockerCode"] == "unity_project_not_selected"
    assert missing["projectPath"] == ""
    assert missing["tools"]["missingRequiredVrcForgeTools"] == ["vrc_alpha", "vrc_beta"]


def test_settings_project_path_overrides_the_persisted_selected_project(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    selected = tmp_path / "SelectedA"
    requested = tmp_path / "RequestedB"
    observed: list[Path] = []

    class FakeCoreClient:
        def __init__(self, project_root: Path, *, timeout_seconds: int) -> None:
            assert timeout_seconds == 7
            observed.append(project_root)

        def core_info(self) -> dict[str, str]:
            return {"coreVersion": "1.7.10"}

    monkeypatch.setattr(unity_status_service, "UnityMcpCoreClient", FakeCoreClient)
    status = make_service(selected_project=str(selected)).build_unity_status_snapshot(
        SimpleNamespace(unity_mcp_timeout_seconds=7, unity_project_path=str(requested))
    )

    assert observed == [requested]
    assert status["projectPath"] == str(requested).replace("\\", "/")


def test_unity_status_keeps_connection_but_blocks_execution_for_exact_reload_dialog(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class FakeCoreClient:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def core_info(self) -> dict[str, str]:
            return {"coreVersion": "1.7.10", "toolContractVersion": TOOL_CONTRACT_VERSION}

    monkeypatch.setattr(unity_status_service, "UnityMcpCoreClient", FakeCoreClient)
    monkeypatch.setattr(
        unity_status_service,
        "probe_unity_reload_dialog",
        lambda project: {
            "projectPath": str(Path(project).resolve()),
            "blocked": True,
            "blockerCode": "unity_editor_reload_dialog",
            "dialog": {"title": "Unity", "reloadLabel": "reload"},
        },
    )
    status = make_service().build_unity_status_snapshot(
        SimpleNamespace(unity_mcp_timeout_seconds=5), tmp_path / "Project"
    )
    assert status["connected"] is True
    assert status["executionReady"] is False
    assert status["blockerCode"] == "unity_editor_reload_dialog"
    assert status["editorBlocker"]["projectPath"].endswith("Project")


@pytest.mark.parametrize("reported", [{}, {"toolContractVersion": ""}, {"toolContractVersion": "garbage"},
                                     {"toolContractVersion": True}, {"toolContractVersion": False}])
def test_unknown_core_contract_does_not_report_readiness(monkeypatch, tmp_path, reported):
    class FakeCoreClient:
        def __init__(self, *_args, **_kwargs):
            pass

        def core_info(self):
            return {"coreVersion": unity_status_service.PRODUCT_VERSION, **reported}

    monkeypatch.setattr(unity_status_service, "UnityMcpCoreClient", FakeCoreClient)
    status = make_service().build_unity_status_snapshot(SimpleNamespace(unity_mcp_timeout_seconds=5), tmp_path)
    assert status["connected"] is True
    assert status["readiness"]["ready"] is False
    assert status["causeCode"] == CORE_CONTRACT_UNKNOWN_CAUSE
    assert status["versionMismatch"]["relation"] == "unknown"
    assert status["nextAction"]["tool"] == "unity_install_unity_core"


def test_gateway_status_and_tools_handlers_forward_the_requested_project(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    requested = tmp_path / "RequestedB"
    observed: list[str] = []

    def fake_snapshot(_self, settings=None, project_root=None):
        assert project_root is None
        observed.append(str(settings.unity_project_path))
        return {"projectPath": str(settings.unity_project_path), "tools": {"ok": True}}

    monkeypatch.setattr(UnityStatusService, "build_unity_status_snapshot", fake_snapshot)
    status = composition.AGENT_GATEWAY._tools["vrcforge_unity_status"].handler(  # noqa: SLF001
        {"projectPath": str(requested)}
    )
    tools = composition.AGENT_GATEWAY._tools["vrcforge_unity_tools"].handler(  # noqa: SLF001
        {"projectPath": str(requested)}
    )

    assert observed == [str(requested), str(requested)]
    assert status["projectPath"] == str(requested)
    assert tools == {"ok": True}


def test_validation_environment_uses_the_requested_project_for_every_component(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    selected = tmp_path / "SelectedA"
    requested = tmp_path / "RequestedB"
    settings = SimpleNamespace(unity_project_path=str(requested), unity_mcp_timeout_seconds=5)
    status = {"projectPath": str(requested), "connected": True}
    observed: dict[str, object] = {}

    monkeypatch.setattr(workspace_selection.DASHBOARD_STATE, "selected_project_path", str(selected))
    monkeypatch.setattr(composition.VALIDATION_DIAGNOSTICS, "load_settings", lambda _request: settings)

    def fake_snapshot(_self, observed_settings=None, project_root=None):
        observed["statusSettings"] = observed_settings
        observed["statusProject"] = project_root
        return status

    def fake_components(
        observed_settings,
        *,
        selected_project_path=None,
        unity_status_override=None,
    ):
        observed["healthSettings"] = observed_settings
        observed["healthProject"] = selected_project_path
        observed["healthStatus"] = unity_status_override
        return {
            name: {"status": "ok", "detail": str(requested)}
            for name in (
                "unityPluginInstalled",
                "mcpPackageConfigured",
                "unityMcpBridgeReachable",
                "unityMcpInstance",
                "vrcForgeUnityTools",
            )
        }

    monkeypatch.setattr(UnityStatusService, "build_unity_status_snapshot", fake_snapshot)
    monkeypatch.setattr(composition.WORKSPACE, "build_health_components", fake_components)

    result = composition.VALIDATION_DIAGNOSTICS.validation_environment_status_sync({"projectPath": str(requested)})

    assert observed == {
        "statusSettings": settings,
        "statusProject": requested,
        "healthSettings": settings,
        "healthProject": str(requested),
        "healthStatus": status,
    }
    assert result["unityStatus"] is status
    assert set(result["components"]) == {
        "unityPluginInstalled",
        "mcpPackageConfigured",
        "unityMcpBridgeReachable",
        "unityMcpInstance",
        "vrcForgeUnityTools",
    }


def test_http_error_mapping_uses_stable_retryability_instead_of_core_error_text() -> None:
    temporary = composition.UnityMcpError(
        "Core is starting.",
        cause_code="unity_core_starting",
        retryable=True,
    )
    terminal = composition.UnityMcpError(
        "Core package is incomplete.",
        cause_code="unity_core_package_incomplete",
    )

    assert to_http_exception(temporary).status_code == 503
    assert to_http_exception(terminal).status_code == 400


def test_dashboard_unity_status_service_is_constructed_with_frozen_ports() -> None:
    assert isinstance(composition.UNITY_STATUS, UnityStatusService)
    assert composition.UNITY_STATUS._ports.required_tools == tuple(write_contract.REQUIRED_VRCFORGE_UNITY_TOOLS)


def test_module_inventory_tracks_reload_and_detects_missing_avatar_command(monkeypatch, tmp_path):
    from unity_mcp_tool_contract import AVATAR_TOOL_NAMES, WORLD_TOOL_NAMES

    info = {"coreVersion": unity_status_service.PRODUCT_VERSION, "toolContractVersion": TOOL_CONTRACT_VERSION,
            "unityVersion": "2022.3.22f1", "enabledModules": ["core", "avatar"],
            "toolNames": ["vrc_alpha", "vrc_beta", *sorted(AVATAR_TOOL_NAMES - {"vrc_read_avatar_descriptor"})]}

    class Client:
        def __init__(self, *_args, **_kwargs):
            pass

        def core_info(self):
            return dict(info)

    monkeypatch.setattr(unity_status_service, "UnityMcpCoreClient", Client)
    monkeypatch.setattr(unity_status_service, "probe_unity_reload_dialog", lambda _: {})
    service = make_service(selected_project=str(tmp_path))
    avatar = service.build_unity_status_snapshot()
    assert avatar["missingRequiredVrcForgeTools"] == ["vrc_read_avatar_descriptor"]
    assert not avatar["readiness"]["ready"]
    world_commands = sorted({"vrc_alpha", "vrc_beta"} | WORLD_TOOL_NAMES)
    info.update(enabledModules=["core", "world"], toolNames=world_commands)
    world = service.build_unity_status_snapshot(project_root=tmp_path / "World")
    assert world["readiness"]["ready"] and world["unityVersion"] == "2022.3.22f1"
    assert world["enabledModules"] == ["core", "world"]
    assert world["tools"]["vrcForgeToolNames"] == world_commands
    info["toolNames"] = [name for name in world_commands if name != "vrc_inspect_udonsharp"]
    incomplete = service.build_unity_status_snapshot(project_root=tmp_path / "World")
    assert incomplete["missingRequiredVrcForgeTools"] == ["vrc_inspect_udonsharp"]
    assert not incomplete["readiness"]["ready"]
