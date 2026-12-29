from backend.context import native as native_context
from backend.context import selection as tool_selection
from copy import deepcopy
import threading

from agent_native_history_store import NativeHistoryStore
from agent_runtime_native_turn import NativeRuntimeTurn
from agent_runtime_session_state import AgentRuntimeSessionState, AgentRuntimeSessionStatePorts
from backend.tools.contracts import PlannerTool, PlannerCatalogSnapshot
from backend.agent.planner import RuntimePlannerService
from tests.test_runtime_planner_service import FakeCatalog
from tests.test_native_runtime_gateway import runtime_state


def sample_tool(name="unity_list_execution_targets", runtime_name="vrcforge_list_execution_targets", block="diagnostics_build/compile_logs"):
    return PlannerTool(
        name,
        "When to use: list targets. When NOT to use: approve. Negative example: listing never writes.",
        "read",
        runtime_name=runtime_name,
        block=block,
        effect="read",
    )


def planner(tools):
    catalog = PlannerCatalogSnapshot(visible_tools=tools, routable_tools=tools)
    return RuntimePlannerService(catalog=FakeCatalog(planning=catalog, execution=catalog), desktop=None)


def request(owner, *, active=True, definition=None):
    return native_context.build_native_plan_request(owner.projection,
        [],
        observe={"internalToolSelections": {}},
        exposure_layer="execution",
        project_context_active=active,
        project_path=None,
        internal_tool_blocks=["core"],
        global_instructions="",
        project_instructions="",
        binding_tool_definition=definition,
    )


def test_unity_binding_is_no_longer_resident_and_selection_respects_blocks():
    list_tool = sample_tool()
    core_tool = sample_tool(name="unity_health", runtime_name="vrcforge_health", block="core")
    owner = planner((list_tool, core_tool))
    wire, selected = request(owner)
    assert tool_selection.binding_tool_definition(True) is None
    assert "unity_bind_execution_target" not in {x.name for x in selected}
    assert "unity_health" in {x.name for x in selected}
    assert "unity_list_execution_targets" not in runtime_state(wire)["availableToolNames"]
    assert '"name":"unity_bind_execution_target"' not in wire["instructions"]
    assert {x["function"]["name"] for x in wire["tools"]} == {
        "load_internal_tool_block", "unload_internal_tool_block", "call_tool", "call_batch", "vrcforge_runtime_action",
    }


def test_binding_definition_returns_none_and_frozen_history_still_loads(tmp_path):
    store = NativeHistoryStore(tmp_path / "native")

    def state():
        return AgentRuntimeSessionState(AgentRuntimeSessionStatePorts(threading.RLock(), native_history_store=store))

    first_state = state()
    first = NativeRuntimeTurn(first_state, None, "session", "one", "binding", "edit", [], None, None, None)
    owner = planner((sample_tool(),))
    assert tool_selection.binding_tool_definition(True) is None
    definition = {"name": "fixture", "description": "desc", "parameters": {"type": "object"}}
    frozen = first.freeze_binding_tool_definition(definition)
    saved = deepcopy(frozen)
    definition["description"] = "caller mutation"
    later = NativeRuntimeTurn(first_state, None, "session", "two", "binding", "continue", [], None, None, None)
    assert later.freeze_binding_tool_definition(definition) == saved
    later.replace_compacted_history(later.snapshot(), "previous task")
    restored = state()
    assert restored.native_conversation("session", binding="binding")["bindingToolDefinition"] == saved
