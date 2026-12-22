"""Exercise built-in agent turns against a real MCP service with scripted model replies."""
import asyncio
from dataclasses import replace

import pytest

from backend.agent.planner import RuntimePlannerService
from backend.application.tool_blocks import InternalToolBlocks
from backend.host import composition
from backend.host.gateway import AgentGateway
from backend.tools.contracts import AgentGatewayError
from backend.tools.scoped_catalog import CatalogScope
from tests.fixtures.mcp_client_server import loopback, stdio_config
from tests.test_dashboard_server import _TestRuntimePlannerDesktop
from tests.test_mcp_client_management import ready
from tests.test_native_permission_modes import _set_mode
from tests.test_native_runtime_gateway import NativeModel, NativeTurn, call, finish, run


ECHO = "mcp__music__echo"


def test_server_notification_replaces_catalog_and_disconnect_revokes_tools(tmp_path):
    async def exercise():
        gateway, _ = runtime(tmp_path, [])
        await enable(gateway, stdio_config(tmp_path))
        clients = gateway.mcp_clients
        try:
            await clients.change({"action": "trust", "name": "music", "readOnlyTools": ["echo"]})
            invoke = gateway.runtime_skills.execute
            response = await asyncio.to_thread(invoke, ECHO, {"text": "switch catalog"}, "test")
            assert response["status"] == "executed", response
            async with asyncio.timeout(3):
                while not clients.lookup("mcp__music__wait_updated"):
                    await asyncio.sleep(0.02)
            assert not clients.lookup("mcp__music__wait")
            result = await asyncio.to_thread(invoke, ECHO, {"text": "disconnect"}, "test")
            assert result["status"] == "failed"
            async with asyncio.timeout(3):
                while clients.planner_tools():
                    await asyncio.sleep(0.02)
            assert clients.status()["servers"][0]["status"] == "error"
        finally:
            await clients.close()

    asyncio.run(exercise())


def runtime(tmp_path, replies):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    model = NativeModel(replies)
    scope = CatalogScope()
    catalog = replace(composition.create_runtime_planner_catalog(), definitions=gateway.external_catalog,
                      read_config=gateway.external_config.ensure_config, read_skills=lambda *_: {},
                      mcp_tools=gateway.mcp_clients.planner_tools)
    blocks = InternalToolBlocks(catalog, scope, gateway.runtime_sessions, dict, gateway.turns.scope._runtime_skill_scope)
    gateway.register_tool("vrcforge_load_internal_tool_block", "Discover and load tools.", "plan/preview",
                          blocks.load, effect="session")
    planner = RuntimePlannerService(catalog=catalog, catalog_scope=scope,
                                    desktop=_TestRuntimePlannerDesktop(gateway), model=model, turn=NativeTurn())
    gateway.bind_runtime_planner(planner)
    return gateway, model


async def enable(gateway, config):
    clients = gateway.mcp_clients
    await clients.start()
    await clients.change({"action": "save", "name": "music", "config": config})
    await clients.change({"action": "enable", "name": "music"})
    row = await ready(clients)
    assert row["status"] == "connected", row


def load_and_call(text="actual reply"):
    return [call("load", "load_internal_tool_block", {"block": "mcp/servers", "tools": [ECHO]}),
            call("echo", ECHO, {"text": text})]


def test_agent_can_read_resources_and_get_prompt_data_from_a_server_without_tools(tmp_path):
    async def exercise():
        config = stdio_config(tmp_path)
        config["env"]["FIXTURE_CONTENT_ONLY"] = "yes"
        reads = {
            "list_resources": ({}, "score://music/verse"),
            "list_resource_templates": ({}, "score://music/{part}"),
            "read_resource": ({"uri": "score://music/verse"}, "Verse in F minor"),
            "list_prompts": ({}, "arrange"),
            "get_prompt": ({"name": "arrange", "arguments": {"part": "verse"}}, "Arrange verse for piano"),
        }
        names = {op: "mcp__data__music__" + op for op in reads}
        gateway, model = runtime(tmp_path, [
            call("load", "load_internal_tool_block", {"block": "mcp/servers", "tools": list(names.values())}),
            *(call(op, names[op], args) for op, (args, _) in reads.items()), finish,
        ])
        await enable(gateway, config)
        try:
            server = gateway.mcp_clients.status()["servers"][0]
            assert set(server["capabilities"]) == {"resources", "prompts"} and not server["tools"]
            result = await asyncio.to_thread(run, gateway, tmp_path, projectRoot="", maxAgenticTurns=len(reads) + 2,
                                             message="Read the verse and show the arrange template for it.")
            messages = model.requests[-1]["messages"]
            receipts = {m["tool_call_id"]: m["content"] for m in messages if m.get("role") == "tool"}
            for op, (_, text) in reads.items():
                assert text in receipts.get(op, ""), (op, receipts.get(op), result.get("plan"))
            assert not any("Arrange verse for piano" in str(m["content"]) for m in messages
                           if m["role"] in ("system", "user", "developer"))
            assert not gateway._approvals
        finally:
            await gateway.mcp_clients.close()

    asyncio.run(exercise())


@pytest.mark.parametrize("query, expected", [("actual reply", "structuredContent"), ("text only", "The title is Moonlight")])
def test_general_turn_uses_selected_tool_and_delivers_content_to_model(tmp_path, query, expected):
    async def exercise():
        gateway, model = runtime(tmp_path, [*load_and_call(query), finish])
        await enable(gateway, stdio_config(tmp_path))
        try:
            await gateway.mcp_clients.change({"action": "trust", "name": "music", "readOnlyTools": ["echo"]})
            result = await asyncio.to_thread(run, gateway, tmp_path, projectRoot="", message="Echo the supplied text")
            assert len(model.requests) == 3, result.get("plan")
            returned = [m for m in model.requests[-1]["messages"] if m.get("tool_call_id") == "echo"]
            assert returned and expected in returned[0]["content"], returned
            if query == "actual reply":
                assert "actual reply" in returned[0]["content"]
            assert not gateway._approvals
            assert not any(t["name"].startswith("mcp__") for t in gateway.build_external_mcp_tools("execution", ["*"]))
            with pytest.raises(AgentGatewayError):
                gateway.approval_transactions.create_apply_request({"targetTool": ECHO, "arguments": {}})
            with pytest.raises(AgentGatewayError):
                gateway.tool_calls.call_tool(ECHO, {"text": "external"}, require_external_gateway=False)
        finally:
            await gateway.mcp_clients.close()

    asyncio.run(exercise())


@pytest.mark.parametrize("mode", ["approval", "auto", "roslyn_full_auto"])
def test_unknown_effect_waits_for_manual_approval_then_calls_once(tmp_path, mode):
    async def exercise():
        async with loopback(tmp_path) as (config, requests):
            gateway, model = runtime(tmp_path, [*load_and_call(), finish])
            _set_mode(gateway, mode)
            await enable(gateway, config)
            try:
                count = len(requests)
                result = await asyncio.to_thread(run, gateway, tmp_path, message="Use the selected server")
                assert result.get("write", {}).get("status") == "awaiting_approval", result.get("plan")
                assert len(requests) == count
                approval_id = result["approval_id"]
                record = gateway._approvals[approval_id]
                assert record["targetTool"] == ECHO and record["requiresExplicitApproval"]
                assert record["arguments"]["arguments"] == {"text": "actual reply"}
                gateway.approval_transactions.approve(approval_id)
                applied = await asyncio.to_thread(gateway.approval_transactions.apply_approved, {"approval_id": approval_id})
                assert applied["status"] == "done", applied
                assert applied["outcome"]["persistenceState"] == "unknown"
                assert applied["result"]["readback"]["externalChangesVerified"] is False
                assert not applied.get("checkpoint")
                assert applied["result"]["mcpResult"]["structuredContent"] == {"echo": "actual reply"}
                resumed = await asyncio.to_thread(gateway.continuations.resume_runtime_task_after_approval, record, applied)
                assert resumed and resumed["plan"]["nextStep"] == "done", resumed
                returned = [m for m in model.requests[-1]["messages"] if m.get("tool_call_id") == "echo"]
                assert returned and "structuredContent" in returned[0]["content"], returned
                assert len(requests) == count + 1
            finally:
                await gateway.mcp_clients.close()

    asyncio.run(exercise())


def test_disconnect_after_dispatch_keeps_the_remote_effect_unknown(tmp_path):
    async def exercise():
        gateway, _ = runtime(tmp_path, load_and_call("disconnect"))
        await enable(gateway, stdio_config(tmp_path))
        try:
            result = await asyncio.to_thread(run, gateway, tmp_path)
            approval_id = result["approval_id"]
            gateway.approval_transactions.approve(approval_id)
            applied = await asyncio.to_thread(gateway.approval_transactions.apply_approved, {"approval_id": approval_id})
            assert (tmp_path / "dispatched").exists()
            assert applied["status"] == "unknown", applied
            assert applied["result"]["safeToRetry"] is False
            assert applied["result"]["rollbackAvailable"] is False
        finally:
            await gateway.mcp_clients.close()

    asyncio.run(exercise())


def test_approval_cannot_be_replayed_on_a_reconnected_server(tmp_path):
    async def exercise():
        async with loopback(tmp_path) as (config, requests):
            gateway, _ = runtime(tmp_path, load_and_call())
            await enable(gateway, config)
            try:
                result = await asyncio.to_thread(run, gateway, tmp_path)
                approval_id = result["approval_id"]
                gateway.approval_transactions.approve(approval_id)
                await gateway.mcp_clients.change({"action": "retry", "name": "music"})
                assert (await ready(gateway.mcp_clients))["status"] == "connected"
                count = len(requests)
                applied = await asyncio.to_thread(gateway.approval_transactions.apply_approved, {"approval_id": approval_id})
                assert applied["status"] == "not_executed", applied
                assert len(requests) == count
            finally:
                await gateway.mcp_clients.close()

    asyncio.run(exercise())


def test_user_stop_cancels_the_live_remote_read(tmp_path):
    async def exercise():
        wait = "mcp__music__wait"
        gateway, _ = runtime(tmp_path, [
            call("load", "load_internal_tool_block", {"block": "mcp/servers", "tools": [wait]}),
            call("wait", wait, {}),
        ])
        await enable(gateway, stdio_config(tmp_path))
        try:
            await gateway.mcp_clients.change({"action": "trust", "name": "music", "readOnlyTools": ["wait"]})
            running = asyncio.create_task(asyncio.to_thread(run, gateway, tmp_path, projectRoot=""))
            async with asyncio.timeout(12):
                while not (tmp_path / "waiting").exists():
                    if running.done():
                        pytest.fail(str((await running).get("plan")))
                    await asyncio.sleep(0.02)
                await asyncio.to_thread(gateway.turns.cancellation.request_runtime_cancel, {"sessionId": "native-session"})
                assert (await running)["plan"]["nextStep"] == "cancelled"
                while not (tmp_path / "cancelled").exists():
                    await asyncio.sleep(0.02)
        finally:
            await gateway.mcp_clients.close()

    asyncio.run(exercise())
