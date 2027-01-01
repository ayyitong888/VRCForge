from backend.unity import import_jobs
from copy import copy
from pathlib import Path

import pytest

from backend.common import values as backend_values
from backend.host import composition
from agent_tool_result_contract import normalize_agent_tool_result
from backend.host.gateway import AgentGateway
from agent_completion_verifier import UnityConsoleCompletionVerifier


def _result(status: str, compile_payload: dict | None) -> dict:
    if compile_payload is not None:
        compile_payload = {"isCompiling": False, "captureComplete": True, "source": "compilation_pipeline",
                           "capturedAt": "2026-10-13T00:59:37Z", **compile_payload}
    return {
        "job_id": "a" * 32,
        "status": status,
        "before": {"observedAtUtc": "2026-10-13T00:59:31Z"},
        "after": {"compile": compile_payload} if compile_payload is not None else None,
    }


def test_refresh_done_with_compile_error_is_failed() -> None:
    result = import_jobs.normalize_refresh_asset_database_outcome(
        _result("done", {"errorCount": 1, "errors": [{"message": "CS1002"}]})
    )
    assert result["ok"] is False
    assert result["status"] == "failed"
    assert result["operationStatus"] == "failed"
    assert result["verification"]["state"] == "failed"
    assert result["error"]["code"] == "unity_compile_failed"
    assert result["commitState"] == "unknown"
    assert result["commitStateKnown"] is False
    assert result["completionKnown"] is True


def test_refresh_done_with_clean_compile_is_complete() -> None:
    result = import_jobs.normalize_refresh_asset_database_outcome(
        _result("done", {"errorCount": 0, "warningCount": 0, "errors": []})
    )
    assert result["ok"] is True
    assert result["status"] == "done"
    assert result["operationStatus"] == "success"
    assert result["verification"]["state"] == "passed"
    assert result["commitState"] == "unknown"
    assert result["commitStateKnown"] is False
    assert result["completionKnown"] is True
    outcome = normalize_agent_tool_result(result, fallback_summary="Refresh asset database", write=True)
    assert outcome["status"] == "done"
    assert "success" not in outcome
    assert outcome["verification"]["state"] == "passed"


@pytest.mark.parametrize("job_state", ["queued", "running", "scheduled"])
def test_refresh_without_after_compile_keeps_observed_pending_phase(job_state) -> None:
    result = import_jobs.normalize_refresh_asset_database_outcome(_result(job_state, None))
    assert result["lastKnownStatus"] == job_state
    assert import_jobs.normalize_refresh_asset_database_outcome(result)["lastKnownStatus"] == job_state
    assert result["ok"] is False
    assert result["status"] == "pending"
    assert result["operationStatus"] == "pending"
    assert result["verification"]["state"] == "pending"
    assert result["commitState"] == "unknown"
    assert result["commitStateKnown"] is False
    assert result["completionKnown"] is False


def test_historical_resolver_submission_is_not_dependency_verification() -> None:
    # Job 6e92acd43a184211965ce4b60c5e9662 had a fresh clean compilation
    # and a terminal refresh, but the only package receipt was "started".
    raw = _result("done", {"errorCount": 0})
    raw["packageResolve"] = {"requested": True, "completed": False, "status": "started"}
    result = import_jobs.normalize_refresh_asset_database_outcome(raw)
    assert result["status"] == "unknown"
    assert result["completionKnown"] is False and result["safeToRetry"] is False
    raw["after"]["packageResolve"] = {"requested": True, "completed": True, "status": "verified"}
    result = import_jobs.normalize_refresh_asset_database_outcome(raw)
    assert result["status"] == "done" and result["packageResolve"]["status"] == "verified"


@pytest.mark.parametrize("error_count", [0, 1])
def test_previous_compilation_cannot_verify_or_fail_a_new_refresh(error_count: int) -> None:
    raw = _result("done", {"errorCount": error_count, "capturedAt": "2026-10-13T00:59:30Z"})
    result = import_jobs.normalize_refresh_asset_database_outcome(raw)
    assert result["ok"] is True
    assert result["verification"]["state"] == "unknown"


def test_real_refresh_failure_record_survives_extraction_and_outcome_normalization() -> None:
    # Minimal portable reproduction of the real done-job / failed-compile envelope.
    raw = _result("done", {"errorCount": 1, "errors": [{"message": "CS0117: missing payload field"}]})
    raw.update({"completionKnown": False, "scheduledStatus": "scheduled", "ok": True})
    result = backend_values.McpResult(
        exit_code=1,
        stdout="",
        stderr="",
        payload={"structuredContent": {"ok": False, "result": raw}},
    )
    extracted = backend_values.extract_tool_result_payload(result)
    normalized = import_jobs.normalize_refresh_asset_database_outcome(extracted)
    outcome = normalize_agent_tool_result(
        normalized,
        fallback_summary="Refresh asset database",
        write=True,
    )

    assert normalized["status"] == "failed"
    assert normalized["ok"] is False
    assert normalized["error"]["code"] == "unity_compile_failed"
    assert normalized["completionKnown"] is True
    assert normalized["commitState"] == "unknown"
    assert normalized["commitStateKnown"] is False
    assert outcome["status"] == "partial"
    assert "success" not in outcome
    assert outcome["verification"]["state"] == "needs_user_action"
    assert outcome["error"]["code"] == "unity_compile_failed"


def test_compile_snapshot_in_progress_is_pending_even_with_zero_errors() -> None:
    result = import_jobs.normalize_refresh_asset_database_outcome(
        _result("done", {"isCompiling": True, "captureComplete": True, "errorCount": 0})
    )
    assert result["ok"] is False
    assert result["status"] == "pending"
    assert result["completionKnown"] is False


def test_done_refresh_keeps_unknown_compilation_separate_from_execution() -> None:
    for compile_payload in (
        {"isCompiling": False, "captureComplete": False, "errorCount": 0},
        {"isCompiling": False, "captureComplete": True, "staleness": "stale", "errorCount": 0},
    ):
        result = import_jobs.normalize_refresh_asset_database_outcome(_result("done", compile_payload))
        assert result["ok"] is True
        assert result["status"] == "done"
        assert result["verification"]["state"] == "unknown"


def test_done_refresh_without_compile_evidence_does_not_claim_compile_success() -> None:
    for compile_payload in (None, {"errorCount": 0}):
        raw = {"status": "done", "after": {"compile": compile_payload}}
        result = import_jobs.normalize_refresh_asset_database_outcome(raw)
        assert result["ok"] is True
        assert result["operationStatus"] == "success"
        assert result["completionKnown"] is True
        assert result["verification"]["state"] == "unknown"


def test_done_refresh_without_a_compilation_pass_keeps_execution_completion() -> None:
    raw = _result("done", {
        "isCompiling": False, "captureComplete": False, "capturedAt": "",
        "source": "compilation_pipeline", "errorCount": 0, "errors": [],
    })
    raw["after"].update({"is_compiling": False, "is_updating": False})
    result = import_jobs.normalize_refresh_asset_database_outcome(raw)
    assert result["ok"] is True
    assert result["status"] == "done"
    assert result["completionKnown"] is True
    assert result["verification"]["state"] == "unknown"
    assert result["after"]["compile"]["captureComplete"] is False


@pytest.mark.parametrize("new_error", [False, True])
def test_done_refresh_uses_current_console_without_claiming_a_compilation_pass(new_error: bool) -> None:
    snapshot = {
        "ok": True, "isCompiling": False, "captureComplete": True,
        "truncated": False, "capturedAt": "", "source": "console_log",
        "errors": [], "warnings": [],
    }
    verifier = UnityConsoleCompletionVerifier(lambda _: snapshot, timeout_seconds=2, sleep=lambda _: None)
    baseline = verifier.capture_baseline("unity_refresh_console", {})
    if new_error:
        snapshot["errors"] = [{"message": "Importer reported an error"}]
    raw = import_jobs.normalize_refresh_asset_database_outcome(
        _result("done", {"captureComplete": False, "errorCount": 0})
    )
    result = verifier.finalize("unity_refresh_console", {}, baseline, raw)
    assert result["status"] == "done"
    assert result["verification"]["state"] == "unknown"
    assert result["consoleVerification"]["status"] == "passed"
    assert len(result["consoleErrors"]) == (1 if new_error else 0)
    outcome = normalize_agent_tool_result(result, fallback_summary="Refresh", write=True)
    # Console errors are attached for reference and never fail a successful refresh.
    assert outcome["status"] == "done"
    assert [item["message"] if isinstance(item, dict) else item for item in outcome.get("consoleErrors", [])] == (
        ["Importer reported an error"] if new_error else []
    )
    assert "success" not in outcome


@pytest.mark.parametrize(("new_warning", "resolved"), [(False, True), (True, True), (False, False)])
def test_package_resolution_refresh_passes_actual_external_write_completion_guard(monkeypatch, tmp_path: Path, new_warning: bool, resolved: bool) -> None:
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)
    project = tmp_path / "UnityProject"
    for folder in ("Assets", "Packages", "ProjectSettings"):
        (project / folder).mkdir(parents=True)
    name = "vrcforge_refresh_asset_database"
    gateway._write_handlers[name] = copy(composition.AGENT_GATEWAY._write_handlers[name])
    service = gateway.approval_transactions
    snapshot = {
        "ok": True, "isCompiling": False, "captureComplete": True,
        "truncated": False, "capturedAt": "2026-09-06T00:00:00Z",
        "source": "compilation_pipeline", "errors": [], "warnings": [],
    }
    read_count = 0

    def read_snapshot(_):
        nonlocal read_count
        read_count += 1
        return {
            **snapshot,
            "warnings": [{"message": "Existing shader warning reappeared after refresh"}]
            if new_warning else [],
        }

    verifier = UnityConsoleCompletionVerifier(read_snapshot, timeout_seconds=2, sleep=lambda _: None)
    monkeypatch.setattr(composition.UNITY_CONSOLE_COMPLETION_VERIFIER, "finalize", verifier.finalize)
    monkeypatch.setattr(type(service), "_create_pre_write_checkpoint", lambda *_: {
        "ok": True, "status": "ready", "id": "ckpt_refresh", "projectRoot": str(project),
    })
    receipt = _result("done", {"errorCount": 0, "errors": []})
    receipt["after"]["packageResolve"] = {"requested": True, "completed": resolved}
    monkeypatch.setattr(type(service), "_call_external_mcp_write_handler", lambda *_, recovery=None:
        import_jobs.normalize_refresh_asset_database_outcome(receipt))
    prepared = service.prepare_external_mcp_write(name, {"projectPath": str(project), "resolvePackages": True})
    result = service.execute_prepared_external_mcp_write(prepared)
    if not resolved:
        assert "ok" not in result
        assert result["status"] == "unknown"
        assert result["result"]["completionKnown"] is False
        assert result["writeFailure"]["errorCode"] == "package_resolution_unverified"
        return
    # New Console warnings do not fail the refresh anymore.
    assert result["status"] == "done", result
    assert result["recovery"]["status"] == "done"
    assert result["consoleVerification"]["status"] == "passed"
    assert read_count == 1


def test_stop_during_refresh_wait_preserves_original_job_without_polling_again(monkeypatch):
    from types import SimpleNamespace
    from unity_mcp_core_client import bind_runtime_core_dispatch

    requests = []
    job = {"tool": "vrc_refresh_asset_database", "job_id": "e" * 32, "status": "queued"}

    def read(*_args, **_kwargs):
        requests.append("read")
        return {**job, "status": "running" if len(requests) == 1 else "done"}

    monkeypatch.setattr(import_jobs, "_read_unity_refresh_job", read)
    monkeypatch.setattr(import_jobs.time, "sleep", lambda _: None)
    with bind_runtime_core_dispatch(lambda **_: not requests):
        result = import_jobs.poll_unity_async_job_sync(SimpleNamespace(unity_project_path="Project"),
            job, label="refresh", timeout_seconds=10)
    assert requests == ["read"]
    assert result["pending"] and not result["completionKnown"] and result["waitStatus"] == "cancelled"
    assert result["nextAction"]["arguments"] == {"projectPath": "Project", "jobId": job["job_id"]}
