"""Offline client discovery through the planner's real session and model boundaries."""
from contextvars import ContextVar
from dataclasses import replace
import json
from threading import RLock

import pytest

from agent_runtime_session_state import AgentRuntimeSessionState, AgentRuntimeSessionStatePorts
from backend.agent.contracts import PlannerModelResult
from backend.application.tool_blocks import InternalToolBlocks
from backend.context import native, selection
from backend.external.config import AgentGatewayConfig
from backend.external.gateway_catalog import ExternalMcpGatewayCatalog
from backend.tools.contracts import AgentTool, PlannerTool
from backend.tools.scoped_catalog import CatalogScope, RuntimePlannerCatalog
from internal_tool_blocks import CANONICAL_TOOL_BLOCKS, canonical_tool_tree
from profiled_tool_registry import ProfiledToolRegistry, ToolSet
from responses_native_protocol import flat_function_tools
from tests.native_planner_fixture import make_native_planner_turn
from test_runtime_planner_service import FakeModel, NativeModel, native_runtime_state, native_tool_call, service
from tool_effect import ToolEffect


BLOCK = "mcp/servers"
SCHEMA = {"type": "object", "properties": {"text": {"type": "string"}},
          "required": ["text"], "additionalProperties": False}
READ = PlannerTool("mcp__music__echo", "Echo a note.", "mcp", block=BLOCK,
                   effect=ToolEffect.READ, input_schema=SCHEMA)
WRITE = PlannerTool("mcp__music__writeScore", "Save a score.", "supervised-write", block=BLOCK,
                    effect=ToolEffect.WRITE, input_schema=SCHEMA)


@pytest.fixture
def blocks():
    loader = AgentTool("vrcforge_load_internal_tool_block", "Discover tools.", "read/debug",
                       lambda params: {}, effect=ToolEffect.SESSION)
    gateway = ExternalMcpGatewayCatalog({loader.name: loader}, {}, {}, RLock(), None)
    registry = ProfiledToolRegistry()
    registry.register(loader.name, loader.handler, ToolSet.CORE)
    catalog = RuntimePlannerCatalog(
        gateway, registry, AgentGatewayConfig, lambda _: False, lambda *_: {}, lambda: None,
        dict, lambda: False, mcp_tools=lambda: (READ, WRITE),
    )
    sessions = AgentRuntimeSessionState(AgentRuntimeSessionStatePorts(shared_state_lock=RLock()))
    return InternalToolBlocks(catalog, CatalogScope(), sessions, dict, ContextVar("loop", default=None))


def parameters(blocks, project=False):
    return {"_projectContextActive": project,
            "_internalToolBlocks": sorted(blocks.sessions.internal_tool_blocks("session")),
            "_internalToolSelections": blocks.sessions.internal_tool_selections("session")}


def test_discovery_is_scoped_lazy_and_internal_only(blocks):
    params = {"sessionId": "session", "tools": []}
    roots = blocks.load(params)["blocks"]
    assert [row["id"] for row in roots] == [*CANONICAL_TOOL_BLOCKS, "mcp"]
    assert blocks.load({**params, "block": "mcp"})["blocks"][0]["toolNames"] == [READ.name]
    assert blocks.load({**params, "block": BLOCK})["tree"]["tools"][0]["name"] == READ.name
    assert not blocks.load({**params, "block": BLOCK, "tools": [WRITE.name]})["ok"]
    matches = blocks.load({**params, "query": WRITE.name})["matches"]
    assert all(WRITE.name not in row["toolNames"] for row in matches)
    assert blocks.sessions.internal_tool_selections("session") == {}
    assert all(row["id"] not in {"mcp", BLOCK} for row in canonical_tool_tree()["roots"])
    assert blocks.catalog.definitions.tool_by_name(READ.name) is None
    assert blocks.catalog.definitions.write_handler_by_name(WRITE.name) is None

    for project in (False, True):
        catalog = blocks.catalog.read_tools("execution", project_context_active=project)
        assert set(t.name for t in catalog.visible_tools if t.block == BLOCK) == {READ.name, WRITE.name}
        for observe in ({}, {"childReadOnly": True}):
            assert not any(t.block == BLOCK for t in selection.select_plan_tools(catalog, None, observe)[1])
    blocks.scope.profile.set("orchestrator")
    assert WRITE not in blocks.scope.view(blocks.catalog).read("execution").visible_tools
    blocks.scope.allowed.set(frozenset())
    assert not blocks.load({**params, "query": READ.name})["matches"]
    disconnected = replace(blocks, catalog=replace(blocks.catalog, mcp_tools=tuple), scope=CatalogScope())
    assert [row["id"] for row in disconnected.load(params)["blocks"]] == list(CANONICAL_TOOL_BLOCKS)


@pytest.mark.parametrize("tool,kind,project", [(READ, "skill", False), (WRITE, "write", True)])
@pytest.mark.parametrize("transport", ["native", "legacy"])
def test_search_load_provider_dispatch_and_unload(blocks, tool, kind, project, transport):
    layer = "execution" if tool.write else "planning"
    params = {"sessionId": "session", "projectContextActive": project, "exposureLayer": layer}
    match, = blocks.load({**params, "query": tool.name, "tools": []})["matches"]
    assert match["loadCall"] == {"block": BLOCK, "tools": [tool.name]}
    args = {"text": "C#4"}
    if transport == "native":
        model = NativeModel(native_tool_call(tool.name, args))
    else:
        model = FakeModel(PlannerModelResult(json.dumps(
            {"action": kind, kind + "_tool": tool.name, kind + "_params": args})))
    planner = service(catalog=blocks.catalog, model=model)

    def invoke():
        turn = make_native_planner_turn(planner, "score") if transport == "native" else None
        return planner.plan_agent_turn("score", parameters(blocks, project), {}, exposure_layer=layer, native_turn=turn)

    loaded = blocks.load({**params, **match["loadCall"]})
    assert loaded["status"] == "loaded"
    plan = invoke()
    assert plan[kind + "Needed"] and plan[kind + "Tool"] == tool.name
    assert plan[kind + "Params"] == args
    assert not plan["toolCapabilities"]
    if transport == "native":
        request, = model.requests
        functions = {item["name"]: item for item in flat_function_tools(request["tools"])}
        assert BLOCK in functions["load_internal_tool_block"]["parameters"]["then"]["properties"]["block"]["enum"]
        assert "call_tool" in functions
        assert tool.name in native_runtime_state(request)["availableToolNames"]
        definitions = native.retained_tool_definitions(request["messages"])
        assert list(definitions) == [tool.name]
        definition = definitions[tool.name]
        assert definition["parameters"] == SCHEMA
        assert "checkpointChoice" not in definition["description"]
    else:
        assert tool.name in model.prompts[0] and '"required":["text"]' in model.prompts[0]
    assert blocks.unload({**params, "block": BLOCK})["status"] == "unloaded"
    rejected = invoke()
    assert rejected["argumentValidation"]["issues"][0]["code"] == "tool_not_visible"


def test_selected_provider_alias_survives_reconnect_without_crossing_servers():
    from backend.tools.mcp_client.tools import project_tools

    tools = [{"name": name, "inputSchema": SCHEMA} for name in ("score.read", "score_read", "score" * 16)]
    first = project_tools("audio.app", "one", tools)
    again = project_tools("audio.app", "two", list(reversed(tools)))
    other = project_tools("audio_app", "three", tools)
    assert all(first[k].name == again[k].name and first[k].connection != again[k].connection for k in first)
    aliases = {tool.name for group in (first, other) for tool in group.values()}
    assert len(aliases) == len(tools) * 2 and all(len(name) <= 64 for name in aliases)


def test_no_argument_client_schema_keeps_its_constraints():
    tool = replace(READ, input_schema={"type": "object", "additionalProperties": False})
    payload, error = selection.model_tool_payload(tool.name, {"extra": 1}, [tool])
    assert not payload and error["issues"]


def remote_inventory(server, count):
    from backend.tools.mcp_client.tools import project_tools

    items = [{"name": f"mix.track.{n}", "description": "Inspect mixer channel.", "inputSchema": SCHEMA}
             for n in range(count)]
    return tuple(tool.planner for tool in project_tools(server, "connected", items, content_read=True).values())


def test_search_pages_tools_across_servers_and_loads_only_one_exact_alias(blocks):
    first, other = remote_inventory("studio.one", 75), remote_inventory("studio_two", 1)
    blocks = replace(blocks, catalog=replace(blocks.catalog, mcp_tools=lambda: first + other))
    params = {"sessionId": "session", "tools": []}
    page = blocks.load({**params, "query": "mixer channel", "source": "mcp:studio.one"})
    seen = []
    while True:
        assert page["hasMore"] == page["truncated"]
        assert 0 < len(page["matches"]) <= 8
        for row in page["matches"]:
            assert row["source"] == "mcp:studio.one" and "sameLeafToolNames" not in row
            assert row["loadCall"]["tools"] == row["toolNames"]
            seen.extend(row["toolNames"])
        if not page["hasMore"]:
            break
        page = blocks.load({**params, **page["nextCall"]})
    assert sorted(seen) == sorted(tool.name for tool in first)
    assert not blocks.sessions.internal_tool_selections("session")
    rows = blocks.load({**params, "query": "mix.track.0"})["matches"]
    assert {row["source"] for row in rows} == {"mcp:studio.one", "mcp:studio_two"}
    load = next(row["loadCall"] for row in rows if row["source"] == "mcp:studio_two")
    assert blocks.load({**params, **load})["selectedTools"] == [other[0].name]
    assert not blocks.load({**params, "query": "mix.track.0", "source": "native"})["matches"]
    assert not blocks.load({**params, "cursor": 1})["ok"]
    assert not blocks.load({**params, "query": "mix", "cursor": -1})["ok"]


def test_full_load_unload_prunes_provider_history_without_erasing_result(blocks):
    tools = remote_inventory("studio.one", 50)
    blocks = replace(blocks, catalog=replace(blocks.catalog, mcp_tools=lambda: tools))
    params = {"sessionId": "session", "block": BLOCK, "tools": []}
    planner = service(catalog=blocks.catalog, model=NativeModel({}))

    def request(history, **observe):
        state = parameters(blocks, True)
        return native.build_native_plan_request(
            planner.projection, history, observe={**observe, "internalToolSelections": state["_internalToolSelections"]},
            internal_tool_blocks=state["_internalToolBlocks"], exposure_layer="planning",
            project_context_active=True, project_path="room", global_instructions="", project_instructions="")[0]

    initial = [{"role": "user", "content": "给房间加一盏灯"}]
    clean = request(initial)
    assert tools[0].name not in json.dumps(clean)
    assert blocks.load({**params, "allTools": True})["status"] == "loaded"
    loaded = request(initial)
    assert len(native.retained_tool_definitions(loaded["messages"])) == len(tools)
    history = loaded["messages"] + [native_tool_call(tools[0].name, {"text": "sample"}),
        {"role": "tool", "tool_call_id": "call-read", "content": "resultRef:recording-7"}]
    assert blocks.unload(params)["status"] == "unloaded"
    for child in (False, True):
        result = request(history, childReadOnly=child)
        assert "Inspect mixer channel." not in json.dumps(result)
        assert "resultRef:recording-7" in json.dumps(result)
        assert tools[0].name in json.dumps(result)  # prior call remains paired
        assert tools[1].name not in json.dumps(result)
    assert len(native.retained_tool_definitions(history)) == len(tools)
    blocks.load({**params, "tools": [tools[1].name]})
    assert list(native.retained_tool_definitions(request(history)["messages"])) == [tools[1].name]
