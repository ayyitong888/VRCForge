"""Native request guidance matches the existing serial multi-call admission contract."""
from backend.context import native as native_context

import pytest
import json

from backend.tools.contracts import PlannerCatalogSnapshot
from backend.agent.planner import RuntimePlannerService


class Catalog:
    def read(self, *args, **kwargs):
        return PlannerCatalogSnapshot()


@pytest.mark.parametrize("layer,plan_mode", [
    ("planning", False), ("execution", False), ("planning", True),
])
def test_native_instruction_allows_independent_calls_with_serial_write_and_control_boundaries(layer, plan_mode):
    planner = RuntimePlannerService(catalog=Catalog(), desktop=None)
    request, _ = native_context.build_native_plan_request(planner.projection,
        [], observe={"planMode": plan_mode}, exposure_layer=layer,
        project_context_active=True, project_path="C:/fixture",
        internal_tool_blocks=["core"], global_instructions="", project_instructions="",
    )
    instructions = request["instructions"]
    assert "Call one advertised tool at a time" not in instructions
    assert "Batch ready independent reads" in instructions
    assert "Independent top-level calls may share a response and are dispatched serially" in instructions
    assert "Independent reads and Shell or correction calls may be proposed together" in instructions
    assert "final reply and enter_execution in separate responses" in instructions
    assert "parallel execution" not in instructions
    assert "availableToolNames covers resident and loaded tools only" in instructions
    assert "Only allowedRuntimeActions govern controls." in instructions
    definitions = {tool["function"]["name"]: tool["function"] for tool in request["tools"]}
    assert "prefer call_batch" in definitions["call_tool"]["description"]
    assert "two or more" in definitions["call_batch"]["description"]
    assert "read-only operations" in definitions["call_batch"]["description"]
    assert "vrcforge_execute_transaction" not in definitions["call_batch"]["description"]
    assert "group preflight" not in definitions["call_batch"]["description"]
    assert "high-level composite writes" in definitions["call_batch"]["description"]
    assert "separate top-level call" in definitions["call_batch"]["description"]
    assert "one action, a new decision" in definitions["call_batch"]["description"]
    assert "Pass exact paths, IDs, and cursors from prior results" in instructions
    control = next(tool["function"] for tool in request["tools"]
                   if tool["function"]["name"] == "vrcforge_runtime_action")
    assert "action" in control["parameters"]["required"]
    assert control["parameters"]["properties"]["action"]["enum"] == ["reply", "shell", "correct", "enter_execution"]
    state = json.loads(request["messages"][-1]["content"].split(": ", 1)[1])
    assert state["allowedRuntimeActions"] == (
        ["reply", "correct"] if plan_mode else
        ["reply", "shell", "correct", "enter_execution"] if layer == "planning" else
        ["reply", "shell", "correct"]
    )
