"""Exercise built-in agent turns against a real MCP service with scripted model replies."""
import asyncio
import base64
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from functools import partial

import pytest

from backend.agent.planner import RuntimePlannerService
from backend.application.tool_blocks import InternalToolBlocks
from backend.context.resources import read_native_tool_image_resource
from backend.host import composition
from backend.host.gateway import AgentGateway
from backend.tools.contracts import AgentGatewayError
from backend.tools.scoped_catalog import CatalogScope
from tests.fixtures.mcp_client_server import loopback, media_blocks, stdio_config
from tests.test_dashboard_server import _TestRuntimePlannerDesktop
from tests.test_mcp_client_management import ready
from tests.test_native_permission_modes import _set_mode
from tests.test_native_runtime_gateway import NativeModel, NativeTurn, call, finish, run, runtime_state


ECHO = "mcp__music__echo"


@asynccontextmanager
async def refreshing_catalog(tmp_path, gateway, *, fail=False):
    listing, release = asyncio.Event(), asyncio.Event()

    async def last_page():
        listing.set()
        await release.wait()
        if fail:
            raise ValueError("Cannot list the remaining tools")

    async with loopback(tmp_path, on_refresh=last_page) as (config, requests):
        clients = gateway.mcp_clients
        try:
            await enable(gateway, config)
            await clients.change({"action": "trust", "name": "music", "readOnlyTools": ["echo"]})
            gateway.runtime_sessions.load_internal_tool_selections("native-session", {"mcp/servers": [ECHO]})
            old = clients.lookup(ECHO)
            await asyncio.to_thread(clients.call, old, {"text": "switch catalog"}, lambda: False)
            await asyncio.wait_for(listing.wait(), 5)
            yield old, requests, release
        finally:
            release.set()
            await clients.close()


def test_selected_tool_stays_advertised_while_refresh_revokes_dispatch(tmp_path):
    async def exercise():
        loop = asyncio.get_running_loop()

        def respond(request):
            # Finish listing between composing the request and receiving the reply.
            loop.call_soon_threadsafe(release.set)
            asyncio.run_coroutine_threadsafe(ready(clients), loop).result(timeout=5)
            return call("again", ECHO, {"text": "fresh reply"})

        gateway, model = runtime(tmp_path, [respond, finish])
        clients = gateway.mcp_clients
        async with refreshing_catalog(tmp_path, gateway) as (old, requests, release):
            count = len(requests)
            assert clients.lookup(ECHO) is None
            refused = await asyncio.to_thread(clients.call, old, {"text": "stale"}, lambda: False)
            assert refused["status"] == "not_executed" and len(requests) == count
            await asyncio.to_thread(run, gateway, tmp_path, projectRoot="")
            advertised = runtime_state(model.requests[0])["availableToolNames"]
            assert [name for name in advertised if name.startswith("mcp__")] == [ECHO]
            assert clients.lookup(ECHO).connection != old.connection
            assert {t.original_name for t in clients.planner_tools()} == {"echo", "wait_updated"}
            assert len(requests) == count + 1
            assert any(m.get("tool_call_id") == "again" and "fresh reply" in m["content"]
                       for m in model.requests[-1]["messages"])

    asyncio.run(exercise())


@pytest.mark.parametrize("end", ["disable", "failure", "revoke"])
def test_catalog_refresh_respects_live_permissions_and_loss_of_service(tmp_path, end):
    async def exercise():
        gateway, _ = runtime(tmp_path, [])
        clients = gateway.mcp_clients
        async with refreshing_catalog(tmp_path, gateway, fail=end == "failure") as (old, requests, release):
            assert old.planner in clients.planner_tools()
            if end == "disable":
                await asyncio.wait_for(clients.change({"action": "disable", "name": "music"}), 5)
                assert not clients.planner_tools()
            elif end == "failure":
                release.set()
                assert (await ready(clients))["status"] == "error"
                assert not clients.planner_tools()
            else:
                trust = {"action": "trust", "name": "music"}
                await clients.change({**trust, "readOnlyTools": []})
                assert next(t for t in clients.planner_tools() if t.name == ECHO).write
                assert clients.lookup(ECHO) is None
                with pytest.raises(ValueError, match="connected server"):
                    await clients.change({**trust, "readOnlyTools": ["echo"]})
                release.set()
                assert (await ready(clients))["status"] == "connected"
                assert clients.lookup(ECHO).planner.write
            count = len(requests)
            refused = await asyncio.to_thread(clients.call, old, {"text": "stale"}, lambda: False)
            assert refused["status"] == "not_executed" and len(requests) == count

    asyncio.run(exercise())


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
            await clients.change({"action": "trust", "name": "music", "readOnlyTools": ["echo"],
                                  "approvalPolicy": "mode", "toolApprovals": {"wait": "ask"}})
            assert clients.status()["servers"][0]["toolApprovals"] == {"wait": "ask"}
            assert clients.lookup("mcp__music__wait_updated").use_permission_mode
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
                                    tool_image_reader=partial(read_native_tool_image_resource, gateway.resources),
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


@pytest.mark.parametrize("approved", [False, True])
def test_media_reaches_the_next_request_without_copying_payloads_into_history(tmp_path, approved):
    async def exercise():
        async with loopback(tmp_path) as (config, _):
            gateway, model = runtime(tmp_path, [*load_and_call("media"), finish])
            await enable(gateway, config)
            try:
                if not approved:
                    await gateway.mcp_clients.change({"action": "trust", "name": "music", "readOnlyTools": ["echo"]})
                result = await asyncio.to_thread(run, gateway, tmp_path, projectRoot="", message="Read the media.")
                if approved:
                    approval_id = result["approval_id"]
                    record = gateway._approvals[approval_id]
                    gateway.approval_transactions.approve(approval_id)
                    applied = await asyncio.to_thread(gateway.approval_transactions.apply_approved,
                                                      {"approval_id": approval_id})
                    result = await asyncio.to_thread(gateway.continuations.resume_runtime_task_after_approval,
                                                     record, applied)
                messages = model.requests[-1]["messages"]
                receipt = next(i for i, row in enumerate(messages) if row.get("tool_call_id") == "echo")
                media = messages[receipt + 1]
                assert media.get("runtimeToolMedia"), messages[receipt]["content"]
                assert "echo" in media["content"]
                assert len(media["runtimeTurnMedia"]) == 2
                for block in media_blocks():
                    assert block.data in json.dumps(media["runtimeTurnMedia"])
                    assert block.data not in json.dumps(result)
                    assert block.data not in messages[receipt]["content"]
                check_media_protocols(media)
            finally:
                await gateway.mcp_clients.close()

    asyncio.run(exercise())


def check_media_protocols(media):
    from responses_native_protocol import build_responses_input
    from tests.test_provider_protocol_clients import _native_chat_settings
    from vrchat_blendshape_agent import (
        _native_messages_to_anthropic, _native_messages_to_gemini, build_openai_compatible_request_payload,
    )

    image, audio = media_blocks()
    chat = build_openai_compatible_request_payload(_native_chat_settings(), "", native_messages=[media])
    _, photo, sound = chat["messages"][-1]["content"]
    assert photo["image_url"]["url"].endswith(image.data)
    assert sound == {"type": "input_audio", "input_audio": {"format": "wav", "data": audio.data}}
    _, photo, sound = build_responses_input([media])[-1]["content"]
    assert photo["type"] == "input_image" and photo["image_url"].endswith(image.data)
    assert sound["type"] == "input_file" and sound["file_data"] == "data:audio/wav;base64," + audio.data
    _, photo, sound = _native_messages_to_anthropic([media])[0]["content"]
    assert photo["source"]["data"] == image.data
    assert sound["source"]["data"] == audio.data and sound["source"]["media_type"] == "audio/wav"
    contents, _ = _native_messages_to_gemini([media])
    _, photo, sound = contents[0]["parts"]
    assert photo["inline_data"]["data"] == base64.b64decode(image.data)
    assert sound["inline_data"]["data"] == base64.b64decode(audio.data)


def test_resource_and_prompt_attachments_are_preserved_across_tool_steps(tmp_path):
    async def exercise():
        config = stdio_config(tmp_path)
        config["env"]["FIXTURE_CONTENT_ONLY"] = "yes"
        read, prompt = "mcp__data__music__read_resource", "mcp__data__music__get_prompt"
        gateway, model = runtime(tmp_path, [
            call("load", "load_internal_tool_block", {"block": "mcp/servers", "tools": [read, prompt]}),
            call("score", read, {"uri": "score://music/binary"}),
            call("arrange", prompt, {"name": "arrange", "arguments": {"part": "media"}}), finish,
        ])
        await enable(gateway, config)
        try:
            await asyncio.to_thread(run, gateway, tmp_path, projectRoot="", maxAgenticTurns=4,
                                    message="Read the score file and the arrangement prompt.")
            messages = model.requests[-1]["messages"]
            attachments = [row for row in messages if row.get("runtimeToolMedia")]
            first, second = attachments
            assert "score" in first["content"] and "arrange" in second["content"]
            [file] = first["runtimeTurnMedia"]
            assert base64.b64decode(file["file"]["file_data"].split(",")[1]) == b"score\0bytes"
            assert [item["type"] for item in second["runtimeTurnMedia"]] == ["image_url", "file"] * 3
        finally:
            await gateway.mcp_clients.close()

    asyncio.run(exercise())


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
def test_unknown_effect_obeys_the_current_mode_and_calls_once(tmp_path, mode):
    async def exercise():
        async with loopback(tmp_path) as (config, requests):
            gateway, model = runtime(tmp_path, [*load_and_call(), finish])
            _set_mode(gateway, mode)
            await enable(gateway, config)
            try:
                count = len(requests)
                result = await asyncio.to_thread(run, gateway, tmp_path, message="Use the selected server")
                [record] = gateway._approvals.values()
                approval_id = record["id"]
                assert record["targetTool"] == ECHO
                assert record["arguments"]["arguments"] == {"text": "actual reply"}
                if mode == "roslyn_full_auto":
                    assert result["write"]["status"] == "done" and record["status"] == "applied"
                    assert not record.get("requiresExplicitApproval") and len(requests) == count + 1
                else:
                    assert result["write"]["status"] == "awaiting_approval"
                    assert record["requiresExplicitApproval"] and len(requests) == count
                    assert result["approval_id"] == approval_id
                    gateway.approval_transactions.approve(approval_id)
                applied = await asyncio.to_thread(gateway.approval_transactions.apply_approved, {"approval_id": approval_id})
                assert applied["status"] == "done", applied
                assert applied["outcome"]["persistenceState"] == "unknown"
                assert applied["result"]["readback"]["externalChangesVerified"] is False
                assert not applied.get("checkpoint")
                assert applied["result"]["mcpResult"]["structuredContent"] == {"echo": "actual reply"}
                resumed = result if mode == "roslyn_full_auto" else await asyncio.to_thread(
                    gateway.continuations.resume_runtime_task_after_approval, record, applied,
                )
                assert resumed and resumed["plan"]["nextStep"] == "done", resumed
                returned = [m for m in model.requests[-1]["messages"] if m.get("tool_call_id") == "echo"]
                assert returned and "structuredContent" in returned[0]["content"], returned
                assert len(requests) == count + 1
            finally:
                await gateway.mcp_clients.close()

    asyncio.run(exercise())


@pytest.mark.parametrize("mode,default,overrides,manual", [
    ("approval", "mode", {}, True),
    ("auto", "mode", {}, False),
    ("roslyn_full_auto", "ask", {"echo": "mode"}, False),
    ("auto", "mode", {"echo": "ask"}, True),
    ("roslyn_full_auto", "mode", {"echo": "ask"}, False),
])
def test_user_selected_server_or_tool_uses_existing_write_policy(tmp_path, mode, default, overrides, manual):
    async def exercise():
        async with loopback(tmp_path) as (config, requests):
            gateway, model = runtime(tmp_path, [*load_and_call(), finish])
            _set_mode(gateway, mode)
            await enable(gateway, config)
            clients = gateway.mcp_clients
            reviewed = []

            def review(approval):
                reviewed.append(approval["targetTool"])
                return "allow_auto"

            gateway.approval_transactions.auto_approval_reviewer = review
            try:
                await clients.change({"action": "trust", "name": "music", "readOnlyTools": [],
                                      "approvalPolicy": default, "toolApprovals": overrides})
                assert clients.lookup(ECHO).planner.write
                count = len(requests)
                result = await asyncio.to_thread(run, gateway, tmp_path, message="Send this text to the selected tool.")
                if manual:
                    assert result["write"]["status"] == "awaiting_approval"
                    assert len(requests) == count
                else:
                    assert len(requests) == count + 1, result.get("write")
                    assert "actual reply" in next(row["content"] for row in model.requests[-1]["messages"]
                                                  if row.get("tool_call_id") == "echo")
                assert reviewed == ([ECHO] if mode == "auto" and not manual else [])
            finally:
                await clients.close()

    asyncio.run(exercise())


def test_changed_permission_revokes_an_older_approval_even_if_restored(tmp_path):
    async def exercise():
        async with loopback(tmp_path) as (config, requests):
            gateway, _ = runtime(tmp_path, load_and_call())
            await enable(gateway, config)
            clients = gateway.mcp_clients
            try:
                result = await asyncio.to_thread(run, gateway, tmp_path)
                approval_id = result["approval_id"]
                gateway.approval_transactions.approve(approval_id)
                count = len(requests)
                for policy in ("mode", "ask"):
                    await clients.change({"action": "trust", "name": "music", "readOnlyTools": [],
                                          "approvalPolicy": policy, "toolApprovals": {}})
                applied = await asyncio.to_thread(gateway.approval_transactions.apply_approved,
                                                  {"approval_id": approval_id})
                assert applied["status"] == "not_executed"
                assert len(requests) == count
            finally:
                await clients.close()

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
