from __future__ import annotations

from pathlib import Path

import pytest

from agent_completion_verifier import (
    AgentCompletionVerificationError,
    UnityConsoleCompletionVerifier,
)


def _payload(
    *,
    compiling: bool = False,
    complete: bool = True,
    errors=None,
    warnings=None,
    source: str = "compilation_pipeline",
):
    return {
        "ok": True,
        "result": {
            "data": {
                "ok": True,
                "isCompiling": compiling,
                "captureComplete": complete,
                "truncated": False,
                "capturedAt": "2026-08-10T00:00:00Z",
                "source": source,
                "errors": list(errors or []),
                "warnings": list(warnings or []),
            }
        },
    }


def test_capture_baseline_does_not_pull_diagnostics_or_block_when_compiling() -> None:
    calls = 0

    def reader(_params):
        nonlocal calls
        calls += 1
        return _payload(compiling=True)

    verifier = UnityConsoleCompletionVerifier(reader)
    baseline = verifier.capture_baseline("persisted_scene_write_console", {"projectPath": "A"})
    assert calls == 0
    assert baseline["profile"] == "persisted_scene_write_console"


def test_capture_baseline_rejects_unknown_profile() -> None:
    verifier = UnityConsoleCompletionVerifier(lambda _params: _payload())
    with pytest.raises(AgentCompletionVerificationError, match="Unsupported"):
        verifier.capture_baseline("unknown_profile", {})


def test_finalize_waits_for_compile_then_reads_once_without_failing_on_warnings() -> None:
    warning = {"assembly": "Editor", "file": "Assets/Warn.cs", "line": 3, "message": "warning CS0219: unused"}
    reads = [_payload(compiling=True), _payload(warnings=[warning])]
    sleeps: list[float] = []
    verifier = UnityConsoleCompletionVerifier(
        lambda _params: reads.pop(0),
        timeout_seconds=2,
        poll_seconds=0.01,
        sleep=sleeps.append,
    )
    baseline = verifier.capture_baseline("persisted_scene_write_console", {"projectPath": "A"})
    result = verifier.finalize(
        "persisted_scene_write_console",
        {"projectPath": "A"},
        baseline,
        {"ok": True, "status": "done"},
    )
    assert reads == []
    assert len(sleeps) == 1
    assert result["consoleErrors"] == []
    assert result["consoleVerification"]["status"] == "passed"
    assert result["status"] == "done"


def test_finalize_attaches_console_errors_for_reference_without_failing_write() -> None:
    error = {"assembly": "Editor", "file": "Assets/Err.cs", "line": 9, "message": "error CS1002: ; expected"}
    verifier = UnityConsoleCompletionVerifier(
        lambda _params: _payload(errors=[error], source="console_log"),
        timeout_seconds=2,
        poll_seconds=0.01,
        sleep=lambda _s: None,
    )
    baseline = verifier.capture_baseline("unity_asset_write_console", {})
    result = verifier.finalize(
        "unity_asset_write_console",
        {},
        baseline,
        {"ok": True, "status": "done"},
    )
    assert len(result["consoleErrors"]) == 1
    assert result["consoleErrors"][0]["message"] == error["message"]
    assert result["consoleVerification"]["status"] == "passed"
    assert result["consoleVerification"]["observedErrorCount"] == 1
    assert result["status"] == "done"


@pytest.mark.parametrize("mode", ["unreadable", "compiling"])
def test_unavailable_diagnostics_neither_certify_nor_fail_the_write(mode) -> None:
    calls = []

    def read(params):
        calls.append(params)
        if mode == "unreadable":
            raise OSError("socket unavailable")
        return _payload(compiling=True)

    verifier = UnityConsoleCompletionVerifier(
        read, timeout_seconds=2, monotonic=iter((0, 0, 2)).__next__,
        sleep=lambda _s: pytest.fail("An unavailable or expired observation must not extend the wait."),
    )
    baseline = verifier.capture_baseline("unity_refresh_console", {})
    result = verifier.finalize(
        "unity_refresh_console",
        {},
        baseline,
        {"ok": True, "status": "done", "committed": True, "readbackVerified": True,
         "readback": {"verified": True}, "persistenceState": "persisted"},
    )
    assert result["consoleErrors"] == []
    assert len(calls) == 1
    assert result["ok"] and result["status"] == "done"
    diagnostic = result["consoleVerification"]
    assert diagnostic["status"] == mode
    assert "No Console errors" not in diagnostic["summary"]
    from agent_tool_result_contract import native_success_receipt, normalize_agent_tool_result
    from agent_task_loop import AgentTaskLoop
    outcome = normalize_agent_tool_result(result, write=True)
    action = AgentTaskLoop("Edit").record_action(kind="write", tool="fixture_write", arguments={},
                                                 raw_result=result, outcome=outcome)
    assert action["status"] == "completed"
    projected = native_success_receipt({**action, "result": result})
    assert projected["consoleVerification"]["status"] == mode
    assert projected["consoleVerification"]["summary"] == diagnostic["summary"]
    if mode == "unreadable":
        assert diagnostic["readFailure"]["exceptionType"] == "OSError"
    else:
        assert diagnostic["isCompiling"] is True


def test_compile_error_reader_csharp_removes_sha256_identity_digests() -> None:
    root = Path(__file__).resolve().parents[1]
    source = (root / "Assets" / "VRCForge" / "Editor" / "CompileErrorReader.cs").read_text(
        encoding="utf-8"
    )
    assert "CompilationPipeline.compilationFinished += OnCompilationFinished" in source
    assert '["severity"] = message.type == CompilerMessageType.Error ? "error" : "warning"' in source
    assert "InspectCurrentProcessIdentity" not in source
    assert "Sha256File" not in source
    assert "unityExecutableDigest" not in source
    assert "projectPathDigest" not in source
