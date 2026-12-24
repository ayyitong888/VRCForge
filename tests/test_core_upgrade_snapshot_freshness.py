from copy import deepcopy
import json
from pathlib import Path

import pytest
from backend.agent import retry as agent_retry
from backend.workspace import projects as workspace_projects
from backend.unity import core_install
from backend.workspace import processes as workspace_processes


@pytest.fixture
def status(monkeypatch, tmp_path):
    project = tmp_path / "project"
    descriptor = project / "Library/VRCForge/mcp-core.json"
    descriptor.parent.mkdir(parents=True)
    descriptor.write_text("{}")
    expected = {"coreIdentity": "vrcforge.unity-core", "coreVersion": "1.7.10", "toolContractVersion": "94",
                "protocolRange": {"minimum": "2026-07-28", "maximum": "2026-07-28"}, "versionSource": "compiled_constant"}
    snapshot = {"source": "compilation_pipeline", "capturedAt": "2026-09-06T09:41:00+09:00", "captureComplete": True,
                "isCompiling": False, "errorCount": 0, "warningCount": 0}
    diagnostic = {"coreInfo": {**expected, "instanceId": "same-instance", "processId": 25008,
                              "compileSnapshot": deepcopy(snapshot)},
                  "compileResult": {"isError": False, "structuredContent": {"success": True,
                                    "data": {**snapshot, "unityProcessId": 25008, "ok": True}}},
                  "transportError": "", "handshakeError": None,
                  "handshakeVerified": True, "compileReplyReceived": True}
    monkeypatch.setattr(workspace_projects, "resolve_target_project", lambda _: str(project))
    monkeypatch.setattr(core_install, "_resolve_install_source_assets", lambda: tmp_path / "source")
    monkeypatch.setattr(core_install, "_unity_core_compiled_identity", lambda _: expected)
    monkeypatch.setattr(core_install, "probe_unity_mcp_core_diagnostics", lambda *args, **kwargs: diagnostic)
    monkeypatch.setattr(core_install, "_signal_installed_unity_core_refresh", lambda *args: pytest.fail("read status must not refresh"))
    def call(installed="2026-09-06T09:40:51+09:00", **options):
        return core_install.core_upgrade_status_sync({"projectPath": str(project), "installedAt": installed, **options})
    return diagnostic, call


@pytest.mark.parametrize("patch", [
    {"capturedAt": "2026-09-06T09:14:10+09:00"},
    {"capturedAt": ""},
    {"capturedAt": "invalid"},
    {"capturedAt": "2026-09-06T09:41:00"},
    {"isCompiling": None},
    {"captureComplete": False},
])
def test_old_or_unknown_actual_compile_snapshot_cannot_report_ready(status, patch):
    diagnostics, call = status
    diagnostics["coreInfo"]["compileSnapshot"].update(patch)
    # A newly captured console response must not replace actual compile evidence.
    result = call()
    assert result["runtimeIdentityMatchesTarget"] is True
    assert result["ready"] is False


def test_console_only_snapshot_is_not_compilation_proof(status):
    diagnostics, call = status
    diagnostics["coreInfo"].pop("compileSnapshot")
    diagnostics["compileResult"]["structuredContent"]["data"]["source"] = "console_log"
    assert call()["ready"] is False


@pytest.mark.parametrize("installed", ["bad", "2026-09-06T09:40:51"])
def test_unknown_install_time_cannot_report_post_install_ready(status, installed):
    _, call = status
    assert call(installed)["ready"] is False


def test_completed_fresh_snapshot_can_pass_without_forcing_a_new_instance(status):
    _, call = status
    result = call("2026-09-06T00:40:51Z")
    assert result["ready"] is True  # Same identity can legitimately remain/reload.


def test_fresh_compilation_in_progress_still_waits(status):
    diagnostics, call = status
    diagnostics["coreInfo"]["compileSnapshot"]["isCompiling"] = True
    assert call()["ready"] is False


def test_health_query_without_install_boundary_preserves_existing_ready(status):
    _, call = status
    assert call("")["ready"] is True


def test_readiness_accepts_the_production_core_compile_reply(tmp_path, status):
    from test_component_property_checkpoint_runtime import run
    from test_curve_fx_authoring_runtime_contract import method

    assets = Path(__file__).resolve().parents[1] / "Assets/VRCForge"
    reader = (assets / "Editor/CompileErrorReader.cs").read_text(encoding="utf-8-sig")
    from unity_core_test_source import core_source

    server = core_source("Transport") + "\n" + core_source()
    contract = "\n".join(
        "namespace " + (assets / "Core/MCP" / name).read_text(encoding="utf-8-sig").split("\nnamespace ", 1)[1]
        for name in ("VRCForgeCommandAttribute.cs", "VRCForgeInputAttribute.cs", "VRCForgeToolResult.cs")
    )
    # Stub the Unity API for an idle editor with a complete compilation capture.
    # The reader, command result, and Core wire projection are production C#.
    probe = r'''
namespace UnityEngine {
    public enum LogType { Error, Assert, Warning, Log, Exception }
    public static class Application {
        public delegate void LogCallback(string condition, string stackTrace, LogType type);
        public static event LogCallback logMessageReceivedThreaded;
    }
}
namespace UnityEditor {
    public static class AssemblyReloadEvents {
        public static event Action beforeAssemblyReload;
    }
    public sealed class InitializeOnLoadAttribute : Attribute { }
    public static class EditorApplication {
        public static bool isCompiling => false;
    }
    public static class SessionState {
        public static string GetString(string key, string fallback) => fallback;
        public static bool GetBool(string key, bool fallback) => true;
        public static void SetString(string key, string value) { }
        public static void SetBool(string key, bool value) { }
    }
}
namespace UnityEditor.Compilation {
    public enum CompilerMessageType { Error, Warning }
    public struct CompilerMessage {
        public CompilerMessageType type;
        public string file, message;
        public int line, column;
    }
    public static class CompilationPipeline {
        public static event Action<object> compilationStarted, compilationFinished;
        public static event Action<string, CompilerMessage[]> assemblyCompilationFinished;
    }
}
class Probe {
    CORE_WIRE_PROJECTOR
    static void Main() {
        var reply = ToolResult(VRCForge.Editor.CompileErrorReader.HandleCommand(new JObject()), true);
        Console.WriteLine(new JObject {
            ["processId"] = Environment.ProcessId,
            ["compileResult"] = reply,
        }.ToString(Formatting.None));
    }
}
'''.replace("CORE_WIRE_PROJECTOR", method(server, "private static JObject ToolResult(object value, bool modern)"))
    live = json.loads(run(tmp_path, "\n".join((reader, contract, probe))))

    diagnostics, call = status
    diagnostics["coreInfo"]["processId"] = live["processId"]
    diagnostics["compileResult"] = live["compileResult"]
    receipt = call("")
    assert receipt["status"] == "ready", receipt.get("missingFields", receipt["status"])
    assert receipt["ready"] is True and receipt["processIdentityStatus"] == "matched"


@pytest.mark.parametrize("field", ["coreInfo.processId", "compileResult.unityProcessId"])
def test_verified_live_read_can_be_ready_without_both_pids(status, field):
    diagnostics, call = status
    section, key = field.split(".")
    payload = diagnostics[section] if section == "coreInfo" else diagnostics[section]["structuredContent"]["data"]
    payload.pop(key)

    for receipt in (call(""), call()):
        assert receipt["status"] == "ready" and receipt["ready"] is True
        assert receipt["coreConnected"] and receipt["handshakeVerified"] and receipt["compileReplyReceived"]
        assert receipt["processIdentityStatus"] == "unknown" and "nextAction" not in receipt


def test_received_incomplete_read_is_reported_immediately(status):
    diagnostics, call = status
    diagnostics["compileResult"]["structuredContent"]["data"].pop("isCompiling")
    receipt = call("")
    assert receipt["status"] == "core_read_incomplete" and receipt["ready"] is False
    assert receipt["coreConnected"] and receipt["handshakeVerified"] and receipt["compileReplyReceived"]
    assert "compileResult.isCompiling" in receipt["missingFields"]
    assert "nextAction" not in receipt and receipt["recommendedAction"]


def test_tool_envelope_does_not_prove_the_handshake(status):
    diagnostics, call = status
    diagnostics["handshakeVerified"] = False
    for receipt in (call(""), call()):
        assert receipt["ready"] is False and receipt["handshakeVerified"] is False
        assert receipt["status"] == "core_read_incomplete" and "nextAction" not in receipt


def test_missing_reply_keeps_the_waiting_state(status):
    diagnostics, call = status
    diagnostics["compileResult"] = {"structuredContent": {"data": diagnostics["coreInfo"]["compileSnapshot"]}}
    diagnostics["compileReplyReceived"] = False
    for receipt in (call(""), call()):
        assert receipt["status"] == "waiting_for_core_read"
        assert receipt["ready"] is False and receipt["compileReplyReceived"] is False and receipt["nextAction"]


@pytest.mark.parametrize(("refresh", "relation", "count"), [
    ("", None, None),
    ("invalid", None, None),
    ("2026-09-06T09:50:00+09:00", False, None),
    ("2026-09-06T09:40:00+09:00", True, 0),
])
def test_health_reply_attributes_compile_count_to_refresh(status, refresh, relation, count):
    _, call = status
    receipt = call("", refreshedAt=refresh)
    assert receipt["ready"] is True
    assert receipt["console"]["capturedAt"] == "2026-09-06T09:41:00+09:00"
    assert receipt["compileSnapshotAfterRefresh"] is relation
    assert receipt["consoleErrorCount"] == count


@pytest.mark.parametrize(("refresh", "after_refresh"), [
    ("2026-09-06T09:50:00+09:00", False),
    ("invalid", None),
])
def test_post_install_readiness_is_bound_independently_of_a_later_or_unknown_refresh(status, refresh, after_refresh):
    from core_upgrade_readiness import ready_process_binding

    _, call = status
    receipt = call(refreshedAt=refresh)
    assert receipt["ready"] is True and receipt["compileSnapshotFresh"] is True
    assert receipt["compileSnapshotAfterRefresh"] is after_refresh
    assert receipt["consoleErrorCount"] == 0
    assert ready_process_binding(receipt)["installedAt"] == receipt["installedAt"]


@pytest.mark.parametrize("console_readable", [True, False])
def test_existing_core_with_live_read_is_ready_without_a_new_compile(status, console_readable):
    from core_upgrade_readiness import ready_process_binding

    diagnostics, call = status
    incomplete = {"captureComplete": False, "capturedAt": ""}
    diagnostics["coreInfo"]["compileSnapshot"].update(incomplete)
    diagnostics["compileResult"]["structuredContent"]["data"].update(
        capturedAt="", captureComplete=console_readable,
        source="console_log" if console_readable else "unavailable",
    )

    receipt = call("")
    assert receipt["status"] == "ready" and receipt["ready"] is True
    assert receipt["compileSnapshotFresh"] is False
    assert receipt["consoleErrorCount"] is None
    assert receipt["console"]["errorCount"] == 0
    assert ready_process_binding(receipt)["processId"] == 25008
    assert call()["ready"] is False


@pytest.mark.parametrize("unavailable", ["transport", "handshake", "tool", "other_process", "editor_compiling"])
def test_health_query_requires_a_usable_live_core_read(status, unavailable):
    diagnostics, call = status
    if unavailable == "transport":
        diagnostics["transportError"] = "connection closed during diagnostics"
    elif unavailable == "handshake":
        diagnostics["handshakeError"] = {"message": "project binding rejected"}
    elif unavailable == "tool":
        diagnostics["compileResult"]["isError"] = True
    elif unavailable == "other_process":
        diagnostics["compileResult"]["structuredContent"]["data"]["unityProcessId"] = 28000
    else:
        diagnostics["compileResult"]["structuredContent"]["data"]["isCompiling"] = True
    assert call("")["ready"] is False


@pytest.mark.parametrize("refresh", ["", "2026-07-01T00:00:00Z"])
def test_stale_console_counts_are_only_historical(status, refresh):
    diagnostics, call = status
    diagnostics["coreInfo"]["compileSnapshot"].update(capturedAt="2026-08-01T00:00:00Z", errorCount=2)
    receipt = call(refreshedAt=refresh)
    assert receipt["status"] == "waiting_for_post_install_compile"
    assert receipt["console"]["errorCount"] == 2 and receipt["consoleErrorCount"] is None
    assert receipt["nextAction"]["arguments"]["installedAt"] == receipt["installedAt"]


@pytest.mark.parametrize("refresh", ["", "2026-09-06T09:50:00+09:00"])
def test_verified_compile_failure_enters_existing_failure_channel(status, refresh):
    from agent_tool_result_contract import normalize_agent_tool_result

    diagnostics, call = status
    diagnostics["coreInfo"]["compileSnapshot"].update(errorCount=1, errors=[{"message": "CS1001"}])
    receipt = call(refreshedAt=refresh)
    assert receipt["console"]["errors"] == [{"message": "CS1001"}]
    assert receipt["consoleErrorCount"] == 1 and "nextAction" not in receipt
    assert normalize_agent_tool_result(receipt, fallback_summary="status", write=False)["status"] == "failed"


def test_unscoped_old_or_other_project_log_is_only_a_hint_after_install(status, monkeypatch, tmp_path):
    _, call = status
    project = tmp_path / "project"
    (project / "Library/VRCForge/mcp-core.json").unlink()
    source = project / "Assets/VRCForge/Editor/MCP/VRCForgeMcpCoreServer.cs"
    source.parent.mkdir(parents=True)
    source.touch()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    log = tmp_path / "Unity/Editor/Editor.log"
    log.parent.mkdir(parents=True)
    log.write_text("-projectPath\nother-project\n[VRCForge MCP] Core failed to start: old failure\n", encoding="utf-8")
    monkeypatch.setattr(workspace_processes, "_unity_editor_process_state", lambda _: "running")
    receipt = call()
    assert receipt["status"] == "waiting_for_domain_reload"
    assert receipt["nextAction"]["tool"] == "unity_core_upgrade_status"
    assert receipt["diagnostics"]["startupDiagnostic"]["message"] == "old failure"
    assert receipt["toolExecutionStatus"] == "ok"
    assert call("")["status"] == "core_start_failed"


@pytest.mark.parametrize("ending", ["ready", "timeout", "cancel", "compile_failed"])
def test_native_core_read_waits_without_replaying_installer(tmp_path, monkeypatch, status, ending):
    import core_upgrade_readiness as cr
    from tests.test_native_runtime_gateway import call, run, setup_gateway

    name = "vrcforge_core_upgrade_status"
    diagnostics, read_status = status
    args = {"projectPath": str(tmp_path / "project"), "installedAt": "2026-09-06T09:40:51+09:00"}
    reads = []
    clock = [0.0]
    def read(params):
        reads.append((params["projectPath"], params["installedAt"]))
        waiting = ending in {"timeout", "cancel"} or len(reads) == 1
        diagnostics["coreInfo"]["compileSnapshot"].update(
            isCompiling=waiting, errorCount=int(not waiting and ending == "compile_failed")
        )
        return read_status(params["installedAt"])

    gateway, model, _ = setup_gateway(tmp_path, [
        call("status", name, args), {"role": "assistant", "content": "Checked."},
    ])
    gateway.register_tool("vrcforge_install_unity_core", "Install Core.", "write",
                          lambda _: pytest.fail("installer replayed"), write=True)

    def wait(delay, **_):
        clock[0] += delay
        if ending == "cancel":
            gateway.turns.cancellation.request_runtime_cancel({"sessionId": "native-session", "clientTurnId": "native-turn"})
            return False
        return True

    bounded_wait = cr.await_core_upgrade_snapshot
    monkeypatch.setattr(cr, "await_core_upgrade_snapshot",
                        lambda read, wait: bounded_wait(read, wait, timeout=8, clock=lambda: clock[0]))
    gateway.register_tool(name, "Check Core.", "read/debug", read, await_observation=cr.await_core_upgrade_snapshot, write=False)
    monkeypatch.setattr(agent_retry, "wait_for_provider_retry", wait)
    result = run(gateway, tmp_path / "project")
    assert len(set(reads)) == 1 and reads[0][1] == args["installedAt"]
    assert [step["tool"] for step in result["steps"]] == [name]
    if ending == "cancel":
        assert len(model.requests) == 1
        assert len(reads) == 1
        assert result["plan"]["nextStep"] == "cancelled"
    elif ending == "timeout":
        assert len(model.requests) == 2 and len(reads) == 3
        tool_history = "\n".join(message["content"] for message in model.requests[-1]["messages"] if message["role"] == "tool")
        assert "tool_poll_timeout" in tool_history and args["installedAt"] in tool_history
    else:
        assert len(model.requests) == 2 and len(reads) == 2
        assert result["steps"][0]["result"]["status"] == ending
        assert result["steps"][0]["outcome"]["status"] == ("ok" if ending == "ready" else "failed")
