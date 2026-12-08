import json
import zipfile

from fastapi.testclient import TestClient

from dashboard_api_models import SupportBundleRequest
from backend.host import composition as dashboard
from diagnostic_privacy import DiagnosticPrivacy


def doctor_snapshot(monkeypatch):
    data = {"ok": True, "schema": "vrcforge.restore_failure_doctor.v1", "recoveries": [{
        "id": "incident-fixture", "diagnostics": [{
            "phase": "prepare_restore", "exceptionType": "ValueError",
            "message": "redacted failure", "requestId": "restore-request-1",
        }],
    }]}
    diagnostics = dashboard.DIAGNOSTICS
    monkeypatch.setattr(type(diagnostics.readiness_report), "build_app_doctor_report", lambda self: {"ok": True})
    monkeypatch.setattr(type(diagnostics.checkpoints), "doctor_restore_diagnostics", lambda self, params: data)
    monkeypatch.setattr(diagnostics, "data_root_status", lambda _: {})
    return data


def test_actual_doctor_route_includes_redacted_restore_diagnostics(monkeypatch):
    data = doctor_snapshot(monkeypatch)
    client = TestClient(dashboard.app, client=("127.0.0.1", 59999))
    response = client.get("/api/app/doctor")
    assert response.status_code == 200
    assert response.json()["restoreFailureDiagnostics"] == data


def test_actual_support_bundle_exports_doctor_failure_phase_type_request_id(tmp_path, monkeypatch):
    data = doctor_snapshot(monkeypatch)
    diagnostics = dashboard.DIAGNOSTICS
    monkeypatch.setattr(diagnostics.archive, "directory", tmp_path)
    monkeypatch.setattr(diagnostics.archive, "privacy", DiagnosticPrivacy(tmp_path))
    monkeypatch.setattr(diagnostics, "build_bootstrap", lambda **_: {})
    monkeypatch.setattr(type(diagnostics.checkpoints), "list_checkpoints", lambda self, params: [])
    monkeypatch.setattr(diagnostics, "recent_audit_logs", lambda **_: [])
    monkeypatch.setattr(type(diagnostics.subagents), "recent_events", lambda self, **_: [])
    monkeypatch.setattr(type(diagnostics.subagents), "list_tasks", lambda self, **_: [])
    monkeypatch.setattr(diagnostics.settings, "diagnostics_state", lambda: {"safetyPosture": {}})
    monkeypatch.setattr(diagnostics.settings, "safety_posture_state", lambda: {})
    monkeypatch.setattr(diagnostics.logs.manager, "tail_lines", lambda _: [])
    monkeypatch.setattr(diagnostics.logs, "emit_log", lambda *_: None)
    monkeypatch.setattr(diagnostics, "artifact_url", lambda path: path)
    result = diagnostics.build_support_bundle(SupportBundleRequest(logLimit=10))
    with zipfile.ZipFile(result["bundlePath"]) as archive:
        doctor = json.loads(archive.read("doctor.json"))
    assert doctor["restoreFailureDiagnostics"] == data
    diagnostic = doctor["restoreFailureDiagnostics"]["recoveries"][0]["diagnostics"][0]
    assert diagnostic["phase"] == "prepare_restore"
    assert diagnostic["exceptionType"] == "ValueError"
    assert diagnostic["requestId"] == "restore-request-1"
