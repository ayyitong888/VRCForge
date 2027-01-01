"""Replay the overlong discovery query without losing read-tool boundaries."""
from backend.agent import responses as planner_responses
import pytest

from agent_task_loop import AgentTaskLoop
from agent_tool_result_contract import normalize_agent_tool_result
from backend.host import composition
from backend.tools.contracts import PlannerCatalogSnapshot, PlannerTool
from backend.tools.schemas import planner_tool_input_schema, validate_planner_tool_arguments
from tests.test_native_runtime_gateway import call
from tool_discovery_search import search_tool_leaves


QUERY = (
    "read only inspect current Unity execution identity loaded avatar scan materials "
    "exact material name semantic properties dissolve readiness without texture dependencies"
)


def _tools():
    return (
        PlannerTool("unity_scan_materials", "Read avatar materials and their semantic properties.",
                    "read", runtime_name="vrcforge_scan_materials",
                    block="appearance/materials_shaders", write=False),
        PlannerTool("unity_avatar_upload_readiness", "Inspect avatar upload readiness.",
                    "read", runtime_name="vrcforge_avatar_upload_readiness",
                    block="diagnostics_build/build_runtime", write=False),
    )


def test_actual_overlong_query_searches_leading_whole_keywords_and_marks_truncation():
    assert len(QUERY) == 167
    result = search_tool_leaves(QUERY, _tools(), {})
    assert result["ok"] and result["status"] == "ok"
    assert result["query"] == QUERY.rsplit(" ", 1)[0]
    assert result["queryTruncated"] is True
    assert result["queryLimit"] == 160
    assert result["originalQueryChars"] == 167
    assert result["effectiveQueryChars"] == len(result["query"]) <= 160
    assert result["matches"][0]["toolNames"] == ["unity_scan_materials"]


def test_ranked_search_offers_more_candidates_without_an_unread_page():
    tools = tuple(
        PlannerTool(f"inspect_material_{i}", "Inspect material properties.", "read",
                    runtime_name=f"vrcforge_inspect_material_{i}", block=f"material/catalogue_{i}", write=False)
        for i in range(12)
    )
    result = search_tool_leaves("inspect material", tools, {})
    assert result["ok"] is True
    assert result["status"] == "truncated"
    assert len(result["matches"]) == 8
    tool = "vrcforge_load_internal_tool_block"
    outcome = normalize_agent_tool_result(result, write=False, tool_name=tool)
    loop = AgentTaskLoop("Report the available tools")
    loop.record_action(kind="skill", tool=tool, arguments={"query": "inspect material", "tools": []},
                       raw_result=result, outcome=outcome)
    assert loop.unfinished_pagination_info() is None
    assert outcome["truncated"] is True
    assert "nextCall" in outcome["next"]["instruction"]
    assert "Continue reading" not in outcome["next"]["instruction"]


def test_native_admission_accepts_overlong_query_before_search_normalization():
    schema = planner_tool_input_schema("vrcforge_load_internal_tool_block")
    assert "160" in schema["properties"]["query"]["description"]
    args = {"query": QUERY, "tools": []}
    assert validate_planner_tool_arguments(schema, args)["ok"]
    loader = PlannerTool("load_internal_tool_block", "Load a tool leaf.", "read",
                         runtime_name="vrcforge_load_internal_tool_block", input_schema=schema, effect="session")
    action, error = planner_responses.native_action_payload(
        call("actual-overlong-search", "load_internal_tool_block", args), (loader,)
    )
    assert error is None
    assert action["skill_params"] == args
    assert not validate_planner_tool_arguments(schema, {"query": QUERY, "tools": "invalid"})["ok"]


def test_host_overlong_search_remains_read_only_and_returns_original_result_metadata(monkeypatch):
    snapshot = PlannerCatalogSnapshot(visible_tools=_tools(), routable_tools=_tools())

    class Catalog:
        def read(self, *args, **kwargs):
            return snapshot

    monkeypatch.setattr(composition.INTERNAL_TOOL_BLOCKS, "catalog", Catalog())
    session = "overlong-discovery-read-only"
    state = composition.AGENT_GATEWAY.runtime_sessions
    before = state.internal_tool_selections(session)
    result = composition.INTERNAL_TOOL_BLOCKS.load({
        "sessionId": session, "query": QUERY, "tools": [],
        "projectContextActive": True, "exposureLayer": "planning",
    })
    assert result["ok"] and result["queryTruncated"]
    assert result["matches"][0]["loadCall"] == {
        "block": "appearance/materials_shaders", "tools": ["unity_scan_materials"]
    }
    assert state.internal_tool_selections(session) == before


def test_oversized_first_keyword_falls_back_without_splitting_or_loading():
    result = search_tool_leaves("x" * 161 + " scan materials", _tools(), {})
    assert result["ok"] and result["status"] == "empty"
    assert result["query"] == ""
    assert result["queryTruncated"]
    assert result["matches"] == [] and result["fallbackCall"] == {"tools": []}


def test_exact_limit_does_not_truncate_valid_keywords():
    query = "scan materials " + "x" * 145
    assert len(query) == 160
    result = search_tool_leaves(query, _tools(), {})
    assert result["query"] == query
    assert not result.get("queryTruncated", False)


@pytest.mark.parametrize("args", [
    {"query": QUERY, "tools": [], "block": "appearance"},
    {"query": QUERY, "tools": ["unity_scan_materials"]},
    {"query": QUERY, "tools": [], "allTools": True},
    {"query": "   ", "tools": []},
])
def test_truncation_does_not_admit_mixed_navigation_or_empty_queries(args):
    result = composition.INTERNAL_TOOL_BLOCKS.load(args)
    assert result["ok"] is False
    assert result["mutationStarted"] is False


def test_independent_search_results_keep_order_and_page_each_query(tmp_path, monkeypatch):
    import json
    from tests.app_turn_fixture import bind_tool_blocks
    from tests.test_native_runtime_gateway import finish, run, setup_gateway
    from tests.test_runtime_planner_service import FakeCatalog

    name = "vrcforge_load_internal_tool_block"
    loader = PlannerTool("load_internal_tool_block", "Search.", "read", runtime_name=name,
                         input_schema=planner_tool_input_schema(name), effect="session")
    tools = (loader, *_tools(), *(PlannerTool(
        f"inspect_meter_{i}", "Inspect meter.", "read", runtime_name=f"vrcforge_inspect_meter_{i}",
        block="behavior/animator_clips_bindings", write=False,
    ) for i in range(11)))
    gateway, model, _ = setup_gateway(tmp_path, [])
    gateway.register_tool(name, "When to use: search. When NOT to use: write.", "read/debug",
                          composition.INTERNAL_TOOL_BLOCKS.load, effect="session")
    gateway.turns._runtime_planner._catalog = FakeCatalog(
        planning=PlannerCatalogSnapshot(visible_tools=tools, routable_tools=tools))
    bind_tool_blocks(monkeypatch, composition, gateway)
    queries = ["inspect meter 缺词", "zzzzunmatched", QUERY, "inspect meter 缺词"]
    args = {"queries": queries, "tools": [], "source": "native"}

    def observation(request, call_id):
        message = next(m for m in request["messages"] if m.get("tool_call_id") == call_id)
        return json.loads(message["content"])["observations"][0]

    def continue_last(request):
        last = observation(request, "search")["toolSearch"]["results"][-1]
        return call("tail", loader.name, last["nextCall"])

    model.replies = iter([call("search", loader.name, args), continue_last, finish])
    run(gateway, tmp_path)
    receipt = observation(model.requests[1], "search")
    first, empty, clipped, last = receipt["toolSearch"]["results"]
    assert first == last and first["status"] == "truncated"
    assert first["matchedTerms"] == ["inspect", "meter"] and first["unmatchedTerms"] == ["缺词"]
    assert first["matches"][0]["matchedTermsByTool"] == {
        name: ["inspect", "meter"] for name in first["matches"][0]["toolNames"]
    }
    assert empty["matchedTerms"] == [] and empty["unmatchedTerms"] == ["zzzzunmatched"]
    assert "dependencies" not in clipped["unmatchedTerms"]
    assert empty["status"] == "empty" and empty["matches"] == [] and not empty["hasMore"]
    assert clipped["queryTruncated"] and clipped["matches"][0]["toolNames"] == ["unity_scan_materials"]
    assert "companionScope" not in clipped["matches"][0]
    assert last["nextCall"] == {"query": queries[-1], "source": "native", "cursor": 8, "tools": []}
    tail = observation(model.requests[2], "tail")["toolSearch"]
    assert len(tail["matches"][0]["toolNames"]) == 3 and not tail["hasMore"]
    assert tail["matchedTerms"] == first["matchedTerms"] and tail["unmatchedTerms"] == first["unmatchedTerms"]
    assert not gateway.runtime_sessions.internal_tool_selections("native-session")
    assert "loadedToolDefinitions" not in receipt


@pytest.mark.parametrize("extra", [
    {"queries": []}, {"queries": ["  "]}, {"queries": "scan"}, {"query": "scan"},
    {"cursor": 8}, {"tools": ["unity_scan_materials"]}, {"block": "appearance"}, {"allTools": True},
])
def test_multiple_searches_do_not_fall_through_to_navigation_or_loading(extra):
    result = composition.INTERNAL_TOOL_BLOCKS.load({"tools": [], "queries": ["inspect material"], **extra})
    assert not result["ok"] and not result["mutationStarted"]
