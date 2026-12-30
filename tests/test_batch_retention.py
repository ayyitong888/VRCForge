"""Native history must retain the same authorized definitions across dispatch forms."""

import json
import threading
from dataclasses import replace

import pytest

from agent_native_history_store import NativeHistoryStore
from agent_runtime_native_turn import NativeRuntimeTurn
from agent_runtime_session_state import AgentRuntimeSessionState, AgentRuntimeSessionStatePorts
from backend.compaction.tool_retention import fit_tools
from backend.context.native import retained_tool_definitions
from tests.test_call_batch_exposure import LEAF, LIVE, PREVIEW, READ, WRITE, decode
from tests.test_native_compaction_tools import Catalog, compact, project
from tests.test_native_context_compaction import Compactor, fixture


def calls(key, steps, *, batch=True, rows=None, skipped=()):
    requests, receipts = [], []

    def emit(identity, name, args, result):
        requests.append({"id": identity, "type": "function",
                         "function": {"name": name, "arguments": json.dumps(args)}})
        receipts.append({"role": "tool", "tool_call_id": identity, "content": json.dumps(result)})

    if rows is None:
        rows = [{"stepId": str(i), "outcome": {"status": "ok"}} for i in range(1, len(steps) + 1)]
    if batch:
        emit(key, "call_batch", {"steps": steps},
             {"batch": {"count": len(steps), "notExecuted": list(skipped)}, "observations": rows})
    else:
        for i, (step, row) in enumerate(zip(steps, rows, strict=True)):
            emit(f"{key}-{i}", "call_tool", step,
                 {"observations": [{k: v for k, v in row.items() if k != "stepId"}]})
    return [{"role": "assistant", "content": None, "tool_calls": requests}, *receipts]


READS = [{"tool": name, "arguments": {}} for name in ("inspect", "measure")]
SELECTED = {"first": ["inspect"], "second": ["measure"]}


def inventory(catalog=None, selected=SELECTED):
    state, planner, _, turn = fixture(Compactor(), prior=False, catalog=catalog or Catalog(), limit=40000)
    state.load_internal_tool_selections("s", selected)
    return project(state, planner, turn)


def fit(request, messages, *, selected=SELECTED, remaining=10000, start=0, **options):
    candidates = {name: block for block, names in selected.items() for name in names}
    return fit_tools(request, {"messages": messages, "activeTurnStart": start},
                     candidates, remaining, **options)[0]


@pytest.mark.parametrize("directory", [[], ["inspect", "measure"]])
def test_two_replies_keep_the_same_definitions_with_or_without_batch(directory):
    request, _ = inventory()
    request.get("_diagnosticOrigin")["directoryToolNames"] = directory
    split = calls("a", READS, batch=False) + calls("b", READS, batch=False)
    grouped = calls("a", READS) + calls("b", READS)
    assert fit(request, split) == SELECTED
    assert fit(request, grouped) == SELECTED
    assert not fit(request, grouped, start=len(grouped))
    assert not fit(request, grouped, remaining=1)


def test_single_reply_does_not_count_parallel_calls_as_reuse():
    request, _ = inventory()
    assert not fit(request, calls("single", READS * 2))
    assert not fit(request, calls("single", READS * 2, batch=False))


@pytest.mark.parametrize("shape", ["split", "batch", "mixed"])
def test_tight_budget_uses_request_order_even_when_results_arrive_in_reverse(shape):
    request, _ = inventory()
    first = calls("a", READS)
    if shape == "mixed":
        message, left = calls("left", READS[:1], batch=False)
        batch, right = calls("right", READS[1:])
        message["tool_calls"].extend(batch["tool_calls"])
        reversed_reply = [message, right, left]
    elif shape == "split":
        message, left, right = calls("b", READS, batch=False)
        reversed_reply = [message, right, left]
    else:
        reversed_reply = calls("b", READS, rows=[{"stepId": "2", "status": "ok"},
                                                {"stepId": "1", "status": "ok"}])
    assert fit(request, first + calls("b", READS), remaining=175) == {"second": ["measure"]}
    assert fit(request, first + reversed_reply, remaining=175) == {"second": ["measure"]}


def test_pending_parent_only_reserves_selected_tools_while_in_flight():
    request, _ = inventory()
    messages = calls("pending", READS)[:1]
    assert not fit(request, messages)
    assert fit(request, messages, pending={"pending"}) == SELECTED
    assert fit(request, messages, pending={"pending"}, selected={"first": ["inspect"]}) == {"first": ["inspect"]}


@pytest.mark.parametrize("tail", ["not_executed", "denied", "rejected", "blocked", "execution_unknown", "failed"])
def test_skipped_or_rejected_write_does_not_disqualify_the_successful_reader(tail):
    selected = {"first": ["inspect"], "second": ["change"]}
    request, _ = inventory(selected=selected)
    steps = [READS[0], {"tool": "change", "arguments": {}}]
    rows = [{"stepId": "2", "outcome": {"status": tail}}, {"stepId": "1", "status": "ok"}]
    history = [m for key in ("a", "b") for m in calls(key, steps, rows=rows)]
    assert fit(request, history, selected=selected) == {"first": ["inspect"]}


def test_group_settlement_counts_each_writer_only_once_and_respects_not_executed():
    selected = {"first": ["inspect"], "second": ["change"]}
    request, _ = inventory(selected=selected)
    steps = [READS[0], *[{"tool": "change", "arguments": {}}] * 2]
    rows = [{"stepId": "1", "status": "ok"}, {"stepIds": ["2", "3"], "status": "done"}]
    first = calls("a", steps, rows=rows)
    assert not fit(request, first, selected=selected)
    assert fit(request, first + calls("b", steps, rows=rows), selected=selected) == selected
    skipped = calls("b", steps, rows=rows[:1], skipped=["2", "3"])
    assert fit(request, first + skipped, selected=selected) == {"first": ["inspect"]}


class AliasCatalog:
    def read(self, layer, **kwargs):
        return LIVE if layer == "execution" else replace(LIVE, visible_tools=(READ, PREVIEW))


ALIAS_SELECTION = {LEAF: ["edit", "inspect"]}
ALIAS_READ = {"tool": READ.runtime_name, "arguments": {"key": "x"}}
ALIAS_PREVIEW = {"tool": PREVIEW.runtime_name, "arguments": {"mode": "preview"}}


def test_alias_and_exact_name_in_one_reply_count_once_then_reuse_across_turn_boundary():
    request, tools = inventory(AliasCatalog(), ALIAS_SELECTION)
    request.get("_diagnosticOrigin")["directoryToolNames"] = []
    options = dict(selected=ALIAS_SELECTION, tools=tools, catalog=LIVE)
    first = calls("a", [ALIAS_READ, {**ALIAS_READ, "tool": READ.name}])
    assert not fit(request, first, **options)
    assert fit(request, first + calls("b", [ALIAS_READ]), start=len(first), **options) == {LEAF: ["inspect"]}


@pytest.mark.parametrize("batch", [False, True])
def test_in_flight_precedes_preview_and_preview_precedes_reuse_with_room_for_one(batch):
    request, tools = inventory(AliasCatalog(), ALIAS_SELECTION)
    request.get("_diagnosticOrigin")["directoryToolNames"] = []
    options = dict(selected=ALIAS_SELECTION, tools=tools, catalog=LIVE, remaining=330)
    history = calls("a", [ALIAS_READ], batch=batch) + calls("b", [ALIAS_PREVIEW, ALIAS_READ], batch=batch)
    assert fit(request, history, **options) == {LEAF: ["edit"]}
    pending = calls("c", [ALIAS_READ], batch=batch)[0]
    parent = pending["tool_calls"][0]["id"]
    assert fit(request, [*history, pending], pending={parent}, **options) == {LEAF: ["inspect"]}


def test_not_executed_overrides_success_and_wrong_mode_or_ambiguous_alias_cannot_select_a_route():
    request, tools = inventory(AliasCatalog(), ALIAS_SELECTION)
    options = dict(selected=ALIAS_SELECTION, tools=tools)
    assert not fit(request, calls("a", [ALIAS_READ], skipped=["1"]), catalog=LIVE, **options)
    for step, catalog in (
        (ALIAS_READ, replace(LIVE, visible_tools=(*LIVE.visible_tools, replace(READ, name="other")))),
        ({**ALIAS_PREVIEW, "arguments": {"mode": "apply"}}, LIVE),
    ):
        assert not decode(tools, step["tool"], step["arguments"], catalog)[0]
        messages = calls("a", [step])
        assert not fit(request, messages, catalog=catalog, **options)
        assert not fit(request, messages[:1], pending={"a"}, catalog=catalog, **options)


@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("alias", [False, True])
def test_real_dispatch_aliases_retain_canonical_schemas_after_reopen(tmp_path, batch, alias):
    state, planner, _, turn = fixture(Compactor(), catalog=AliasCatalog(), store=NativeHistoryStore(tmp_path),
                                      limit=40000, old_context_repeats=15000)
    selected = ALIAS_SELECTION
    state.load_internal_tool_selections("s", selected)
    steps = [{"tool": READ.runtime_name if alias else READ.name, "arguments": {"key": "x"}},
             {"tool": PREVIEW.runtime_name if alias else WRITE.name, "arguments": {"mode": "preview"}}]
    for key in ("a", "b"):
        message, *results = calls(key, steps, batch=batch)
        state.append_native_assistant("s", binding="b", message=message)
        for result in results:
            state.settle_native_call("s", binding="b", call_id=result["tool_call_id"], content=result["content"])
    response, tools, _ = compact(state, planner, turn)
    assert turn.compaction["applied"]
    assert state.internal_tool_selections("s") == selected
    reopened = AgentRuntimeSessionState(AgentRuntimeSessionStatePorts(threading.RLock(), NativeHistoryStore(tmp_path)))
    next_turn = NativeRuntimeTurn(reopened, planner.projection.observe_result, "s", "next", "b",
                                  "Continue checking", [], None, None, None)
    assert reopened.internal_tool_selections("s") == selected
    for request, routes in ((response, tools), project(reopened, planner, next_turn)):
        assert set(retained_tool_definitions(request["messages"])) == {"inspect", "edit"}
        for step in steps:
            assert decode(routes, step["tool"], step["arguments"])[0]
    reopened.unload_internal_tool_block("s", LEAF)
    request, routes = project(reopened, planner, next_turn, unloadedToolBlocks=[LEAF])
    assert not retained_tool_definitions(request["messages"])
    assert not decode(routes, READ.runtime_name, {"key": "x"})[0]
