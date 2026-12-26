import json
import threading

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


@pytest.mark.parametrize("failure", ["summary", "cancel", "unload", "history", "save"])
def test_compact_preserves_live_selection_on_failure(tmp_path, failure, monkeypatch):
    state, planner, _, turn, compactor = prepare(tmp_path)
    original = state.internal_tool_selections("s")
    def race():
        if failure == "unload":
            state.unload_internal_tool_block("s", "second")
            original.pop("second")
        elif failure == "history":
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


@pytest.mark.parametrize("race", [False, True])
def test_planner_first_response_can_call_without_reload_or_stale_selection(tmp_path, monkeypatch, race):
    state, planner, model, turn, compactor = prepare(tmp_path)
    if race:
        compactor.hook = lambda: state.unload_internal_tool_block("s", "first")

    def respond(request):
        model.requests.append(request)
        return PlannerModelResult("", finish_reason="tool_calls", assistant_message={
            "role": "assistant", "content": None, "tool_calls": [{
                "id": "after", "type": "function", "function": {"name": "call_tool",
                "arguments": json.dumps({"tool": "inspect", "arguments": {"path": "asset"}})}}]})

    monkeypatch.setattr(model, "plan_native", respond)
    with planner.turn_scope.bind({}):
        result = planner.plan_agent_turn("Continue checking", {
            "_internalToolBlocks": sorted(state.internal_tool_blocks("s")),
            "_internalToolSelections": state.internal_tool_selections("s"),
        }, {}, native_turn=turn, exposure_layer="execution")
    if race:
        assert not model.requests and result["contextCompaction"]["failureClass"] == "selection_changed"
    else:
        assert turn.compaction["applied"] and len(model.requests) == 1
        assert "inspect" in retained_tool_definitions(model.requests[0]["messages"])
        assert result["skillTool"] == "inspect" and result["skillParams"] == {"path": "asset"}
