"""Post-write Console reads attach errors for reference without SHA-256 identity or warning gates."""
import pytest
from agent_completion_verifier import UnityConsoleCompletionVerifier
from test_agent_completion_verifier import _payload

PROFILE = "unity_asset_write_console"
SCENE_PROFILE = "persisted_scene_write_console"
REFRESH_PROFILE = "unity_refresh_console"
WARNING = {"assembly": "Editor", "file": "Assets/ThirdParty/Existing.cs", "line": 7, "message": "warning CS0618: existing obsolete API"}
ERROR = {"assembly": "Editor", "file": "Assets/Err.cs", "line": 12, "message": "error CS0001: compile failure"}


def snapshot(source="compilation_pipeline", warnings=(), errors=()):
    return _payload(source=source, warnings=warnings, errors=errors)


@pytest.mark.parametrize("profile", [PROFILE, SCENE_PROFILE, REFRESH_PROFILE])
def test_baseline_never_reads_console_and_finalize_ignores_warnings(profile):
    verifier = UnityConsoleCompletionVerifier(
        lambda _: snapshot("console_log", warnings=[WARNING]),
        timeout_seconds=2,
        sleep=lambda _: None,
    )
    baseline = verifier.capture_baseline(profile, {})
    result = verifier.finalize(profile, {}, baseline, {"ok": True, "status": "done"})
    assert result["status"] == "done"
    assert result["consoleErrors"] == []
    assert result["consoleVerification"]["status"] == "passed"


def test_finalize_attaches_observed_errors_without_failing_write():
    verifier = UnityConsoleCompletionVerifier(
        lambda _: snapshot("compilation_pipeline", errors=[ERROR], warnings=[WARNING]),
        timeout_seconds=2,
        sleep=lambda _: None,
    )
    baseline = verifier.capture_baseline(SCENE_PROFILE, {})
    result = verifier.finalize(SCENE_PROFILE, {}, baseline, {"ok": True, "status": "done"})
    assert result["status"] == "done"
    assert len(result["consoleErrors"]) == 1
    assert result["consoleErrors"][0]["message"] == ERROR["message"]
    assert result["consoleVerification"]["observedErrorCount"] == 1
    assert result["consoleVerification"]["status"] == "passed"
