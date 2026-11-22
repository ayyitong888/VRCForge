from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

import dashboard_server
from agent_gateway import AgentGateway, AgentGatewayError
from agent_mcp_2026 import PROTOCOL_VERSION, Mcp2026Router
from agent_mcp_standard import LATEST_PROTOCOL_VERSION, McpStandardRouter
from runtime_planner_service import PlannerTool, RuntimePlannerService
from tool_effect import ToolEffect


def test_all_first_party_registration_sites_declare_an_effect() -> None:
    missing = []
    for module in Path(__file__).resolve().parents[1].glob("*.py"):
        source = module.read_bytes()
        if b"register_tool" not in source:
            continue
        for call in ast.walk(ast.parse(source, filename=str(module))):
            if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                continue
            if call.func.attr != "register_tool":
                continue
            if not any(keyword.arg in {"write", "effect"} for keyword in call.keywords):
                missing.append(f"{module.name}:{call.lineno}")
    assert not missing


def test_all_first_party_runtime_tools_and_projections_share_the_declared_effect() -> None:
    gateway = dashboard_server.AGENT_GATEWAY
    config = gateway.ensure_config()
    assert gateway._tools and gateway._write_handlers
    assert all(tool.effect is not None for tool in gateway._tools.values())
    for tool in gateway._tools.values():
        descriptor = gateway.shared_agent_tool_descriptor(tool.name, write=False, config=config)
        assert descriptor["effect"] == descriptor["_meta"]["effect"] == tool.effect.value, tool.name
    for handler in gateway._write_handlers.values():
        descriptor = gateway.shared_agent_tool_descriptor(handler.name, write=True, config=config)
        assert descriptor["effect"] == descriptor["_meta"]["effect"] == "write", handler.name
    for project_context in (True, False):
        catalog = dashboard_server._RuntimePlannerCatalog().read(
            "execution", project_context_active=project_context,
        )
        for tool in catalog.routable_tools:
            registered = gateway._tools.get(tool.runtime_name)
            expected = registered.effect if registered else ToolEffect.WRITE
            assert tool.effect is expected, tool.name


def test_session_changes_have_a_separate_effect_from_reads_and_approved_writes() -> None:
    tools = dashboard_server.AGENT_GATEWAY._tools
    for name in (
        "vrcforge_progress_replace",
        "vrcforge_progress_create",
        "vrcforge_progress_update",
        "vrcforge_progress_delete",
        "vrcforge_load_internal_tool_block",
        "vrcforge_unload_internal_tool_block",
        "vrcforge_delegate_subagent",
        "vrcforge_bind_execution_target",
    ):
        assert tools[name].effect is ToolEffect.SESSION
        assert tools[name].write is False
    assert tools["vrcforge_progress_list"].effect is ToolEffect.READ
    assert tools["vrcforge_execute_shell"].effect is ToolEffect.WRITE


def test_missing_effect_cannot_reach_a_handler_or_an_external_read_block(tmp_path: Path) -> None:
    gateway = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit")
    handled = []
    name = "vrcforge_find_assets"
    gateway.register_tool(name, "Fixture", "read/debug", lambda args: handled.append(args))
    tool = gateway._tools[name]
    config = gateway.ensure_config()
    assert tool.effect is None
    assert tool.write is True
    assert tool.effective_effect is ToolEffect.WRITE
    assert not gateway._tool_runtime_visible(tool, config, "planning")
    assert not gateway._tool_runtime_visible(tool, config, "execution")
    assert not gateway._external_mcp_read_tool_block(tool, config)
    with pytest.raises(AgentGatewayError) as rejected:
        gateway._call_registered_tool(name, {}, "fixture")
    assert rejected.value.cause_code == "tool_effect_not_declared"
    assert gateway.runtime_skills.execute(name, {}, "fixture")["status"] == "blocked"
    assert not handled

    planner_tool = PlannerTool("find_assets", "Fixture", "read/debug")
    dispatcher = PlannerTool("call_tool", "Fixture", "runtime/dispatch", effect="session",
                             input_schema={"type": "object"})
    call = {"tool_calls": [{"function": {"name": "call_tool", "arguments": json.dumps({
        "tool": "find_assets", "arguments": {},
    })}}]}
    assert planner_tool.effective_effect is ToolEffect.WRITE
    action, rejection = RuntimePlannerService._native_action_payload(call, [dispatcher, planner_tool])
    assert action is None
    assert rejection["issues"][0]["code"] == "tool_effect_not_declared"


@pytest.mark.parametrize("surface", ["2026", "stdio"])
def test_external_mcp_hints_require_an_explicit_read_declaration(surface: str) -> None:
    descriptors = [
        {"name": "observe", "effect": "read"},
        {"name": "progress", "effect": "session"},
        {"name": "change", "effect": "write"},
        {"name": "unclassified", "annotations": {"readOnlyHint": True}},
    ]
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {
        "_meta": {
            "io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
            "io.modelcontextprotocol/clientCapabilities": {},
            "io.modelcontextprotocol/clientInfo": {"name": "effects-test", "version": "1"},
        }
    }}
    if surface == "2026":
        router = Mcp2026Router(lambda _params: descriptors, lambda _name, _params: {})
        response, _ = router.handle(request)
    else:
        router = McpStandardRouter(lambda: descriptors, lambda _name, _params: {})
        router.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": LATEST_PROTOCOL_VERSION, "capabilities": {},
            "clientInfo": {"name": "effects-test", "version": "1"},
        }})
        response = router.handle({**request, "params": {}})
    listed = {tool["name"]: tool for tool in response["result"]["tools"]}
    assert {name: tool["annotations"]["readOnlyHint"] for name, tool in listed.items()} == {
        "observe": True, "progress": False, "change": False, "unclassified": False,
    }
