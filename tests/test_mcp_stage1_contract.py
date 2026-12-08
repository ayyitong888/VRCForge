from __future__ import annotations

import asyncio
from pathlib import Path

from agent_mcp_2026 import Mcp2026Router, PROTOCOL_VERSION
from backend.host.gateway import AgentGateway
from mcp_tool_descriptor import standardize_tool_descriptor
from tests.external_mcp_approval_support import review_external_proposal


def _meta() -> dict:
    return {
        "io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
        "io.modelcontextprotocol/clientCapabilities": {},
        "io.modelcontextprotocol/clientInfo": {"name": "blackbox-test", "version": "1"},
    }


def test_external_blackbox_handshake_list_generation_and_planning_write_lock():
    state = {"layer": "planning", "generation": 0}
    calls: list[str] = []
    tools = {
        "vrcforge_read_probe": {"name": "vrcforge_read_probe", "effect": "read", "description": "When to use: read. When NOT to use: write. Negative example: write.", "inputSchema": {"type": "object"}},
        "vrcforge_write_probe": {"name": "vrcforge_write_probe", "write": True, "description": "When to use: write. When NOT to use: plan. Negative example: plan.", "inputSchema": {"type": "object"}, "_meta": {"permission": "Write"}},
    }

    def list_tools(params):
        layer = str(params.get("exposureLayer") or state["layer"])
        state["layer"] = layer
        return [tools["vrcforge_read_probe"]] + ([tools["vrcforge_write_probe"]] if layer == "execution" else [])

    async def call_tool(name, _arguments):
        calls.append(name)
        return {"ok": True, "status": "success", "operationId": "op-blackbox-1"}

    router = Mcp2026Router(
        list_tools,
        call_tool,
        tool_list_revision=lambda: state["generation"],
        tool_call_catalogue=lambda _params: list_tools({"exposureLayer": state["layer"]}),
    )

    async def run():
        discover, _ = await router.handle_async({"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {"_meta": _meta()}})
        planning, _ = await router.handle_async({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {"_meta": _meta(), "exposureLayer": "planning"}})
        blocked, _ = await router.handle_async({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"_meta": _meta(), "name": "vrcforge_write_probe", "arguments": {}}})
        execution, _ = await router.handle_async({"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {"_meta": _meta(), "exposureLayer": "execution"}})
        allowed, _ = await router.handle_async({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"_meta": _meta(), "name": "vrcforge_write_probe", "arguments": {}}})
        state["generation"] = 1
        refreshed, _ = await router.handle_async({"jsonrpc": "2.0", "id": 6, "method": "tools/list", "params": {"_meta": _meta(), "exposureLayer": "execution"}})
        return discover, planning, blocked, execution, allowed, refreshed

    discover, planning, blocked, execution, allowed, refreshed = asyncio.run(run())
    assert discover["result"]["capabilities"]["tools"]["listChanged"] is True
    assert [item["name"] for item in planning["result"]["tools"]] == ["vrcforge_read_probe"]
    assert blocked["error"]["code"] == -32602
    assert {item["name"] for item in execution["result"]["tools"]} == set(tools)
    assert allowed["result"]["structuredContent"]["operationId"] == "op-blackbox-1"
    assert refreshed["result"]["catalogGeneration"] == 1
    assert router.drain_notifications() == []
    assert calls == ["vrcforge_write_probe"]


def test_descriptor_exposes_stage1_contract_and_future_unavailable_boundaries():
    descriptor = standardize_tool_descriptor(
        {
            "name": "vrcforge_set_property",
            "description": "When to use: set one property. When NOT to use: bulk edit. Negative example: use a hierarchy path as identity.",
            "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
        },
        write=True,
        block="avatar",
        add_identity_schema=True,
    )
    assert descriptor["canonicalName"] == "vrcforge.set.property"
    assert descriptor["requiredIdentity"]["scope"] == "component"
    assert descriptor["requiredIdentity"]["writeBinding"] == "handler_managed"
    assert descriptor["_meta"]["resources"]["status"] == "unavailable"
    assert descriptor["_meta"]["promptSkillProvenance"]["status"] == "unavailable"
    assert descriptor["outputSchema"]["properties"]["operationId"]["type"] == "string"
    assert "operationId" in descriptor["outputSchema"]["required"]
    assert "status" in descriptor["outputSchema"]["required"]
    assert "resources" not in descriptor["outputSchema"]["required"]
    assert "promptSkillProvenance" not in descriptor["outputSchema"]["required"]
    assert "operationResource" in descriptor["outputSchema"]["required"]
    assert "executionTarget" in descriptor["inputSchema"]["properties"]


def test_gateway_read_and_supervised_write_return_operation_and_fresh_readback_contract(tmp_path: Path):
    gateway = AgentGateway(tmp_path / "config" / "agent_gateway.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "auto"
    gateway.external_config.save_config(config)

    gateway.register_tool("vrcforge_stage1_read", "Read one exact value.", "unity", lambda _args: {"ok": True, "value": 1}, write=False)
    gateway.external_catalog.register_external_mcp_unity_tool("vrcforge_stage1_read", "diagnostics")
    read_result = gateway.external_tools.call_external_mcp_tool("vrcforge_stage1_read", {})
    assert read_result["operationId"].startswith("mcpread_")
    assert read_result["mutationStarted"] is False
    assert read_result["status"] == "ok" and read_result["result"]["value"] == 1

    target = tmp_path / "value.txt"

    def write_value(arguments):
        target.write_text(str(arguments["value"]), encoding="utf-8")
        return {"ok": True, "status": "success", "mutationStarted": True, "mutationApplied": True, "committed": True, "commitState": "complete"}

    def read_back(arguments, _baseline, result):
        actual = target.read_text(encoding="utf-8")
        verified = actual == str(arguments["value"])
        return {**result, "verified": verified, "persistedReadback": verified, "readback": {"value": actual}}

    gateway.approval_transactions.register_write_handler(
        "vrcforge_stage1_supervised_write",
        "Write one exact value.",
        "medium",
        write_value,
        pre_write_checkpoint_required=False,
        fresh_readback_required=True,
        verification_finalize_handler=read_back,
    )
    gateway.external_catalog.register_external_mcp_unity_tool("vrcforge_stage1_supervised_write", "avatar")
    proposal = gateway.external_tools.call_external_mcp_tool("vrcforge_stage1_supervised_write", {"value": 2})
    assert proposal["outcome"]["status"] == "awaiting_approval"
    assert "VRCForge App" in proposal["nextAction"] and "arguments.confirmation" in proposal["nextAction"]
    assert proposal["mutationStarted"] is False and proposal["mutationApplied"] is False
    assert not target.exists()
    confirmation = review_external_proposal(gateway, proposal)
    write_result = gateway.external_tools.call_external_mcp_tool("vrcforge_stage1_supervised_write", {"value": 2, "confirmation": confirmation})
    assert write_result["operationId"] == proposal["operationId"] == confirmation["operationId"]
    assert target.read_text(encoding="utf-8") == "2"
    assert write_result["readback"] == {"value": "2"}
    assert write_result["persistenceState"] == "persisted"
    assert write_result["outcome"]["status"] == "done"
