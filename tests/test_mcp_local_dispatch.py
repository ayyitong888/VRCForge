"""Check dispatch through both STDIO routers and the in-process HTTP gateway."""

import pytest
from starlette.testclient import TestClient

from backend.host.gateway import AgentGateway
from external_mcp_approval import create_agent_mcp_app
from tests.test_external_mcp_tool_selection import requester
from tools import vrcforge_agent_mcp_stdio as stdio


@pytest.mark.parametrize(("transport", "target"), [
    ("standard", "vrcforge_test_roundtrip_read"),
    ("2026", "vrcforge_test_second_read"),
])
def test_local_control_only_looks_up_the_live_target(tmp_path, monkeypatch, transport, target):
    config_path = tmp_path / "gateway.json"
    gateway = AgentGateway(config_path, tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)
    calls, requests, routers = [], [], []

    def read(_arguments):
        calls.append(target)
        return {"ok": True}

    gateway.register_tool(target, "Read a fixture.", "fixture", read, write=False)
    gateway.external_catalog.register_external_mcp_unity_tool(target, "avatar")
    bridge = stdio.VRCForgeBridge(
        base_url="http://127.0.0.1:0", config_path=config_path, timeout_seconds=1, start_runtime=False,
    )
    with TestClient(create_agent_mcp_app(gateway)) as http:
        def send(method, path, *, payload, extra_headers, token, **kwargs):
            response = http.request(
                method, path, json=payload, headers={**extra_headers, "Authorization": f"Bearer {token}"},
            )
            params = payload["params"]
            names = params["_meta"].get("io.vrcforge/toolNames", [params.get("name")])
            requests.append((payload["method"], names, response.status_code))
            if response.is_error:
                raise stdio.ExternalHttpBridgeError(status_code=response.status_code, path=path, body=response.text)
            return response.json()

        monkeypatch.setattr(bridge, "request_json", send)
        loop = "run_standard_stdio_loop" if transport == "standard" else "run_stdio_loop"
        monkeypatch.setattr(stdio, loop, routers.append)
        profile = "mcp-1x" if transport == "standard" else "vrcforge-2026"
        stdio.run_stdio_server(bridge, protocol_profile=profile, exposure_layer="execution")
        request = requester(routers[0], transport)
        leaf = "avatar_structure/hierarchy_components"
        loaded = request("tools/call", name="vrcforge_load_tool_block", arguments={"block": leaf, "toolNames": [target]})
        handle = loaded["result"]["structuredContent"]["activationHandle"]
        args = {"activationHandle": handle, "toolName": target, "arguments": {}}
        invoke = "vrcforge_invoke_loaded_read_tool"
        assert not request("tools/call", name=invoke, arguments=args)["result"]["isError"]
        assert calls == [target]
        assert requests == [
            ("tools/list", [target], 200), ("tools/list", [target], 200), ("tools/call", [target], 200),
        ]

        # Revocation after a successful invocation must still reach the client.
        requests.clear()
        monkeypatch.setattr(gateway, "build_external_mcp_tools", lambda *args, **kwargs: [])
        result = request("tools/call", name=invoke, arguments=args)["result"]
        assert result["isError"] and target in result["structuredContent"]["error"]
        details = result["structuredContent"]["errorDetails"]["details"]
        assert (details["httpStatus"], details["jsonRpcErrorCode"]) == (400, -32602)
        assert requests == [("tools/list", [target], 400)]
        assert calls == [target]
