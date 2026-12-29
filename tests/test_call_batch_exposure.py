"""The batch transport carries no extra tool authority."""
from dataclasses import replace

import pytest

from backend.agent.planner import RuntimePlannerService
from backend.context.native import build_native_plan_request
from backend.context.selection import current_authority, model_tool_payload
from backend.tools.contracts import PlannerCatalogSnapshot, PlannerTool
from backend.tools.schemas import validate_planner_tool_arguments
from tests.test_runtime_planner_service import FakeCatalog


LEAF = "behavior/animator_clips_bindings"
READ = PlannerTool("inspect", "Inspect.", "read", "registered_read", write=False, block=LEAF,
                   input_schema={"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]})
PREVIEW = PlannerTool("preview_edit", "Preview.", "read", "registered_preview", write=False, block=LEAF,
                      preview_for="edit")
WRITE = PlannerTool("edit", "Edit.", "write", "registered_edit", write=True, block=LEAF)
LIVE = PlannerCatalogSnapshot(visible_tools=(READ, PREVIEW, WRITE))


def project(catalog=LIVE, *, queued=False, **observe):
    planner = RuntimePlannerService(catalog=FakeCatalog(planning=catalog), desktop=None)
    return build_native_plan_request(planner.projection, [], observe=observe, exposure_layer="execution",
        project_context_active=True, project_path="", internal_tool_blocks=["core"], global_instructions="",
        project_instructions="", dispatch_only=queued)


def decode(tools, name, args, catalog=LIVE):
    return model_tool_payload("call_tool", {"tool": name, "arguments": args}, tools, catalog=catalog)


def test_batch_is_a_fixed_native_dispatcher_with_a_flat_step_contract():
    progress = PlannerTool("progress_update", "Update.", "session", "vrcforge_progress_update", effect="session")
    live = replace(LIVE, visible_tools=(*LIVE.visible_tools, progress))
    request, tools = project(live)
    definition, = [t["function"] for t in request["tools"] if t["function"]["name"] == "call_batch"]
    assert "When to use:" in definition["description"] and "When NOT to use:" in definition["description"]
    assert '"$from"' in definition["description"] and "call_batch" in request["instructions"]
    schema = definition["parameters"]
    for available in (tools, project(live, queued=True)[1], current_authority(tools, live, [LEAF])):
        batch, = [t for t in available if t.name == "call_batch"]
        assert batch.category == "runtime/dispatch" and batch.input_schema == schema
    step = {"id": "s", "tool": "inspect", "arguments": {"key": "a"}}
    args = {"steps": [step, {"tool": "inspect", "arguments": {"key": {"$from": "s", "pointer": "/x"}}}],
            "progressDelta": {"progressId": "current", "status": "in_progress"}}
    assert validate_planner_tool_arguments(schema, args)["ok"]
    for invalid in ({"steps": []}, {"steps": [{"tool": "inspect"}]}, {"steps": [{**step, "code": ""}]},
                    {**args, "checkpoint_choice": {"mode": "skip", "quote": "skip"}}):
        assert not validate_planner_tool_arguments(schema, invalid)["ok"]
    assert decode(tools, "call_batch", args, live)[0] is None
    correction = {"action": "correct", "tool": "call_batch", "arguments": args, "correction_for_action_id": "x"}
    assert model_tool_payload("vrcforge_runtime_action", correction, tools, catalog=live)[0] is None
    assert model_tool_payload("call_batch", args, tools, catalog=live)[0] is None


@pytest.mark.parametrize("queued", [False, True])
def test_registered_alias_needs_unique_current_route_and_uses_the_same_schema(queued):
    _, tools = project(queued=queued)
    for arguments in ({"key": "x"}, {"key": 1}):
        assert decode(tools, READ.runtime_name, arguments) == decode(tools, READ.name, arguments)
    assert decode(tools, PREVIEW.runtime_name, {"mode": "preview"})[0]["action"] == "skill"
    assert decode(tools, PREVIEW.runtime_name, {"mode": "apply"})[0] is None
    assert decode(tools, WRITE.runtime_name, {"mode": "apply"})[0]["action"] == "write"
    assert decode(tools, "read", {"key": "x"})[0] is None
    for observe in ({"unloadedToolBlocks": [LEAF]}, {"skillPolicy": {"allowedTools": [PREVIEW.runtime_name]}}):
        limited = project(queued=queued, **observe)[1]
        for name in (READ.name, READ.runtime_name):
            assert decode(limited, name, {"key": "x"})[0] is None
        assert decode(limited, WRITE.runtime_name, {"mode": "apply"})[0] is None
    revoked = replace(LIVE, visible_tools=(PREVIEW,))
    restricted = list(current_authority(tools, revoked, ()))
    assert decode(restricted, WRITE.runtime_name, {"mode": "apply"}, revoked)[0] is None
    shared = replace(LIVE, visible_tools=(READ, replace(READ, name="other")))
    assert decode(project(shared)[1], READ.runtime_name, {"key": "x"}, shared)[0] is None


def test_skill_restrictions_exclude_even_resident_operations_from_dispatch():
    live = replace(LIVE, visible_tools=(replace(READ, block="core"),))
    _, tools = project(live, skillPolicy={"disallowedTools": [READ.runtime_name]})
    for name in (READ.name, READ.runtime_name):
        assert decode(tools, name, {"key": "x"}, live)[0] is None
