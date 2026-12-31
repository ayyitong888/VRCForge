from copy import deepcopy

import pytest

from backend.tools.contracts import PlannerCatalogSnapshot, PlannerTool
from backend.agent.planner import RuntimePlannerService


class Catalog:
    def read(self, layer, *, project_context_active=True):
        assert layer == "planning"
        loader = PlannerTool("load_internal_tool_block", "Load", "read",
                             runtime_name="vrcforge_load_internal_tool_block", effect="session")
        tools = [loader, PlannerTool("resident", "Read", "read", write=False)]
        if project_context_active:
            tools += [
                PlannerTool("descriptor", "Read", "read", runtime_name="vrcforge_descriptor", block="avatar/hierarchy", write=False),
                PlannerTool("controls", "Read", "read", runtime_name="vrcforge_controls", block="avatar/hierarchy", write=False),
                PlannerTool("fx", "Read", "read", runtime_name="vrcforge_fx", block="behavior/animation", write=False),
                PlannerTool("write", "Write", "write", write=True, block="behavior/animation"),
                PlannerTool("advanced", "Read", "read", advanced=True, block="advanced", write=False),
                PlannerTool("activated", "Read", "read", requires_user_activation=True, block="desktop", write=False),
            ]
        return PlannerCatalogSnapshot(visible_tools=tuple(tools), routable_tools=(
            *tools, PlannerTool("hidden", "Hidden", "read", block="hidden", write=False)))


def skill_step():
    return {"tool": "vrcforge_read_installed_skill", "status": "done",
            "result": {"ok": True, "schema": "vrcforge.installed_skill.v1", "name": "fixture",
                       "allowedTools": ["vrcforge_descriptor", "controls", "vrcforge_fx", "controls",
                                        "resident", "write", "advanced", "activated", "hidden", "unknown"]}}


def test_skill_reads_offer_exact_read_only_leaf_loads_without_mutating_source():
    planner = RuntimePlannerService(catalog=Catalog(), desktop=None)
    step = skill_step()
    before = deepcopy(step)
    result = planner.projection.observe_result(step, project_context_active=True)
    assert result["skillReadLoads"] == [
        {"tool": "load_internal_tool_block", "arguments": {"block": "avatar/hierarchy", "tools": ["descriptor", "controls"]}},
        {"tool": "load_internal_tool_block", "arguments": {"block": "behavior/animation", "tools": ["fx"]}},
    ]
    assert "only task-relevant" in result["skillReadLoadPolicy"]
    assert step == before


@pytest.mark.parametrize("mode", ["general", "failed", "support", "other"])
def test_no_recipes_outside_successful_visible_skill_read(mode):
    planner = RuntimePlannerService(catalog=Catalog(), desktop=None)
    step = skill_step()
    if mode == "failed":
        step["status"] = "failed"
    elif mode == "support":
        step["result"]["schema"] = "vrcforge.installed_skill_file.v1"
    elif mode == "other":
        step["tool"] = "vrcforge_read_text_file"
    result = planner.projection.observe_result(step, project_context_active=mode != "general")
    assert "skillReadLoads" not in result


def test_ambiguous_alias_and_missing_loader_do_not_invent_recipes():
    from skill_tool_load_plan import skill_read_loads
    ambiguous = (
        PlannerTool("one", "Read", "read", runtime_name="shared", block="a", write=False),
        PlannerTool("two", "Read", "read", runtime_name="shared", block="b", write=False),
    )
    loader = Catalog().read("planning").visible_tools[0]
    assert skill_read_loads({"allowedTools": ["shared"]}, PlannerCatalogSnapshot(visible_tools=(loader, *ambiguous))) == []
    assert skill_read_loads({"allowedTools": ["one"]}, PlannerCatalogSnapshot(visible_tools=ambiguous)) == []


def test_skill_read_does_not_recommend_loading_retained_definitions_again():
    planner = RuntimePlannerService(catalog=Catalog(), desktop=None)
    result = planner.projection.observe_result(
        skill_step(), project_context_active=True,
        retained_tool_definitions={"descriptor": {}, "controls": {}, "fx": {}},
    )
    assert "skillReadLoads" not in result


def test_skill_read_only_recommends_missing_tools_from_a_partly_retained_leaf():
    planner = RuntimePlannerService(catalog=Catalog(), desktop=None)
    result = planner.projection.observe_result(
        skill_step(), project_context_active=True,
        retained_tool_definitions={"descriptor": {}, "fx": {}},
    )
    assert result["skillReadLoads"] == [{"tool": "load_internal_tool_block", "arguments": {
        "block": "avatar/hierarchy", "tools": ["controls"]}}]


@pytest.mark.parametrize("layer", ["planning", "execution"])
def test_recommendations_use_the_live_public_operations_and_never_grant_authority(layer):
    class LiveCatalog:
        def read(self, layer, **kwargs):
            tools = Catalog().read("planning").visible_tools + (
                PlannerTool("check_clip", "Preview.", "read", "preview_registered", write=False,
                            block="behavior/animator_clips_bindings", preview_for="edit_clip"),
                PlannerTool("edit_clip", "Apply.", "write", "apply_registered", write=True,
                            block="behavior/animator_clips_bindings"),
            )
            return PlannerCatalogSnapshot(visible_tools=tools)

    planner = RuntimePlannerService(catalog=LiveCatalog(), desktop=None)
    planner.begin_catalog_dispatch(layer, True, queued=False)
    step = skill_step()
    step["result"].update(allowedTools=[], recommendedTools=[
        "preview_registered", "apply_registered", "write", "vrcforge_descriptor", "hidden", "activated"])
    result = planner.projection.observe_result(step, project_context_active=True)
    expected = ["edit_clip", *(["write"] if layer == "execution" else []), "descriptor"]
    assert result["skillReadLoads"] == [{"tool": "load_internal_tool_block", "arguments": {"tools": expected}}]
    assert "allowedTools" not in result["installedSkillRead"]
    assert result["installedSkillRead"]["recommendedTools"] == step["result"]["recommendedTools"]
    restricted = planner.projection.observe_result(
        step, project_context_active=True, admitted_tool_names={"load_internal_tool_block", "descriptor"})
    assert "edit_clip" not in restricted["skillReadLoads"][0]["arguments"]["tools"]
    assert "skillReadLoads" not in planner.projection.observe_result(
        step, project_context_active=True, admitted_tool_names={"descriptor"})
    step["result"].update(allowedTools=["vrcforge_descriptor", "write"], disallowedTools=["write"])
    limited = planner.projection.observe_result(step, project_context_active=True)
    # A legacy recommendation cannot suppress the clip operation. The explicit
    # denial still removes "write" even when the execution catalog contains it.
    assert limited["skillReadLoads"][0]["arguments"]["tools"] == ["edit_clip", "descriptor"]


@pytest.mark.parametrize("active", [True, False])
def test_real_gateway_emits_advice_once_without_loading_or_rewriting_history(tmp_path, active):
    import json
    from tests.test_native_runtime_gateway import call, run, setup_gateway

    class RuntimeCatalog:
        def read(self, layer, *, project_context_active=True):
            snapshot = Catalog().read("planning", project_context_active=project_context_active)
            reader = PlannerTool("read_installed_skill", "Read Skill", "read",
                                 runtime_name="vrcforge_read_installed_skill", write=False)
            return PlannerCatalogSnapshot(visible_tools=(*snapshot.visible_tools, reader),
                                          routable_tools=(*snapshot.routable_tools, reader))

    gateway, model, _ = setup_gateway(tmp_path, [
        call("guide", "read_installed_skill", {"name": "fixture"}),
        {"role": "assistant", "content": "Guide read"},
        {"role": "assistant", "content": "Continued"},
    ])
    gateway.register_tool("vrcforge_read_installed_skill", "When to use: read Skill. When NOT to use: write.",
                          "read/debug", lambda args: skill_step()["result"], write=False)
    gateway.turns.runtime_planner._catalog = RuntimeCatalog()
    run(gateway, tmp_path, _projectContextActive=active, maxAgenticTurns=2)
    assert len(model.requests) == 2
    receipt = next(m for m in model.requests[1]["messages"] if m.get("tool_call_id") == "guide")
    observation = json.loads(receipt["content"])["observations"][0]
    assert ("skillReadLoads" in observation) == active
    assert gateway.runtime_sessions.internal_tool_blocks("native-session") == frozenset({"core"})
    assert model.requests[0]["tools"] == model.requests[1]["tools"]
    prefix = deepcopy(model.requests[1]["messages"][:-1])
    run(gateway, tmp_path, _projectContextActive=active, clientTurnId="later", message="Continue")
    assert model.requests[-1]["messages"][:len(prefix)] == prefix
