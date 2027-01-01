from copy import deepcopy

import pytest

from agent_mcp_2026 import _normalise_tool
from backend.host import composition
from backend.tools.contracts import PlannerCatalogSnapshot, PlannerTool
from backend.agent.planner import RuntimePlannerService
from external_mcp_result_projection import project_tool
from external_mcp_stdio_catalog import search_external_tools
from tool_discovery_search import search_tool_leaves
from tests.test_runtime_planner_service import FakeCatalog


BLOCK = "behavior/animator_clips_bindings"


def _tool(name, runtime_name, *, block=BLOCK, write=False, description="", input_schema=None):
    return PlannerTool(
        name,
        description or name,
        "write" if write else "read",
        write=write,
        runtime_name=runtime_name,
        block=block,
        input_schema=input_schema or {"type": "object"},
    )


def _fx_tools():
    return (
        _tool("scan_fx_animator", "vrcforge_unity_scan_fx_animator", description="Inspect FX Animator state."),
        _tool("preview_fx_animator", "vrcforge_preview_manage_fx_animator", description="Preview FX Animator changes."),
        _tool("manage_fx_animator", "vrcforge_manage_fx_animator", write=True,
              description="Manage FX Animator bindings."),
        _tool("scan_curves", "vrcforge_unity_scan_curves", description="Inspect animation curves."),
    )


def _task_tools():
    contract = {
        "type": "object",
        "properties": {
            "controllerPath": {"type": "string"},
            "layerName": {"type": "string"},
            "stateName": {"type": "string"},
            "speed": {"type": "number"},
            "action": {"enum": ["update_state", "ensure_state"]},
        },
    }
    return (
        _tool("scan_fx_animator", "vrcforge_unity_scan_fx_animator",
              description="Inspect FX Animator controller and state.", input_schema={"type": "object", "properties": {"controllerPath": {"type": "string"}}}),
        _tool("preview_manage_fx_animator", "vrcforge_preview_manage_fx_animator",
              description="Preview one exact FX Animator state update.", input_schema=contract),
        _tool("manage_fx_animator", "vrcforge_manage_fx_animator", write=True,
              description="Apply one approved FX Animator state update.", input_schema=contract),
        _tool("preview_ensure_animator_state", "vrcforge_preview_ensure_animator_state",
              description="Preview ensuring an Animator state exists.", input_schema={"type": "object", "properties": {"stateName": {"type": "string"}}}),
        _tool("ensure_animator_state", "vrcforge_ensure_animator_state", write=True,
              description="Ensure an Animator state exists.", input_schema={"type": "object", "properties": {"stateName": {"type": "string"}}}),
    )


def test_search_returns_full_leaf_and_target_family_without_unrelated_matches():
    result = search_tool_leaves("FX animator", _fx_tools(), {})

    assert result["status"] == "ok"
    match = result["matches"][0]
    assert match["leafPath"] == BLOCK
    assert match["toolNames"] == ["manage_fx_animator", "preview_fx_animator", "scan_fx_animator"]
    assert match["requiredTools"] == ["manage_fx_animator", "preview_fx_animator"]
    assert match["loadCall"] == {"block": BLOCK, "tools": [
        "manage_fx_animator", "preview_fx_animator", "scan_fx_animator"
    ]}
    assert "scan_curves" not in match["toolNames"]
    assert "sameLeafToolNames" not in match


def test_term_feedback_keeps_query_spelling_and_covers_both_pages():
    tools = tuple(
        _tool(f"scan_{subject}_{i}", f"vrcforge_scan_{subject}_{i}")
        for subject in ("avatar", "strasse") for i in range(8)
    )
    first = search_tool_leaves("Straße STRASSE avatar カタカナ", tools, {})
    second = search_tool_leaves(first["query"], tools, {}, cursor=first["nextCursor"])
    for page in (first, second):
        assert page["matchedTerms"] == ["Straße", "avatar"]
        assert page["unmatchedTerms"] == ["カタカナ"]
        row = page["matches"][0]
        assert row["matchedTermsByTool"] == {
            name: ["avatar"] if "avatar" in name else ["Straße"] for name in row["toolNames"]
        }


def test_filter_terms_are_distinct_from_words_in_the_result():
    tools = (_tool("material_info", "vrcforge_material_info"),
             _tool("paint_material", "vrcforge_paint_material", write=True))
    read, write = search_tool_leaves(["check material", "change material"], tools, {})["results"]
    for page, word, name in ((read, "check", "material_info"), (write, "change", "paint_material")):
        assert page["filterTerms"] == [word]
        assert page["unmatchedTerms"] == []
        assert page["matches"][0]["matchedTermsByTool"] == {name: ["material"]}


def test_writer_selection_reports_the_input_that_qualified_it():
    tool = _tool("make_switch", "vrcforge_make_switch", write=True,
                 input_schema={"type": "object", "properties": {"defaultOn": {"type": "boolean"}}})
    result = search_tool_leaves("update on empty", (tool,), {})
    assert result["matchedTerms"] == ["on"]
    assert result["filterTerms"] == ["update"]
    assert result["unmatchedTerms"] == ["empty"]
    assert result["matches"][0]["matchedTermsByTool"] == {"make_switch": ["on"]}


def test_composed_operation_reports_plural_description_used_for_selection():
    tools = tuple(_tool(f"create_avatar_color_{suffix}", f"vrcforge_create_avatar_color_{suffix}",
                        write=True, description=description) for suffix, description in (("a", "UVs"), ("z", "RGB")))
    result = search_tool_leaves("set create avatar color UV", tools, {})
    assert result["matches"][0]["toolNames"] == ["create_avatar_color_a"]
    assert "UV" in result["matchedTerms"]
    assert "UV" in result["matches"][0]["matchedTermsByTool"]["create_avatar_color_a"]


@pytest.mark.parametrize("prefix", ["PREVİEW", "prevıew"])
def test_preview_feedback_uses_the_command_that_was_parsed(prefix):
    result = search_tool_leaves(f"{prefix} FX", _fx_tools(), {})
    assert result["matchedTerms"] == [prefix, "FX"]
    assert result["unmatchedTerms"] == []
    assert result["matches"][0]["matchedTermsByTool"] == {"preview_fx_animator": [prefix, "FX"]}


def test_search_required_bundle_uses_same_leaf_scope_family():
    tools = (
        _tool("scan_target", "vrcforge_unity_scan_target"),
        _tool("preview_target", "vrcforge_preview_apply_target"),
        _tool("apply_target", "vrcforge_apply_target", write=True),
        _tool("scan_other", "vrcforge_unity_scan_other"),
    )

    result = search_tool_leaves("target", tools, {})
    match = result["matches"][0]

    assert match["toolNames"] == ["apply_target", "preview_target", "scan_target"]
    assert match["requiredTools"] == ["apply_target", "preview_target"]
    assert match["loadCall"] == {"block": BLOCK, "tools": [
        "apply_target", "preview_target", "scan_target"
    ]}
    assert "sameLeafToolNames" not in match


def test_search_no_match_returns_root_browse_fallback():
    result = search_tool_leaves("does-not-exist", _fx_tools(), {})

    assert result["status"] == "empty"
    assert result["matches"] == []
    assert result["fallbackCall"] == {"tools": []}


def test_non_english_descriptions_are_not_search_documents():
    tools = (
        _tool("inspect_lights", "inspect_lights", description="列出舞台灯光的亮度。"),
        _tool("inspect_sound", "inspect_sound", description="读取音量。 when-NOT-to-use: 舞台灯光。"),
        _tool("apply_lights", "apply_lights", description="调整舞台灯光的亮度。", write=True),
    )
    for query in ("有哪些舞台灯光", "舞台", "舞台剧本", "灯光师"):
        assert search_tool_leaves(query, tools, {})["status"] == "empty"


def test_incomplete_keywords_rank_more_topic_hits_first_across_and_within_leaves():
    original_block = "appearance/materials_shaders"
    tools = (
        _tool("inspect_blendshape_morph", "vrcforge_inspect_blendshape_morph", block=original_block),
        _tool("inspect_blendshape_regions", "vrcforge_inspect_blendshape_regions"),
        _tool("read_blendshape_weights", "vrcforge_read_blendshape_weights"),
        _tool("set_blendshape_weights", "vrcforge_set_blendshape_weights", write=True),
    )

    result = search_tool_leaves("inspect blendsh wei", tools, {})

    assert result["matchedTerms"] == ["inspect", "blendsh", "wei"]
    assert result["unmatchedTerms"] == []
    assert [match["leafPath"] for match in result["matches"]] == [BLOCK, original_block]
    assert result["matches"][0]["toolNames"] == ["read_blendshape_weights", "inspect_blendshape_regions"]
    assert result["matches"][1]["toolNames"] == ["inspect_blendshape_morph"]
    assert all("set_blendshape_weights" not in row["loadCall"]["tools"] for row in result["matches"])


@pytest.mark.parametrize("boundary", ["When-NOT-to-use:", "Negative examples:"])
def test_only_positive_description_terms_find_a_tool(boundary):
    tools = [_tool("inspect_material", "vrcforge_inspect_material",
                   description=f"When to use: inspect roughness. {boundary} upload readiness.")]
    assert search_tool_leaves("roughness", tools, {})["matches"][0]["toolNames"] == ["inspect_material"]
    assert search_tool_leaves("upload readiness", tools, {})["matches"] == []


@pytest.mark.parametrize("query", [
    "exit Gesture Manager Play Mode",
    "exit Gestu Manag Play Mode",
])
def test_incomplete_keywords_find_exit_gesture_manager_play_mode(query):
    result = composition.INTERNAL_TOOL_BLOCKS.load({
        "sessionId": "discovery-exit-gesture-manager",
        "query": query,
        "tools": [],
        "exposureLayer": "execution",
        "projectContextActive": True,
    })

    match = result["matches"][0]
    assert match["leafPath"] == "diagnostics_build/build_runtime"
    assert match["toolNames"][0] == "unity_set_play_mode"
    assert "unity_set_play_mode" in match["loadCall"]["tools"]

    external_tools = composition.AGENT_GATEWAY.build_external_mcp_tools("execution", tool_blocks=["*"])
    match = search_external_tools(query, external_tools, {})["matches"][0]
    assert match["leafPath"] == "diagnostics_build/build_runtime"
    assert match["toolNames"][0] == "vrcforge_set_play_mode"
    assert "vrcforge_set_play_mode" in match["loadCall"]["arguments"]["toolNames"]


def test_task_query_selects_fx_update_bundle_for_english_requests():
    match = search_tool_leaves(
        "temporary controller Left Hand Fist speed 1 to 0.75", _task_tools(), {}
    )["matches"][0]
    assert match["leafPath"] == BLOCK
    assert set(match["toolNames"]) == {
        "scan_fx_animator", "preview_manage_fx_animator", "manage_fx_animator"
    }
    assert match["requiredTools"] == ["manage_fx_animator", "preview_manage_fx_animator"]
    assert "ensure_animator_state" not in match["toolNames"]
    assert "ensure_animator_state" not in match["requiredTools"]


def test_real_task_query_prefers_fx_manage_bundle_over_ensure_state():
    catalog = composition.create_runtime_planner_catalog().read(
        "execution", project_context_active=True
    )

    result = search_tool_leaves(
        "project identity animator state speed preview controller",
        catalog.visible_tools,
        {},
    )

    match = next(item for item in result["matches"]
                 if item["leafPath"] == BLOCK)
    assert match["toolNames"] == [
        "unity_manage_fx_animator",
        "unity_preview_manage_fx_animator",
        "unity_scan_fx_animator",
    ]
    assert "unity_ensure_animator_state" not in match["toolNames"]
    assert "unity_preview_ensure_animator_state" not in match["toolNames"]
    assert match["requiredTools"] == [
        "unity_manage_fx_animator",
        "unity_preview_manage_fx_animator",
    ]


def test_external_full_catalog_keeps_preview_in_the_action_bundle():
    tools = composition.AGENT_GATEWAY.build_external_mcp_tools("execution", tool_blocks=["*"])
    catalog = [project_tool(_normalise_tool(tool), mode="full") for tool in tools]
    writer = "vrcforge_manage_fx_animator"
    preview = "vrcforge_preview_manage_fx_animator"
    match = search_external_tools(
        "project identity animator state speed preview controller", catalog, {BLOCK: [writer]},
    )["matches"][0]
    assert match["requiredTools"] == [writer, preview]
    assert preview in match["toolNames"]
    assert preview in match["loadCall"]["arguments"]["toolNames"]


@pytest.mark.parametrize("field", ["checkpointChoice", "confirmation"])
def test_same_named_business_fields_still_prevent_pairing(field):
    preview = _tool("preview_change", "vrcforge_preview_change",
                    input_schema={"type": "object", "properties": {}})
    writer = _tool("change", "vrcforge_change", write=True,
                   input_schema={"type": "object", "properties": {field: {"type": "string"}}})
    match = search_tool_leaves(writer.name, [preview, writer], {})["matches"][0]
    assert match["requiredTools"] == []
    assert match["loadCall"]["tools"] == [writer.name]


def test_non_modification_query_does_not_implicitly_add_write_bundle():
    match = search_tool_leaves("inspect FX animator", _task_tools(), {})["matches"][0]

    assert "manage_fx_animator" not in match["toolNames"]
    assert "manage_fx_animator" not in match["requiredTools"]
    assert "manage_fx_animator" not in (match["loadCall"] or {}).get("tools", [])



def test_scan_query_stays_read_only_and_does_not_infer_preview_pair():
    scanned = search_tool_leaves("scan FX animator", _task_tools(), {})["matches"][0]

    assert "manage_fx_animator" not in scanned["toolNames"]
    assert "preview_manage_fx_animator" not in scanned["requiredTools"]
    assert all(not name.startswith("manage") for name in scanned["loadCall"]["tools"])


def test_explicit_preview_search_loads_blendshape_preview_after_write_and_scan_are_loaded():
    catalog = composition.create_runtime_planner_catalog().read(
        "execution", project_context_active=True
    )
    block = "avatar_structure/mesh_shape_data"
    loaded = {"unity_apply_blendshapes", "unity_scan_blendshapes"}

    result = search_tool_leaves(
        "preview blendshape adjustments", catalog.visible_tools, {block: sorted(loaded)},
        available_tool_names=loaded,
    )

    match = result["matches"][0]
    assert match["leafPath"] == block
    assert match["toolNames"] == ["unity_preview_blendshape_apply"]
    assert "preview" in result["matchedTerms"]
    assert match["requiredTools"] == []
    assert match["loadCall"] == {"block": block, "tools": ["unity_preview_blendshape_apply"]}


def test_explicit_preview_search_stays_read_only_even_with_an_exact_write_pair():
    result = search_tool_leaves("preview update FX animator state speed", _task_tools(), {})

    match = result["matches"][0]
    assert "preview_manage_fx_animator" in match["toolNames"]
    assert "manage_fx_animator" not in match["loadCall"]["tools"]
    assert match["requiredTools"] == []


@pytest.mark.parametrize("query", [
    "inspect fixture_on blendshape value preview set weight submit approval request",
    "inspect and set avatar mesh blendshape weight fixture_on preview change value",
    "read inspect mesh blendshape current weight; set preview blendshape weight with approval",
])
def test_mixed_blendshape_task_ranks_writers_by_topic_relevance(query):
    catalog = composition.create_runtime_planner_catalog().read(
        "execution", project_context_active=True
    )

    result = search_tool_leaves(query, catalog.visible_tools, {})

    match = result["matches"][0]
    assert match["leafPath"] == "avatar_structure/mesh_shape_data"
    assert "unity_apply_blendshapes" in match["toolNames"]
    assert "unity_scan_blendshapes" in match["toolNames"]

    external = composition.AGENT_GATEWAY.build_external_mcp_tools("execution", tool_blocks=["*"])
    match = search_external_tools(query, external, {})["matches"][0]
    assert "vrcforge_apply_blendshapes" in match["loadCall"]["arguments"]["toolNames"]


@pytest.mark.parametrize("operation, expected", [
    ("set material texture", "set_material_texture"),
    ("set play mode", "set_play_mode"),
    ("create wardrobe", "create_wardrobe"),
])
def test_approval_wording_keeps_the_requested_operation_in_both_catalogs(operation, expected):
    query = f"{operation} preview submit approval request"
    catalog = composition.create_runtime_planner_catalog().read("execution", project_context_active=True)
    internal = search_tool_leaves(query, catalog.visible_tools, {})["matches"][0]
    assert f"unity_{expected}" in internal["loadCall"]["tools"]

    tools = composition.AGENT_GATEWAY.build_external_mcp_tools("execution", tool_blocks=["*"])
    external = search_external_tools(query, tools, {})["matches"][0]
    assert f"vrcforge_{expected}" in external["loadCall"]["arguments"]["toolNames"]


def test_search_can_still_find_an_explicit_parameter_compression_request():
    catalog = composition.create_runtime_planner_catalog().read("execution", project_context_active=True)
    result = search_tool_leaves("request VRCFury parameter compressor apply", catalog.visible_tools, {})
    assert "unity_optimization_vrcfury_parameter_compressor_apply_request" in result["matches"][0]["toolNames"]


def test_temporary_is_context_only_and_unknown_change_falls_back():
    inspected = search_tool_leaves(
        "inspect temporary controller", _task_tools(), {}
    )
    assert inspected["status"] == "ok"
    assert all(not name.startswith("manage") for name in inspected["matches"][0]["toolNames"])
    assert all(not name.startswith("ensure") for name in inspected["matches"][0]["toolNames"])

    unknown = search_tool_leaves("change nonexistent-zorb", _task_tools(), {})
    assert unknown["status"] == "empty"
    assert unknown["matches"] == []
    assert unknown["fallbackCall"] == {"tools": []}


def test_exact_tool_query_cannot_be_redirected_by_write_intent():
    result = search_tool_leaves("manage_fx_animator", _task_tools(), {})

    assert result["matches"][0]["toolNames"] == ["manage_fx_animator"]
    assert "ensure_animator_state" not in result["matches"][0]["requiredTools"]


def test_search_does_not_mutate_selection_and_reports_loaded_bundle_reuse():
    tools = _fx_tools()
    selections = {BLOCK: ["scan_fx_animator", "preview_fx_animator", "manage_fx_animator"]}
    before = deepcopy(selections)

    result = search_tool_leaves("FX animator", tools, selections)

    assert selections == before
    match = result["matches"][0]
    assert match["reuse"] is True
    assert match["alreadyLoadedTools"] == match["toolNames"]
    assert match["loadCall"] is None


def test_exact_tool_and_full_leaf_queries_keep_direct_match_scope():
    tools = _fx_tools()

    exact = search_tool_leaves("scan_fx_animator", tools, {})["matches"][0]
    assert exact["leafPath"] == BLOCK
    assert exact["toolNames"] == ["scan_fx_animator"]
    assert exact["requiredTools"] == []

    leaf = search_tool_leaves(BLOCK, tools, {})["matches"][0]
    assert leaf["leafPath"] == BLOCK
    assert leaf["toolNames"] == [
        "manage_fx_animator", "preview_fx_animator", "scan_curves", "scan_fx_animator"
    ]


def test_project_query_does_not_make_unrelated_gameobject_writes_required():
    project_block = "project_environment/files"
    tools = (
        _tool("read_project", "vrcforge_read_project", block=project_block),
        _tool("create_gameobject", "vrcforge_create_gameobject", block=project_block, write=True),
        _tool("delete_gameobject", "vrcforge_delete_gameobject", block=project_block, write=True),
        _tool("rename_gameobject", "vrcforge_rename_gameobject", block=project_block, write=True),
    )

    match = search_tool_leaves("project", tools, {})["matches"][0]
    assert match["toolNames"] == ["read_project"]
    assert match["requiredTools"] == []
    assert match["loadCall"] == {"block": project_block, "tools": ["read_project"]}


def test_planning_query_filters_write_tools_before_search(monkeypatch):
    tools = _fx_tools()
    catalog = PlannerCatalogSnapshot(
        visible_tools=tuple(tool for tool in tools if not tool.write),
        routable_tools=tools,
    )

    class Catalog:
        def read(self, exposure_layer, *, project_context_active=True):
            return catalog

    monkeypatch.setattr(composition.INTERNAL_TOOL_BLOCKS, "catalog", Catalog())
    result = composition.INTERNAL_TOOL_BLOCKS.load({
        "sessionId": "discovery-planning-filter",
        "query": "FX animator",
        "tools": [],
        "exposureLayer": "planning",
        "projectContextActive": True,
    })

    match = result["matches"][0]
    assert "manage_fx_animator" not in match["toolNames"]
    assert "manage_fx_animator" not in match["requiredTools"]
    assert "manage_fx_animator" not in match["loadCall"]["tools"]


def test_native_reused_projection_only_defines_missing_tools():
    tools = _fx_tools()
    planner = RuntimePlannerService(
        catalog=FakeCatalog(
            planning=PlannerCatalogSnapshot(visible_tools=tools, routable_tools=tools)
        ),
        desktop=None,
    )
    step = {
        "tool": "vrcforge_load_internal_tool_block",
        "status": "executed",
        "outcome": {"status": "ok"},
        "result": {
            "ok": True,
            "status": "reused",
            "block": BLOCK,
            "selectedTools": ["preview_fx_animator", "manage_fx_animator"],
            "exposureLayer": "planning",
        },
    }

    loaded_step = {**step, "result": {**step["result"], "status": "loaded"}}
    loaded = planner.projection.observe_result(loaded_step)
    retained = {item["name"]: item for item in loaded["loadedToolDefinitions"]}
    complete = planner.projection.observe_result(
        step, retained_tool_definitions=retained
    )
    assert "loadedToolDefinitions" not in complete

    partial = planner.projection.observe_result(
        step, retained_tool_definitions={"preview_fx_animator": retained["preview_fx_animator"]}
    )
    assert [item["name"] for item in partial["loadedToolDefinitions"]] == ["manage_fx_animator"]


def test_repeated_loader_call_reuses_session_without_second_state_mutation(monkeypatch):
    tools = (_tool("scan_fx_animator", "vrcforge_unity_scan_fx_animator"),)
    catalog = PlannerCatalogSnapshot(visible_tools=tools, routable_tools=tools)

    class Catalog:
        def read(self, exposure_layer, *, project_context_active=True):
            return catalog

    monkeypatch.setattr(composition.INTERNAL_TOOL_BLOCKS, "catalog", Catalog())
    state = composition.AGENT_GATEWAY.runtime_sessions
    saves = []
    save = type(state)._save_native_selection

    def track(owner, session):
        saves.append(session)
        return save(owner, session)

    monkeypatch.setattr(type(state), "_save_native_selection", track)
    params = {
        "sessionId": "discovery-reuse-session",
        "block": BLOCK,
        "tools": ["scan_fx_animator"],
        "exposureLayer": "planning",
        "projectContextActive": True,
    }

    first = composition.INTERNAL_TOOL_BLOCKS.load(dict(params))
    second = composition.INTERNAL_TOOL_BLOCKS.load(dict(params))

    assert first["status"] == "loaded"
    assert second["status"] == "reused"
    assert saves == [params["sessionId"]]
    assert state.internal_tool_selections(params["sessionId"]) == {BLOCK: ["scan_fx_animator"]}
    assert second["selectedTools"] == ["scan_fx_animator"]


def test_unknown_modification_does_not_match_unrelated_real_schema_description():
    catalog = composition.create_runtime_planner_catalog().read("execution", project_context_active=True)
    result = search_tool_leaves("change nonexistent-zorb", catalog.visible_tools, {})
    assert result["status"] == "empty"
    assert result["matches"] == []
    assert result["fallbackCall"] == {"tools": []}


def test_wide_read_query_uses_full_keywords_and_prefers_material_scan():
    materials_block = "appearance/materials_shaders"
    diagnostics_block = "diagnostics_build/build_runtime"
    tools = (
        _tool(
            "scan_materials",
            "vrcforge_scan_materials",
            block=materials_block,
            description=(
                "Read the current loaded avatar materials and semantic shader "
                "properties, including shader family and dissolve settings."
            ),
        ),
        _tool(
            "avatar_upload_readiness",
            "vrcforge_avatar_upload_readiness",
            block=diagnostics_block,
            description=(
                "Inspect avatar upload readiness for the current execution "
                "identity and loaded avatar."
            ),
        ),
    )

    result = search_tool_leaves(
        "read only current execution identity loaded avatar scan materials "
        "semantic properties shader family dissolve readiness",
        tools,
        {},
    )

    assert result["status"] == "ok"
    assert result["matches"][0]["leafPath"] == materials_block
    assert result["matches"][0]["toolNames"] == ["scan_materials"]
    # The other visible tool mentions readiness, but it did not make the result set.
    assert "readiness" in result["unmatchedTerms"]
    assert "materials" in result["matchedTerms"]
    assert all(
        item["leafPath"] != diagnostics_block
        for item in result["matches"][:1]
    )


def test_read_keyword_does_not_match_readiness_name_as_a_substring():
    tools = (
        _tool("read_identity", "vrcforge_read_identity", description="Read identity."),
        _tool(
            "avatar_upload_readiness",
            "vrcforge_avatar_upload_readiness",
            description="Inspect upload readiness.",
        ),
    )

    result = search_tool_leaves("read", tools, {})

    assert result["matches"][0]["toolNames"] == ["read_identity"]


@pytest.mark.parametrize("modules", [["core"], ["core", "world"], ["core", "avatar"]])
def test_bound_inventory_filters_internal_and_external_tools(monkeypatch, modules):
    gateway = composition.AGENT_GATEWAY.external_catalog
    commands = ["vrc_create_gameobject", "vrc_add_component", "vrc_scene_save", "vrc_get_gameobject"]
    if "avatar" in modules:
        commands.append("vrc_read_avatar_descriptor")
    if "world" in modules:
        commands.append("vrc_world_build_readiness")
    monkeypatch.setattr(gateway, "unity_status", lambda: {
        "connected": True, "enabledModules": modules, "tools": {"vrcForgeToolNames": commands}})
    internal = composition.RUNTIME_CATALOG.read_tools("execution", project_context_active=True)
    external = composition.AGENT_GATEWAY.build_external_mcp_tools("execution", ["*"])
    for names in ({t.runtime_name for t in internal.visible_tools}, {t["name"] for t in external}):
        assert {"vrcforge_create_gameobject", "vrcforge_add_component", "vrcforge_scene_save"} <= names
        assert ("vrcforge_read_avatar_descriptor" in names) == ("avatar" in modules)
        assert ("vrcforge_read_vrchat_sdk_builder_alerts" in names) == ("world" in modules)
        assert "vrcforge_remove_component" not in names
    planning = composition.RUNTIME_CATALOG.read_tools("planning", project_context_active=True)
    assert "vrcforge_create_gameobject" not in {t.runtime_name for t in planning.visible_tools}


def test_external_search_continuation_uses_external_arguments_only():
    items = [{"name": f"vrcforge_scan_track_{i}", "description": "Inspect mixer channel.",
              "_meta": {"toolBlock": "avatar"}, "inputSchema": {"type": "object"}} for i in range(19)]
    page = search_external_tools("mixer channel", items, {})
    seen = []
    while True:
        for row in page["matches"]:
            seen.extend(row["loadCall"]["arguments"]["toolNames"])
        if not page["hasMore"]:
            break
        assert page["nextCall"]["name"] == "vrcforge_list_tool_blocks"
        page = search_external_tools(items=items, displayed_tools={}, **page["nextCall"]["arguments"])
    assert sorted(seen) == sorted(item["name"] for item in items)


@pytest.mark.parametrize("modules", [["core"], ["core", "world"], ["core", "avatar"]])
def test_compiled_commands_do_not_grant_disabled_sdk_workflows(monkeypatch, modules):
    from backend.unity.udon_contract import CORE as UDON_COMMANDS
    from optimization_service import STABLE_OPTIMIZATION_APPLY_REQUEST_GATEWAY_NAMES
    from unity_mcp_tool_contract import EXPECTED_TOOL_NAMES

    gateway = composition.AGENT_GATEWAY
    monkeypatch.setattr(gateway.external_catalog, "unity_status", lambda: {
        "connected": True, "enabledModules": modules, "tools": {"vrcForgeToolNames": sorted(EXPECTED_TOOL_NAMES)}})
    avatar = {"vrcforge_atomic_reference_rename", "vrcforge_preview_atomic_reference_rename",
              "vrcforge_scan_avatar_items", "vrcforge_gesture_manager_enter_play_mode",
              "vrcforge_gesture_manager_set_parameter", "vrcforge_create_component_feature",
              "vrcforge_get_runtime_observation", "vrcforge_start_runtime_observation", "vrcforge_build_test_avatar"}
    world = set(UDON_COMMANDS) | {
        "vrcforge_get_clientsim_state", "vrcforge_get_world_runtime_state", "vrcforge_build_test_world",
    }
    sdk = {"vrcforge_build_test_readiness", "vrcforge_get_build_test_status", "vrcforge_read_vrchat_sdk_builder_alerts"}
    common = {"vrcforge_inspect_outfit_package", "vrcforge_plan_outfit_import", "vrcforge_import_outfit_package",
              "vrcforge_optimization_material_slot_audit", "vrcforge_optimization_texture_vram_audit",
              "vrcforge_get_gameobject", "vrcforge_add_component", "vrcforge_create_gameobject",
              "vrcforge_scene_save", "vrcforge_save_new_scene", "vrcforge_scan_materials",
              "vrcforge_list_execution_targets", "vrcforge_physics_query", "vrcforge_set_gameobject_layer",
              "vrcforge_set_material_shader", "vrcforge_capture_screenshot", "vrcforge_capture_multi_screenshot"}
    internal = {t.runtime_name for t in composition.RUNTIME_CATALOG.read_tools("execution").visible_tools}
    external = {t["name"] for t in gateway.build_external_mcp_tools("execution", ["*"])}
    for names in (internal, external):
        assert common <= names
        assert names & avatar == (avatar if "avatar" in modules else set())
        assert names & world == (world if "world" in modules else set())
        assert names & sdk == (sdk if set(modules) & {"avatar", "world"} else set())
    requests = set(STABLE_OPTIMIZATION_APPLY_REQUEST_GATEWAY_NAMES)
    assert internal & requests == (requests if "avatar" in modules else set())
    assert not external & requests  # these are internal approval request tools


def test_world_can_find_generic_import_by_package_and_use(monkeypatch):
    from backend.tools.project_visibility import project_visibility
    from backend.unity.core_inventory import required_tool_names

    modules = ["core", "world"]
    status = {"connected": True, "enabledModules": modules,
              "tools": {"vrcForgeToolNames": sorted(required_tool_names(modules))}}
    assert project_visibility(status)("vrcforge_import_wardrobe_texture")
    gateway = composition.AGENT_GATEWAY
    monkeypatch.setattr(gateway.external_catalog, "unity_status", lambda: status)
    internal = composition.create_runtime_planner_catalog().read("execution", project_context_active=True).visible_tools
    external = gateway.build_external_mcp_tools("execution", ["*"])
    for query in ("import unitypackage", "import furniture unitypackage", "import scene asset package"):
        assert "unity_import_outfit_package" in search_tool_leaves(query, internal, {})["matches"][0]["toolNames"]
        assert "vrcforge_import_outfit_package" in search_external_tools(query, external, {})["matches"][0]["toolNames"]
