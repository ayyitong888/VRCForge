from __future__ import annotations

from backend.unity import import_jobs

from types import SimpleNamespace
import json
from pathlib import Path

from backend.common import values as backend_values
from backend.host import composition


def test_late_refresh_reads_only_the_original_job_and_cannot_certify_import_content(tmp_path):
    from agent_tool_wait import await_tool_observation

    job = "a" * 32
    route = import_jobs._refresh_job_next_action(str(tmp_path), job)
    initial = {"assetDatabaseRefresh": {"job_id": job}, "nextAction": route}
    for project, expected in ((tmp_path, "partial"), (tmp_path / "other", "unavailable")):
        def read(target):
            assert target == route
            return {"result": {"tool": "vrc_refresh_asset_database", "job_id": job, "status": "done",
                               "before": {"project_path": str(project)}, "ok": True}}

        (_, _, state), = import_jobs.await_import_observation(
            initial, read, lambda _: True, timeout=1, poll=await_tool_observation)
        assert state == expected


def _settings():
    return SimpleNamespace(unity_mcp_timeout_seconds=30)


def test_prepared_refresh_wiring_polls_existing_core_job_and_accepts_done_without_ok(monkeypatch):
    calls = []
    # Selected fields from the isolated Core import job and its post-reload Console read.
    receipt = json.loads((Path(__file__).parent / "fixtures" / "outfit_refresh_readback.json").read_text(encoding="utf8"))

    def invoke(_settings, tool, arguments, **_kwargs):
        calls.append((tool, dict(arguments)))
        if tool == "vrc_refresh_asset_database":
            return backend_values.McpResult(0, "", "", {"structuredContent": {"status": "queued", "job_id": "a" * 32}})
        if tool == "vrc_poll_job":
            body = {"job_id": "a" * 32, **receipt["job"]}
        else:
            assert tool == "vrc_get_compile_errors"
            body = receipt["console"]
        return backend_values.McpResult(0, "", "", {"structuredContent": body})

    monkeypatch.setattr(import_jobs, "invoke_unity_mcp", invoke)
    result = composition.PREPARED_OUTFIT_IMPORT_APPROVED_WRITE._ports.refresh_assets(
        _settings(), {"projectPath": "D:/Fixture", "resolvePackages": False, "packageResolveTimeoutSeconds": 120}
    )
    assert result["ok"] is True and result["status"] == "done" and result["completionKnown"] is True
    assert [tool for tool, _ in calls] == ["vrc_refresh_asset_database", "vrc_poll_job", "vrc_get_compile_errors"]


def test_prepared_refresh_wiring_reports_terminal_compile_failure(monkeypatch):
    calls = []

    def invoke(_settings, tool, arguments, **_kwargs):
        calls.append(tool)
        if tool == "vrc_refresh_asset_database":
            return backend_values.McpResult(0, "", "", {"structuredContent": {"status": "queued", "job_id": "b" * 32}})
        return backend_values.McpResult(0, "", "", {"structuredContent": {
            "job_id": "b" * 32, "status": "done",
            "before": {"observedAtUtc": "2026-09-01T10:00:00Z"},
            "after": {"compile": {
                "source": "compilation_pipeline", "capturedAt": "2026-09-01T10:00:01Z",
                "errorCount": 2, "isCompiling": False, "captureComplete": True, "isStale": False,
            }},
        }})

    monkeypatch.setattr(import_jobs, "invoke_unity_mcp", invoke)
    result = composition.PREPARED_OUTFIT_IMPORT_APPROVED_WRITE._ports.refresh_assets(_settings(), {"projectPath": "D:/Fixture", "resolvePackages": False, "packageResolveTimeoutSeconds": 120})
    assert result["ok"] is False and result["status"] == "failed" and result["completionKnown"] is True
    assert calls == ["vrc_refresh_asset_database", "vrc_poll_job"]
