"""Cross-block loader rejections must report the authoritative owner block."""
from agent_task_loop import AgentTaskLoop
from backend.context.native import build_native_plan_request
from backend.context.selection import model_tool_payload
from backend.tools import scoped_catalog
from backend.host import composition
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
import json


HIERARCHY = "avatar_structure/hierarchy_components"
MESH = "avatar_structure/mesh_shape_data"
ITEMS = "unity_scan_avatar_items"
SHAPES = "unity_scan_blendshapes"


def _execution_leaves():
    return scoped_catalog.internal_tool_block_leaves(composition.AGENT_GATEWAY.turns.runtime_planner.catalog_view.read(
        "execution", project_context_active=True
    ))


def _load(session_id, block, tools):
    return composition.INTERNAL_TOOL_BLOCKS.load({
        "sessionId": session_id,
        "block": block,
        "tools": tools,
        "exposureLayer": "execution",
        "projectContextActive": True,
    })


def test_exact_names_load_one_visible_leaf_without_a_search():
    loader = composition.INTERNAL_TOOL_BLOCKS
    params = {"sessionId": "exact-owner", "exposureLayer": "execution", "projectContextActive": True}
    names = [SHAPES, "unity_scan_blendshape_drivers"]
    try:
        result = loader.load({**params, "tools": names})
        assert result["status"] == "loaded" and result["block"] == MESH
        assert result["selectedTools"] == names
        step = {"tool": "vrcforge_load_internal_tool_block", "status": "executed", "result": result}
        observation = composition.RUNTIME_PLANNER.projection.observe_result(step, project_context_active=True)
        assert {item["name"] for item in observation["loadedToolDefinitions"]} == set(names)
        assert loader.load({**params, "tools": names})["status"] == "reused"
    finally:
        loader.sessions.discard_session(params["sessionId"])


def test_omitted_leaf_never_loads_a_partial_or_unavailable_selection():
    loader = composition.INTERNAL_TOOL_BLOCKS
    session = "no-partial-selection"
    try:
        # A mixed-owner request still fails if the role cannot see the second owner.
        token = loader.scope.allowed.set(frozenset({"vrcforge_scan_avatar_items"}))
        try:
            result = loader.load({"sessionId": session, "tools": [ITEMS, SHAPES],
                                  "exposureLayer": "planning", "projectContextActive": True})
            assert result["ok"] is False and result["mutationStarted"] is False
        finally:
            loader.scope.allowed.reset(token)
        for names in ([SHAPES, "unknown_tool"], ["unity_apply_blendshapes"]):
            result = loader.load({"sessionId": session, "tools": names,
                                  "exposureLayer": "planning", "projectContextActive": True})
            assert result["ok"] is False and result["mutationStarted"] is False
        assert loader.sessions.internal_tool_selections(session) == {}
    finally:
        loader.sessions.discard_session(session)


def test_cross_leaf_load_commits_once_and_exposes_only_canonical_definitions(monkeypatch):
    loader = composition.INTERNAL_TOOL_BLOCKS
    sessions = loader.sessions
    loop = AgentTaskLoop("Inspect avatar", session_id="cross-leaf", turn_id="turn")
    params = {"sessionId": loop.session_id, "exposureLayer": "execution", "projectContextActive": True}
    public = "vrcforge_scan_blendshapes"
    saves = []
    save = type(sessions)._save_native_selection

    def record(state, sid):
        saves.append(sid)
        save(state, sid)

    monkeypatch.setattr(type(sessions), "_save_native_selection", record)
    with _model_turn(loop):
        result = loader.load({**params, "tools": [ITEMS, public]})
        assert result["status"] == "loaded" and result["block"] == ""
        assert result["selectedBlocks"] == [HIERARCHY, MESH]
        assert result["selectedTools"] == [ITEMS, SHAPES]
        assert loader.load({**params, "tools": [ITEMS, SHAPES]})["status"] == "reused"
        assert saves == [loop.session_id]
        step = {"tool": "vrcforge_load_internal_tool_block", "status": "executed", "result": result}
        observation = composition.RUNTIME_PLANNER.projection.observe_result(step, project_context_active=True)
        definitions = observation["loadedToolDefinitions"]
        assert sorted(t["name"] for t in definitions) == sorted([ITEMS, SHAPES])
        assert all(t["description"] and t["parameters"]["properties"] for t in definitions)
        selections = sessions.internal_tool_selections(loop.session_id)
        assert selections == {HIERARCHY: [ITEMS], MESH: [SHAPES]}
        request, tools = build_native_plan_request(
            composition.RUNTIME_PLANNER.projection, [], observe={"internalToolSelections": selections},
            exposure_layer="execution", project_context_active=True, project_path="",
            internal_tool_blocks=sessions.internal_tool_blocks(loop.session_id),
            global_instructions="", project_instructions="",
        )
        available = json.loads(request["messages"][-1]["content"].split(": ", 1)[1])["availableToolNames"]
        assert {ITEMS, SHAPES} <= set(available) and public not in available
        _, rejection = model_tool_payload("call_tool", {"tool": public, "arguments": {}}, tools)
        assert rejection["issues"][0]["code"] == "tool_not_visible"
        loader.unload({**params, "block": MESH})
        assert sessions.internal_tool_selections(loop.session_id) == {HIERARCHY: [ITEMS]}
        assert loader.load({**params, "block": MESH, "tools": [public]})["selectedTools"] == [SHAPES]


def test_invalid_mixed_selection_preserves_preexisting_tools():
    loader = composition.INTERNAL_TOOL_BLOCKS
    session = "invalid-mixed"
    params = {"sessionId": session, "exposureLayer": "planning", "projectContextActive": True}
    try:
        assert loader.load({**params, "tools": [ITEMS]})["ok"]
        for extra in ("unknown_tool", "unity_apply_blendshapes", "vrcforge_apply_blendshapes",
                      "vrcforge_scan_blendshapes"):
            result = loader.load({**params, "tools": [ITEMS, SHAPES, extra]})
            assert not result["ok"] and result["mutationStarted"] is False
            assert loader.sessions.internal_tool_selections(session) == {HIERARCHY: [ITEMS]}
        assert not loader.load({**params, "block": HIERARCHY, "tools": [ITEMS, SHAPES]})["ok"]
        assert loader.sessions.internal_tool_selections(session) == {HIERARCHY: [ITEMS]}
    finally:
        loader.sessions.discard_session(session)


def test_inactive_or_ambiguous_public_name_cannot_expand_selection(monkeypatch):
    loader = composition.INTERNAL_TOOL_BLOCKS
    params = {"sessionId": "inactive-selection", "exposureLayer": "execution", "projectContextActive": True}
    catalog = loader._catalog(params)
    shape = next(t for t in catalog.visible_tools if t.name == SHAPES)
    extra = (replace(shape, name="second_projection"),
             replace(shape, name="pending", runtime_name="needs_activation", requires_user_activation=True))
    snapshot = replace(catalog, visible_tools=(*catalog.visible_tools, *extra), computer_use_model_invocable=False)
    monkeypatch.setattr(loader, "_catalog", lambda _: snapshot)
    try:
        for name in ("pending", "needs_activation", shape.runtime_name):
            result = loader.load({**params, "tools": [ITEMS, name]})
            assert not result["ok"] and result["unavailableTools"] == [name]
            assert loader.sessions.internal_tool_selections(params["sessionId"]) == {}
    finally:
        loader.sessions.discard_session(params["sessionId"])


def test_exact_name_does_not_bypass_active_skill_policy():
    loop = AgentTaskLoop("Inspect hierarchy", session_id="exact-skill-scope", turn_id="turn")
    loop.activate_skill_policy(name="inspect", allowed_tools=["vrcforge_load_internal_tool_block"],
                               disallowed_tools=["vrcforge_scan_blendshapes"])
    with _model_turn(loop):
        loader = composition.INTERNAL_TOOL_BLOCKS
        result = loader.load({"sessionId": loop.session_id, "tools": [SHAPES],
                              "exposureLayer": "execution", "projectContextActive": True})
        assert not result["ok"] and result["unavailableTools"] == [SHAPES]
        assert MESH not in loader.sessions.internal_tool_selections(loop.session_id)


@contextmanager
def _model_turn(loop, blocks=("core",)):
    sessions = composition.AGENT_GATEWAY.runtime_sessions
    request, _ = build_native_plan_request(
        composition.RUNTIME_PLANNER.projection, [], observe=loop.planner_projection(), exposure_layer="execution",
        project_context_active=True, project_path="", internal_tool_blocks=blocks,
        global_instructions="", project_instructions="",
    )
    message = request["messages"][-1]
    sessions.begin_native_turn(loop.session_id, binding="fixture", turn_id=loop.turn_id, message=loop.objective)
    try:
        sessions.append_native_runtime_state(loop.session_id, binding="fixture", message=message)
        with composition.AGENT_GATEWAY.turns.scope._bind_runtime_skill_scope(loop):
            yield json.loads(message["content"].split(": ", 1)[1])["availableToolNames"]
    finally:
        sessions.discard_session(loop.session_id)


def test_cross_block_request_reports_authoritative_owner_block_and_retry_hint():
    requested_block = "project_environment/files"
    victim = next(
        item for item in _execution_leaves()
        if item.get("name")
        and item.get("block") not in (requested_block, "core")
        and item.get("mode") == "read"
    )
    victim_name = victim["name"]
    owner_block = victim["block"]

    result = _load("loader-cross-block-guidance-regression", requested_block, [victim_name])

    assert result["ok"] is False
    assert result["status"] == "failed"
    assert result["errorCode"] == "internal_tool_selection_invalid"
    assert result["mutationStarted"] is False
    assert result["expectedBlock"] == owner_block
    assert result["nextActions"] == [
        f"Retry load_internal_tool_block with block={owner_block} and the exact requested tools."
    ]


def test_unknown_tool_reports_empty_expected_block_and_no_next_actions():
    result = _load(
        "loader-unknown-tool-guidance-regression",
        "project_environment/files",
        ["definitely_not_a_real_vrcforge_tool_name"],
    )

    assert result["ok"] is False
    assert result["status"] == "failed"
    assert result["errorCode"] == "internal_tool_selection_invalid"
    assert result["mutationStarted"] is False
    assert result["expectedBlock"] == ""
    assert "nextActions" not in result


def test_core_members_in_wrong_leaf_remain_callable_without_loading():
    names = ["find_files", "list_directory"]
    scope = composition.INTERNAL_TOOL_BLOCKS.scope
    token = scope.allowed.set(frozenset({"vrcforge_find_files"}))
    try:
        loop = AgentTaskLoop("Find files", session_id="role-core", turn_id="turn")
        with _model_turn(loop):
            result = _load(loop.session_id, "project_environment/files", names)
        assert result["ok"] is False
        assert result["alreadyAvailableTools"] == ["find_files"]
        assert result["unavailableTools"] == ["list_directory"]
        assert not result.get("loadCalls")
    finally:
        scope.allowed.reset(token)


def test_core_owner_guidance_respects_current_skill_and_unknown_turn():
    block = "project_environment/files"
    names = ["find_files", "list_directory", "read_text_file", ITEMS]
    loop = AgentTaskLoop("Find files", session_id="skill-core", turn_id="turn")
    loop.activate_skill_policy(name="search", allowed_tools=["vrcforge_load_internal_tool_block",
                                                             "vrcforge_find_files", "vrcforge_list_directory",
                                                             "vrcforge_scan_avatar_items"],
                               disallowed_tools=["vrcforge_list_directory"])
    with _model_turn(loop, ("core", HIERARCHY)) as available:
        result = _load(loop.session_id, block, names)
    assert result["alreadyAvailableTools"] == [name for name in names if name in available] == ["find_files", ITEMS]
    assert result["unavailableTools"] == ["list_directory", "read_text_file"]

    outside = _load("", block, ["find_files"])
    assert outside["expectedBlock"] == "core"
    assert not outside.get("alreadyAvailableTools")
    assert "call_tool" not in str(outside)


def test_mixed_avatar_load_returns_independently_executable_leaf_calls():
    selection = [ITEMS, SHAPES, "unknown_tool"]
    for block in (HIERARCHY, MESH):
        result = _load("", block, selection)
        assert result["ok"] is False
        assert result["expectedBlock"] == ""
        assert result["unavailableTools"] == ["unknown_tool"]
        assert result["loadCalls"] == [
            {"name": "load_internal_tool_block", "arguments": {"block": HIERARCHY, "tools": [ITEMS]}},
            {"name": "load_internal_tool_block", "arguments": {"block": MESH, "tools": [SHAPES]}},
        ]
        assert "exact requested tools" not in str(result.get("nextActions"))
        for call in result["loadCalls"]:
            assert _load("", **call["arguments"])["selectedTools"] == call["arguments"]["tools"]
        observation = composition.RUNTIME_PLANNER.projection.observe_result({
            "tool": "vrcforge_load_internal_tool_block", "status": "failed", "result": result,
        }, project_context_active=True)
        assert observation["loadCalls"] == result["loadCalls"]


def test_planning_does_not_suggest_loading_unavailable_write():
    result = composition.INTERNAL_TOOL_BLOCKS.load({
        "block": HIERARCHY, "tools": [ITEMS, SHAPES, "unity_apply_blendshapes"],
        "exposureLayer": "planning", "projectContextActive": True,
    })
    assert result["ok"] is False
    assert result["unavailableTools"] == ["unity_apply_blendshapes"]
    assert [call["arguments"]["tools"] for call in result["loadCalls"]] == [[ITEMS], [SHAPES]]


def test_overlapping_loads_report_only_their_own_selection(monkeypatch):
    sessions = composition.AGENT_GATEWAY.runtime_sessions
    monkeypatch.setattr(type(sessions), "_load_native", lambda *_: None)
    monkeypatch.setattr(type(sessions), "_save_native_selection", lambda *_: None)
    session = "parallel-cross-block-regression"
    preview = "unity_preview_blendshape_apply"
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(_load, session, leaf, names) for leaf, names in (
            (MESH, [SHAPES]), (MESH, [SHAPES, preview]), (HIERARCHY, [ITEMS]),
        )]
    assert [f.result()["selectedTools"] for f in futures] == [[SHAPES], [SHAPES, preview], [ITEMS]]
    assert sessions.internal_tool_selections(session) == {
        MESH: sorted([SHAPES, preview]), HIERARCHY: [ITEMS],
    }


def test_editor_script_guidance_only_names_steps_every_unity_project_has():
    from backend.context.instructions import build_runtime_scope_instruction
    from backend.unity.core_inventory import required_tool_names

    for orchestrator in (False, True):
        guidance = build_runtime_scope_instruction(True, orchestrator=orchestrator)
        assert "MenuItem" not in guidance
        assert "installed user tools" in guidance
        assert "Write source when explicitly requested" in guidance
    assert "Editor script" not in build_runtime_scope_instruction(False)
    for modules in (["core"], ["core", "avatar"], ["core", "world"]):
        assert {"vrc_refresh_asset_database", "vrc_get_compile_errors", "vrc_inspect_editor_capabilities",
                "vrc_execute_unity_editor_menu"} <= set(required_tool_names(modules))
