import json
from datetime import datetime, timedelta, timezone

import unity_status_service
from backend.unity import core_install
from test_paired_unity_core_install import _write_project
from test_unity_status_service import make_service
from unity_mcp_core_client import UnityMcpCoreError


def write_compiler_log(project):
    path = project / "Library" / "Bee" / "tundra.log.json"
    path.parent.mkdir(parents=True)
    entries = [
        {"msg": "init", "targets": ["ScriptAssemblies"]},
        {"msg": "noderesult", "annotation": "Csc broken.dll", "exitcode": 1,
         "stdout": "Assets/Broken.cs(4,5): error CS1002: ; expected\r\n"},
        {"msg": "noderesult", "annotation": "Csc clean.dll", "exitcode": 0},
    ]
    path.write_text("\n".join(map(json.dumps, entries)), encoding="utf-8")
    return path


def test_cold_compile_error_is_reported_for_its_project_without_a_descriptor(tmp_path):
    project = _write_project(tmp_path / "chosen")
    source = project / "Assets" / "VRCForge" / "Editor" / "MCP" / "VRCForgeMcpCoreServer.cs"
    source.parent.mkdir(parents=True)
    source.write_text("// isolated test fixture", encoding="utf-8")
    log = write_compiler_log(project)
    boundary = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
    result = core_install.core_upgrade_status_sync({"projectPath": str(project), "installedAt": boundary})
    assert result["status"] == "compile_failed" and not result["ready"]
    assert result["toolExecutionStatus"] == "failed" and "nextAction" not in result
    assert result["recommendedAction"] == "fix_unity_compile_errors"
    assert result["consoleErrorCount"] == 1 and not result["consoleCaptureComplete"]
    assert result["console"]["path"] == str(log)
    assert result["console"]["errors"] == [{"message": "Assets/Broken.cs(4,5): error CS1002: ; expected"}]
    from backend.unity.editor_compile_log import read_project_compile_errors

    assert read_project_compile_errors(tmp_path / "other", after=boundary) is None
    assert read_project_compile_errors(project, after=(datetime.now(timezone.utc) + timedelta(seconds=10)).isoformat()) is None


def test_desktop_reports_cold_compiler_failure_instead_of_a_connection_error(monkeypatch, tmp_path):
    class UnavailableCore:
        def __init__(self, *_args, **_kwargs):
            pass

        def core_info(self):
            raise UnityMcpCoreError("No Unity Core descriptor")

    monkeypatch.setattr(unity_status_service, "UnityMcpCoreClient", UnavailableCore)
    service = make_service(selected_project=str(tmp_path))
    assert service.build_unity_status_snapshot()["blockerCode"] == "unity_core_contract_invalid"
    write_compiler_log(tmp_path)
    result = service.build_unity_status_snapshot()
    assert not result["connected"] and not result["readiness"]["ready"]
    assert result["readiness"]["blockerCode"] == "unity_compile_errors"
    assert result["recommendedAction"] == "fix_unity_compile_errors"
