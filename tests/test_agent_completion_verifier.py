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


def test_finalize_tolerates_unreadable_diagnostics_without_double_read_gate() -> None:
    verifier = UnityConsoleCompletionVerifier(
        lambda _params: (_ for _ in ()).throw(ConnectionError("socket unavailable")),
        timeout_seconds=2,
        poll_seconds=0.01,
        sleep=lambda _s: None,
    )
    baseline = verifier.capture_baseline("unity_refresh_console", {})
    result = verifier.finalize(
        "unity_refresh_console",
        {},
        baseline,
        {"ok": True, "status": "done"},
    )
    assert result["consoleErrors"] == []
    assert result["consoleVerification"]["status"] == "passed"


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
