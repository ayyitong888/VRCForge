import json
import threading
from dataclasses import replace

import pytest

from agent_native_history_store import NativeHistoryStore
from agent_runtime_native_turn import NativeRuntimeTurn
from agent_runtime_session_state import AgentRuntimeSessionState, AgentRuntimeSessionStatePorts, NATIVE_RUNTIME_STATE_PREFIX
from backend.agent.contracts import PlannerModelResult
from backend.context.native import build_native_plan_request, retained_tool_definitions
from backend.context.selection import model_tool_payload
from backend.tools.contracts import PlannerCatalogSnapshot, PlannerTool
from tests.test_native_context_compaction import Compactor, fixture


class Catalog:
    description = "Modify"

    def read(self, layer, **kwargs):
        tools = [
            PlannerTool(name, "Read " + name, "read", name, block=block, write=False,
                        input_schema={"type": "object", "properties": {"path": {"type": "string"}}})
            for name, block in (("inspect", "first"), ("unused", "first"), ("measure", "second"), ("base", "core"))
        ]
        if layer == "execution":
            tools.append(PlannerTool("change", self.description, "write", "change", block="second", write=True,
                                     input_schema={"type": "object"}))
        return PlannerCatalogSnapshot(visible_tools=tuple(tools))


def test_unload_before_first_explicit_load_excludes_the_block_until_reload(tmp_path):
    state, _, _, _ = fixture(Compactor(), prior=False, catalog=Catalog(), store=NativeHistoryStore(tmp_path))
    assert state.internal_tool_blocks("s") == {"core"}
    state.unload_internal_tool_block("s", "first")
    assert state.unloaded_tool_blocks("s") == ("first",)
    state.load_internal_tool_selections("s", {"first": ["inspect"]})
    assert not state.unloaded_tool_blocks("s")


def prepare(tmp_path, catalog=None):
    compactor = Compactor()
    state, planner, model, turn = fixture(compactor, catalog=catalog or Catalog(), store=NativeHistoryStore(tmp_path),
                                           limit=40000, old_context_repeats=15000)
    state.load_internal_tool_selections("s", {"first": ["inspect", "unused"], "second": ["measure", "change"]})
    for i, name in enumerate(("inspect", "measure", "change", "unused", "inspect", "measure", "change", "unused", "base")):
        wrapper = {"inspect": "call_tool", "change": "vrcforge_runtime_action"}.get(name, name)
        args = {"tool": name, "arguments": {}} if wrapper != name else {}
        if name == "change":
            args["action"] = "correct"
        state.append_native_assistant("s", binding="b", message={
            "role": "assistant", "content": None, "tool_calls": [{
                "id": str(i), "type": "function", "function": {"name": wrapper, "arguments": json.dumps(args)}}]})
        status = "not_executed" if name == "unused" and i == 7 else "ok"
        state.settle_native_call("s", binding="b", call_id=str(i), content=json.dumps({"status": status}))
    return state, planner, model, turn, compactor


def project(state, planner, turn, layer="execution", **observe):
    return build_native_plan_request(planner.projection, turn.messages(),
        observe={**observe, "internalToolSelections": state.internal_tool_selections("s")},
        exposure_layer=layer, project_context_active=True, project_path="",
        internal_tool_blocks=state.internal_tool_blocks("s"), global_instructions="", project_instructions="")


def compact(state, planner, turn, layer="execution", **observe):
    request, tools = project(state, planner, turn, layer, **observe)
    with planner.turn_scope.bind({}):
        response, guard = planner.native_compaction.compact(request, turn, selected_tools=tools)
    return response, tools, guard


def test_compact_restores_only_used_tools_before_first_dispatch_and_restart(tmp_path):
    state, planner, _, turn, compactor = prepare(tmp_path)
    response, tools, guard = compact(state, planner, turn)
    assert turn.compaction["applied"]
    expected = {"first": ["inspect"], "second": ["change", "measure"]}
    assert state.internal_tool_selections("s") == expected
    assert guard["beforeTokens"] == turn.compaction["afterTokens"]
    state = AgentRuntimeSessionState(AgentRuntimeSessionStatePorts(threading.RLock(), NativeHistoryStore(tmp_path)))
    turn = NativeRuntimeTurn(state, planner.projection.observe_result, "s", "current", "b",
                             "Continue checking", [], None, None, None)
    assert state.internal_tool_selections("s") == expected
    assert retained_tool_definitions(turn.messages()) == retained_tool_definitions(response["messages"])
    for request in (response, project(state, planner, turn)[0]):
        defs = retained_tool_definitions(request["messages"])
        assert set(defs) == {"inspect", "measure", "change"}
        assert defs["inspect"]["parameters"]["properties"]["path"]["type"] == "string"
        assert sum('"loadedToolDefinitions"' in str(m.get("content")) for m in request["messages"]) == 1
        assert "unused" not in request["_requestMetadata"]["toolMetadata"]
        runtime = json.loads(request["messages"][-1]["content"][len(NATIVE_RUNTIME_STATE_PREFIX):])
        assert set(runtime["loadedToolBlocks"]) == {"core", "first", "second"}
        assert "unused" not in runtime["availableToolNames"] and set(defs) <= set(runtime["availableToolNames"])
    action, error = model_tool_payload("call_tool", {"tool": "inspect", "arguments": {"path": "a"}}, tools)
    assert action and not error
    assert not model_tool_payload("call_tool", {"tool": "unused", "arguments": {}}, tools)[0]
    assert "loadedToolDefinitions" not in str(compactor.calls[0][0])
    state.unload_internal_tool_block("s", "first")
    assert "inspect" not in retained_tool_definitions(project(state, planner, turn)[0]["messages"])


@pytest.mark.parametrize("child", [True, False])
def test_compact_never_promotes_hidden_writes(tmp_path, child):
    state, planner, _, turn, _ = prepare(tmp_path)
    state.unload_internal_tool_block("s", "first")
    response, tools, _ = compact(state, planner, turn, "execution" if child else "planning", childReadOnly=child)
    assert turn.compaction["applied"]
    assert not {"inspect", "change"} & {t.name for t in tools}
    assert "change" not in response["_requestMetadata"]["toolMetadata"]
    for message in response["messages"]:
        if "activatedToolDefinitions" in str(message.get("content")):
            payload = json.loads(message["content"].split(": ", 1)[1])
            assert {d["name"] for d in payload["activatedToolDefinitions"]} <= {t.name for t in tools}
    assert state.internal_tool_selections("s") == ({} if child else {"second": ["measure"]})
    assert "change" not in {t.name for t in project(state, planner, turn)[1]}


@pytest.mark.parametrize("failure", ["summary", "cancel", "history", "both", "save"])
def test_compact_preserves_live_selection_on_failure(tmp_path, failure, monkeypatch):
    state, planner, _, turn, compactor = prepare(tmp_path)
    original = state.internal_tool_selections("s")
    def race():
        if failure == "both":
            state.unload_internal_tool_block("s", "second")
            original.pop("second")
        if failure in {"history", "both"}:
            state.append_native_user("s", binding="b", message="new instruction")
        elif failure == "cancel":
            monkeypatch.setattr(turn, "cancelled", lambda: True)
        elif failure == "save":
            def fail(*args):
                raise OSError("storage unavailable")
            monkeypatch.setattr(state._ports.native_history_store, "save", fail)
    compactor.hook = race
    if failure == "summary":
        compactor.summary = ""
    compact(state, planner, turn)
    assert not turn.compaction["applied"]
    if failure in {"history", "both"}:
        assert turn.messages()[-1]["content"] == "new instruction"
        assert turn.compaction["failureClass"] == "snapshot_changed"
    assert state.internal_tool_selections("s") == original
    assert NativeHistoryStore(tmp_path).load("s", "b")["selections"] == original


def test_oversized_definition_does_not_displace_other_tools_or_the_summary(tmp_path):
    catalog = Catalog()
    catalog.description = "large schema " * 16000
    state, planner, _, turn, _ = prepare(tmp_path, catalog)
    response, tools, guard = compact(state, planner, turn)
    assert turn.compaction["applied"] and guard["beforeTokens"] < guard["triggerTokens"]
    assert set(retained_tool_definitions(response["messages"])) == {"inspect", "measure"}
    assert "change" not in {t.name for t in tools}


@pytest.mark.parametrize("race", ["none", "load", "unload", "swap", "late", "revoke", "oversized"])
def test_planner_first_response_can_call_without_reload_or_stale_selection(tmp_path, monkeypatch, race):
    class LiveCatalog(Catalog):
        revoked = False

        def read(self, layer, **kwargs):
            view = super().read("planning" if self.revoked else layer, **kwargs)
            fresh = PlannerTool("fresh", "Read " * (60000 if race == "oversized" else 1),
                                "read", "fresh", block="third", write=False, input_schema={"type": "object"})
            return PlannerCatalogSnapshot(visible_tools=(*view.visible_tools, fresh))

    catalog = LiveCatalog()
    state, planner, model, turn, compactor = prepare(tmp_path, catalog)
    added = race in {"load", "swap", "oversized"}
    removed = race in {"unload", "swap", "late"}

    def change_selection():
        if added:
            state.load_internal_tool_selections("s", {"third": ["fresh"]})
        if removed:
            state.unload_internal_tool_block("s", "first")
        if race == "revoke":
            catalog.revoked = True

    if race == "late":
        commit = turn.replace_compacted_history

        def interleave(*args, **kwargs):
            if "first" in state.internal_tool_selections("s"):
                change_selection()
            else:
                monkeypatch.setattr(turn, "replace_compacted_history", commit)
                state.load_internal_tool_selections("s", {"third": ["fresh"]})
            commit(*args, **kwargs)

        monkeypatch.setattr(turn, "replace_compacted_history", interleave)
    else:
        compactor.hook = change_selection
    target = "fresh" if race in {"load", "swap", "late"} else "measure" if removed else "inspect"

    def respond(request):
        model.requests.append(request)
        return PlannerModelResult("", finish_reason="tool_calls", assistant_message={
            "role": "assistant", "content": None, "tool_calls": [{
                "id": "after", "type": "function", "function": {"name": "call_tool",
                "arguments": json.dumps({"tool": target, "arguments": {"path": "asset"}})}}]})

    monkeypatch.setattr(model, "plan_native", respond)
    with planner.turn_scope.bind({}):
        planner.begin_catalog_dispatch("execution", True, queued=False)
        result = planner.plan_agent_turn("Continue checking", {
            "_internalToolBlocks": sorted(state.internal_tool_blocks("s")),
            "_internalToolSelections": state.internal_tool_selections("s"),
        }, {}, native_turn=turn, exposure_layer="execution")
    assert turn.compaction["applied"] and len(compactor.calls) == len(model.requests) == 1
    assert turn.compaction["afterTokens"] < turn.compaction["triggerTokens"]
    expected = {"measure", "change", "inspect"}
    if removed:
        expected.remove("inspect")
    if catalog.revoked:
        expected.remove("change")
    if race in {"load", "swap", "late"}:
        expected.add("fresh")
    request = model.requests[0]
    assert set(retained_tool_definitions(request["messages"])) == expected
    runtime = json.loads(request["messages"][-1]["content"][len(NATIVE_RUNTIME_STATE_PREFIX):])
    names = {"measure", "change", "inspect", "fresh", "unused"}
    assert set(runtime["availableToolNames"]) & names == expected
    assert set(request["_requestMetadata"]["toolMetadata"]) & names == expected
    assert result["skillTool"] == target and result["skillParams"] == {"path": "asset"}
    saved = NativeHistoryStore(tmp_path).load("s", "b")["selections"]
    assert saved == state.internal_tool_selections("s")
    assert {name for group in saved.values() for name in group} == expected | ({"fresh"} if added else set())


@pytest.mark.parametrize("shadow_after_summary", [False, True])
def test_compaction_resolves_aliases_against_the_refreshed_dispatch_catalog(tmp_path, shadow_after_summary):
    class LiveCatalog(Catalog):
        shadow = False

        def read(self, layer, **kwargs):
            base = super().read(layer, **kwargs)
            tools = [replace(tool, runtime_name="registered_read") if tool.name == "unused" else tool
                     for tool in base.visible_tools]
            if self.shadow:
                # A visible owner in an unselected block still makes the alias ambiguous.
                tools.append(PlannerTool("other", "Read", "read", "registered_read", block="third", write=False))
            return replace(base, visible_tools=tuple(tools))

    catalog = LiveCatalog()
    state, planner, model, turn, compactor = prepare(tmp_path, catalog)
    # prepare() has one executed "unused" read. This alias is its second use.
    state.append_native_assistant("s", binding="b", message={
        "role": "assistant", "content": None, "tool_calls": [{
            "id": "alias", "type": "function", "function": {"name": "call_tool",
            "arguments": json.dumps({"tool": "registered_read", "arguments": {}})}}]})
    state.settle_native_call("s", binding="b", call_id="alias", content='{"status":"ok"}')
    compactor.hook = lambda: setattr(catalog, "shadow", shadow_after_summary)
    with planner.turn_scope.bind({}):
        planner.begin_catalog_dispatch("execution", True, queued=False)
        planner.plan_agent_turn("Continue checking", {
            "_internalToolBlocks": sorted(state.internal_tool_blocks("s")),
            "_internalToolSelections": state.internal_tool_selections("s"),
        }, {}, native_turn=turn, exposure_layer="execution")
    assert turn.compaction["applied"]
    expected = ["inspect"] if shadow_after_summary else ["inspect", "unused"]
    assert state.internal_tool_selections("s")["first"] == expected
    assert ("unused" in retained_tool_definitions(model.requests[0]["messages"])) is not shadow_after_summary


def test_manual_compaction_uses_new_selection_and_current_planning_catalog(tmp_path):
    from types import SimpleNamespace

    state, planner, _, _, compactor = prepare(tmp_path)
    state.unload_internal_tool_block("s", "first")
    compactor.hook = lambda: state.load_internal_tool_selections("s", {"first": ["unused"]})
    with planner.turn_scope.bind({}):
        result = planner.native_compaction.compact_session(
            "s", "", binding="b", state=state, projection=planner.projection,
            progress=SimpleNamespace(model_context=lambda *_: {"activeTodo": []}),
            global_instructions=None, trigger="manual", phase="pre_turn", record_provider_usage=None,
        )
    assert result["ok"] and len(compactor.calls) == 1
    assert state.internal_tool_selections("s") == {"first": ["unused"], "second": ["measure"]}
    saved = NativeHistoryStore(tmp_path).load("s", "b")
    assert set(retained_tool_definitions(saved["native"]["messages"])) == {"unused", "measure"}


@pytest.mark.parametrize("stop", [False, True])
def test_selection_churn_respects_stop_and_compaction_deadline(tmp_path, monkeypatch, stop):
    from backend.compaction.summary import RuntimePlannerCompactor

    state, planner, model, turn, compactor = prepare(tmp_path)
    commit = turn.replace_compacted_history
    if not stop:
        monkeypatch.setattr(RuntimePlannerCompactor, "_TOTAL_TIMEOUT_SECONDS", 0)

    def interleave(*args, **kwargs):
        state.unload_internal_tool_block("s", "first")
        if stop:
            monkeypatch.setattr(turn, "cancelled", lambda: True)
        commit(*args, **kwargs)

    monkeypatch.setattr(turn, "replace_compacted_history", interleave)
    with planner.turn_scope.bind({}):
        planner.plan_agent_turn("Continue checking", {
            "_internalToolBlocks": sorted(state.internal_tool_blocks("s")),
            "_internalToolSelections": state.internal_tool_selections("s"),
        }, {}, native_turn=turn, exposure_layer="execution")
    assert not turn.compaction["applied"] and not model.requests and len(compactor.calls) == 1
    assert turn.compaction["failureClass"] == ("cancelled" if stop else "selection_changed")
    assert state.internal_tool_selections("s") == {"second": ["change", "measure"]}


def test_continuous_selection_changes_stop_after_bounded_local_refits(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from backend.agent import compaction
    from backend.sessions.history_format import NativeSelectionChanged

    state, planner, model, turn, compactor = prepare(tmp_path)
    attempts, sleeps = [], []

    def conflict(*args, **kwargs):
        attempts.append(kwargs["expected_selections"])
        raise NativeSelectionChanged("selection changed during commit")

    # Let an unbounded implementation hit its deadline without spinning for five minutes.
    monkeypatch.setattr(compaction, "time", SimpleNamespace(
        monotonic=lambda: 0 if len(attempts) < 8 else 301, sleep=sleeps.append))
    monkeypatch.setattr(turn, "replace_compacted_history", conflict)
    with planner.turn_scope.bind({}):
        planner.plan_agent_turn("Continue checking", {
            "_internalToolBlocks": sorted(state.internal_tool_blocks("s")),
            "_internalToolSelections": state.internal_tool_selections("s"),
        }, {}, native_turn=turn, exposure_layer="execution")
    assert turn.compaction["failureClass"] == "selection_changed"
    assert 1 < len(attempts) <= 6 and len(sleeps) == len(attempts) - 1
    assert all(0 < delay < 0.1 for delay in sleeps)
    assert len(compactor.calls) == 1 and not model.requests


@pytest.mark.parametrize("failure", ["timeout", "empty"])
def test_failed_summary_reprojects_live_tools_before_sending_original_history(tmp_path, monkeypatch, failure):
    monkeypatch.setenv("VRCFORGE_RUNTIME_WORK_BUDGET_TOKENS", "25000")
    catalog, compactor = Catalog(), Compactor()
    state, planner, model, turn = fixture(compactor, catalog=catalog, store=NativeHistoryStore(tmp_path),
                                          limit=90000, old_context_repeats=20000)
    state.load_internal_tool_selections("s", {"first": ["inspect"], "second": ["change", "measure"]})
    for index, name in enumerate(("inspect", "change", "measure")):
        state.append_native_assistant("s", binding="b", message={
            "role": "assistant", "content": None, "tool_calls": [{
                "id": str(index), "type": "function", "function": {"name": name, "arguments": "{}"}}]})
        state.settle_native_call("s", binding="b", call_id=str(index), content='{"status":"ok"}')

    def revoke():
        state.unload_internal_tool_block("s", "first")
        monkeypatch.setattr(catalog, "read", lambda layer, **kw: Catalog().read("planning", **kw))
        if failure == "timeout":
            raise TimeoutError("summary timed out")
        compactor.summary = ""

    compactor.hook = revoke
    with planner.turn_scope.bind({}):
        planner.begin_catalog_dispatch("execution", True, queued=False)
        planner.plan_agent_turn("Continue checking", {
            "_internalToolBlocks": sorted(state.internal_tool_blocks("s")),
            "_internalToolSelections": state.internal_tool_selections("s"),
        }, {}, native_turn=turn, exposure_layer="execution")
    assert not turn.compaction["applied"] and len(compactor.calls) == len(model.requests) == 1
    request = model.requests[0]
    assert set(retained_tool_definitions(request["messages"])) == {"measure"}
    assert not {"inspect", "change"} & set(request["_requestMetadata"]["toolMetadata"])
    runtime = json.loads(request["messages"][-1]["content"][len(NATIVE_RUNTIME_STATE_PREFIX):])
    assert set(runtime["availableToolNames"]) == {"measure", "base"}
    assert any(str(m.get("content")).startswith("old context ") for m in request["messages"])


def test_new_load_is_retained_once_before_first_use(tmp_path):
    state, planner, _, turn, _ = prepare(tmp_path)
    definition = retained_tool_definitions(project(state, planner, turn)[0]["messages"])["unused"]
    state.append_native_assistant("s", binding="b", message={
        "role": "assistant", "content": None, "tool_calls": [{
            "id": "latest", "type": "function", "function": {
                "name": "load_internal_tool_block", "arguments": json.dumps({"tools": ["unused"]})}}]})
    state.settle_native_call("s", binding="b", call_id="latest", content=json.dumps({
        "observations": [{"loadedToolDefinitions": [definition]}]}))
    response, tools, _ = compact(state, planner, turn)
    assert turn.compaction["applied"]
    assert retained_tool_definitions(response["messages"])["unused"] == definition
    assert model_tool_payload("call_tool", {"tool": "unused", "arguments": {}}, tools)[0]
    with planner.turn_scope.bind({}):
        second, _ = planner.native_compaction.compact(response, turn, selected_tools=tools, force=True)
    assert turn.compaction["applied"]
    assert "unused" not in retained_tool_definitions(second["messages"])


@pytest.mark.parametrize("oversized", [False, True])
def test_compaction_keeps_live_directory_route_even_when_preview_definition_does_not_fit(tmp_path, oversized):
    leaf = "behavior/animator_clips_bindings"
    preview = PlannerTool("inspect_clip", "Inspect changes.", "read", "registered_preview",
                          block=leaf, write=False, preview_for="edit_clip", input_schema={"type": "object"})
    writer = PlannerTool("edit_clip", "Edit. " * (50000 if oversized else 1), "write", "registered_apply",
                         block=leaf, write=True, input_schema={"type": "object"})

    class LiveCatalog:
        def read(self, layer, **kwargs):
            return PlannerCatalogSnapshot(visible_tools=(preview, writer) if layer == "execution" else (preview,))

    state, planner, _, turn = fixture(Compactor(), catalog=LiveCatalog(), store=NativeHistoryStore(tmp_path),
                                     limit=40000, old_context_repeats=15000)
    state.load_internal_tool_selections("s", {leaf: ["edit_clip"]})
    state.append_native_assistant("s", binding="b", message={
        "role": "assistant", "content": None, "tool_calls": [{
            "id": "preview", "type": "function", "function": {"name": "call_tool",
            "arguments": json.dumps({"tool": "edit_clip", "arguments": {"mode": "preview"}})}}]})
    state.settle_native_call("s", binding="b", call_id="preview", content='{"status":"ok"}')
    response, tools, _ = compact(state, planner, turn)
    assert turn.compaction["applied"]
    assert "edit_clip" in response["_requestMetadata"]["toolMetadata"]
    assert ("edit_clip" in retained_tool_definitions(response["messages"])) is not oversized
    args = {"tool": "edit_clip", "arguments": {"mode": "apply"}}
    for live in (tools, project(state, planner, turn)[1]):
        payload, error = model_tool_payload("call_tool", args, live)
        assert not error and payload["action"] == "write"
    for kwargs in ({"layer": "planning"}, {"skillPolicy": {"disallowedTools": ["registered_apply"]}},
                   {"unloadedToolBlocks": [leaf]}, {"childReadOnly": True}):
        restricted = project(state, planner, turn, **kwargs)[1]
        assert model_tool_payload("call_tool", args, restricted)[0] is None
