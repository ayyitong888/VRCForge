from __future__ import annotations
from backend.context import selection as tool_selection

from backend.host import composition
import pytest
from backend.tools.contracts import PlannerTool
from tool_discovery_search import search_tool_leaves


@pytest.mark.parametrize("query", ["modal", "dialog", "frozen", "not responding"])
def test_unity_dialog_probe_is_discoverable_when_editor_stops_responding(query):
    catalogue = composition.create_runtime_planner_catalog().read("execution", project_context_active=True)
    assert not catalogue.computer_use_model_invocable

    result = search_tool_leaves(query, catalogue.visible_tools, {})

    assert any(
        "unity_inspect_unity_editor_dialogs" in match["toolNames"]
        for match in result["matches"][:3]
    ), result["matches"]


@pytest.mark.parametrize(
    ("layer", "queries", "expected_tool"),
    [
        ("execution", ["弹窗", "窗口", "卡住", "没反应", "查看弹窗"], "unity_inspect_unity_editor_dialogs"),
        ("planning", ["查看衣服导入任务状态"], "unity_get_unitypackage_import_status"),
    ],
)
def test_unmatched_queries_can_browse_to_the_visible_tool(layer, queries, expected_tool):
    load = composition.INTERNAL_TOOL_BLOCKS.load
    scope = {"exposureLayer": layer, "projectContextActive": True}
    for query in queries:
        result = load({**scope, "query": query, "tools": []})
        assert result["status"] == "empty" and result["matches"] == [], query
        assert result["fallbackCall"] == {"tools": []}, query

    roots = load({**scope, **result["fallbackCall"]})
    for root in roots["blocks"]:
        category = load({**scope, **root["expandArguments"]})
        for leaf in category["blocks"]:
            if expected_tool in leaf["toolNames"]:
                directory = load({**scope, **leaf["expandArguments"]})
                assert expected_tool in {tool["name"] for tool in directory["tree"]["tools"]}
                return
    pytest.fail(f"{expected_tool} was not listed in the {layer} directory")


def test_mixed_unity_query_can_be_refined_to_find_the_dialog_probe():
    load = composition.INTERNAL_TOOL_BLOCKS.load
    scope = {"tools": [], "exposureLayer": "execution", "projectContextActive": True}
    mixed = load({**scope, "query": "Unity 卡住"})
    assert mixed["ok"] and mixed["query"] == "Unity 卡住"
    assert mixed["matchedTerms"] == ["Unity"]
    assert mixed["unmatchedTerms"] == ["卡住"]
    refined = load({**scope, "query": "inspect Unity editor dialogs"})
    assert any("unity_inspect_unity_editor_dialogs" in row["toolNames"] for row in refined["matches"][:3])


@pytest.mark.parametrize(
    ("query", "expected_tool"),
    [
        ("hide body under clothes", "unity_optimization_aao_hidden_body_cut_plan"),
        ("check WD", "unity_scan_fx_animator"),
        ("check write defaults", "unity_scan_fx_animator"),
        ("write defaults mixed", "unity_manage_fx_animator"),
        ("delete object with children", "unity_delete_gameobject"),
    ],
)
def test_common_avatar_phrases_find_their_tool(query, expected_tool):
    catalogue = composition.create_runtime_planner_catalog().read("execution", project_context_active=True)

    result = search_tool_leaves(query, catalogue.visible_tools, {})

    assert any(expected_tool in match["toolNames"] for match in result["matches"]), result["matches"]


def test_actual_broad_queries_rank_their_subject_over_shared_inspect_and_avatar_terms():
    catalog = composition.create_runtime_planner_catalog().read(
        "execution", project_context_active=True
    )
    cases = (
        (
            "inspect current Unity avatar execution identity",
            "diagnostics_build/compile_logs",
            "unity_list_execution_targets",
        ),
        (
            "read only current execution identity loaded avatar scan materials "
            "semantic properties shader family dissolve readiness",
            "appearance/materials_shaders",
            "unity_scan_materials",
        ),
        (
            "inspect AnimationClip binding curves for this avatar",
            "behavior/animator_clips_bindings",
            "unity_scan_animation_bindings",
        ),
        (
            "inspect Modular Avatar component on this avatar",
            "behavior/interaction_generated_systems",
            "unity_inspect_modular_avatar_component",
        ),
    )

    for query, expected_block, expected_tool in cases:
        result = search_tool_leaves(query, catalog.visible_tools, {})

        assert result["status"] == "ok", query
        assert result["matches"][0]["leafPath"] == expected_block, query
        assert expected_tool in result["matches"][0]["toolNames"], query


def test_explicit_modular_avatar_topic_does_not_escape_to_other_avatar_tools():
    catalog = composition.create_runtime_planner_catalog().read(
        "execution", project_context_active=True
    )

    result = search_tool_leaves(
        "inspect Modular Avatar component on this avatar",
        catalog.visible_tools,
        {},
    )

    assert result["matches"][0]["leafPath"] == "behavior/interaction_generated_systems"
    assert "unity_inspect_modular_avatar_component" in result["matches"][0]["toolNames"]
    assert all(
        match["leafPath"] != "appearance/materials_shaders"
        for match in result["matches"][:1]
    )


def test_search_reuses_only_tools_in_the_current_runtime_available_set():
    catalog = composition.create_runtime_planner_catalog().read(
        "execution", project_context_active=True
    )
    _blocks, available = tool_selection.select_plan_tools(
        catalog,
        ["appearance/materials_shaders"],
        {"internalToolSelections": {"appearance/materials_shaders": ["unity_scan_materials"]}},
        project_context_active=True,
    )
    available_names = {tool.name for tool in available}

    result = search_tool_leaves(
        "inspect current Unity avatar execution identity",
        catalog.visible_tools,
        {"appearance/materials_shaders": ["unity_scan_materials"]},
        available_tool_names=available_names,
    )

    match = result["matches"][0]
    assert match["leafPath"] == "diagnostics_build/compile_logs"
    assert "unity_bind_execution_target" not in available_names
    assert "unity_list_execution_targets" in match["loadCall"]["tools"]


def test_dashboard_search_uses_host_runtime_availability_not_model_claims():
    session_id = "discovery-host-availability"
    runtime_sessions = composition.AGENT_GATEWAY.runtime_sessions
    runtime_sessions.discard_session(session_id)
    runtime_sessions.load_internal_tool_block_selected(
        session_id,
        "appearance/materials_shaders",
        ["unity_scan_materials"],
    )

    try:
        params = {
            "sessionId": session_id,
            "query": "inspect current Unity avatar execution identity",
            "tools": [],
            "exposureLayer": "planning",
            "projectContextActive": True,
        }
        active = composition.INTERNAL_TOOL_BLOCKS.load(params)
        active_match = active["matches"][0]
        assert "unity_bind_execution_target" not in active_match["alreadyLoadedTools"]
        assert "unity_list_execution_targets" in active_match["loadCall"]["tools"]

        inactive = composition.INTERNAL_TOOL_BLOCKS.load({
            **params,
            "query": "list user Unity tools",
            "projectContextActive": False,
            "availableToolNames": ["list_user_unity_tools"],
        })
        inactive_match = inactive["matches"][0]
        assert "unity_bind_execution_target" not in inactive_match["alreadyLoadedTools"]
        assert "list_user_unity_tools" not in inactive_match["alreadyLoadedTools"]
        assert "list_user_unity_tools" in inactive_match["loadCall"]["tools"]
    finally:
        runtime_sessions.discard_session(session_id)


def test_multiple_description_and_schema_subject_hits_beat_a_generic_tool_name():
    block = "appearance/materials_shaders"
    tools = (
        PlannerTool(
            "avatar_inspector",
            "Inspect avatar state.",
            "read",
            write=False,
            runtime_name="vrcforge_avatar_inspector",
            block=block,
            input_schema={"type": "object", "properties": {}},
        ),
        PlannerTool(
            "read_target_details",
            "Read shader family and dissolve material properties.",
            "read",
            write=False,
            runtime_name="vrcforge_read_target_details",
            block=block,
            input_schema={
                "type": "object",
                "properties": {"shaderFamily": {"type": "string"}, "dissolve": {"type": "number"}},
            },
        ),
    )

    result = search_tool_leaves("inspect avatar shader family dissolve", tools, {})

    assert result["matches"][0]["toolNames"] == ["read_target_details"]

def test_original_overlay_search_surfaces_layer_binding_and_the_exact_enable_preview():
    # The original tool call searched for a baked PNG and missed the supported
    # material-layer operation. Replay that query through the real catalog.
    result = composition.INTERNAL_TOOL_BLOCKS.load({
        "query": "PNG texture alpha composite layers bake merge source overlay",
        "tools": [],
        "exposureLayer": "execution",
        "projectContextActive": True,
    })
    match = result["matches"][0]
    assert "unity_set_material_texture" in match["toolNames"]
    assert match["loadCall"]["block"] == "appearance/textures_visual_properties"

    planning = composition.create_runtime_planner_catalog().read(
        "planning", project_context_active=True
    )
    queries = (
        ("inspect lilToon second main texture layer", "unity_inspect_material_properties"),
        ("preview enable lilToon second main texture layer", "unity_preview_material_shader_assignment"),
        ("preview bind transparent PNG overlay second main texture layer", "unity_preview_material_texture_assignment"),
    )
    for query, expected in queries:
        matches = search_tool_leaves(query, planning.visible_tools, {})["matches"]
        assert any(expected in row["toolNames"] for row in matches[:2]), query
        assert not any(row["requiredTools"] for row in matches)

def test_composed_requests_retain_independently_loadable_actions_in_visible_catalog():
    cases = (
        ("material duplicate set texture mainTex renderer assign material", {
            "planning": {"unity_preview_project_asset_duplicate", "unity_set_material_texture", "unity_set_renderer_material_slot"},
            "execution": {"unity_duplicate_project_asset", "unity_set_material_texture", "unity_set_renderer_material_slot"},
        }),
        ("duplicate material edit shader float properties", {
            "planning": {"unity_preview_project_asset_duplicate", "unity_set_material_shader"},
            "execution": {"unity_duplicate_project_asset", "unity_set_material_shader"},
        }),
        ("install VPM Gesture Manager package and instantiate its prefab", {
            "execution": {"unity_package_install_request", "unity_instantiate_prefab"},
        }),
        ("check unitypackage import status", {"planning": {"unity_get_unitypackage_import_status"}}),
        ("import copy external asset file into project", {
            "planning": {"unity_plan_outfit_import"},
            "execution": {"unity_import_outfit_package"},
        }),
        ("Add Outfit requires an existing verified wardrobe. Approve vrcforge_create_wardrobe first, then retry.", {
            "planning": {"unity_create_wardrobe"},
            "execution": {"unity_create_wardrobe"},
        }),
    )
    for query, layers in cases:
        for layer, expected in layers.items():
            result = composition.INTERNAL_TOOL_BLOCKS.load({
                "query": query, "tools": [], "exposureLayer": layer, "projectContextActive": True,
            })
            names = {name for row in result["matches"] for name in row["toolNames"]}
            assert expected <= names, (query, layer, expected - names, names)
            if query == "duplicate material edit shader float properties":
                assert result["matches"][0]["leafPath"] == "appearance/materials_shaders"
                assert not any("animation_curve" in name for name in names)
            if layer == "planning":
                assert all(not row["requiredTools"] for row in result["matches"])
