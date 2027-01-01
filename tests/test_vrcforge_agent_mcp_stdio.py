from __future__ import annotations

import importlib
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
import urllib.error

import pytest

from execution_target import project_root_key
from internal_tool_blocks import canonical_block_routing

from agent_mcp_2026 import PROTOCOL_VERSION
from avatar_composition_workflow_skills import AVATAR_COMPOSITION_WORKFLOW_SKILLS


@pytest.mark.parametrize("http_status, rpc_code, domain_code", [
    (409, -32602, "multiple_projects_connected"),
    (409, -32602, "external_mcp_project_path_required"),
    (409, -32602, "external_mcp_project_path_conflict"),
    (409, -32602, "external_mcp_project_scope_ambiguous"),
    (401, None, "http_401"),
    (403, None, "http_403"),
    (404, None, "http_404"),
    (None, -32602, "-32602"),
])
def test_bridge_preserves_pre_dispatch_rejection(monkeypatch, tmp_path, http_status, rpc_code, domain_code):
    from tools import vrcforge_agent_mcp_stdio as stdio

    bridge = stdio.VRCForgeBridge(base_url="http://127.0.0.1:8757", config_path=tmp_path / "missing.json",
                                 timeout_seconds=0.1, start_runtime=False)
    monkeypatch.setenv("VRCFORGE_AGENT_TOKEN", "test-token")
    message = "Choose the intended project or correct the request."
    facts = {
        "reason": "Request rejected before dispatch.",
        "connectedProjects": ["D:/Unity/One", "D:/Unity/Two"],
        "knownProjectPaths": ["D:/Unity/One"],
        "toolRoutingStarted": False, "mutationStarted": False, "committed": False,
    }
    if rpc_code is None:
        response = {"error": message}
    else:
        if http_status:
            facts["errorCode"] = domain_code
        response = {"jsonrpc": "2.0", "id": 1, "error": {"code": rpc_code, "message": message, "data": facts}}

    def rejected(*args, **kwargs):
        if http_status:
            raise stdio.ExternalHttpBridgeError(status_code=http_status, path="/mcp", body=json.dumps(response))
        raise stdio.ExternalMcpBridgeError(message, raw_result=response)

    monkeypatch.setattr(bridge, "_mcp_request", rejected)
    result = bridge.call_tool("vrcforge_set_property", {})
    details = result["errorDetails"]
    assert result["errorCode"] == domain_code and result["error"] == message
    assert all(details[key] is False for key in ("toolRoutingStarted", "mutationStarted", "committed"))
    if rpc_code is not None:
        assert details["details"]["jsonRpcErrorCode"] == rpc_code
        assert details["reason"] == facts["reason"]
        for key in ("connectedProjects", "knownProjectPaths"):
            assert details["details"][key] == facts[key]


def test_bridge_preserves_known_mutation_after_upstream_http_error(monkeypatch, tmp_path):
    from tools import vrcforge_agent_mcp_stdio as stdio

    bridge = stdio.VRCForgeBridge(base_url="http://127.0.0.1:8757", config_path=tmp_path / "missing.json",
                                 timeout_seconds=0.1, start_runtime=False)
    monkeypatch.setenv("VRCFORGE_AGENT_TOKEN", "test-token")
    bridge._listed_tool_effects["vrcforge_set_property"] = True

    def rejected(*args, **kwargs):
        raise stdio.ExternalHttpBridgeError(status_code=500, path="/mcp", body=json.dumps({
            "jsonrpc": "2.0", "error": {"code": -32603, "message": "Readback failed after commit", "data": {
                "errorCode": "readback_failed", "toolRoutingStarted": True, "mutationStarted": True, "committed": True,
            }},
        }))

    monkeypatch.setattr(bridge, "_mcp_request", rejected)
    result = bridge.call_tool("vrcforge_set_property", {})
    assert result["status"] == "partial"
    assert result["errorCode"] == "readback_failed"
    assert result["errorDetails"]["toolRoutingStarted"] is True
    assert result["mutationStarted"] is True and result["committed"] is True


def test_preflight_with_env_token_and_no_local_config(monkeypatch, tmp_path):
    from tools.vrcforge_agent_mcp_stdio import VRCForgeBridge

    bridge = VRCForgeBridge(base_url="http://127.0.0.1:8757", config_path=tmp_path / "missing.json",
                            timeout_seconds=0.1, start_runtime=False)
    monkeypatch.setenv("VRCFORGE_AGENT_TOKEN", "test-token")
    monkeypatch.setattr(bridge, "_mcp_request", lambda *_args, **_kw: {
        "tools": [{"name": "vrcforge_health"}],
    })

    report = bridge.preflight("planning")
    assert report["configFound"] is False and report["tokenSource"] == "env"
    assert report["runtimeOnline"] is True and report["readReady"] is True and report["ok"] is True


def test_bridge_missing_token_rejects_before_contacting_gateway(monkeypatch, tmp_path):
    from tools.vrcforge_agent_mcp_stdio import VRCForgeBridge

    bridge = VRCForgeBridge(base_url="http://127.0.0.1:8757", config_path=tmp_path / "missing.json",
                            timeout_seconds=0.1, start_runtime=False)
    monkeypatch.delenv("VRCFORGE_AGENT_TOKEN", raising=False)

    def unexpected_request(*args, **kwargs):
        pytest.fail("A missing token must stop before the gateway request.")

    monkeypatch.setattr(bridge, "_mcp_request", unexpected_request)
    result = bridge.call_tool("vrcforge_set_property", {})
    assert result["errorCode"] == "external_gateway_token_missing"
    assert all(result[key] is False for key in ("toolRoutingStarted", "mutationStarted", "committed"))


def test_real_gateway_project_rejection_survives_stdio_http_hop(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from backend.host.gateway import AgentGateway
    from agent_mcp_2026 import Mcp2026Router, create_asgi_app
    from tools.vrcforge_agent_mcp_stdio import ExternalHttpBridgeError, VRCForgeBridge

    gateway = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)
    for project in ("project-a", "project-b"):
        gateway.workspace_guard.register_runtime_project_scope(str(tmp_path / project))
    name = "vrcforge_list_avatars"
    calls = []
    gateway.register_tool(name, "List avatars", "read/debug", lambda args: calls.append(args), write=False)
    router = Mcp2026Router(lambda _: [{"name": name}], gateway.external_tools.call_external_mcp_tool)
    bridge = VRCForgeBridge(base_url="http://127.0.0.1:8757", config_path=tmp_path / "gateway.json",
                            timeout_seconds=0.1, start_runtime=False)

    with TestClient(create_asgi_app(router, route_path="/mcp")) as client:
        def send(method, path, *, payload, extra_headers, **kwargs):
            response = client.request(method, path, json=payload, headers=extra_headers)
            if response.is_error:
                raise ExternalHttpBridgeError(status_code=response.status_code, path=path, body=response.text)
            return response.json()

        monkeypatch.setattr(bridge, "request_json", send)
        result = bridge.call_tool(name, {})

    details = result["errorDetails"]
    assert details["details"]["httpStatus"] == 409
    assert result["errorCode"] == "external_mcp_project_scope_ambiguous"
    assert details["details"]["knownProjectPaths"] == [project_root_key(tmp_path / name) for name in ("project-a", "project-b")]
    assert all(result[key] is False for key in ("toolRoutingStarted", "mutationStarted", "committed"))
    assert calls == []


@pytest.mark.parametrize("transport", ["standard", "2026"])
@pytest.mark.parametrize("failure", ["offline", 401, 500])
def test_stdio_manifest_failures_report_their_cause_before_tool_dispatch(monkeypatch, transport, failure):
    from test_external_mcp_tool_selection import LEAF, NAMES, stdio_requester
    from tools import vrcforge_agent_mcp_stdio as stdio

    request, bridge = stdio_requester(monkeypatch, transport, "execution", [{
        "name": NAMES[0], "inputSchema": {"type": "object"}, "_meta": {"toolBlock": LEAF},
    }])
    initial = request("tools/call", name="vrcforge_load_tool_block", arguments={"block": LEAF, "toolNames": NAMES[:1]})
    handle = initial["result"]["structuredContent"]["activationHandle"]

    def unavailable(*_args, **_kwargs):
        if failure == "offline":
            raise urllib.error.URLError(ConnectionRefusedError("Backend offline"))
        raise stdio.ExternalHttpBridgeError(status_code=failure, path="/mcp", body='{"error":"Backend rejected catalogue request"}')

    monkeypatch.setattr(bridge, "manifest", unavailable)
    for name, arguments in (
        ("vrcforge_invoke_loaded_read_tool", {"activationHandle": handle, "toolName": NAMES[0], "arguments": {}}),
        ("vrcforge_load_tool_block", {"block": LEAF, "toolNames": NAMES[:1]}),
        ("vrcforge_load_tool_block", {"block": LEAF, "allTools": True}),
        ("vrcforge_list_tool_blocks", {"query": NAMES[0]}),
    ):
        response = request("tools/call", name=name, arguments=arguments)["result"]
        result = response["structuredContent"]
        assert response["isError"] is True
        assert result["errorCode"] == ("bridge_connection_error" if failure == "offline" else f"http_{failure}")
        assert "Backend" in result["error"]
        assert all(result["errorDetails"][key] is False for key in ("toolRoutingStarted", "mutationStarted", "committed"))
    assert bridge.calls == []


def test_idle_stdio_host_keeps_presence_and_reconnects_after_backend_restart(tmp_path: Path) -> None:
    import threading
    import uvicorn
    from agent_mcp_2026 import Mcp2026Router, create_asgi_app
    from tools.vrcforge_agent_mcp_stdio import VRCForgeBridge

    config = tmp_path / "gateway.json"
    config.write_text(json.dumps({"enabled": True, "token": "connection-test-token"}), encoding="utf-8")
    servers = []
    disconnected = threading.Event()

    def start_backend(port=0):
        def on_connection_changed():
            if not app.state.mcp_connection_status()["connected"]:
                disconnected.set()

        app = create_asgi_app(Mcp2026Router(lambda _: [], lambda *_: {}),
                              bearer_validator=lambda token: token == "connection-test-token", route_path="/mcp",
                              on_connection_changed=on_connection_changed)
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", ws_ping_interval=None,
                                                timeout_graceful_shutdown=1))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        servers.append((server, thread))
        return app, listener.getsockname()[1], server, thread

    def wait_for(predicate):
        deadline = time.monotonic() + 8
        while not predicate() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert predicate()

    try:
        first, port, server, thread = start_backend()
        bridge = VRCForgeBridge(base_url=f"http://127.0.0.1:{port}", config_path=config,
                                timeout_seconds=2, start_runtime=False)
        with bridge.connected_host():
            wait_for(lambda: first.state.mcp_connection_status()["bridgeConnectionCount"] == 1)
            assert first.state.mcp_connection_status()["sessionCount"] == 0
            assert not disconnected.wait(timeout=3), "an idle presence socket disconnected before backend shutdown"
            server.should_exit = True
            thread.join(timeout=4)
            assert not thread.is_alive()
            assert not first.state.mcp_connection_status()["connected"]
            second, _, _, _ = start_backend(port)
            wait_for(lambda: second.state.mcp_connection_status()["bridgeConnectionCount"] == 1)
            assert second.state.mcp_connection_status()["sessionCount"] == 0
        wait_for(lambda: not second.state.mcp_connection_status()["connected"])
    finally:
        for server, thread in servers:
            server.should_exit = True
            thread.join(timeout=4)


def test_stdio_bridge_forces_utf8_over_a_legacy_windows_code_page() -> None:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "cp1252"
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from tools.vrcforge_agent_mcp_stdio import configure_utf8_stdio;"
                "configure_utf8_stdio();"
                "print('衣服/表情')"
            ),
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr.decode("utf-8", errors="replace")
    assert completed.stdout.decode("utf-8").strip() == "衣服/表情"


def test_find_vrcforge_executable_prefers_current_packaged_root(monkeypatch, tmp_path: Path) -> None:
    module = importlib.import_module("tools.vrcforge_agent_mcp_stdio")
    current_root = tmp_path / "Current VRCForge"
    backend = current_root / "backend" / "vrcforge_backend.exe"
    desktop = current_root / "VRCForge.exe"
    old_program_files = tmp_path / "Program Files"
    old_desktop = old_program_files / "VRCForge" / "VRCForge.exe"
    backend.parent.mkdir(parents=True)
    old_desktop.parent.mkdir(parents=True)
    backend.write_text("backend", encoding="utf-8")
    desktop.write_text("desktop", encoding="utf-8")
    old_desktop.write_text("old desktop", encoding="utf-8")

    monkeypatch.delenv("VRCFORGE_EXE", raising=False)
    monkeypatch.setenv("ProgramFiles", str(old_program_files))
    monkeypatch.setenv("ProgramFiles(x86)", "")
    monkeypatch.setattr(module.sys, "executable", str(backend))
    monkeypatch.setattr(module.sys, "frozen", True, raising=False)

    assert module.find_vrcforge_executable() == desktop.resolve()


def test_preflight_does_not_launch_runtime_when_start_disabled(monkeypatch, tmp_path: Path) -> None:
    module = importlib.import_module("tools.vrcforge_agent_mcp_stdio")
    config = tmp_path / "agent_gateway.json"
    config.write_text('{"token":"test-token","enabled":true}', encoding="utf-8")
    bridge = module.VRCForgeBridge(
        base_url="http://127.0.0.1:8757",
        config_path=config,
        timeout_seconds=0.1,
        start_runtime=False,
    )

    monkeypatch.setattr(bridge, "runtime_port_open", lambda: False)

    def fail_launch() -> dict[str, object]:
        raise AssertionError("try_launch_runtime should not be called when start_runtime is false")

    def offline_request(*args, **kwargs) -> dict[str, object]:
        raise RuntimeError("runtime offline")

    monkeypatch.setattr(bridge, "try_launch_runtime", fail_launch)
    monkeypatch.setattr(bridge, "request_json", offline_request)

    report = bridge.preflight()

    assert report["ok"] is False
    assert "launch" not in report
    assert report["error"] == "runtime offline"
    assert report["errorDetails"]["schema"] == "vrcforge.external_tool_error.v1"
    assert report["errorDetails"]["failureLayer"] == "external_stdio_http_transport"
    assert report["errorDetails"]["toolRoutingStarted"] is False
    assert report["errorDetails"]["mutationStarted"] is False
    assert report["errorDetails"]["committed"] is False


def test_preflight_missing_token_uses_canonical_external_error(monkeypatch, tmp_path: Path) -> None:
    module = importlib.import_module("tools.vrcforge_agent_mcp_stdio")
    config = tmp_path / "agent_gateway.json"
    config.write_text('{"enabled":true}', encoding="utf-8")
    monkeypatch.delenv("VRCFORGE_AGENT_TOKEN", raising=False)
    bridge = module.VRCForgeBridge(
        base_url="http://127.0.0.1:8757",
        config_path=config,
        timeout_seconds=0.1,
        start_runtime=False,
    )

    report = bridge.preflight()

    assert report["status"] == "failed"
    assert report["errorCode"] == "external_gateway_token_missing"
    assert report["errorDetails"]["schema"] == "vrcforge.external_tool_error.v1"
    assert report["errorDetails"]["failureLayer"] == "external_stdio_authentication"
    assert report["errorDetails"]["mutationStarted"] is False
    assert report["errorDetails"]["committed"] is False
    assert report["committed"] is False and report["mutationStarted"] is False


def test_preflight_http_rejection_preserves_gateway_layer_and_raw_result(monkeypatch, tmp_path: Path) -> None:
    module = importlib.import_module("tools.vrcforge_agent_mcp_stdio")
    config = tmp_path / "agent_gateway.json"
    config.write_text('{"token":"test-token","enabled":false}', encoding="utf-8")
    bridge = module.VRCForgeBridge(
        base_url="http://127.0.0.1:8757",
        config_path=config,
        timeout_seconds=0.1,
        start_runtime=False,
    )

    def reject_request(*args, **kwargs) -> dict[str, object]:
        raise module.ExternalHttpBridgeError(
            status_code=403,
            path="/mcp",
            body='{"ok":false,"error":"Agent Gateway is disabled."}',
        )

    monkeypatch.setattr(bridge, "_mcp_request", reject_request)

    report = bridge.preflight()

    assert report["status"] == "failed"
    assert report["errorCode"] == "http_403"
    assert report["failureLayer"] == "external_gateway_http"
    assert report["error"] == "Agent Gateway is disabled."
    assert report["errorDetails"]["details"] == {"httpStatus": 403, "path": "/mcp", "baseUrl": "http://127.0.0.1:8757"}
    assert report["errorDetails"]["rawResult"] == {"ok": False, "error": "Agent Gateway is disabled."}
    assert report["errorDetails"]["toolRoutingStarted"] is False
    assert report["errorDetails"]["mutationStarted"] is False
    assert report["committed"] is False and report["mutationStarted"] is False


def test_call_tool_preserves_structured_pre_routing_provenance_rejection_across_http_bridge(monkeypatch, tmp_path: Path) -> None:
    module = importlib.import_module("tools.vrcforge_agent_mcp_stdio")
    config = tmp_path / "agent_gateway.json"
    config.write_text('{"token":"test-token","enabled":true}', encoding="utf-8")
    bridge = module.VRCForgeBridge(
        base_url="http://127.0.0.1:8757",
        config_path=config,
        timeout_seconds=0.1,
        start_runtime=False,
    )
    message = "Prompt/Skill provenance rejected this Tool call: declared Tool set mismatch"
    upstream = {
        "schema": "vrcforge.external_tool_error.v1",
        "success": False,
        "tool": "vrcforge_get_asset_info",
        "operationKind": "tool",
        "errorCode": "prompt_skill_provenance_mismatch",
        "error": message,
        "failureLayer": "gateway_validation",
        "failurePhase": "prompt_skill_provenance_validation",
        "toolRoutingStarted": False,
        "mutationStarted": False,
        "committed": False,
        "commitState": "not_started",
        "commitStateKnown": True,
        "checkpointRecoveryRequired": False,
        "temporaryCleanupRequired": False,
        "recovery": {"required": False, "reason": "No mutation started."},
        "safeToRetry": False,
        "what": "The tool request was rejected before routing.",
        "why": message,
        "next": {"action": "follow_instruction", "instruction": "Use the matching prompt and tool set."},
    }
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 733,
            "error": {"code": -32602, "message": message, "data": upstream},
        }
    )

    monkeypatch.setattr(
        bridge,
        "_mcp_request",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            module.ExternalHttpBridgeError(status_code=409, path="/mcp", body=body)
        ),
    )

    result = bridge.call_tool("vrcforge_get_asset_info", {})

    assert result["status"] == "failed"
    assert result["errorCode"] == "prompt_skill_provenance_mismatch"
    assert result["failureLayer"] == "gateway_validation"
    assert result["errorDetails"]["failurePhase"] == "prompt_skill_provenance_validation"
    assert result["errorDetails"]["toolRoutingStarted"] is False
    assert result["errorDetails"]["mutationStarted"] is False
    assert result["errorDetails"]["committed"] is False
    assert result["committed"] is False and result["mutationStarted"] is False
    assert result["errorDetails"]["recovery"]["required"] is False
    serialized = json.dumps(result, ensure_ascii=False)
    assert "http_409" not in serialized
    assert result["errorDetails"]["rawResult"] == json.loads(body)


def test_runtime_launch_rejections_use_canonical_external_error(monkeypatch, tmp_path: Path) -> None:
    module = importlib.import_module("tools.vrcforge_agent_mcp_stdio")
    monkeypatch.setattr(module, "find_vrcforge_executable", lambda: None)
    bridge = module.VRCForgeBridge(
        base_url="http://127.0.0.1:8757",
        config_path=tmp_path / "missing.json",
        timeout_seconds=0.1,
        start_runtime=True,
    )

    result = bridge.try_launch_runtime()

    assert result["status"] == "failed"
    assert result["errorDetails"]["schema"] == "vrcforge.external_tool_error.v1"
    assert result["errorDetails"]["failureLayer"] == "external_runtime_bootstrap"
    assert result["errorDetails"]["mutationStarted"] is False
    assert result["committed"] is False and result["mutationStarted"] is False


def test_runtime_launch_requests_job_breakaway_and_preserves_host_denial(monkeypatch, tmp_path: Path) -> None:
    module = importlib.import_module("tools.vrcforge_agent_mcp_stdio")
    exe = tmp_path / "VRCForge.exe"
    monkeypatch.setattr(module, "find_vrcforge_executable", lambda: exe)
    bridge = module.VRCForgeBridge(
        base_url="http://127.0.0.1:8757",
        config_path=tmp_path / "missing.json",
        timeout_seconds=0.1,
        start_runtime=True,
    )
    monkeypatch.setattr(bridge, "runtime_port_open", lambda: True)
    monkeypatch.setattr(module, "os", type("Windows", (), {"name": "nt"}))
    monkeypatch.setattr(module.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(module.subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000, raising=False)
    calls = []

    def popen(command, **kwargs):
        calls.append((command, kwargs))
        if len(calls) == 2:
            raise PermissionError("Hosting job denied Windows breakaway")

    monkeypatch.setattr(module.subprocess, "Popen", popen)

    assert bridge.try_launch_runtime() == {"ok": True, "path": str(exe)}
    assert calls == [([str(exe)], {
        "cwd": str(exe.parent),
        "stdin": module.subprocess.DEVNULL,
        "stdout": module.subprocess.DEVNULL,
        "stderr": module.subprocess.DEVNULL,
        "creationflags": module.subprocess.CREATE_NO_WINDOW | module.subprocess.CREATE_BREAKAWAY_FROM_JOB,
    })]

    denied = bridge.try_launch_runtime()

    assert denied["status"] == "failed"
    assert denied["errorCode"] == "permission_denied"
    assert denied["error"] == "Hosting job denied Windows breakaway"
    assert len(calls) == 2


def test_stdio_bridge_start_runtime_is_explicit_opt_in() -> None:
    module = importlib.import_module("tools.vrcforge_agent_mcp_stdio")

    assert module.parse_args([]).start_runtime is False
    assert module.parse_args(["--start-runtime"]).start_runtime is True
    parsed = module.parse_args(["--start-runtime", "--no-start"])
    assert parsed.start_runtime is True
    assert parsed.no_start is True


def test_stdio_bridge_protocol_profile_and_exposure_are_explicit() -> None:
    module = importlib.import_module("tools.vrcforge_agent_mcp_stdio")

    defaults = module.parse_args([])
    assert defaults.protocol_profile == "auto"
    # With no explicit selection, the bridge uses the App's execution policy.
    assert defaults.exposure_layer is None
    assert defaults.timeout == 30.0
    assert defaults.tool_timeout == 360.0

    standard = module.parse_args(["--protocol-profile", "mcp-1x", "--exposure-layer", "planning"])
    assert standard.protocol_profile == "mcp-1x"
    assert standard.exposure_layer == "planning"


def test_stdio_bridge_exposes_writes_only_in_execution_layer(monkeypatch) -> None:
    module = importlib.import_module("tools.vrcforge_agent_mcp_stdio")

    class Bridge:
        calls = []

        def preflight(self):
            return {"runtimeOnline": True}

        def manifest(self, exposure_layer="planning", tool_blocks=None, tool_names=None):
            del tool_blocks
            read_tool = {
                "name": "vrcforge_read_status",
                "description": "Read status",
                "inputSchema": {"type": "object"},
                "_meta": {"toolBlock": "core"},
            }
            tools = [read_tool]
            if exposure_layer == "execution":
                tools.append(
                    {
                        "name": "vrcforge_create_gameobject",
                        "description": "Create a scene GameObject",
                        "inputSchema": {"type": "object"},
                        "write": True,
                        "_meta": {
                            "permission": "Write",
                            "confirmationPolicy": "risk_based",
                            "toolBlock": "avatar",
                        },
                    }
                )
            return {"tools": tools}

        def call_tool(self, tool_name, arguments, **_kwargs):
            self.calls.append((tool_name, arguments))
            return {"ok": True, "queued": tool_name}

    captured = {}
    monkeypatch.setattr(module, "run_stdio_loop", lambda router: captured.setdefault("router", router))
    module.run_stdio_server(Bridge(), protocol_profile="vrcforge-2026")
    router = captured["router"]
    meta = {
        "io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
        "io.modelcontextprotocol/clientCapabilities": {},
        "io.modelcontextprotocol/clientInfo": {"name": "stdio-test", "version": "1.4.0"},
    }
    loaded, loaded_status = router.handle(
        {
            "jsonrpc": "2.0",
            "id": 0,
            "method": "tools/call",
            "params": {
                "_meta": meta,
                "name": "vrcforge_load_tool_block",
                "arguments": {"block": "avatar", "allTools": True},
            },
        }
    )
    assert loaded_status == 200
    assert loaded["result"]["structuredContent"]["status"] == "ok"

    planning, planning_status = router.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"_meta": meta}}
    )
    execution, execution_status = router.handle(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/list",
            "params": {"_meta": meta, "exposureLayer": "execution"},
        }
    )
    execution_loaded, execution_load_status = router.handle(
        {
            "jsonrpc": "2.0",
            "id": 21,
            "method": "tools/call",
            "params": {
                "_meta": meta,
                "name": "vrcforge_load_tool_block",
                "arguments": {"block": "avatar", "allTools": True},
            },
        }
    )
    execution, execution_status = router.handle(
        {
            "jsonrpc": "2.0",
            "id": 22,
            "method": "tools/list",
            "params": {"_meta": meta, "exposureLayer": "execution"},
        }
    )

    assert planning_status == 200
    assert execution_status == 200
    assert execution_load_status == 200
    assert execution_loaded["result"]["structuredContent"]["catalogGeneration"] == 1
    planning_names = {tool["name"] for tool in planning["result"]["tools"]}
    execution_names = {tool["name"] for tool in execution["result"]["tools"]}
    assert "vrcforge_request_apply" not in planning_names
    assert "vrcforge_request_apply" not in execution_names
    assert "vrcforge_create_gameobject" not in planning_names
    assert "vrcforge_create_gameobject" not in execution_names
    assert "vrcforge_invoke_loaded_write_tool" not in planning_names
    assert "vrcforge_invoke_loaded_write_tool" not in execution_names
    assert "vrcforge_invoke_loaded_read_tool" in planning_names
    assert planning["result"]["tools"] == execution["result"]["tools"]
    for tool in execution["result"]["tools"]:
        assert "When to use:" in tool["description"]
        assert "When NOT to use:" in tool["description"]
        assert "Negative example:" in tool["description"]

    blocked_bridge_write, blocked_bridge_write_status = router.handle(
        {
            "jsonrpc": "2.0",
            "id": 20,
            "method": "tools/call",
            "params": {
                "_meta": meta,
                "name": "vrcforge_invoke_loaded_write_tool",
                "arguments": {
                    "activationHandle": loaded["result"]["structuredContent"]["activationHandle"],
                    "toolName": "vrcforge_create_gameobject",
                    "arguments": {"name": "Blocked"},
                },
            },
        }
    )
    assert blocked_bridge_write_status == 400
    assert blocked_bridge_write["error"]["code"] == -32602

    called, called_status = router.handle(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "_meta": meta,
                "name": "vrcforge_create_gameobject",
                "arguments": {"projectRoot": "D:/Avatar", "name": "External"},
            },
        }
    )
    assert called_status == 400
    assert called["error"]["code"] == -32602
    assert Bridge.calls == []


@pytest.mark.parametrize("transport", ["standard", "2026"])
@pytest.mark.parametrize("layer", ["planning", "execution"])
def test_directory_text_follows_visible_leaf_tools(monkeypatch, transport, layer):
    from test_external_mcp_tool_selection import LEAF, NAMES, stdio_requester

    request, bridge = stdio_requester(monkeypatch, transport, layer, [
        {"name": NAMES[0], "_meta": {"toolBlock": LEAF, "permission": "read"}},
        {"name": "vrcforge_write_animation_curve", "write": True, "_meta": {"toolBlock": LEAF, "permission": "write"}},
    ])

    def call(name, arguments):
        reply = request("tools/call", name=name, arguments=arguments)["result"]
        assert not reply["isError"]
        return reply["structuredContent"], json.loads(reply["content"][0]["text"])

    parent, text = call("vrcforge_list_tool_blocks", {"block": LEAF.split("/")[0]})
    child = next(row for row in text["blocks"] if row["name"] == LEAF)
    node = next(row for row in parent["tree"]["children"] if row["name"] == LEAF)
    assert child["toolCount"] == node[layer + "ToolCount"]
    assert child["whenNotToUse"] == node["doNotUse"]
    leaf, view = call(**child["loadCall"])
    assert view["tools"] == leaf["tree"]["tools"]
    assert [row["mode"] for row in view["tools"]] == (["read"] if layer == "planning" else ["read", "write"])
    assert view["nextCall"] == leaf["nextCall"]
    loaded, _ = call(**view["nextCall"])
    assert [tool["name"] for tool in loaded["selectedTools"]] == [view["tools"][0]["name"]]
    assert bridge.calls == []


def test_stdio_bridge_loads_external_unity_tool_blocks_on_demand(monkeypatch) -> None:
    module = importlib.import_module("tools.vrcforge_agent_mcp_stdio")

    class Bridge:
        calls = []

        def preflight(self):
            return {"runtimeOnline": True}

        def manifest(self, exposure_layer="planning", tool_blocks=None, tool_names=None):
            del tool_blocks
            tools = [
                {
                    "name": "vrcforge_get_compile_errors",
                    "description": "Read Unity compile errors",
                    "inputSchema": {"type": "object"},
                    "_meta": {"toolBlock": "core"},
                },
                {
                    "name": "vrcforge_scan_blendshapes",
                    "description": "Scan avatar blendshapes",
                    "inputSchema": {"type": "object"},
                    "_meta": {"toolBlock": "avatar"},
                },
                {
                    "name": "vrcforge_scan_vrcfury",
                    "description": "Scan VRCFury",
                    "inputSchema": {"type": "object"},
                    "_meta": {"toolBlock": "integrations/vrcfury"},
                },
                {
                    "name": "vrcforge_gesture_manager_status",
                    "description": "Read Gesture Manager runtime status",
                    "inputSchema": {"type": "object"},
                    "_meta": {"toolBlock": "integrations/gesture-manager"},
                },
                {
                    "name": "vrcforge_preflight_skill_package",
                    "description": "Preflight one local VSK package",
                    "inputSchema": {"type": "object"},
                    "_meta": {"toolBlock": "skills/vsk"},
                },
            ]
            if exposure_layer == "execution":
                tools.append(
                    {
                        "name": "vrcforge_apply_blendshapes",
                        "description": "Apply avatar blendshapes",
                        "inputSchema": {"type": "object"},
                        "write": True,
                        "_meta": {"permission": "Write", "toolBlock": "avatar"},
                    }
                )
                tools.append(
                    {
                        "name": "vrcforge_gesture_manager_enter_play_mode",
                        "description": "Enter Gesture Manager Play Mode for one avatar",
                        "inputSchema": {"type": "object"},
                        "write": True,
                        "_meta": {
                            "permission": "Write",
                            "toolBlock": "integrations/gesture-manager",
                        },
                    }
                )
                tools.append(
                    {
                        "name": "vrcforge_gesture_manager_set_parameter",
                        "description": "Set one Gesture Manager runtime parameter",
                        "inputSchema": {"type": "object"},
                        "write": True,
                        "_meta": {
                            "permission": "Write",
                            "toolBlock": "integrations/gesture-manager",
                        },
                    }
                )
                tools.extend(
                    [
                        {
                            "name": "vrcforge_export_skill_package",
                            "description": "Export one user Skill to VSK",
                            "inputSchema": {"type": "object"},
                            "write": True,
                            "_meta": {"permission": "Write", "toolBlock": "skills/vsk"},
                        },
                        {
                            "name": "vrcforge_import_skill_package",
                            "description": "Import one local VSK package",
                            "inputSchema": {"type": "object"},
                            "write": True,
                            "_meta": {"permission": "Write", "toolBlock": "skills/vsk"},
                        },
                    ]
                )
            return {"tools": tools}

        def call_tool(self, tool_name, arguments, **_kwargs):
            self.calls.append((tool_name, arguments))
            return {"ok": True, "tool": tool_name}

    captured = {}
    monkeypatch.setattr(module, "run_stdio_loop", lambda router: captured.setdefault("router", router))
    module.run_stdio_server(Bridge(), protocol_profile="vrcforge-2026", exposure_layer="execution")
    router = captured["router"]
    meta = {
        "io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
        "io.modelcontextprotocol/clientCapabilities": {},
        "io.modelcontextprotocol/clientInfo": {"name": "block-test", "version": "1"},
    }

    mixed, mixed_status = router.handle({
        "jsonrpc": "2.0", "id": 301, "method": "tools/call",
        "params": {"_meta": meta, "name": "vrcforge_load_tool_block", "arguments": {
            "block": "avatar_structure/mesh_shape_data",
            "toolNames": ["vrcforge_scan_blendshapes", "vrcforge_scan_vrcfury", "vrcforge_unavailable"],
        }},
    })
    assert mixed_status == 200
    recovery = mixed["result"]["structuredContent"]
    assert recovery["unavailableTools"] == ["vrcforge_unavailable"]
    assert recovery["recoveryToolCalls"] == [
        {"name": "vrcforge_load_tool_block", "arguments": {"block": "avatar_structure/mesh_shape_data", "toolNames": ["vrcforge_scan_blendshapes"]}},
        {"name": "vrcforge_load_tool_block", "arguments": {"block": "behavior/interaction_generated_systems", "toolNames": ["vrcforge_scan_vrcfury"]}},
    ]
    assert recovery["loadedBlocks"] == ["core"]

    before, before_status = router.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"_meta": meta}}
    )
    before_names = {tool["name"] for tool in before["result"]["tools"]}
    assert before_status == 200
    # Compact startup discovery is intentionally smaller; full discovery retains the old catalogue.
    assert "vrcforge_get_compile_errors" not in before_names
    full, _ = router.handle(
        {"jsonrpc": "2.0", "id": 101, "method": "tools/list", "params": {"_meta": {**meta, "io.vrcforge/resultMode": "full"}}}
    )
    assert "vrcforge_get_compile_errors" in {tool["name"] for tool in full["result"]["tools"]}
    assert "vrcforge_scan_blendshapes" not in before_names
    assert "vrcforge_apply_blendshapes" not in before_names
    assert {
        "vrcforge_list_tool_blocks",
        "vrcforge_load_tool_block",
        "vrcforge_unload_tool_block",
        "vrcforge_invoke_loaded_read_tool",
        "vrcforge_invoke_loaded_write_tool",
    }.issubset(before_names)

    root, root_status = router.handle(
        {
            "jsonrpc": "2.0",
            "id": 20,
            "method": "tools/call",
            "params": {
                "_meta": meta,
                "name": "vrcforge_list_tool_blocks",
                "arguments": {},
            },
        }
    )
    assert root_status == 200
    root_tree = root["result"]["structuredContent"]["tree"]
    assert root_tree["index"] == "0"
    assert root_tree["name"] == "capabilities"
    assert [node["name"] for node in root_tree["children"]] == [
        "avatar_structure", "appearance", "behavior", "project_environment",
        "diagnostics_build", "research",
    ]
    assert all({"whenToUse", "doNotUse", "provides"} <= set(node) for node in root_tree["children"])
    for node in root_tree["children"]:
        routing = canonical_block_routing(node["name"])
        for field, source in (("whenToUse", "useWhen"), ("doNotUse", "doNotUse"), ("provides", "provides")):
            expected = routing.get(source, ())
            assert node[field] == ([expected] if isinstance(expected, str) else list(expected))
    appearance = next(node for node in root_tree["children"] if node["name"] == "appearance")
    behavior = next(node for node in root_tree["children"] if node["name"] == "behavior")
    assert "expression triggers" in " ".join(appearance["whenToUse"])
    assert "route those to Appearance" in " ".join(behavior["doNotUse"])
    compact_text = root["result"]["content"][0]["text"]
    roots = json.loads(compact_text)["blocks"]
    assert [row["name"] for row in roots] == [node["name"] for node in root_tree["children"]]
    assert all(row.get("toolCount") is None for row in roots)
    assert "vrcforge_apply_blendshapes" not in compact_text

    avatar_branch, avatar_branch_status = router.handle(
        {
            "jsonrpc": "2.0",
            "id": 22,
            "method": "tools/call",
            "params": {
                "_meta": meta,
                "name": "vrcforge_list_tool_blocks",
                "arguments": {"block": "1"},
            },
        }
    )
    assert avatar_branch_status == 200
    avatar_node = avatar_branch["result"]["structuredContent"]["tree"]
    assert avatar_node["name"] == "avatar_structure"
    assert avatar_node["doNotUse"]
    assert avatar_node["provides"]
    assert [child["name"] for child in avatar_node["children"]] == [
        "avatar_structure/hierarchy_components",
        "avatar_structure/rig_constraints",
        "avatar_structure/mesh_shape_data",
    ]

    mesh_leaf, mesh_leaf_status = router.handle(
        {
            "jsonrpc": "2.0",
            "id": 23,
            "method": "tools/call",
            "params": {
                "_meta": meta,
                "name": "vrcforge_list_tool_blocks",
                "arguments": {"block": "1.3"},
            },
        }
    )
    assert mesh_leaf_status == 200
    mesh_tree = mesh_leaf["result"]["structuredContent"]["tree"]
    assert mesh_tree["name"] == "avatar_structure/mesh_shape_data"
    assert "vrcforge_scan_blendshapes" in {tool["name"] for tool in mesh_tree["tools"]}

    loaded_leaf, loaded_leaf_status = router.handle(
        {
            "jsonrpc": "2.0",
            "id": 24,
            "method": "tools/call",
            "params": {
                "_meta": meta,
                "name": "vrcforge_load_tool_block",
                "arguments": {"block": "avatar_structure/mesh_shape_data", "allTools": True},
            },
        }
    )
    assert loaded_leaf_status == 200
    assert loaded_leaf["result"]["structuredContent"]["status"] == "ok"
    after_leaf, _ = router.handle(
        {"jsonrpc": "2.0", "id": 25, "method": "tools/list", "params": {"_meta": meta}}
    )
    assert "vrcforge_scan_blendshapes" not in {tool["name"] for tool in after_leaf["result"]["tools"]}
    loaded = loaded_leaf
    assert loaded["result"]["structuredContent"]["operationId"]
    assert loaded["result"]["structuredContent"]["loadedBlocks"] == ["avatar_structure/mesh_shape_data", "core"]
    activation_handle = loaded["result"]["structuredContent"]["activationHandle"]
    assert activation_handle.startswith("vrcforge-act-")
    assert loaded["result"]["structuredContent"]["catalogGeneration"] == 1
    assert router.drain_notifications() == []
    assert "vrcforge_apply_blendshapes" not in {tool["name"] for tool in after_leaf["result"]["tools"]}
    assert Bridge.calls == []

    integration_leaf, integration_status = router.handle(
        {
            "jsonrpc": "2.0", "id": 26, "method": "tools/call",
            "params": {"_meta": meta, "name": "vrcforge_list_tool_blocks",
                       "arguments": {"block": "behavior/interaction_generated_systems"}},
        }
    )
    assert integration_status == 200
    integration_tools = {tool["name"] for tool in integration_leaf["result"]["structuredContent"]["tree"]["tools"]}
    assert {
        "vrcforge_scan_vrcfury", "vrcforge_gesture_manager_status",
        "vrcforge_gesture_manager_enter_play_mode", "vrcforge_gesture_manager_set_parameter",
    }.issubset(integration_tools)

    repeated, _ = router.handle(
        {
            "jsonrpc": "2.0", "id": 27, "method": "tools/call",
            "params": {"_meta": meta, "name": "vrcforge_load_tool_block",
                       "arguments": {"block": "1.3", "allTools": True}},
        }
    )
    assert repeated["result"]["structuredContent"]["changed"] is False
    assert repeated["result"]["structuredContent"]["catalogGeneration"] == 1
    assert repeated["result"]["structuredContent"]["activationHandle"] == activation_handle
    assert router.drain_notifications() == []

    delegated_read, delegated_read_status = router.handle(
        {
            "jsonrpc": "2.0",
            "id": 30,
            "method": "tools/call",
            "params": {
                "_meta": meta,
                "name": "vrcforge_invoke_loaded_read_tool",
                "arguments": {
                    "activationHandle": activation_handle,
                    "toolName": "vrcforge_scan_blendshapes",
                    "arguments": {"avatarPath": "Avatar"},
                },
            },
        }
    )
    assert delegated_read_status == 200
    assert delegated_read["result"]["structuredContent"]["delegatedToolName"] == "vrcforge_scan_blendshapes"
    assert delegated_read["result"]["structuredContent"]["catalogGeneration"] == 1

    mismatched, mismatched_status = router.handle(
        {
            "jsonrpc": "2.0",
            "id": 31,
            "method": "tools/call",
            "params": {
                "_meta": meta,
                "name": "vrcforge_invoke_loaded_read_tool",
                "arguments": {
                    "activationHandle": activation_handle,
                    "toolName": "vrcforge_apply_blendshapes",
                    "arguments": {},
                },
            },
        }
    )
    assert mismatched_status == 200
    assert mismatched["result"]["structuredContent"]["status"] == "failed"
    assert mismatched["result"]["structuredContent"]["errorCode"] == "external_tool_activation_effect_mismatch"

    delegated_write, delegated_write_status = router.handle(
        {
            "jsonrpc": "2.0",
            "id": 32,
            "method": "tools/call",
            "params": {
                "_meta": meta,
                "name": "vrcforge_invoke_loaded_write_tool",
                "arguments": {
                    "activationHandle": activation_handle,
                    "toolName": "vrcforge_apply_blendshapes",
                    "arguments": {"avatarPath": "Avatar"},
                },
            },
        }
    )
    assert delegated_write_status == 200
    assert delegated_write["result"]["structuredContent"]["delegatedToolName"] == "vrcforge_apply_blendshapes"
    assert Bridge.calls == [
        ("vrcforge_scan_blendshapes", {"avatarPath": "Avatar"}),
        ("vrcforge_apply_blendshapes", {"avatarPath": "Avatar"}),
    ]

    rejected, rejected_status = router.handle(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "_meta": meta,
                "name": "vrcforge_unload_tool_block",
                "arguments": {"block": "core"},
            },
        }
    )
    assert rejected_status == 200
    rejection = rejected["result"]["structuredContent"]
    assert rejection["status"] == "failed"
    assert rejection["errorCode"] == "external_tool_arguments_invalid"
    assert rejection["errorDetails"]["failurePhase"] == "tool_argument_validation"
    assert rejection["errorDetails"]["schema"] == "vrcforge.external_tool_error.v1"
    assert rejection["errorDetails"]["failureLayer"] == "external_tool_discovery"
    assert rejection["errorDetails"]["mutationStarted"] is False

    skills_loaded, skills_loaded_status = router.handle(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "_meta": meta,
                "name": "vrcforge_load_tool_block",
                "arguments": {"block": "skills", "allTools": True},
            },
        }
    )
    assert skills_loaded_status == 200
    assert skills_loaded["result"]["structuredContent"]["loadedBlocks"] == [
        "avatar_structure/mesh_shape_data",
        "core",
        "project_environment/files",
    ]

    with_skills, with_skills_status = router.handle(
        {"jsonrpc": "2.0", "id": 6, "method": "tools/list", "params": {"_meta": meta}}
    )
    with_skill_names = {tool["name"] for tool in with_skills["result"]["tools"]}
    assert with_skills_status == 200
    assert {
        "vrcforge_preflight_skill_package",
        "vrcforge_import_skill_package",
        "vrcforge_export_skill_package",
    }.issubset({tool["name"] for tool in skills_loaded["result"]["structuredContent"]["selectedTools"]})
    assert with_skill_names == {tool["name"] for tool in after_leaf["result"]["tools"]}
    assert skills_loaded["result"]["structuredContent"]["catalogGeneration"] == 2
    assert router.drain_notifications() == []
    unloaded, _ = router.handle(
        {
            "jsonrpc": "2.0", "id": 7, "method": "tools/call",
            "params": {"_meta": meta, "name": "vrcforge_unload_tool_block",
                       "arguments": {"block": "avatar_structure/mesh_shape_data"}},
        }
    )
    assert unloaded["result"]["structuredContent"]["catalogGeneration"] == 3
    assert router.drain_notifications() == []
    after_unload, _ = router.handle(
        {"jsonrpc": "2.0", "id": 8, "method": "tools/list", "params": {"_meta": meta}}
    )
    assert "vrcforge_scan_blendshapes" not in {tool["name"] for tool in after_unload["result"]["tools"]}
    stale_handle, _ = router.handle(
        {
            "jsonrpc": "2.0", "id": 9, "method": "tools/call",
            "params": {"_meta": meta, "name": "vrcforge_invoke_loaded_read_tool",
                       "arguments": {"activationHandle": activation_handle,
                                     "toolName": "vrcforge_scan_blendshapes", "arguments": {}}},
        }
    )
    assert stale_handle["result"]["structuredContent"]["status"] == "failed"
    assert stale_handle["result"]["structuredContent"]["errorCode"] == "external_tool_activation_handle_invalid"
    assert len(Bridge.calls) == 2
    for index, call in enumerate(recovery["recoveryToolCalls"], start=302):
        selected, status = router.handle({
            "jsonrpc": "2.0", "id": index, "method": "tools/call", "params": {"_meta": meta, **call},
        })
        assert status == 200
        assert [item["name"] for item in selected["result"]["structuredContent"]["selectedTools"]] == call["arguments"]["toolNames"]


def test_bridge_uses_http_mcp_for_manifest_and_tool_calls(monkeypatch, tmp_path: Path) -> None:
    module = importlib.import_module("tools.vrcforge_agent_mcp_stdio")
    config = tmp_path / "agent_gateway.json"
    config.write_text('{"token":"test-token","enabled":true}', encoding="utf-8")
    bridge = module.VRCForgeBridge(
        base_url="http://127.0.0.1:8757",
        config_path=config,
        timeout_seconds=0.1,
        start_runtime=False,
    )
    calls: list[dict] = []

    def fake_request(method, path, **kwargs):
        calls.append({"method": method, "path": path, **kwargs})
        rpc_method = kwargs["payload"]["method"]
        if rpc_method == "tools/list":
            return {"result": {"tools": [{"name": "vrcforge_create_gameobject"}]}}
        return {"result": {"structuredContent": {"ok": True, "status": "executed"}}}

    monkeypatch.setattr(bridge, "request_json", fake_request)

    assert bridge.manifest("execution")["tools"][0]["name"] == "vrcforge_create_gameobject"
    assert bridge.call_tool("vrcforge_create_gameobject", {"name": "External"})["status"] == "executed"
    assert [call["path"] for call in calls] == ["/mcp", "/mcp"]
    assert [call["extra_headers"]["Mcp-Method"] for call in calls] == ["tools/list", "tools/call"]
    assert calls[1]["extra_headers"]["Mcp-Name"] == "vrcforge_create_gameobject"
    assert all("Mcp-Session-Id" not in call["extra_headers"] for call in calls)
    contexts = [call["payload"]["params"]["_meta"]["io.vrcforge/clientContext"] for call in calls]
    assert contexts[0] and contexts[0] == contexts[1]
    assert calls[0]["timeout_seconds"] == 0.1
    assert calls[1]["timeout_seconds"] == 360.0


def test_tool_transport_timeout_is_structured_and_never_safe_to_blind_retry(
    monkeypatch, tmp_path: Path
) -> None:
    module = importlib.import_module("tools.vrcforge_agent_mcp_stdio")
    config = tmp_path / "agent_gateway.json"
    config.write_text('{"token":"test-token"}', encoding="utf-8")
    bridge = module.VRCForgeBridge(
        base_url="http://127.0.0.1:8757",
        config_path=config,
        timeout_seconds=0.1,
        start_runtime=False,
    )

    calls = []
    def timeout(_method, _path, **kwargs):
        rpc = kwargs["payload"]["method"]
        calls.append(rpc)
        if rpc == "tools/list":
            return {"result": {"tools": [
                {"name": "asset_writer", "_meta": {"permission": "write"}},
                {"name": "asset_reader", "_meta": {"permission": "read"}},
            ]}}
        raise socket.timeout("loopback response deadline exceeded")

    monkeypatch.setattr(bridge, "request_json", timeout)
    bridge.manifest("execution")
    result = bridge.call_tool("asset_writer", {"projectPath": "D:/Avatar"})
    assert result["status"] == "unknown"
    assert result["requestMayHaveCommitted"] is True and result["safeToRetry"] is False
    assert result["mutationStarted"] is None and result["committed"] is None
    assert result["errorDetails"]["schema"] == "vrcforge.external_tool_error.v1"
    assert result["failureLayer"] == result["errorDetails"]["failureLayer"] == "external_stdio_http_transport"
    assert result["errorCode"] == "bridge_timeout"
    assert result["error"] == "loopback response deadline exceeded"
    assert result["toolName"] == "asset_writer"
    assert result["recoveryAction"] == "read_live_target"
    assert "recoveryResourceRequest" not in result
    read = bridge.call_tool("asset_reader")
    assert read["status"] == "failed" and read.get("requestMayHaveCommitted") is not True
    assert calls == ["tools/list", "tools/call", "tools/call"]

    def connection_refused(_method, _path, **kwargs):
        calls.append(kwargs["payload"]["method"])
        raise urllib.error.URLError(ConnectionRefusedError("gateway refused connection"))

    monkeypatch.setattr(bridge, "request_json", connection_refused)
    before_call = bridge.call_tool("asset_writer", {"confirmation": {"operationId": "mcp-original"}})
    assert calls == ["tools/list", "tools/call", "tools/call", "tools/call"]
    assert before_call["status"] == "not_executed"
    assert before_call["mutationStarted"] is False and before_call["committed"] is False
    assert before_call.get("requestMayHaveCommitted") is not True


def test_lost_confirmed_write_reply_points_to_exact_operation_receipt(tmp_path, monkeypatch):
    from http.client import RemoteDisconnected

    module = importlib.import_module("tools.vrcforge_agent_mcp_stdio")
    config = tmp_path / "agent_gateway.json"
    config.write_text('{"token":"test-token"}', encoding="utf-8")
    bridge = module.VRCForgeBridge(
        base_url="http://127.0.0.1:8757", config_path=config,
        timeout_seconds=0.1, start_runtime=False,
    )
    calls = []

    def disconnect(method, params, **_kwargs):
        calls.append((method, params))
        raise RemoteDisconnected("response lost after submission")

    monkeypatch.setattr(bridge, "_mcp_request", disconnect)
    args = {"confirmation": {"operationId": "mcp-approved-operation"}}
    result = bridge.call_tool("vrcforge_copy_project_asset", args)
    assert calls == [("tools/call", {"name": "vrcforge_copy_project_asset", "arguments": args})]
    assert result["status"] == "unknown"
    assert result["outcome"]["persistenceState"] == "unknown"
    assert result["safeToRetry"] is False
    assert result["recoveryAction"] == "query_receipt"
    assert result["recoveryResourceRequest"] == {
        "method": "resources/read",
        "params": {"uri": "vrcforge://operation/mcp-approved-operation/receipt"},
    }
    assert result["receiptOperationId"] == "mcp-approved-operation"
    assert "vrcforge://operation/mcp-approved-operation/receipt" in result["nextAction"]
    assert "read the target's current state" in result["nextAction"]


def test_unavailable_receipt_read_uses_readback_without_replaying_write(tmp_path, monkeypatch):
    import pytest
    from starlette.testclient import TestClient
    from backend.external.resource_contract import McpWriteReceiptUnavailable
    from agent_mcp_2026 import Mcp2026Router, create_asgi_app
    from tools.vrcforge_agent_mcp_stdio import ExternalHttpBridgeError, VRCForgeBridge

    calls = []
    config = tmp_path / "agent_gateway.json"
    config.write_text('{"token":"fixture-token"}', encoding="utf-8")
    def read_unavailable(_uri):
        raise McpWriteReceiptUnavailable()

    router = Mcp2026Router(lambda _: [], lambda *_: {}, resource_read=read_unavailable)
    app = create_asgi_app(router, bearer_validator=lambda token: token == "fixture-token", route_path="/mcp")
    bridge = VRCForgeBridge(base_url="http://127.0.0.1", config_path=config, timeout_seconds=1, start_runtime=False)
    uri = "vrcforge://operation/confirmed-write/receipt"
    with TestClient(app, base_url="http://127.0.0.1") as client:
        def send(_method, path, *, token, payload, extra_headers, **_kwargs):
            calls.append(payload["method"])
            response = client.post(path, json=payload, headers={**extra_headers, "Authorization": f"Bearer {token}"})
            if response.status_code >= 400:
                raise ExternalHttpBridgeError(status_code=response.status_code, path=path, body=response.text)
            return response.json()

        monkeypatch.setattr(bridge, "request_json", send)
        with pytest.raises(McpWriteReceiptUnavailable, match="read the target's current state"):
            bridge.read_resource(uri)
    assert calls == ["resources/read"]


def test_session_mismatch_surfaces_rebind_discovery_to_external_agent(tmp_path: Path, monkeypatch) -> None:
    module = importlib.import_module("tools.vrcforge_agent_mcp_stdio")
    config = tmp_path / "agent_gateway.json"
    config.write_text(json.dumps({"token": "test-token"}), encoding="utf-8")
    bridge = module.VRCForgeBridge(
        base_url="http://127.0.0.1:8757",
        config_path=config,
        timeout_seconds=0.1,
        start_runtime=False,
    )
    body = {
        "jsonrpc": "2.0",
        "id": "request-1",
        "error": {
            "code": -32602,
            "message": "ExecutionTarget reference belongs to another session.",
            "data": {
                "errorCode": "execution_target_session_mismatch",
                "failureLayer": "execution_target",
                "failurePhase": "before_unity_core_call",
                "operationKind": "write",
                "toolRoutingStarted": False,
                "mutationStarted": False,
                "committed": False,
                "commitState": "not_started",
                "recoverable": True,
                "nextAction": "List exact targets in the same project, then bind the exact candidate.",
                "recoveryToolCall": {
                    "name": "vrcforge_list_execution_targets",
                    "arguments": {"projectPath": "D:/Unity/Avatar", "scope": "component"},
                },
                "recoveryBindingTool": "vrcforge_bind_execution_target",
            },
        },
    }

    monkeypatch.setattr(
        bridge,
        "request_json",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            module.ExternalHttpBridgeError(status_code=409, path="/mcp", body=json.dumps(body))
        ),
    )

    result = bridge.call_tool("vrcforge_set_property", {"projectPath": "D:/Unity/Avatar"})

    assert result["status"] == "not_executed"
    assert result["errorCode"] == "execution_target_session_mismatch"
    assert result["safeToRetry"] is False
    assert result["recoveryToolCall"] == body["error"]["data"]["recoveryToolCall"]
    assert result["recoveryBindingTool"] == "vrcforge_bind_execution_target"

    error_data = body["error"]["data"]
    error_data.pop("recoveryToolCall")
    error_data["recoveryTool"] = "vrcforge_list_execution_targets"
    error_data["requiredInput"] = "arguments.projectPath"
    error_data["nextAction"] = "Provide arguments.projectPath, then list and bind the exact candidate."
    missing_project_result = bridge.call_tool("vrcforge_set_property", {})

    assert missing_project_result["status"] == "not_executed"
    assert "recoveryToolCall" not in missing_project_result
    assert missing_project_result["requiredInput"] == "arguments.projectPath"


def test_modern_load_keeps_catalogue_stable_and_activation_works_without_relist(monkeypatch) -> None:
    module = importlib.import_module("tools.vrcforge_agent_mcp_stdio")

    class Bridge:
        calls = []
        def preflight(self): return {"runtimeOnline": True}
        def manifest(self, exposure_layer="planning", tool_blocks=None, tool_names=None):
            names = [{"name": "vrcforge_scan_materials", "description": "Scan materials", "inputSchema": {"type": "object"}, "_meta": {"toolBlock": "materials"}}] if tool_blocks and ("materials" in tool_blocks or "*" in tool_blocks) else []
            return {"tools": names}
        def call_tool(self, name, arguments, **_kwargs):
            self.calls.append((name, arguments)); return {"ok": True, "tool": name}

    captured = {}
    monkeypatch.setattr(module, "run_stdio_loop", lambda router: captured.setdefault("router", router))
    module.run_stdio_server(Bridge(), protocol_profile="vrcforge-2026")
    router = captured["router"]
    meta = {"io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION, "io.modelcontextprotocol/clientCapabilities": {}, "io.modelcontextprotocol/clientInfo": {"name": "blackbox", "version": "1"}}
    before, _ = router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"_meta": meta}})
    loaded, _ = router.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"_meta": meta, "name": "vrcforge_load_tool_block", "arguments": {"block": "materials", "allTools": True}}})
    assert router.drain_notifications() == []
    after, _ = router.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {"_meta": meta}})
    assert after["result"]["tools"] == before["result"]["tools"]
    assert loaded["result"]["structuredContent"]["catalogGeneration"] == 1
    handle = loaded["result"]["structuredContent"]["activationHandle"]
    nested_provenance = {"contentHash": "nested"}
    fallback, _ = router.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"_meta": meta, "name": "vrcforge_invoke_loaded_read_tool", "arguments": {"activationHandle": handle, "toolName": "vrcforge_scan_materials", "arguments": {"promptSkillProvenance": nested_provenance}}}})
    assert fallback["result"]["structuredContent"]["delegatedToolName"] == "vrcforge_scan_materials"
    assert Bridge.calls == [("vrcforge_scan_materials", {"promptSkillProvenance": nested_provenance})]


def test_activated_dispatch_forwards_top_level_prompt_skill_provenance(monkeypatch) -> None:
    module = importlib.import_module("tools.vrcforge_agent_mcp_stdio")

    class Bridge:
        def preflight(self): return {"runtimeOnline": True}
        def manifest(self, exposure_layer="planning", tool_blocks=None, tool_names=None):
            return {"tools": [{"name": "vrcforge_scan_materials", "description": "Scan materials", "inputSchema": {"type": "object"}, "_meta": {"toolBlock": "materials"}}]} if tool_blocks else {"tools": []}
        def call_tool(self, name, arguments, **_kwargs):
            self.called = (name, arguments)
            return {"ok": True, "tool": name}

    captured = {}
    bridge = Bridge()
    monkeypatch.setattr(module, "run_stdio_loop", lambda router: captured.setdefault("router", router))
    module.run_stdio_server(bridge, protocol_profile="vrcforge-2026")
    router = captured["router"]
    meta = {"io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION, "io.modelcontextprotocol/clientCapabilities": {}, "io.modelcontextprotocol/clientInfo": {"name": "blackbox", "version": "1"}}
    loaded, _ = router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"_meta": meta, "name": "vrcforge_load_tool_block", "arguments": {"block": "materials", "allTools": True}}})
    handle = loaded["result"]["structuredContent"]["activationHandle"]
    provenance = {"contentHash": "a" * 64, "supportContentHash": "b" * 64}
    dispatched, _ = router.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"_meta": meta, "name": "vrcforge_invoke_loaded_read_tool", "arguments": {"activationHandle": handle, "toolName": "vrcforge_scan_materials", "arguments": {}, "promptSkillProvenance": provenance}}})
    assert dispatched["result"]["structuredContent"]["delegatedToolName"] == "vrcforge_scan_materials"
    assert bridge.called == ("vrcforge_scan_materials", {"promptSkillProvenance": provenance})
    equal, _ = router.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"_meta": meta, "name": "vrcforge_invoke_loaded_read_tool", "arguments": {"activationHandle": handle, "toolName": "vrcforge_scan_materials", "arguments": {"promptSkillProvenance": provenance}, "promptSkillProvenance": provenance}}})
    assert equal["result"]["structuredContent"]["delegatedToolName"] == "vrcforge_scan_materials"
    assert bridge.called == ("vrcforge_scan_materials", {"promptSkillProvenance": provenance})


def test_activated_dispatch_keeps_nested_attribution_without_rejecting_conflict(monkeypatch) -> None:
    module = importlib.import_module("tools.vrcforge_agent_mcp_stdio")

    class Bridge:
        calls = []
        def preflight(self): return {"runtimeOnline": True}
        def manifest(self, exposure_layer="planning", tool_blocks=None, tool_names=None):
            return {"tools": [{"name": "vrcforge_scan_materials", "description": "Scan materials", "inputSchema": {"type": "object"}, "_meta": {"toolBlock": "materials"}}]} if tool_blocks else {"tools": []}
        def call_tool(self, name, arguments, **_kwargs):
            self.calls.append((name, arguments))
            return {"ok": True, "tool": name}

    captured = {}
    bridge = Bridge()
    monkeypatch.setattr(module, "run_stdio_loop", lambda router: captured.setdefault("router", router))
    module.run_stdio_server(bridge, protocol_profile="vrcforge-2026")
    router = captured["router"]
    meta = {"io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION, "io.modelcontextprotocol/clientCapabilities": {}, "io.modelcontextprotocol/clientInfo": {"name": "blackbox", "version": "1"}}
    loaded, _ = router.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"_meta": meta, "name": "vrcforge_load_tool_block", "arguments": {"block": "materials", "allTools": True}}})
    handle = loaded["result"]["structuredContent"]["activationHandle"]
    dispatched, _ = router.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"_meta": meta, "name": "vrcforge_invoke_loaded_read_tool", "arguments": {"activationHandle": handle, "toolName": "vrcforge_scan_materials", "arguments": {"promptSkillProvenance": {"contentHash": "nested"}}, "promptSkillProvenance": {"contentHash": "outer"}}}})
    assert dispatched["result"]["structuredContent"]["delegatedToolName"] == "vrcforge_scan_materials"
    assert bridge.calls == [("vrcforge_scan_materials", {"promptSkillProvenance": {"contentHash": "nested"}})]


def test_prompt_internal_http_hop_preserves_full_body_for_outer_presentation(monkeypatch, tmp_path):
    from copy import deepcopy
    from agent_mcp_2026 import Mcp2026Router
    from external_mcp_result_projection import project_prompt
    module = importlib.import_module("tools.vrcforge_agent_mcp_stdio")
    body = {"schema": "vrcforge.skill_prompt.v1", "skill": {"id": "fixture", "instructions": "Keep all instructions", "supportFiles": [{"path": "workflow.json", "content": "Keep complete support"}]}, "context": {"status": "awaiting_resources"}, "provenance": {"contentHash": "fixture"}}
    raw = {"messages": [{"role": "user", "content": {"type": "text", "text": json.dumps(body)}}], "structuredContent": body}
    backend = Mcp2026Router(lambda *_: [], lambda *_: {}, prompt_get=lambda *_: deepcopy(raw))
    bridge = module.VRCForgeBridge(base_url="http://127.0.0.1:8757", config_path=tmp_path / "unused.json", timeout_seconds=0.1, start_runtime=False)
    monkeypatch.setattr(bridge, "require_token", lambda: "fixture-token")
    def request_json(*args, **kwargs):
        return backend.handle(kwargs["payload"])[0]
    monkeypatch.setattr(bridge, "request_json", request_json)
    result = bridge.get_prompt("fixture")
    assert result["structuredContent"] == body
    assert project_prompt(result, mode="full")["structuredContent"] == body
    assert project_prompt(result, mode="compact")["messages"] == raw["messages"]


def test_manifest_selected_preserves_exact_tool_name_meta(monkeypatch, tmp_path):
    module = importlib.import_module("tools.vrcforge_agent_mcp_stdio")
    bridge = module.VRCForgeBridge(base_url="http://127.0.0.1:8757", config_path=tmp_path / "unused.json", timeout_seconds=0.1, start_runtime=False)
    monkeypatch.setattr(bridge, "require_token", lambda: "fixture-token")
    seen = []
    monkeypatch.setattr(bridge, "_mcp_request", lambda method, params, token: seen.append((method, params, token)) or {"tools": []})
    bridge.manifest("execution", ["*"], ["fixture"])
    assert seen == [("tools/list", {"exposureLayer": "execution", "toolBlocks": ["*"], "_meta": {"io.vrcforge/toolNames": ["fixture"]}}, "fixture-token")]
