from types import SimpleNamespace
from unittest.mock import patch

from backend.common import values as backend_values
from backend.external.catalog import CONTEXT_PROPERTY
from backend.host import composition
from external_mcp_tool_blocks import EXTERNAL_MCP_READ_TOOL_BLOCKS
from internal_tool_blocks import internal_tool_block_for_name
from provider_tool_phases import PHASE_BY_TOOL


TOOL = "vrcforge_get_ndmf_errors"


def test_ndmf_reader_is_exposed_as_one_shared_read_only_diagnostic():
    gateway = composition.AGENT_GATEWAY
    assert TOOL in EXTERNAL_MCP_READ_TOOL_BLOCKS["diagnostics"]
    assert internal_tool_block_for_name(TOOL, "unity") == "diagnostics_build/compile_logs"
    assert PHASE_BY_TOOL[TOOL] == PHASE_BY_TOOL["vrcforge_get_compile_errors"]
    assert PHASE_BY_TOOL["unity_get_ndmf_errors"] == PHASE_BY_TOOL["unity_get_compile_errors"]
    external = {item["name"]: item for item in gateway.build_external_mcp_tools("planning", tool_blocks=["*"])}
    descriptor = external[TOOL]
    assert descriptor["permission"] == "ReadOnly"
    assert descriptor["write"] is False
    assert "last report currently retained" in descriptor["description"]
    assert "Show NDMF Console" in descriptor["description"]
    shared = gateway.external_catalog.shared_agent_tool_descriptor(TOOL, write=False)["inputSchema"]
    shared_project = shared["properties"]["projectPath"]
    external_project = {
        **shared_project,
        "type": "string",
        "minLength": 1,
        "description": " ".join(filter(None, (
            shared_project.get("description"),
            "Supply the absolute project root when multiple Unity projects are connected. With one connected project, this field may be omitted.",
        ))),
    }
    assert descriptor["inputSchema"] == {
        **shared,
        "required": [field for field in shared.get("required", []) if field != "projectPath"],
        "properties": {**shared["properties"], "projectPath": external_project, "contextId": CONTEXT_PROPERTY},
    }
    assert descriptor["inputSchema"]["required"] == []


def test_registered_ndmf_reader_routes_once_and_preserves_real_error_payload():
    payload = {"ndmfErrorCount": 1, "ndmfErrors": [{
        "message": "InvalidOperationException: NDMF fixture build failed",
        "severity": "InternalError", "avatar": "Fixture", "pass": "Optimize",
    }]}
    with patch("backend.unity.job_status.load_dashboard_settings", return_value=SimpleNamespace()) as load, \
            patch("backend.unity.job_status.invoke_unity_mcp", return_value=backend_values.McpResult(
                exit_code=0, stdout="ok", stderr="", payload={"data": payload},
            )) as invoke:
        actual = composition.AGENT_GATEWAY._tools[TOOL].handler({"projectPath": "D:/Fixture"})
    assert actual == payload
    assert invoke.call_count == 1
    assert invoke.call_args.args[1:] == ("vrc_get_ndmf_errors", {})
    assert load.call_count == 1


def test_registered_ndmf_reader_preserves_empty_last_report_payload():
    payload = {"ndmfErrorCount": 0, "ndmfErrors": []}
    with patch("backend.unity.job_status.load_dashboard_settings", return_value=SimpleNamespace()), \
            patch("backend.unity.job_status.invoke_unity_mcp", return_value=backend_values.McpResult(
                exit_code=0, stdout="ok", stderr="", payload={"data": payload},
            )):
        actual = composition.AGENT_GATEWAY._tools[TOOL].handler({"projectPath": "D:/Fixture"})
    assert actual == payload


def test_registered_ndmf_reader_preserves_failed_read_instead_of_zero_errors():
    payload = {
        "readable": False, "reportAvailable": True, "readStatus": "unavailable",
        "ndmfErrorCount": None, "ndmfErrors": [], "failurePhase": "report_read",
        "diagnostics": {"exceptionType": "System.InvalidOperationException", "message": "report getter exploded"},
        "nextAction": "Inspect the retained NDMF report and the reported API exception.",
    }
    structured = {"success": False, "code": "ndmf_report_read_failed",
                  "error": "NDMF report read failed: report getter exploded", "data": payload}
    with patch("backend.unity.job_status.load_dashboard_settings", return_value=SimpleNamespace()), \
            patch("backend.unity.job_status.invoke_unity_mcp", return_value=backend_values.McpResult(
                exit_code=1, stdout="", stderr="", payload={"isError": True, "structuredContent": structured},
            )):
        actual = composition.AGENT_GATEWAY._tools[TOOL].handler({"projectPath": "D:/Fixture"})
    assert actual["ok"] is False
    assert actual["code"] == "ndmf_report_read_failed"
    for key, value in payload.items():
        assert actual[key] == value
