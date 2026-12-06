"""Two independent investigations travel through the actual stdio -> HTTP Gateway."""
from io import StringIO
import json

import pytest
from starlette.testclient import TestClient

from agent_gateway import AgentGateway, create_agent_mcp_app
from agent_mcp_2026 import PROTOCOL_VERSION
from agent_mcp_standard import LATEST_PROTOCOL_VERSION, run_standard_stdio_loop
from external_mcp_http import CLIENT_CONTEXT_META_KEY
from external_mcp_knowledge import TOOL
from external_mcp_knowledge import delivered_ranges
from external_installed_skill_registry import ExternalInstalledSkillRegistryService
from mcp_resource_registry import McpResourceError
from test_external_installed_skill_registry import write_installed_skill
from test_scene_workflow_checkpoint_scope import _target
from tests.external_mcp_approval_support import review_external_proposal
from tools import vrcforge_agent_mcp_stdio as stdio


def test_external_topics_keep_separate_ranges_and_original_tool_results(tmp_path, monkeypatch):
    gateway = AgentGateway(tmp_path / "config/gateway.json", tmp_path / "audit")
    config = gateway.ensure_config()
    config.enabled = True
    gateway.save_config(config)
    gateway.register_tool("vrcforge_health", "Read health.", "read/debug", lambda _: {"ok": True}, write=False)
    file = "references/fit.md"
    for name, body in (("outfit-a", "A checks the existing sleeve binding."), ("outfit-b", "B checks the existing cuff binding.")):
        write_installed_skill(tmp_path, name, support_files={file: body})
    gateway.register_tool(TOOL, "Find current knowledge.", "read/debug", gateway.external_knowledge.query, write=False, effect="session")
    observed = []
    tool = "vrcforge_test_outfit_read"

    def scan(arguments):
        observed.append(dict(arguments))
        return {"ok": not arguments.get("fail"), "rendererPath": "Avatar/Body", "rows": list(range(6500)),
                **({"error": "mesh unreadable"} if arguments.get("fail") else {})}

    gateway.register_tool(tool, "Read a fixture renderer.", "read/debug", scan, write=False)
    gateway.register_external_mcp_unity_tool(tool, "avatar")
    bridge = stdio.VRCForgeBridge(base_url="http://127.0.0.1:8757", config_path=gateway.config_path,
                                 timeout_seconds=1, start_runtime=False)
    monkeypatch.delenv("VRCFORGE_AGENT_TOKEN", raising=False)
    with TestClient(create_agent_mcp_app(gateway)) as http:
        def send(method, path, *, payload, extra_headers, token, **kwargs):
            response = http.request(method, path, json=payload, headers={**extra_headers, "Authorization": f"Bearer {token}"})
            response.raise_for_status()
            return response.json()

        monkeypatch.setattr(bridge, "request_json", send)
        routers = []
        monkeypatch.setattr(stdio, "run_standard_stdio_loop", routers.append)
        stdio.run_stdio_server(bridge, exposure_layer="planning", protocol_profile="mcp-1x")

        def rpc(method, **params):
            request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
            output = StringIO()
            run_standard_stdio_loop(routers[0], input_stream=StringIO(json.dumps(request) + "\n"), output_stream=output)
            message = json.loads(output.getvalue().splitlines()[0])
            assert "result" in message, message
            return message["result"]

        def call(name, **arguments):
            message = rpc("tools/call", name=name, arguments=arguments)
            return message, message["structuredContent"]

        rpc("initialize", protocolVersion=LATEST_PROTOCOL_VERSION, capabilities={}, clientInfo={"name": "fixture", "version": "1"})
        _, found = call("vrcforge_list_tool_blocks", query=TOOL)
        match = next(item for item in found["matches"] if TOOL in item["toolNames"])
        _, activated = call(match["loadCall"]["name"], **match["loadCall"]["arguments"])

        def query(**arguments):
            message, value = call("vrcforge_invoke_loaded_read_tool", activationHandle=activated["activationHandle"],
                                  toolName=TOOL, arguments=arguments)
            assert not message.get("isError"), value
            return value["relatedContext"]

        from tests.test_investigation_sources import _case
        clue = _case(gateway, tmp_path)
        recovered = query(executionTarget=_target(tmp_path), userIntent="Sleeve weight reverts")
        assert recovered["historicalClues"][0]["clueId"] == clue["experienceId"]
        assert "historicalClues" not in query(contextId=recovered["contextId"])
        details = query(contextId=recovered["contextId"], selection={"clueId": clue["experienceId"]})
        assert details["historicalClues"][0]["details"]["usefulCheck"] == clue["usefulCheck"]

        a = query(userIntent="Sleeve fit", selection={"name": "outfit-a", "file": file})
        b = query(userIntent="Cuff fit", selection={"name": "outfit-b", "file": file})
        assert a["contextId"] != b["contextId"]
        fresh = query(userIntent="独立话题")
        assert fresh["contextId"] not in {a["contextId"], b["contextId"]}
        assert not fresh["sources"] and "deliveries" not in fresh
        assert a["deliveries"][0]["text"] == "A checks the existing sleeve binding."
        assert b["deliveries"][0]["text"] == "B checks the existing cuff binding."
        assert "deliveries" not in query(contextId=a["contextId"])
        _, scan_found = call("vrcforge_list_tool_blocks", query=tool)
        scan_match = next(item for item in scan_found["matches"] if tool in item["toolNames"])
        _, scan_leaf = call(scan_match["loadCall"]["name"], **scan_match["loadCall"]["arguments"])
        for topic, failed in ((a, False), (b, True)):
            message, result = call("vrcforge_invoke_loaded_read_tool", activationHandle=scan_leaf["activationHandle"],
                                   toolName=tool, arguments={"contextId": topic["contextId"], "fail": failed})
            assert message["isError"] is failed, result
            related = result["relatedContext"]
            assert related["contextId"] == topic["contextId"] and related["sources"] == topic["sources"]
            assert "deliveries" not in related
            assert result["operationResource"] in related["sourceUris"]
            assert "Avatar/Body" in [item["value"] for item in related["objects"]]
            text = json.loads(message["content"][0]["text"])
            assert text["relatedContext"] == related
        assert observed == [{"fail": False}, {"fail": True}]
        prompt = rpc("prompts/get", name="outfit-a", arguments={"userIntent": "Cuff fit", "contextId": b["contextId"]})
        delivered = json.loads(prompt["messages"][0]["content"]["text"])["context"]["relatedContext"]
        assert delivered["sources"] == b["sources"] and "deliveries" not in delivered
        prompt = rpc("prompts/get", name="outfit-a", arguments={
            "referenceSources": json.dumps(["outfit-b", file]),
        })
        selected = json.loads(prompt["messages"][0]["content"]["text"])["context"]["relatedContext"]
        assert selected["contextId"] not in {a["contextId"], b["contextId"]}
        assert selected["deliveries"] == b["deliveries"]
        with gateway.resource_context("external:different-client"):
            with pytest.raises(McpResourceError, match="different context"):
                gateway.external_knowledge.topic(a["contextId"])
            foreign = gateway.call_external_mcp_tool(tool, {"contextId": a["contextId"]})
            assert foreign["status"] == "ok" and observed[-1] == {}
            assert foreign.get("relatedContext", {}).get("contextId") != a["contextId"]
            assert "different context" in foreign["gatewayContext"]["knowledgeDiagnostic"]["message"]
            assert foreign["gatewayContext"]["knowledgeDiagnostic"]["type"] == "McpResourceError"


def test_unpresented_range_is_available_for_retry_and_no_change_keeps_topic_revision(tmp_path):
    gateway = AgentGateway(tmp_path / "config/gateway.json", tmp_path / "audit")
    config = gateway.ensure_config()
    config.enabled = True
    gateway.save_config(config)
    gateway.register_tool("vrcforge_health", "Read health.", "read/debug", lambda _: {"ok": True}, write=False)
    write_installed_skill(tmp_path, "outfit", support_files={"refs.md": "recoverable text"})
    select = {"name": "outfit", "file": "refs.md"}
    with gateway.resource_context("external:reader"):
        target = _target(tmp_path, "component")
        original = gateway.external_knowledge.query({"selection": select, "executionTarget": target})
        handle = original["contextId"]
        args = {"contextId": handle, "selection": select}
        assert gateway.external_knowledge.query(args)["deliveries"] == original["deliveries"]
        assert "visible" not in gateway.external_knowledge.topic(handle)["data"]
        related, ranges = delivered_ranges("tools/call", {"structuredContent": {"relatedContext": original}})
        gateway.external_knowledge.delivered("reader", related, ranges)
        revision = gateway.external_knowledge.topic(handle)["revision"]
        assert "deliveries" not in gateway.external_knowledge.query(args)
        assert gateway.external_knowledge.topic(handle)["revision"] == revision
        reread = gateway.external_knowledge.query({**args, "selection": {**select, "offset": 2}})
        assert reread["deliveries"][0]["start"] == 2
        assert reread["deliveries"][0]["text"] == "coverable text"
        other_component = {**target, "component": {**target["component"], "globalObjectId": "another-component"}}
        assert gateway.external_knowledge.query({**args, "executionTarget": other_component})["contextId"] == handle
        other_avatar = {**target, "avatar": {**target["avatar"], "globalObjectId": "another-avatar"}}
        with pytest.raises(McpResourceError, match="different Unity target"):
            gateway.external_knowledge.query({**args, "executionTarget": other_avatar})


def test_confirmed_http_write_uses_its_original_topic_and_shows_new_page(tmp_path):
    gateway = AgentGateway(tmp_path / "config/gateway.json", tmp_path / "audit")
    config = gateway.ensure_config()
    config.enabled = True
    gateway.save_config(config)
    gateway.register_tool("vrcforge_health", "Read health.", "read/debug", lambda _: {"ok": True}, write=False)
    gateway.register_tool(TOOL, "Find guidance.", "read/debug", gateway.external_knowledge.query, write=False, effect="session")
    read_skill = "vrcforge_read_installed_skill"
    gateway.register_tool(read_skill, "Read an installed Skill.", "read/debug",
                          ExternalInstalledSkillRegistryService(gateway.skills).read_installed_skill, write=False)
    write_installed_skill(tmp_path, "outfit", support_files={
        "refs.md": "opening\n" + "p\n" * 2000 + "SleeveFit correction", "other.md": "Explicitly read sleeve instructions.",
    })
    name = "vrcforge_test_fit_write"
    writes = []

    def apply(arguments):
        writes.append(arguments["setting"])
        assert "contextId" not in arguments
        return {"ok": True, "status": "done", "committed": True, "mutationApplied": True,
                "propertyName": "SleeveFit", "rows": list(range(6000))}

    gateway.approval_transactions.register_write_handler(name, "Set fixture fit.", "medium", apply, pre_write_checkpoint_required=False)
    gateway.register_external_mcp_unity_tool(name, "avatar")
    with TestClient(create_agent_mcp_app(gateway)) as http:
        def call(tool, **arguments):
            meta = {"io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION, "io.modelcontextprotocol/clientCapabilities": {},
                    CLIENT_CONTEXT_META_KEY: "external-fit-application-fixture"}
            response = http.post("/mcp", json={"jsonrpc": "2.0", "method": "tools/call", "id": 1,
                                 "params": {"name": tool, "arguments": arguments, "_meta": meta}},
                                 headers={"Accept": "application/json, text/event-stream", "Mcp-Method": "tools/call",
                                          "Mcp-Name": tool, "MCP-Protocol-Version": PROTOCOL_VERSION,
                                          "Authorization": f"Bearer {config.token}"})
            assert response.status_code == 200, response.text
            return response.json()["result"]

        start = call(TOOL, selection={"name": "outfit", "file": "refs.md", "query": "opening"})
        handle = start["structuredContent"]["relatedContext"]["contextId"]
        assert "SleeveFit correction" not in start["content"][0]["text"]
        proposal = call(name, contextId=handle, setting=65)["structuredContent"]
        assert not writes
        other = call(TOOL, userIntent="Another topic")["structuredContent"]["relatedContext"]["contextId"]
        review_external_proposal(gateway, proposal)
        applied = call(name, confirmation=proposal["confirmation"], contextId=other)
        result = applied["structuredContent"]
        assert result["status"] == "done" and writes == [65]
        assert result["relatedContext"]["contextId"] == handle
        assert result["relatedContext"]["deliveries"][0]["text"].endswith("SleeveFit correction")
        assert result["resultPresentation"]["mode"] == "compact"
        assert json.loads(applied["content"][0]["text"])["relatedContext"] == result["relatedContext"]
        explicit = call(read_skill, name="outfit", file="other.md", contextId=handle)
        assert "Explicitly read sleeve instructions." in explicit["content"][0]["text"]
        again = call(TOOL, contextId=handle, selection={"name": "outfit", "file": "other.md"})
        assert "deliveries" not in again["structuredContent"]["relatedContext"]
        summary_only = {"structuredContent": {"tool": read_skill, "relatedContext": {"contextId": handle},
                        "result": {"ok": True, "name": "outfit", "file": "other.md"}, "operationResource": "vrcforge://operation/ref"}}
        assert delivered_ranges("tools/call", summary_only)[1] == []

        proposal = call(name, rendererPath="Avatar/Body", setting=25)["structuredContent"]
        auto_topic = proposal["relatedContext"]["contextId"]
        review_external_proposal(gateway, proposal)
        applied = call(name, confirmation=proposal["confirmation"])["structuredContent"]
        assert applied["status"] == "done" and writes == [65, 25]
        assert applied["relatedContext"]["contextId"] == auto_topic
