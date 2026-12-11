from __future__ import annotations

import ast
import asyncio
import subprocess
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from conftest import read_runtime_snapshot
import dashboard_server
from backend.application import workspace
from backend.host import composition
from backend.transport.http.workspace import build_workspace_router
import workspace_diff_service as service


def test_owner_keeps_helpers_and_only_forward_dependencies() -> None:
    assert workspace.run_workspace_git is service.run_workspace_git
    assert workspace.parse_workspace_numstat is service.parse_workspace_numstat
    tree = ast.parse(Path(service.__file__).read_text(encoding="utf-8"))
    assert {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)} == {
        "__future__", "pathlib", "typing",
    }
    assert {item.name for node in ast.walk(tree) if isinstance(node, ast.Import) for item in node.names} == {"subprocess"}


def test_numstat_preserves_binary_and_tabbed_paths() -> None:
    assert service.parse_workspace_numstat("3\t2\ta.txt\n-\t-\timage.png\n1\t0\twith\ttab.txt\ninvalid") == {
        "a.txt": {"additions": 3, "deletions": 2, "binary": False},
        "image.png": {"additions": 0, "deletions": 0, "binary": True},
        "with\ttab.txt": {"additions": 1, "deletions": 0, "binary": False},
    }


@pytest.mark.parametrize("failure,code,message", [
    (FileNotFoundError(), 127, "git executable was not found."),
    (subprocess.TimeoutExpired("git", 10), 124, "git command timed out."),
])
def test_git_failure_envelopes_and_process_scope(tmp_path, monkeypatch, failure, code, message) -> None:
    def fail(argv, **kwargs):
        assert argv == ["git", "status", "--short"]
        assert kwargs == {
            "cwd": str(tmp_path), "capture_output": True, "text": True,
            "encoding": "utf-8", "errors": "replace", "timeout": 10, "check": False,
        }
        raise failure

    monkeypatch.setattr(service.subprocess, "run", fail)
    assert service.run_workspace_git(tmp_path, ["status", "--short"]) == {
        "ok": False, "stdout": "", "stderr": message, "returncode": code,
    }


def test_missing_root_does_not_start_git(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(workspace, "run_workspace_git", lambda *_a, **_k: pytest.fail("missing root must not start git"))
    result = workspace.build_workspace_diff_summary(str(tmp_path / "absent"))
    assert result["status"] == "missing"
    assert result["files"] == []
    assert result["ok"] is False


def test_root_ports_remain_late_bound_and_patch_is_bounded(tmp_path, monkeypatch) -> None:
    calls = []

    def git(root, args, timeout_seconds=10):
        assert root == tmp_path
        calls.append((args, timeout_seconds))
        output = {
            "rev-parse": str(tmp_path), "status": " M image.png\n M text.txt\n",
            "branch": "topic", "--numstat": "-\t-\timage.png\n2\t1\ttext.txt\n",
            "--shortstat": "2 files changed", "--patch": "x" * 40001,
        }
        key = args[1] if args[0] == "diff" else args[0]
        return {"ok": True, "stdout": output[key], "stderr": "", "returncode": 0}

    monkeypatch.setattr(workspace.runtime_paths, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(workspace, "run_workspace_git", git)
    result = workspace.build_workspace_diff_summary(include_patch=True)
    assert result["requestedRoot"] == str(tmp_path)
    assert result["additions"] == 2 and result["deletions"] == 1
    assert result["files"][0]["binary"] is True
    assert result["patchTruncated"] is True
    assert result["patch"] == "x" * 40000 + "\n\n[diff truncated]"
    assert calls[-1] == (["diff", "--patch", "--stat", "HEAD"], 15)
    monkeypatch.setattr(workspace, "parse_workspace_numstat", lambda _text: {})
    assert workspace.build_workspace_diff_summary()["additions"] == 0


def test_runtime_snapshot_reuses_workspace_diff_between_sessions(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    calls = []

    def build(root, include_patch=False):
        calls.append((root, include_patch))
        return {"requestedRoot": root, "patch": "patch" if include_patch else ""}

    monkeypatch.setattr(workspace, "build_workspace_diff_summary", build)
    with TestClient(dashboard_server.app) as client:
        root = str(tmp_path)
        first = read_runtime_snapshot(client, params={"sessionId": "one", "projectRoot": root})
        second = read_runtime_snapshot(client, params={"sessionId": "two", "projectRoot": root})
        patch = read_runtime_snapshot(client, params={"projectRoot": root, "includePatch": "true"})

    assert first.status_code == second.status_code == patch.status_code == 200
    assert calls == [(root, False), (root, True)]
    assert first.json()["workspaceDiff"] == second.json()["workspaceDiff"]
    assert patch.json()["workspaceDiff"]["patch"] == "patch"


def test_runtime_snapshot_route_stays_responsive_while_a_scope_is_blocked(monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    entered = threading.Event()
    release = threading.Event()
    invocations = []
    snapshots = replace(composition.WORKSPACE)

    def build(session_id, project_root, include_patch):
        invocations.append((session_id, project_root, include_patch))
        if session_id == "blocked":
            entered.set()
            assert release.wait(5)
        return {"ok": True, "runs": {"runs": [{"sessionId": session_id}]}}

    monkeypatch.setattr(snapshots, "runtime_snapshot", build)
    app = FastAPI()
    app.include_router(build_workspace_router(snapshots, lambda: None))

    async def exercise():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            async def read(session):
                return (await client.get("/api/app/runtime/snapshot", params={"sessionId": session})).json()

            assert (await asyncio.wait_for(read("blocked"), 1))["refreshing"] is True
            try:
                assert await asyncio.to_thread(entered.wait, 1)
                assert (await asyncio.wait_for(read("blocked"), 1))["refreshing"] is True
                assert (await asyncio.wait_for(read("other"), 1))["refreshing"] is True
                await asyncio.wait_for(snapshots._runtime_refreshes[("other", "", False)], 1)
                assert (await read("other"))["runs"]["runs"] == [{"sessionId": "other"}]
            finally:
                release.set()
            await asyncio.wait_for(snapshots._runtime_refreshes[("blocked", "", False)], 1)
            assert (await read("blocked"))["runs"]["runs"] == [{"sessionId": "blocked"}]

    asyncio.run(exercise())
    assert invocations == [("blocked", "", False), ("other", "", False)]
