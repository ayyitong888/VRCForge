"""Cross-block loader rejections must report the authoritative owner block."""
from agent_task_loop import AgentTaskLoop
from backend.context.native import build_native_plan_request
from backend.tools import scoped_catalog
from backend.host import composition
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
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
