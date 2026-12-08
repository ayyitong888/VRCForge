import asyncio
import json
from pathlib import Path

import pytest

from backend.host.gateway import AgentGateway
from backend.external.resource_contract import McpResourceError
from tests.test_dashboard_server import bind_test_runtime_planner
from tests.test_execution_target import _target


def target(project):
    return _target(Path("D:/Unity") / project.replace(":", "-"), scope="project")


def publish(gateway, project):
    result = {"ok": True, "operationId": "same-operation", "executionTarget": target(project)}
    gateway.resources.publish_mcp_tool_result_resource("vrcforge_status", {}, result, source_mode="test")
    return result


def test_sessions_keep_identity_and_explicit_history_sharing(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    with gateway.resources.resource_context("a"):
        a = publish(gateway, "a")
        identity_a = a["resources"]["identityLockUri"]
        gateway.resources.validate_prompt_resource(identity_a, "session_identity_lock")
    with gateway.resources.resource_context("b"):
        b = publish(gateway, "b")
        listed = {r["uri"] for r in gateway.list_mcp_resources()["resources"]}
        assert b["operationResource"] in listed and a["operationResource"] not in listed
        assert gateway.resources.read_mcp_resource(a["operationResource"])["structuredContent"]["contextId"] == "a"
        with pytest.raises(McpResourceError, match="context"):
            gateway.resources.validate_prompt_resource(identity_a, "session_identity_lock")
        assert gateway.resources.read_mcp_resource("vrcforge://session/current/identity")["structuredContent"]["data"]["exactExecutionTarget"] == target("b")
    with gateway.resources.resource_context("a"):
        assert gateway.resources.read_mcp_resource("vrcforge://session/current/identity")["structuredContent"]["uri"] == identity_a
    assert gateway.resources.context.get() is None


def test_context_survives_thread_hop_and_resets_on_error(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    async def run():
        with gateway.resources.resource_context("a"):
            result = await asyncio.to_thread(publish, gateway, "a")
            with pytest.raises(RuntimeError):
                with gateway.resources.resource_context("b"):
                    raise RuntimeError("fixture")
            assert gateway.resources.context.get() == "a"
            return result
    a = asyncio.run(run())
    assert gateway.resources.read_mcp_resource(a["operationResource"])["structuredContent"]["contextId"] == "a"
    assert gateway.resources.context.get() is None
    assert all(r["_meta"]["resourceType"] == "tool_catalog" for r in gateway.list_mcp_resources()["resources"])


def test_runtime_sessions_and_exception_restore_resource_owner(tmp_path, monkeypatch):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    captures = []
    def respond(prompt):
        captures.append(publish(gateway, gateway.resources.context.get()))
        return {"text": json.dumps({"action": "reply", "reply": "done"})}
    bind_test_runtime_planner(gateway, respond)
    for session in ("a", "b"):
        gateway.turns.run_turn({"message": "hello", "sessionId": session, "clientTurnId": session})
        assert gateway.resources.context.get() is None
    assert [gateway.resources.read_mcp_resource(r["operationResource"])["structuredContent"]["contextId"] for r in captures] == ["runtime:a", "runtime:b"]
    def fail(*args, **kwargs):
        assert gateway.resources.context.get() == "runtime:c"
        raise RuntimeError("fixture")
    monkeypatch.setattr(gateway.turns, "runtime_observe", fail)
    with gateway.resources.resource_context("outer"):
        with pytest.raises(RuntimeError):
            gateway.turns.run_turn({"message": "hello", "sessionId": "c", "clientTurnId": "c"})
        assert gateway.resources.context.get() == "outer"


def test_approved_resource_context_restores_only_internal_session_when_context_is_missing(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    internal = {"approvalChannel": "internal", "taskContext": {"sessionId": "approval-session"}}
    external = {"approvalChannel": "external_mcp", "taskContext": {"sessionId": "external-session"}}

    with gateway.resources.approved_resource_context(internal):
        assert gateway.resources.context.get() == "runtime:approval-session"
    assert gateway.resources.context.get() is None

    with gateway.resources.approved_resource_context(external):
        assert gateway.resources.context.get() is None

    with gateway.resources.resource_context("external:existing"):
        with gateway.resources.approved_resource_context(internal):
            assert gateway.resources.context.get() == "external:existing"


def test_stateless_http_gateway_interleaves_application_contexts_and_shares_explicit_history(tmp_path):
    import httpx
    from external_mcp_approval import create_agent_mcp_app
    from agent_mcp_2026 import PROTOCOL_VERSION
    from external_mcp_http import CLIENT_CONTEXT_META_KEY, encode_mcp_name
    from tests.test_agent_gateway_integrity import _external_gateway
    gateway = _external_gateway(tmp_path)
    name = "vrcforge_context_fixture"
    gateway.register_tool(name, "When to use: inspect fixture. When NOT to use: writes.", "unity",
                          lambda _: {"ok": True, "executionTarget": target(gateway.resources.context.get())}, write=False)
    gateway.external_catalog.register_external_mcp_unity_tool(name, "diagnostics")
    app = create_agent_mcp_app(gateway)
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            async def post(method, context, **params):
                meta = {
                    "io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
                    "io.modelcontextprotocol/clientCapabilities": {},
                    CLIENT_CONTEXT_META_KEY: context,
                }
                body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": {"_meta": meta, **params}}
                h = {
                    "Accept": "application/json, text/event-stream",
                    "MCP-Protocol-Version": PROTOCOL_VERSION,
                    "Mcp-Method": method,
                    "Authorization": f"Bearer {gateway.external_config.ensure_config().token}",
                }
                if method == "tools/call":
                    h["Mcp-Name"] = name
                elif method == "resources/read":
                    h["Mcp-Name"] = encode_mcp_name(params["uri"])
                response = await client.post("/mcp", json=body, headers=h)
                assert response.status_code == 200, response.text
                assert "error" not in response.json(), response.text
                assert "Mcp-Session-Id" not in response.headers
                return response
            a, b = "application-context-a-01", "application-context-b-02"
            first = (await post("tools/call", a, name=name, arguments={})).json()["result"]["structuredContent"]
            second = (await post("tools/call", b, name=name, arguments={})).json()["result"]["structuredContent"]
            assert first["status"] == second["status"] == "ok"
            for session, own, other in ((a, first, second), (b, second, first)):
                listed = (await post("resources/list", session)).json()["result"]["resources"]
                uris = {r["uri"] for r in listed}
                assert own["operationResource"] in uris and other["operationResource"] not in uris
                shared = (await post("resources/read", session, uri=other["operationResource"])).json()["result"]["structuredContent"]
                current = (await post("resources/read", session, uri="vrcforge://session/current/identity")).json()["result"]["structuredContent"]
                assert current["uri"] == own["resources"]["identityLockUri"]
                assert shared["contextId"] != current["contextId"]
            assert gateway.resources.context.get() is None
    asyncio.run(run())

def test_same_session_keeps_current_identities_and_list_views_for_two_projects(tmp_path):
    from urllib.parse import urlencode

    from backend.tools.contracts import AgentGatewayError

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    projects = [target(name)["project"]["root"] for name in ("project-a", "project-b")]
    gateway.workspace_guard.set_connected_projects_provider(lambda: projects)
    with gateway.resources.resource_context("one-session-two-projects"):
        captured = [publish(gateway, name) for name in ("project-a", "project-b")]
        for root, own, other in zip(projects, captured, reversed(captured)):
            uri = "vrcforge://session/current/identity?" + urlencode({"projectPath": root})
            identity = gateway.resources.read_mcp_resource(uri)["structuredContent"]
            assert identity["uri"] == own["resources"]["identityLockUri"]
            listed = gateway.list_mcp_resources({"projectPath": root})["resources"]
            assert own["operationResource"] in {entry["uri"] for entry in listed}
            assert other["operationResource"] not in {entry["uri"] for entry in listed}
            assert gateway.resources.read_mcp_resource(other["operationResource"])["structuredContent"]["data"]["operationId"] == "same-operation"
        with pytest.raises(AgentGatewayError) as missing:
            gateway.resources.read_mcp_resource("vrcforge://session/current/identity")
        assert missing.value.external_error["status"] == "not_executed"
        assert missing.value.external_error["details"]["connectedProjects"] == projects
