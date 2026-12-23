from __future__ import annotations

from backend.workspace import readiness as workspace_readiness
import ast
from pathlib import Path
from dataclasses import replace
from typing import Any
from fastapi.testclient import TestClient

from backend.workspace import selection as workspace_selection
from backend.unity import validation
from backend.host import composition
from backend.workspace import processes as workspace_processes
from doctor_readiness_report_service import DoctorReadinessReportPorts, DoctorReadinessReportService


ROOT = Path(__file__).parents[1]


def _check(check_id: str, title: str, status: str, message: str, *_args: Any, **kwargs: Any) -> dict[str, Any]:
    return {
        "id": check_id,
        "title": title,
        "status": status,
        "message": message,
        "detail": kwargs.get("detail"),
        "fixable": bool(kwargs.get("fixable")),
    }


def _component_check(check_id: str, title: str, component: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
    component = component if isinstance(component, dict) else {}
    return _check(
        check_id,
        title,
        str(component.get("status") or "unknown"),
        str(component.get("message") or "Check did not report a result."),
        *args,
        **kwargs,
    )


def _package_check(check_id: str, title: str, project: Path | None, package_ids: list[str], *_args: Any, **_kwargs: Any) -> dict[str, Any]:
    return _check(check_id, title, "ok" if project else "unknown", ",".join(package_ids))


def _ports(*, calls: list[dict[str, Any]]) -> DoctorReadinessReportPorts:
    health = {
        "components": {
            "backend": {"status": "ok", "message": "Backend ready."},
            "selectedUnityProject": {"status": "ok", "message": "Project ready."},
            "unityPluginInstalled": {"status": "ok", "message": "Plugin ready."},
            "mcpPackageConfigured": {"status": "ok", "message": "Core ready."},
            "unityMcpBridgeReachable": {"status": "ok", "message": "Bridge ready."},
            "unityMcpInstance": {"status": "ok", "message": "Instance ready."},
            "vrcForgeUnityTools": {"status": "ok", "message": "Tools ready."},
            "providerConfigPresent": {"status": "ok", "message": "Provider ready."},
        },
        "projects": {"selectedProjectPath": r"C:\fixture\Avatar"},
    }
    return DoctorReadinessReportPorts(
        build_health=lambda: health,
        serialize_api_config=lambda: {"provider": "openai", "configured": True, "apiKeyRequired": True, "apiKeyPresent": True, "model": "model", "base_url": "https://example.invalid"},
        safe_agent_health=lambda: {"enabled": True, "requiresToken": True, "mcpUrl": "http://127.0.0.1:8757/mcp", "pendingApprovalCount": 0},
        safe_agent_manifest=lambda: {"writeTargets": ["request"]},
        safe_permission_state=lambda: {"executionMode": "approval"},
        selected_project_path_from_health=lambda payload: str(payload["projects"]["selectedProjectPath"]),
        doctor_check=_check,
        doctor_check_from_component=_component_check,
        package_doctor_check=_package_check,
        status_from_counts=lambda errors, warnings: "error" if errors else "warning" if warnings else "ok",
        check_skill_registry=lambda: {"schema": "vrcforge.skills.v1", "count": 2, "errorCount": 0, "warningCount": 0},
        list_checkpoints=lambda params: calls.append(params) or {"ok": True, "count": 3},
        checkpoint_paths=lambda: (r"C:\state\checkpoints.jsonl", r"C:\state\checkpoints"),
        package_manager_status=lambda params: {"managers": [], "preferredCli": {"name": "vrc-get"}},
        merge_registered_checks=lambda checks, health, project_path: checks,
        doctor_summary=lambda checks: {
            "okCount": sum(check["status"] == "ok" for check in checks),
            "warningCount": sum(check["status"] == "warning" for check in checks),
            "errorCount": sum(check["status"] == "error" for check in checks),
            "unknownCount": sum(check["status"] == "unknown" for check in checks),
        },
        doctor_sections=lambda checks: [{"id": "fixture", "name": "Fixture", "summary": {"okCount": len(checks), "warningCount": 0, "errorCount": 0, "unknownCount": 0}, "checkIds": [check["id"] for check in checks]}],
        redact_local_path=lambda value: f".../{Path(value).name}",
        version=lambda: "1.4.0",
    )


def test_doctor_readiness_service_has_frozen_ports_and_no_root_facade() -> None:
    source = (ROOT / "doctor_readiness_report_service.py").read_text(encoding="utf-8")
    dashboard_source = (ROOT / "backend/host/composition.py").read_text(encoding="utf-8")
    service = next(node for node in ast.parse(source).body if isinstance(node, ast.ClassDef) and node.name == "DoctorReadinessReportService")
    methods = {node.name for node in service.body if isinstance(node, ast.FunctionDef) and node.name != "__init__"}
    assert methods == {"build_app_doctor_report"}
    assert "dashboard_server import" not in source
    assert "sys.modules" not in source
    assert "_host" not in source
    assert "__getattr__" not in source
    assert not any(
        (isinstance(node, ast.Import) and any(alias.name == "fastapi" for alias in node.names))
        or (isinstance(node, ast.ImportFrom) and node.module == "fastapi")
        for node in ast.parse(source).body
    )
    assert "Lock(" not in source
    assert "Thread(" not in source
    assert DoctorReadinessReportService.__slots__ == ("_ports",)

    tree = ast.parse(dashboard_source)
    assert not any(
        isinstance(node, ast.FunctionDef) and node.name == "build_app_doctor_report"
        for node in tree.body
    )
    assert "_DOCTOR_READINESS_REPORT" not in dashboard_source
    assert "STOPGAP: Migration-only owner for the root Doctor report facade below." not in dashboard_source


def test_doctor_readiness_service_projects_existing_schema_from_fake_ports() -> None:
    calls: list[dict[str, Any]] = []
    report = DoctorReadinessReportService(_ports(calls=calls)).build_app_doctor_report()

    assert calls == [{"projectRoot": r"C:\fixture\Avatar", "limit": 1}]
    assert report["schema"] == "vrcforge.doctor.v1"
    assert report["scope"] == "vrcforge.environment.v1"
    assert report["projectContentInspected"] is False
    assert report["version"] == "1.4.0"
    assert report["selectedUnityEnvironment"] == {"configured": True, "label": ".../Avatar"}
    assert [item["id"] for item in report["checks"]] == [
        "desktop.runtime", "backend.online", "unity.project_root", "unity.plugin", "unity.mcp.package",
        "unity.mcp.bridge", "unity.mcp.instance", "unity.tools", "package.vrchat_sdk", "package.newtonsoft",
        "package.modular_avatar", "package.vrcfury", "provider.configured", "provider.test",
        "provider.local_ollama", "agent.gateway", "skills.registry", "checkpoint.backend",
        "package.manager", "external.security_contract",
    ]
    by_id = {item["id"]: item for item in report["checks"]}
    assert by_id["provider.test"]["status"] == "unknown"
    assert by_id["external.security_contract"]["status"] == "ok"


def test_dashboard_constructs_doctor_report_service_with_frozen_ports() -> None:
    assert isinstance(composition.DOCTOR_READINESS_REPORT, DoctorReadinessReportService)


def test_doctor_projects_scoped_connection_and_registered_checks(tmp_path, monkeypatch):
    from backend.host import composition as server

    selected = str(tmp_path / "UnityB" / "Avatar")
    conversation = str(tmp_path / "UnityA" / "Avatar")
    for project in (Path(selected), Path(conversation)):
        (project / "Assets" / "VRCForge" / "Editor").mkdir(parents=True)
        (project / "Packages").mkdir()
        (project / "Packages" / "manifest.json").write_text("{}", encoding="utf-8")
        (project / "ProjectSettings").mkdir()
        (project / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 2022.3.22f1", encoding="utf-8")

    monkeypatch.setattr(workspace_selection.DASHBOARD_STATE, "selected_project_path", selected)
    monkeypatch.setattr(workspace_readiness, "CURRENT_UNITY_STATUS", {
        "projectPath": selected,
        "connected": True,
        "unityInstanceRegistered": True,
    })
    valid = server.UNITY_STATUS.build_vrcforge_mcp_core_unavailable_status(
        Path(conversation), "Core at the conversation project did not answer.",
    )
    scoped_projects = []

    def scoped_snapshot(_self, _settings=None, *, project_root=None):
        scoped_projects.append(project_root)
        return valid

    monkeypatch.setattr(type(server.UNITY_STATUS), "build_unity_status_snapshot", scoped_snapshot)
    monkeypatch.setattr(type(server.AGENT_GATEWAY.checkpoint_recovery), "_coalesced_apply_recoveries",
                        lambda _self, **_kwargs: [
                            {"id": "different-project", "projectRoot": selected},
                            {"id": "conversation-project", "projectRoot": conversation},
                            {"id": "temporary"},
                        ])
    monkeypatch.chdir(tmp_path)
    client = TestClient(server.app, client=("127.0.0.1", 59999))
    response = client.get("/api/app/doctor", params={"projectPath": conversation})
    relative = client.get("/api/app/doctor", params={"projectPath": "UnityA/Avatar"})
    temporary = client.get("/api/app/doctor", params={"projectPath": ""})

    assert response.status_code == relative.status_code == temporary.status_code == 200
    checks = {check["id"]: check for check in response.json()["checks"]}
    assert checks["unity.project_root"]["status"] == "ok"
    assert checks["unity.mcp.bridge"]["status"] == "warning"
    assert checks["unity.mcp.instance"]["status"] == "warning"
    assert temporary.json()["selectedUnityEnvironment"]["configured"] is False
    assert [entry["id"] for entry in response.json()["restoreFailureDiagnostics"]["recoveries"]] == ["conversation-project", "temporary"]
    assert relative.json()["restoreFailureDiagnostics"] == response.json()["restoreFailureDiagnostics"]
    assert [entry["id"] for entry in temporary.json()["restoreFailureDiagnostics"]["recoveries"]] == ["temporary"]
    assert scoped_projects == [Path(conversation), Path("UnityA/Avatar")]
    assert workspace_selection.DASHBOARD_STATE.selected_project_path == selected


def test_doctor_fix_keeps_legacy_relative_scope_and_explicit_projectless_scope(tmp_path, monkeypatch):
    from backend.host import composition as server

    monkeypatch.setattr(workspace_selection.DASHBOARD_STATE, "selected_project_path", str(tmp_path / "OtherAvatar"))
    monkeypatch.setattr(server.DIAGNOSTICS, "build_doctor_service_context", lambda project: {"selected_project_path": project})
    repair_paths = []

    def repair(request):
        repair_paths.append(request.project_path)
        return {"status": "healthy", "changed": False, "phases": []}

    monkeypatch.setattr(server.DIAGNOSTICS, "repair_unity_mcp_bridge_sync", repair)
    client = TestClient(server.app, client=("127.0.0.1", 59999))
    path = "/api/app/doctor/fix/unity.mcp.bridge"
    relative = client.post(path, json={"mode": "safe", "projectPath": "Legacy/Avatar"})
    projectless = client.post(path, json={"mode": "safe", "projectPath": ""})

    assert relative.status_code == projectless.status_code == 200
    assert relative.json()["status"] == "healthy"
    assert projectless.json()["status"] == "needs_user_action"
    assert projectless.json()["phases"][0]["status"] == "warning"
    assert repair_paths == ["Legacy/Avatar"]


def test_doctor_repair_resolves_a_valid_relative_root_before_unity_changes_working_directory(tmp_path, monkeypatch):
    project = tmp_path / "Legacy" / "Avatar"
    for folder in ("Assets", "Packages", "ProjectSettings"):
        (project / folder).mkdir(parents=True)
    (project / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 2022.3.22f1", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert workspace_processes.resolve_unity_mcp_repair_project("Legacy/Avatar") == project


def test_provider_test_uses_configuration_owner_without_claiming_test_success():
    ports = _ports(calls=[])
    for configured, expected in [(False, "warning"), (True, "unknown")]:
        projection = {"provider": "openai", "configured": configured,
                      "apiKeyRequired": True, "apiKeyPresent": True}
        report = DoctorReadinessReportService(replace(
            ports, serialize_api_config=lambda: projection,
        )).build_app_doctor_report()
        check = next(item for item in report["checks"] if item["id"] == "provider.test")
        assert check["status"] == expected


def test_optional_newtonsoft_does_not_block_core():
    ports = _ports(calls=[])
    blocked_health = {
        **ports.build_health(),
        "components": {
            **ports.build_health()["components"],
            "vrcForgeUnityTools": {
                "status": "warning",
                "detail": {
                    "readiness": {"ready": False},
                    "dependencyPreflight": {
                        "ready": False,
                        "status": "error",
                        "missing": ["newtonsoft"],
                        "checks": {"newtonsoft": {"status": "missing", "message": "Unity Newtonsoft JSON was not detected."}},
                        "message": "Required package metadata was not detected: Unity Newtonsoft Json.",
                    },
                },
            },
        },
    }
    report = DoctorReadinessReportService(replace(ports, build_health=lambda: blocked_health)).build_app_doctor_report()
    check = next(item for item in report["checks"] if item["id"] == "package.newtonsoft")
    assert check["status"] == "ok"
    assert "optional" in check["message"]
    assert "Newtonsoft" in check["message"]
    assert "VCC" not in check["message"]

    healthy_health = {
        **blocked_health,
        "components": {
            **blocked_health["components"],
            "vrcForgeUnityTools": {
                "status": "ok",
                "detail": {
                    "readiness": {"ready": True},
                    "dependencyPreflight": {
                        "ready": False,
                        "status": "error",
                        "missing": ["newtonsoft"],
                        "checks": {"newtonsoft": {"status": "missing", "message": "Unity Newtonsoft JSON was not detected."}},
                    },
                },
            },
        },
    }
    healthy_report = DoctorReadinessReportService(
        replace(ports, build_health=lambda: healthy_health)
    ).build_app_doctor_report()
    healthy_check = next(item for item in healthy_report["checks"] if item["id"] == "package.newtonsoft")
    assert healthy_check["status"] == "ok"


def test_readiness_preserves_separate_sdk_and_pending_dependency_evidence():
    ports = _ports(calls=[])
    health = ports.build_health()
    health["components"]["vrcForgeUnityTools"] = {"detail": {"dependencyPreflight": {
        "status": "pending", "ready": None, "checks": {
            "vrchatSdk": {"status": "installed", "message": "Both SDK packages detected."},
            "newtonsoft": {"status": "pending", "message": "Unity has not resolved this dependency yet."},
        },
    }}}
    report = DoctorReadinessReportService(replace(ports, build_health=lambda: health)).build_app_doctor_report()
    checks = {check["id"]: check for check in report["checks"]}
    assert checks["package.vrchat_sdk"]["status"] == "ok"
    assert checks["package.newtonsoft"]["status"] == "unknown"
    assert "not resolved" in checks["package.newtonsoft"]["message"]


def test_optional_unreadable_package_is_not_reported_installed_or_missing(tmp_path):
    package = tmp_path / "Packages" / "com.vrcfury.vrcfury"
    package.mkdir(parents=True)
    (package / "package.json").write_text("{")
    result = composition.DIAGNOSTICS._package_doctor_check(
        "package.vrcfury", "VRCFury", tmp_path, ["com.vrcfury.vrcfury"], "", "", optional=True,
    )
    assert result["status"] == "unknown"


def test_vpm_version_conflict_is_visible_in_doctor_and_avatar_validation(tmp_path):
    import json

    package_id = "com.vrcfury.vrcfury"
    package = tmp_path / "Packages" / package_id
    package.mkdir(parents=True)
    (package / "package.json").write_text(json.dumps({"name": package_id, "version": "1.0.0"}))
    (package.parent / "vpm-manifest.json").write_text(json.dumps({"locked": {package_id: {"version": "1.1.0"}}}))
    check = composition.DIAGNOSTICS._package_doctor_check("package.vrcfury", "VRCFury", tmp_path, [package_id], "", "", optional=True)
    assert check["status"] == "warning"
    assert "1.0.0" in check["message"] and "1.1.0" in check["message"]

    findings = []
    validation._dependency_validation(findings, {"ok": True, "payload": {
        "projectConfigured": True, "projectReadable": True, "packages": {
            "vrchat_sdk": {"status": "unknown", "installed": True, "message": "SDK version differs from the lock."},
            "vrcfury": check["detail"],
        },
    }})
    assert any("SDK version differs" in finding["message"] for finding in findings)
    assert any("1.1.0" in finding["message"] and finding["severity"] == "Warning" for finding in findings)
