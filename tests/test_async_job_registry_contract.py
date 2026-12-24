from __future__ import annotations

from test_unity_mcp_core_policy import _declared_core_commands

import re
from pathlib import Path

import pytest

from backend.common import values as backend_values
from backend.unity import build
import unity_mcp_tool_contract
import backend.unity.import_jobs as import_jobs
import backend.unity.job_status as job_status


@pytest.fixture(autouse=True)
def non_saving_core_capability(monkeypatch):
    from backend.host import composition
    import backend.unity.import_jobs as import_jobs

    class Core:
        def __init__(self, *_args, **_kwargs):
            pass

        def core_info(self):
            return {"assetDatabaseRefreshSavesDirtyAssets": False}

    monkeypatch.setattr(import_jobs, "UnityMcpCoreClient", Core)


ROOT = Path(__file__).resolve().parents[1]
EDITOR_STATE = (ROOT / "Assets" / "VRCForge" / "Editor" / "EditorStateTools.cs").read_text(
    encoding="utf-8-sig"
)


def test_poll_job_is_a_fixed_read_only_core_tool() -> None:
    declaration = EDITOR_STATE[EDITOR_STATE.index('toolId: "vrc_poll_job"') :]

    assert 'Access = VRCForgeCommandAccess.ReadOnly' in declaration
    assert 'Category = "diagnostics"' in declaration
    assert "When to use:" in declaration
    assert "When NOT to use:" in declaration
    assert 'public string job_id' in declaration
    assert _declared_core_commands()["vrc_poll_job"] == ("VRCForge.Editor.AsyncJobPollTool", "ReadOnly")
    assert "vrc_poll_job" in unity_mcp_tool_contract.EXPECTED_TOOL_NAMES
    assert "vrc_poll_job" in unity_mcp_tool_contract.READ_ONLY_TOOL_NAMES
    assert "vrc_poll_job" in unity_mcp_tool_contract.PLANNING_TOOL_NAMES


def test_registry_persists_exact_schema_and_bounded_lifecycle() -> None:
    assert 'VRCForge.AsyncJob.Index.v1' in EDITOR_STATE
    assert 'VRCForge.AsyncJob.Record.v1.' in EDITOR_STATE
    assert 'VRCForge.AsyncJob.Active.v1.' in EDITOR_STATE
    assert 'vrcforge.async-job.v1' in EDITOR_STATE
    assert 'Guid.NewGuid().ToString("N").ToLowerInvariant()' in EDITOR_STATE
    assert 'TimeSpan.FromMinutes(15)' in EDITOR_STATE
    assert '["status"] = "queued"' in EDITOR_STATE
    assert 'record["status"] = "running"' in EDITOR_STATE
    assert 'record["status"] = "expired"' in EDITOR_STATE
    assert 'status == "done" || status == "failed" || status == "expired"' in EDITOR_STATE


def test_after_can_only_enter_the_registry_through_a_read_delegate() -> None:
    complete_signature = re.search(
        r"internal static JObject Complete\(string jobId, Func<JObject> readAfter\)",
        EDITOR_STATE,
    )
    assert complete_signature
    complete_body = EDITOR_STATE[complete_signature.start() : EDITOR_STATE.index("internal static JObject Fail", complete_signature.end())]
    assert "var after = readAfter();" in complete_body
    assert 'return SetTerminal(jobId, "done", after, null);' in complete_body
    assert "Complete(string jobId, JObject after)" not in EDITOR_STATE


def test_unknown_job_has_canonical_non_retrying_failure_envelope() -> None:
    poll_tool = EDITOR_STATE[EDITOR_STATE.index("public static class AsyncJobPollTool") :]
    assert '["before"] = JValue.CreateNull()' in poll_tool
    assert '["after"] = JValue.CreateNull()' in poll_tool
    assert '["status"] = "failed"' in poll_tool
    assert '["code"] = "job_not_found"' in poll_tool
    assert '["retryable"] = false' in poll_tool
    assert "Create(" not in poll_tool


def test_refresh_keeps_response_release_order_and_completes_from_fresh_readback() -> None:
    importer = (ROOT / "Assets" / "VRCForge" / "Editor" / "OutfitPackageImporter.cs").read_text(
        encoding="utf-8-sig"
    )
    refresh = importer[importer.index("public static class AssetDatabaseRefreshTool") :]
    handler = refresh[
        refresh.index("public static object HandleCommand") : refresh.index(
            "private static void RunScheduledRefresh"
        )
    ]
    runner = refresh[
        refresh.index("private static void RunScheduledRefresh") : refresh.index(
            "private static void TryCompleteScheduledRefresh"
        )
    ]

    assert "UnityAsyncJobRegistry.Create(" in handler
    assert "EditorApplication.update += RunScheduledRefresh;" in handler
    assert "AssetDatabase.Refresh" not in handler
    assert runner.index("UnityAsyncJobRegistry.MarkRunning(requestId);") < runner.index(
        "AssetDatabase.Refresh();"
    )
    assert "UnityAsyncJobRegistry.Complete(jobId, () =>" in refresh
    assert "var snapshot = ReadSnapshot(reimportAssets);" in refresh
    assert "AssetDatabase.GetAllAssetPaths()" in refresh
    assert "asset_path_count" in refresh


def test_dashboard_refresh_starts_then_polls_the_same_job(monkeypatch) -> None:
    from backend.host import composition

    calls: list[tuple[str, dict[str, object]]] = []
    job_id = "b" * 32

    class Settings:
        unity_mcp_timeout_seconds = 30
        unity_project_path = "D:/isolated"

    monkeypatch.setattr(import_jobs, "load_dashboard_settings", lambda _request: Settings())
    monkeypatch.setattr(import_jobs, "build_agent_connection_request", lambda _params: {})

    def invoke(_settings, tool_name, arguments, **_kwargs):
        calls.append((tool_name, dict(arguments)))
        payload = (
            {
                "job_id": job_id,
                "before": {"asset_path_count": 10},
                "after": None,
                "status": "queued",
                "requestId": job_id,
            }
            if tool_name == "vrc_refresh_asset_database"
            else {
                "job_id": job_id,
                "before": {"asset_path_count": 10},
                "after": {
                    "asset_path_count": 11,
                    "compile": {
                        "isCompiling": False,
                        "captureComplete": False,
                        "errorCount": 0,
                    },
                },
                "status": "done",
            }
        )
        if tool_name == "vrc_get_compile_errors":
            payload = {
                "ok": True,
                "isCompiling": False,
                "captureComplete": True,
                "hasErrors": False,
                "hasWarnings": False,
                "errorCount": 0,
                "warningCount": 0,
                "errors": [],
                "warnings": [],
                "source": "console_log",
            }
        return backend_values.McpResult(0, "", "", payload)

    monkeypatch.setattr(import_jobs, "invoke_unity_mcp", invoke)

    result = import_jobs.refresh_asset_database_sync(
        {"projectPath": "D:/isolated", "resolvePackages": False}
    )

    assert calls == [
        (
            "vrc_refresh_asset_database",
            {
                "projectPath": "D:/isolated",
                "resolvePackages": False,
                "packageResolveTimeoutSeconds": 120,
            },
        ),
        ("vrc_poll_job", {"job_id": job_id}),
        ("vrc_get_compile_errors", {"includeConsoleFallback": True, "maxErrors": 200}),
    ]
    assert result["before"] == {"asset_path_count": 10}
    assert result["after"]["asset_path_count"] == 11
    assert result["after"]["compile"]["source"] == "console_log"
    assert result["status"] == "done"
    assert result["ok"] is True


@pytest.mark.parametrize("cause_code", ["unity_core_starting", "unity_core_connection_failed"])
def test_dashboard_refresh_retries_poll_when_core_is_starting(monkeypatch, cause_code) -> None:
    from backend.host import composition

    calls: list[str] = []
    sleeps: list[float] = []
    job_id = "c" * 32

    class Settings:
        unity_mcp_timeout_seconds = 30
        unity_project_path = "D:/isolated"

    monkeypatch.setattr(import_jobs, "load_dashboard_settings", lambda _request: Settings())
    monkeypatch.setattr(import_jobs, "build_agent_connection_request", lambda _params: {})
    monkeypatch.setattr(composition.time, "sleep", lambda seconds: sleeps.append(seconds))

    def invoke(_settings, tool_name, _arguments, **_kwargs):
        calls.append(tool_name)
        if tool_name == "vrc_refresh_asset_database":
            return backend_values.McpResult(0, "", "", {"job_id": job_id, "status": "queued"})
        if calls.count("vrc_poll_job") == 1:
            assert _arguments == {"job_id": job_id}
            raise composition.UnityMcpError(
                "Core descriptor is temporarily absent during domain reload.",
                cause_code=cause_code,
                retryable=True,
                core_tool="vrc_poll_job",
            )
        if tool_name == "vrc_get_compile_errors":
            return backend_values.McpResult(
                0, "", "", {"isCompiling": False, "captureComplete": True, "errorCount": 0, "errors": [], "warnings": [], "source": "console_log"}
            )
        assert tool_name == "vrc_poll_job"
        assert _arguments == {"job_id": job_id}
        return backend_values.McpResult(0, "", "", {"job_id": job_id, "status": "done"})

    monkeypatch.setattr(import_jobs, "invoke_unity_mcp", invoke)
    result = import_jobs.refresh_asset_database_sync(
        {"projectPath": "D:/isolated", "resolvePackages": False}
    )

    assert result["status"] == "done"
    assert result["ok"] is True
    assert calls == ["vrc_refresh_asset_database", "vrc_poll_job", "vrc_poll_job", "vrc_get_compile_errors"]
    assert sleeps == [import_jobs.UNITY_ASYNC_JOB_POLL_SECONDS]


@pytest.mark.parametrize("cause_code,error_message", [
    ("unity_core_connection_failed", "Core connection failed."),
    ("unity_editor_window_probe_failed", "VRCForge could not inspect the target Unity editor for a blocking Reload dialog. No Core tool was called."),
])
def test_dashboard_refresh_does_not_retry_non_reload_poll_error(monkeypatch, cause_code, error_message) -> None:
    from backend.host import composition

    calls: list[str] = []
    job_id = "d" * 32

    class Settings:
        unity_mcp_timeout_seconds = 30
        unity_project_path = "D:/isolated"

    monkeypatch.setattr(import_jobs, "load_dashboard_settings", lambda _request: Settings())
    monkeypatch.setattr(import_jobs, "build_agent_connection_request", lambda _params: {})

    def invoke(_settings, tool_name, _arguments, **_kwargs):
        calls.append(tool_name)
        if tool_name == "vrc_refresh_asset_database":
            return backend_values.McpResult(0, "", "", {"job_id": job_id, "status": "queued"})
        raise composition.UnityMcpError(
            error_message,
            cause_code=cause_code,
            retryable=False,
            core_tool="vrc_poll_job",
        )

    monkeypatch.setattr(import_jobs, "invoke_unity_mcp", invoke)
    result = import_jobs.refresh_asset_database_sync(
        {"projectPath": "D:/isolated", "resolvePackages": False}
    )

    assert result["status"] == "pending"
    assert result["job_id"] == job_id
    assert result["error"]["code"] == cause_code
    assert result["commitState"] == "unknown"
    assert result["safeToRetry"] is False
    assert "already submitted" in result["error"]["message"]
    assert result["nextAction"] == {
        "tool": "vrcforge_get_refresh_asset_database_status",
        "arguments": {"projectPath": "D:/isolated", "jobId": job_id},
    }
    assert calls == ["vrc_refresh_asset_database", "vrc_poll_job"]
    from agent_tool_result_contract import normalize_agent_tool_result
    from backend.host.gateway import AgentGateway
    internal = normalize_agent_tool_result(result, fallback_summary="Refresh observation failed", write=True)
    external = AgentGateway._external_mcp_write_result(AgentGateway.__new__(AgentGateway),
        "vrcforge_refresh_asset_database", {"ok": False, "result": result})["outcome"]
    for outcome in (internal, external):
        assert "already submitted" in outcome["summary"]
        assert outcome["error"]["code"] == cause_code
        assert outcome["nextAction"] == result["nextAction"]
        assert outcome["status"] == "unknown" and outcome["safeToRetry"] is False


@pytest.mark.parametrize("status,error", [
    ("done", None),
    ("failed", {"code": "job_not_found", "message": "Async job was not found.", "retryable": False}),
    ("failed", {"code": "refresh_failed", "message": "Asset import failed.", "retryable": False}),
])
def test_unified_poll_preserves_confirmed_terminal_status(monkeypatch, status, error):
    from backend.host import composition

    job_id = "f" * 32
    payload = {"job_id": job_id, "status": status, "error": error}
    monkeypatch.setattr(import_jobs, "invoke_unity_mcp", lambda *_a, **_kw:
        backend_values.McpResult(0, "", "", payload))
    result = import_jobs.poll_unity_async_job_sync(
        object(), {"job_id": job_id, "status": "queued"}, label="refresh asset database", timeout_seconds=30)
    assert result["status"] == status
    assert result["error"] == error
    assert result["ok"] is (status == "done")
    assert "pending" not in result


def test_unified_poll_bounded_wait_keeps_running_job_unknown(monkeypatch):
    from backend.host import composition

    ticks = iter([0.0, 0.0, 1.0])
    monkeypatch.setattr(import_jobs.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(import_jobs.time, "sleep", lambda _seconds: None)
    job_id = "e" * 32
    monkeypatch.setattr(import_jobs, "invoke_unity_mcp", lambda *_a, **_kw:
        backend_values.McpResult(0, "", "", {"job_id": job_id, "status": "running"}))
    result = import_jobs.poll_unity_async_job_sync(
        object(), {"job_id": job_id, "status": "queued"}, label="refresh asset database", timeout_seconds=0)
    assert result["status"] == "pending"
    assert result["pending"] is True
    assert result["job_id"] == job_id
    assert result["error"]["code"] == "async_job_poll_timeout"
    assert "already submitted" in result["error"]["message"]
    assert result["commitState"] == "unknown"
    assert result["safeToRetry"] is False


@pytest.mark.parametrize("foreign", [{"job_id": "b" * 32}, {}, {"job_id": "a" * 32, "tool": "vrc_set_property"}])
def test_refresh_resumes_original_job_after_mismatched_or_unidentified_receipt(monkeypatch, foreign):
    from types import SimpleNamespace
    from types import SimpleNamespace
    from backend.host import composition as ds

    path = "D:/isolated"
    job_id = "a" * 32
    requested = []
    snapshots = iter([
        {"status": "done", **foreign},
        {"job_id": job_id, "tool": "vrc_refresh_asset_database", "status": "running"},
        {"job_id": job_id, "tool": "vrc_refresh_asset_database", "status": "done",
         "after": {"compile": {"captureComplete": True, "isCompiling": False, "errorCount": 0}}},
    ])
    settings = SimpleNamespace(unity_project_path=path, unity_mcp_timeout_seconds=30)
    monkeypatch.setattr(import_jobs, "load_dashboard_settings", lambda _: settings)

    def invoke(_settings, name, arguments, **kwargs):
        requested.append((name, arguments))
        if name == "vrc_refresh_asset_database":
            return backend_values.McpResult(0, "", "", {"status": "queued", "job_id": job_id})
        assert name == "vrc_poll_job" and arguments == {"job_id": job_id}
        return backend_values.McpResult(0, "", "", next(snapshots))

    monkeypatch.setattr(import_jobs, "invoke_unity_mcp", invoke)
    pending = import_jobs.refresh_asset_database_sync({"projectPath": path})
    assert pending["status"] == "pending" and pending["job_id"] == job_id
    assert pending["error"]["code"] == ("async_job_tool_mismatch" if "tool" in foreign else "async_job_identity_mismatch")
    next_action = pending["nextAction"]
    assert next_action["arguments"] == {"projectPath": path, "jobId": job_id}
    tool = ds.AGENT_GATEWAY._tools[next_action["tool"]]
    assert tool.polling and not tool.write
    still_running = tool.handler(next_action["arguments"])
    assert still_running["status"] == "pending" and still_running["nextAction"] == next_action
    done = tool.handler(still_running["nextAction"]["arguments"])
    assert done["ok"] is True and done["job_id"] == job_id and done["status"] == "done"
    assert [name for name, _ in requested] == ["vrc_refresh_asset_database"] + ["vrc_poll_job"] * 3


@pytest.mark.parametrize("tool", ["vrcforge_get_unitypackage_import_status", "vrcforge_get_setup_outfit_status",
                                  "vrcforge_get_build_test_status", "vrcforge_get_avatar_upload_status"])
@pytest.mark.parametrize("reply", [{"jobId": "b" * 32}, {}])
def test_status_queries_reject_foreign_or_missing_identity_before_adopting_terminal_result(monkeypatch, tool, reply):
    from types import SimpleNamespace
    from backend.host import composition as ds

    monkeypatch.setattr("execution_target.validate_execution_target", lambda *args, **kwargs: None)
    for owner in (job_status, build):
        monkeypatch.setattr(owner, "load_dashboard_settings", lambda _: SimpleNamespace(unity_project_path="D:/isolated"))
        monkeypatch.setattr(owner, "invoke_unity_mcp", lambda *args, **kwargs:
                            backend_values.McpResult(0, "", "", {"ok": True, "status": "completed", **reply}))
    monkeypatch.setattr(build, "UnityMcpCoreClient", lambda *_args, **_kwargs: SimpleNamespace(
        _request=lambda *_a, **_k: {"status": "completed", "result": {"ok": True, "status": "completed", **reply}},
    ))
    with pytest.raises(ds.UnityMcpError) as exc:
        ds.AGENT_GATEWAY._tools[tool].handler({"jobId": "a" * 32, "projectPath": "D:/isolated",
                                              "executionTarget": {"scope": "project"}})
    assert exc.value.cause_code == "async_job_identity_mismatch"


def test_retryable_poll_connection_failure_still_respects_deadline(monkeypatch):
    from backend.host import composition

    ticks = iter([0.0, 0.0, 0.0, 2.0])
    sleeps = []
    calls = []
    monkeypatch.setattr(import_jobs.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(import_jobs.time, "sleep", sleeps.append)
    job_id = "c" * 32

    def disconnected(_settings, name, arguments, **_kwargs):
        calls.append((name, arguments))
        raise composition.UnityMcpError(
            "Unity MCP Core connection failed during reload.",
            cause_code="unity_core_connection_failed", retryable=True, core_tool=name)

    monkeypatch.setattr(import_jobs, "invoke_unity_mcp", disconnected)
    result = import_jobs.poll_unity_async_job_sync(
        object(), {"job_id": job_id, "status": "running"}, label="refresh asset database", timeout_seconds=1)
    assert result["status"] == "pending"
    assert result["error"]["code"] == "unity_core_connection_failed"
    assert result["error"]["retryable"] is True
    assert result["job_id"] == job_id
    assert result["commitState"] == "unknown"
    assert result["safeToRetry"] is False
    assert calls == [("vrc_poll_job", {"job_id": job_id})]
    assert sleeps == [import_jobs.UNITY_ASYNC_JOB_POLL_SECONDS]


@pytest.mark.parametrize(
    ("compile_payload", "expected_status", "expected_verification"),
    [
        (None, "done", "unknown"),
        ({"isCompiling": True, "captureComplete": True, "errorCount": 0}, "pending", "pending"),
        ({"isCompiling": False, "captureComplete": True, "source": "compilation_pipeline",
          "capturedAt": "2026-10-13T00:59:37Z", "errorCount": 1, "errors": [{"message": "CS1002"}]}, "failed", "failed"),
    ],
)
def test_dashboard_refresh_fallback_preserves_incomplete_and_failed_compile_states(
    monkeypatch, compile_payload, expected_status, expected_verification
) -> None:
    from backend.host import composition

    job_id = "e" * 32
    calls: list[str] = []

    class Settings:
        unity_mcp_timeout_seconds = 30
        unity_project_path = "D:/isolated"

    monkeypatch.setattr(import_jobs, "load_dashboard_settings", lambda _request: Settings())
    monkeypatch.setattr(import_jobs, "build_agent_connection_request", lambda _params: {})

    def invoke(_settings, tool_name, _arguments, **_kwargs):
        calls.append(tool_name)
        if tool_name == "vrc_refresh_asset_database":
            return backend_values.McpResult(0, "", "", {"job_id": job_id, "status": "queued"})
        if tool_name == "vrc_poll_job":
            return backend_values.McpResult(
                0, "", "", {"job_id": job_id, "status": "done", "before": {"observedAtUtc": "2026-10-13T00:59:31Z"},
                            "after": {"compile": {"isCompiling": False, "captureComplete": False, "errorCount": 0}}}
            )
        return backend_values.McpResult(
            0,
            "",
            "",
            compile_payload if compile_payload is not None else {},
        )

    monkeypatch.setattr(import_jobs, "invoke_unity_mcp", invoke)
    result = import_jobs.refresh_asset_database_sync({"projectPath": "D:/isolated"})

    assert result["status"] == expected_status
    assert result["verification"]["state"] == expected_verification
    if compile_payload is None:
        assert result["completionKnown"] is True
        assert result["verificationWarning"]
    assert calls == ["vrc_refresh_asset_database", "vrc_poll_job", "vrc_get_compile_errors"]


def test_dashboard_refresh_does_not_use_transport_complete_as_job_completion(monkeypatch) -> None:
    from backend.host import composition

    job_id = "f" * 32
    calls: list[str] = []

    class Settings:
        unity_mcp_timeout_seconds = 30
        unity_project_path = "D:/isolated"

    monkeypatch.setattr(import_jobs, "load_dashboard_settings", lambda _request: Settings())
    monkeypatch.setattr(import_jobs, "build_agent_connection_request", lambda _params: {})

    def invoke(_settings, tool_name, _arguments, **_kwargs):
        calls.append(tool_name)
        return backend_values.McpResult(
            0,
            "",
            "",
            {"job_id": job_id, "status": "pending", "resultType": "complete"},
        )

    monkeypatch.setattr(import_jobs, "invoke_unity_mcp", invoke)
    result = import_jobs.refresh_asset_database_sync({"projectPath": "D:/isolated"})

    assert result["status"] == "pending"
    assert result["operationStatus"] == "pending"
    assert calls == ["vrc_refresh_asset_database"]
