from dataclasses import replace
from types import SimpleNamespace

import unity_status_service
from backend.host import composition
from backend.workspace import processes
from dashboard_api_models import UnityMcpRepairRequest
from doctor_readiness_report_service import DoctorReadinessReportService
from test_doctor_readiness_report_service import _ports
from test_unity_status_service import make_service


def test_live_core_compilation_failure_takes_precedence_over_an_older_contract(monkeypatch, tmp_path):
    class OldCoreWithCompileErrors:
        def __init__(self, *_args, **_kwargs):
            pass

        def core_info(self):
            return {
                "coreVersion": unity_status_service.PRODUCT_VERSION,
                "toolContractVersion": "198",
                "compileSnapshot": {
                    "source": "compilation_pipeline", "capturedAt": "2026-12-10T04:00:00+00:00",
                    "captureComplete": True, "isCompiling": False, "errorCount": 1,
                },
            }

        def list_tools(self, **_kwargs):
            raise AssertionError("A known compiler error must not start a Unity tools call")

    monkeypatch.setattr(unity_status_service, "UnityMcpCoreClient", OldCoreWithCompileErrors)
    service = make_service(selected_project=str(tmp_path))
    status = service.build_unity_status_snapshot()
    assert status["connected"] and not status["readiness"]["ready"]
    assert status["readiness"]["blockerCode"] == "unity_compile_errors"
    assert "versionMismatch" not in status and "nextAction" not in status
    assert status["recommendedAction"] == "fix_unity_compile_errors"
    assert "original install receipt" in status["next"]["instruction"]
    assert service.build_unity_tools_snapshot()["causeCode"] == "unity_compile_errors"


def test_doctor_stops_repair_on_compile_errors_and_returns_corrective_action(monkeypatch, tmp_path):
    snapshot = {
        "connected": False, "blockerCode": "unity_compile_errors",
        "error": "The Unity project has compilation errors.", "readiness": {"ready": False},
    }

    def unexpected_launch(*_args, **_kwargs):
        raise AssertionError("A compiler error must guide the user without launching again")

    monkeypatch.setattr(processes, "resolve_unity_mcp_repair_project", lambda _value: tmp_path)
    monkeypatch.setattr(processes, "open_unity_project_sync", unexpected_launch)
    monkeypatch.setattr(composition.DIAGNOSTICS, "load_settings", lambda _request: SimpleNamespace())
    monkeypatch.setattr(composition.DIAGNOSTICS, "unity_status", SimpleNamespace(
        build_unity_status_snapshot=lambda *_args: snapshot,
    ))
    result = composition.DIAGNOSTICS.repair_unity_mcp_bridge_sync(
        UnityMcpRepairRequest(projectPath=str(tmp_path), allowUnityRelaunch=True),
    )
    assert result["status"] == "needs_user_action" and not result["ok"]
    assert result["recommendedAction"] == "fix_unity_compile_errors"
    assert result["phases"][0]["id"] == "unity_compile"
    assert "Unity Console" in result["phases"][0]["message"]
    assert "nextAction" not in result


def test_doctor_report_names_compile_errors_instead_of_reinstalling():
    ports = _ports(calls=[])
    health = ports.build_health()
    health["components"]["vrcForgeUnityTools"]["detail"] = {
        "readiness": {"ready": False, "blockerCode": "unity_compile_errors"},
    }
    report = DoctorReadinessReportService(replace(ports, build_health=lambda: health)).build_app_doctor_report()
    check = next(row for row in report["checks"] if row["id"] == "unity.tools")
    assert check["status"] == "error"
    assert "compilation errors" in check["message"]
