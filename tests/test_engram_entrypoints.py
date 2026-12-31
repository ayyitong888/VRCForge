"""Exercise the registered read tool from the planner and an authenticated STDIO client."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

import pytest
import uvicorn

from agent_task_loop import AgentTaskLoop
from backend import engram
from backend.agent.tool_actions import bind_action_arguments
from backend.context.engram import opening
from backend.context.native import build_native_plan_request
from backend.context.selection import model_tool_payload
from backend.host import composition, register_controls
from backend.host.gateway import AgentGateway
from backend.sessions import project_index
from backend.tools.contracts import resolve_catalog_tool
from backend.workspace import selection
from external_mcp_approval import create_agent_mcp_app


TOOL = "vrcforge_query_engram"


def _unity_project(root, parameter):
    (root / "Assets").mkdir(parents=True)
    (root / "ProjectSettings").mkdir()
    (root / "ProjectSettings/ProjectVersion.txt").write_text("m_EditorVersion: 2022.3.22f1\n")
    # Identical asset and object IDs in two projects must not alias one another.
    asset = root / "Assets/Fx.controller"
    asset.with_suffix(".controller.meta").write_text("guid: 123456789abcdef0123456789abcdef0\n")
    asset.write_text("--- !u!91 &9100000\nAnimatorController:\n  m_AnimatorParameters:\n"
                     f"  - m_Name: {parameter}\n    m_Type: 4\n")
    return str(root)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    active = _unity_project(tmp_path / "Selected", "Hat")
    other = _unity_project(tmp_path / "History", "Cape")
    unknown = _unity_project(tmp_path / "Unknown", "Private")
    monkeypatch.setattr(project_index, "_state_root", lambda: tmp_path)
    monkeypatch.setattr(selection.PROJECT_SNAPSHOT_SELECTION, "selection_path", tmp_path / "selection.json")
    monkeypatch.setattr(selection.DASHBOARD_STATE, "selected_project_path", active)
    project_index.chat_project_index_path().write_text(json.dumps({"projectPaths": [other]}))
    # A requested path alone is not a persistent grant.
    monkeypatch.setattr(project_index, "CHAT_REQUESTED_PROJECT_PATHS", {"unknown": unknown})
    gateway = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit")
    gateway.workspace_guard.set_connected_projects_provider(lambda: [])
    monkeypatch.setattr(engram, "active", None)
    register_controls.register_observation_tools(gateway, client=None)
    try:
        yield gateway, active, other, unknown
        assert selection.DASHBOARD_STATE.selected_project_path == active
        assert not gateway.workspace_guard.known_project_paths()
        assert not engram.active.path_for(unknown).exists()
    finally:
        engram.active.close()


def _index(call, active, other):
    job = call({"mode": "index", "sourceProjects": [active, other]})
    deadline = time.monotonic() + 10
    while job["status"] in {"queued", "running"} and time.monotonic() < deadline:
        time.sleep(0.02)
        job = call({"mode": "status", "jobId": job["jobId"]})
    assert job["status"] == "completed", job
    assert [row["parsed"] for row in job["results"]] == [1, 1]


def _check_sources(result, active, other):
    current, history = result["sources"]
    assert [row["sourceProject"] for row in (current, history)] == list(map(os.path.normcase, (active, other)))
    assert not current["observed"] and not current["items"]
    assert history["observed"] and history["items"][0][2] == "Assets/Fx.controller"
    assert history["stale"] and history["partial"] and history["coverage"] == ["offline"]
    assert history["freshness"] == "saved_snapshot_not_live_verified"


def test_planning_dispatch_queries_selected_and_authorized_history_only(workspace):
    gateway, active, other, unknown = workspace
    observe = AgentTaskLoop("Compare outfit controllers.", session_id="read", turn_id="turn").planner_projection()
    _, tools = build_native_plan_request(
        composition.RUNTIME_PLANNER.projection, [], observe=observe, exposure_layer="planning",
        project_context_active=True, project_path=active, internal_tool_blocks=["core"],
        global_instructions="", project_instructions="",
    )
    tool = resolve_catalog_tool(tools, TOOL)
    assert tool and tool.block == "core" and not tool.write

    def call(args):
        action, error = model_tool_payload("call_tool", {"tool": tool.name, "arguments": args}, tools)
        assert error is None, error
        name = resolve_catalog_tool(tools, action["skill_tool"]).runtime_name
        bound = bind_action_arguments(action["action"], name, action["skill_params"], project_root=active,
                                      is_child=False, write_input_schema=gateway.external_catalog.write_input_schema)
        assert bound["projectPath"] == active
        return gateway.runtime_skills.execute(name, bound, "planner")["result"]

    assert {item["sourceProject"] for item in call({"mode": "discover"})["items"]} == {
        os.path.normcase(active), os.path.normcase(other),
    }
    _index(call, active, other)
    assert call({"parameterName": "Hat"})["sourceProject"] == os.path.normcase(active)
    _check_sources(call({"parameterName": "Cape", "sourceProjects": [active, other]}), active, other)
    assert call({"mode": "index", "sourceProjects": [other, unknown]})["error"] == "project_not_authorized"


def _stdio(gateway, cases):
    # Only a test-owned loopback socket and a temporary Gateway bearer are used.
    # subprocess.run owns all pipes and reaps the child on completion or timeout.
    with gateway.external_config.edit_config() as config:
        config.enabled = True
        config.require_token = True
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(
            create_agent_mcp_app(gateway), lifespan="off", access_log=False, log_level="error",
        ))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while thread.is_alive() and not server.started and time.monotonic() < deadline:
                time.sleep(0.02)
            assert server.started
            env = os.environ.copy()
            env.pop("VRCFORGE_AGENT_TOKEN", None)
            env["VRCFORGE_AGENT_BASE_URL"] = f"http://127.0.0.1:{listener.getsockname()[1]}"
            frames = [
                {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                 "clientInfo": {"name": "engram-test", "version": "1"}}},
                {"method": "notifications/initialized"}, {"id": 2, "method": "tools/list"},
                *({"id": i, "method": "tools/call", "params": {"name": TOOL, "arguments": args}}
                  for i, args in enumerate(cases, 3)),
            ]
            result = subprocess.run(
                [sys.executable, str(Path(__file__).resolve().parents[1] / "dashboard_server.py"),
                 "--agent-mcp-stdio", "--no-start", "--config", str(gateway.external_config.path),
                 "--protocol-profile", "mcp-1x", "--exposure-layer", "planning"],
                input="".join(json.dumps({"jsonrpc": "2.0", **frame}) + "\n" for frame in frames),
                env=env, text=True, encoding="utf-8", capture_output=True, timeout=40,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            assert result.returncode == 0, result.stderr
            return {row["id"]: row["result"] for row in map(json.loads, result.stdout.splitlines()) if "id" in row}
        finally:
            server.should_exit = True
            thread.join(5)
            assert not thread.is_alive()


def test_stdio_default_read_catalog_and_scoped_calls_without_running_editor(workspace):
    gateway, active, other, unknown = workspace
    _index(lambda args: gateway.runtime_skills.execute(TOOL, args, "seed")["result"], active, other)
    responses = _stdio(gateway, [
        {"mode": "discover"}, {"parameterName": "Hat"},
        {"sourceProjects": [active, other], "parameterName": "Cape"},
        {"sourceProjects": [active, unknown]}, {"projectPath": unknown},
        {"sourceProjects": [other], "refresh": True},
    ])
    tool = next(item for item in responses[2]["tools"] if item["name"] == TOOL)
    assert tool["annotations"]["readOnlyHint"] and tool["_meta"]["toolBlock"] == "core"
    receipts = [responses[i]["structuredContent"] for i in range(3, 9)]
    assert all(receipt["mutationStarted"] is False for receipt in receipts)
    discovered, current, cross, denied, direct, refresh = [r["result"] for r in receipts]
    assert discovered["total"] == 2
    assert current["sourceProject"] == os.path.normcase(active) and current["observed"]
    _check_sources(cross, active, other)
    assert denied["error"] == direct["error"] == "project_not_authorized"
    assert refresh["error"] == "refresh_bound_project_only"


def test_authorized_history_is_explicit_only_and_revocation_removes_access(workspace):
    gateway, active, other, _ = workspace
    _index(engram.active.query, active, other)
    assert opening(active)
    assert not opening(other)
    direct = engram.active.query({"projectPath": other, "parameterName": "Cape"})
    assert direct["observed"] and direct["stale"] and direct["sourceProject"] == os.path.normcase(other)
    assert engram.active.query({"projectPath": other, "refresh": True})["error"] == "refresh_bound_project_only"
    project_index.chat_project_index_path().write_text(json.dumps({"projectPaths": []}))
    assert not opening(other)
    assert engram.active.query({"sourceProjects": [other]})["error"] == "project_not_authorized"
    assert opening(active)
