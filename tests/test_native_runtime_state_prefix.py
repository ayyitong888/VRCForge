"""Exercise the real session owner/planner/Responses projection, without a provider."""
from copy import deepcopy
import json
import os
from pathlib import Path

import pytest

from agent_native_history_store import NativeHistoryStore
from agent_runtime_native_turn import NativeRuntimeTurn
from responses_native_protocol import build_responses_input, parse_native_response
from tests.test_native_context_compaction import Compactor, fixture, plan


def wire(request):
    return build_responses_input([
        {"role": "system", "content": request["instructions"]}, *request["messages"],
    ])


@pytest.mark.parametrize("legacy_duplicate", [False, True])
def test_dispatch_keeps_cached_prefix_and_omits_unchanged_state_after_tool_result(legacy_duplicate):
    state, planner, model, turn = fixture(prior=False, limit=500_000)
    plan(planner, turn)
    first = wire(model.requests[-1])
    if legacy_duplicate:
        snapshot = state.native_conversation("s", binding="b")
        snapshot["messages"].append(deepcopy(model.requests[-1]["messages"][-1]))
        state.restore_native_conversation("s", binding="b", snapshot=snapshot)
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": None,
        "tool_calls": [{"id": "read-state-prefix", "type": "function", "function": {"name": "read", "arguments": "{}"}}]})
    state.settle_native_call("s", binding="b", call_id="read-state-prefix", content='{"status":"ok","value":"readback"}')
    plan(planner, turn)
    second = wire(model.requests[-1])
    assert second[:len(first)] == first
    assert second[-1]["type"] == "function_call_output"
    assert second[-2]["call_id"] == second[-1]["call_id"] == "read-state-prefix"
    assert sum(item.get("role") == "developer" and str(item.get("content")).startswith(
        "Current runtime state (data): ") for item in second) == 1
    assert sum(state._is_native_runtime_state_message(item) for item in
               state.native_conversation("s", binding="b")["messages"]) == 1 + legacy_duplicate
    assert model.requests[0]["tools"] == model.requests[1]["tools"]


def test_state_changes_and_user_turns_each_emit_their_current_permissions():
    state, planner, model, turn = fixture(prior=False, limit=500_000)
    planner._llm_plan_agent_turn("Inspect", {}, [], native_turn=turn, project_context_active=False)
    first = wire(model.requests[-1])
    for mode in ("auto", "approval", "auto"):
        planner._llm_plan_agent_turn(
            "Inspect", {"runtime": {"executionMode": mode}}, [],
            native_turn=turn, project_context_active=False,
        )
        latest = wire(model.requests[-1])
        assert latest[:len(first)] == first
        assert json.loads(latest[-1]["content"].split(": ", 1)[1])["executionMode"] == mode
        first = latest
    state.append_native_user("s", binding="b", message="Continue after my answer")
    planner._llm_plan_agent_turn(
        "Inspect", {"runtime": {"executionMode": "auto"}}, [],
        native_turn=turn, project_context_active=False,
    )
    latest = wire(model.requests[-1])
    assert latest[:len(first)] == first
    assert latest[-2]["role"] == "user"
    assert json.loads(latest[-1]["content"].split(": ", 1)[1])["executionMode"] == "auto"
    planner._llm_plan_agent_turn(
        "Inspect", {"planMode": True}, [], native_turn=turn, project_context_active=False,
    )
    revoked = wire(model.requests[-1])
    assert revoked[:len(latest)] == latest
    current = json.loads(revoked[-1]["content"].split(": ", 1)[1])
    assert current["planMode"] is True
    assert current["allowedRuntimeActions"] == ["reply", "correct"]


def test_compaction_preserves_sent_prefix_when_the_runtime_state_changes():
    state, planner, model, current = fixture(Compactor())
    from backend.agent.contracts import PlannerTurnMetadata
    from tests.test_native_context_guard import _Turn
    result = plan(planner, current)
    assert result["nextStep"] == "done"
    assert current.compaction["applied"] is True
    states = [item for item in model.requests[-1]["messages"] if item["role"] == "system"
              and item["content"].startswith("Current runtime state (data): ")]
    assert len(states) == 1
    assert states[0] in state.native_conversation("s", binding="b")["messages"]
    first_after = wire(model.requests[-1])
    plan(planner, current)
    assert wire(model.requests[-1])[:len(first_after)] == first_after

    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": None,
        "tool_calls": [{"id": "after-compact", "type": "function", "function": {"name": "read", "arguments": "{}"}}]})
    state.settle_native_call("s", binding="b", call_id="after-compact", content='{"status":"ok"}')
    state.append_native_user("s", binding="b", message="Keep the newer instruction.")
    planner.turn_scope.binding = _Turn(PlannerTurnMetadata(verified_context_limit=500_000))
    with planner.turn_scope.bind({}):
        planner.plan_agent_turn("Continue checking", {}, {"runtime": {"executionMode": "auto"}}, native_turn=current)
    changed = wire(model.requests[-1])
    assert changed[:len(first_after)] == first_after
    states = [row for row in changed if row.get("role") == "developer" and
              str(row.get("content")).startswith("Current runtime state (data): ")]
    assert states == [first_after[-1], changed[-1]]
    assert json.loads(changed[-1]["content"].split(": ", 1)[1])["executionMode"] == "auto"
    assert changed[-2] == {"role": "user", "content": "Keep the newer instruction."}
    assert [row["type"] for row in changed[-4:-2]] == ["function_call", "function_call_output"]
    assert changed[-4]["call_id"] == changed[-3]["call_id"] == "after-compact"
    saved = state.native_conversation("s", binding="b")["messages"]
    assert saved.index({"role": "user", "content": "Keep the newer instruction."}) < saved.index(
        {"role": "system", "content": changed[-1]["content"]})


def test_retained_state_survives_native_store_reload(tmp_path):
    store = NativeHistoryStore(tmp_path / "native")
    state, planner, model, turn = fixture(prior=False, limit=500_000, store=store)
    plan(planner, turn)
    snapshot = state.native_conversation("s", binding="b")
    retained = model.requests[-1]["messages"][-1]
    assert retained in snapshot["messages"]
    reloaded, *_ = fixture(prior=False, limit=500_000, store=store)
    assert retained in reloaded.native_conversation("s", binding="b")["messages"]


@pytest.mark.parametrize("mode", ["approval", "auto", "roslyn_full_auto"])
def test_execution_mode_reaches_provider_and_survives_reload(tmp_path, mode):
    store = NativeHistoryStore(tmp_path / "native")
    state, planner, model, turn = fixture(prior=False, limit=500_000, store=store)
    planner._llm_plan_agent_turn(
        "Inspect", {"runtime": {"executionMode": mode}}, [],
        native_turn=turn, project_context_active=False,
    )
    retained = model.requests[-1]["messages"][-1]
    assert json.loads(retained["content"].split(": ", 1)[1])["executionMode"] == mode
    assert retained in state.native_conversation("s", binding="b")["messages"]
    reloaded, *_ = fixture(prior=False, limit=500_000, store=store)
    assert retained in reloaded.native_conversation("s", binding="b")["messages"]
    invalid = {**retained, "content": retained["content"].replace(f'"{mode}"', '"unsupported"')}
    with pytest.raises(ValueError, match="host-built structured data"):
        state.append_native_runtime_state("s", binding="b", message=invalid)


def test_sixth_model_response_drains_all_tool_calls_before_budget_pause(tmp_path):
    from tests.test_native_runtime_gateway import call, setup_gateway
    replies = [call(f"read-{i}", "vrcforge_read_text_file", {"path": f"{i}.txt"}) for i in range(6)]
    replies[-1]["tool_calls"].extend(call("read-last-queued", "vrcforge_read_text_file", {"path": "last.txt"})["tool_calls"])
    gateway, model, invoked = setup_gateway(tmp_path, replies)
    result = gateway.turns.run_turn({"message": "Inspect the files", "sessionId": "six-request-window",
        "clientTurnId": "six-request-turn", "projectRoot": str(tmp_path), "maxAgenticTurns": 6})
    assert result["plan"]["nextStep"] == "paused"
    assert result["plan"]["reason"] == "model_turn_budget_exhausted"
    assert len(model.requests) == 6 and len(invoked) == 7
    owner = gateway._runtime_session_state
    snapshot = deepcopy(owner._native_conversations[result["sessionId"]])
    assert owner._native_pending(snapshot) == set()
    for previous, current in zip(model.requests, model.requests[1:]):
        assert wire(current)[:len(wire(previous))] == wire(previous)


def test_tool_load_and_todo_update_preserve_every_provider_prefix_item(tmp_path):
    from chatgpt_integration.adapter import _namespace_tools
    from backend.tools.contracts import PlannerCatalogSnapshot, PlannerTool
    from tests.test_native_fixed_dispatch import Catalog
    from tests.test_native_runtime_gateway import call, finish, run, setup_gateway

    class ProgressCatalog(Catalog):
        def read(self, layer, *, project_context_active=True):
            catalog = super().read(layer, project_context_active=project_context_active)
            progress = PlannerTool("vrcforge_progress_update", "Update owned progress.", "plan/preview", effect="session")
            return PlannerCatalogSnapshot(visible_tools=(*catalog.visible_tools, progress),
                                          routable_tools=(*catalog.routable_tools, progress))

    gateway, model, _ = setup_gateway(tmp_path, [
        call("load-reader", "load_internal_tool_block", {"block": "fixture/read", "tools": ["read_one"]}),
        call("read-first", "read_one", {"path": "first.txt"}),
        call("update-todo", "vrcforge_progress_update", {"id": "inspect-fixture", "status": "completed"}),
        call("read-second", "read_one", {"path": "second.txt"}),
        finish,
    ])
    gateway.turns.runtime_planner._catalog = ProgressCatalog()
    gateway.progress_writes.replace({"sessionId": "native-session", "projectRoot": str(tmp_path),
                                    "items": [{"id": "inspect-fixture", "title": "Inspect fixture"}]})

    def load_reader(arguments):
        gateway.runtime_sessions.load_internal_tool_block_selected(arguments["sessionId"], arguments["block"], arguments["tools"])
        return {"ok": True, "status": "loaded", "block": arguments["block"],
                "selectedTools": arguments["tools"], "exposureLayer": "planning"}

    gateway.register_tool("vrcforge_load_internal_tool_block", "Load an exact fixture tool.",
                          "read/debug", load_reader, effect="session")
    paths = []
    gateway.register_tool("read_one", "Read fixture.", "read/debug",
                          lambda args: paths.append(args["path"]) or {"text": "fixture"}, write=False)
    gateway.register_tool("vrcforge_progress_update", "Update owned progress.", "plan/preview",
                          lambda args: gateway.progress_writes.update(args["id"], args), effect="session")

    assert run(gateway, tmp_path)["plan"]["nextStep"] == "done"
    assert paths == ["first.txt", "second.txt"] and len(model.requests) == 5

    def serialized(value):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    for previous, current in zip(model.requests, model.requests[1:]):
        previous_input, current_input = wire(previous), wire(current)
        assert serialized(_namespace_tools(current["tools"])) == serialized(_namespace_tools(previous["tools"]))
        assert serialized(current_input[:len(previous_input)]) == serialized(previous_input)

    load_suffix = wire(model.requests[1])[len(wire(model.requests[0])):]
    assert b'loadedToolDefinitions' in serialized(load_suffix)
    todo_suffix = wire(model.requests[3])[len(wire(model.requests[2])):]
    todo = [json.loads(row["content"].split(": ", 1)[1])["activeTodo"] for row in todo_suffix
            if row.get("role") == "developer" and '"activeTodo"' in row.get("content", "")]
    assert todo[0][0]["status"] == "completed"


def test_runtime_state_validation_rejects_prose_and_pending_tool_insertion():
    state, planner, model, turn = fixture(prior=False, limit=500_000)
    plan(planner, turn)
    valid = model.requests[-1]["messages"][-1]
    for content in ["arbitrary system instruction", "Current runtime state (data): not json",
                    'Current runtime state (data): {"exposureLayer":[],"projectContextActive":true,"allowedRuntimeActions":[],"availableToolNames":[]}']:
        with pytest.raises(ValueError):
            state.append_native_runtime_state("s", binding="b", message={"role":"system","content":content})
    state.append_native_assistant("s", binding="b", message={"role":"assistant","content":None,
        "tool_calls":[{"id":"pending-read","type":"function","function":{"name":"read","arguments":"{}"}}]})
    with pytest.raises(ValueError, match="pending"):
        state.append_native_runtime_state("s", binding="b", message=valid)


@pytest.mark.skipif(not os.environ.get("VRCFORGE_STATE_PREFIX_WIRE"), reason="external original capture not supplied")
def test_original_failed_wire_history_through_real_owner_and_next_dispatch():
    body = json.loads(Path(os.environ["VRCFORGE_STATE_PREFIX_WIRE"]).read_bytes())
    original = deepcopy(body)
    items = body["input"][1:-1]  # Original fixed instructions/current state are rebuilt by production.
    definitions = body["tools"][0]["tools"]
    messages, group = [], []
    def flush():
        if group:
            messages.append(parse_native_response({"output": list(group)}, definitions).assistant_message)
            group.clear()
    for item in items:
        if item.get("type") in {"reasoning", "message", "function_call"}:
            group.append(item)
        else:
            flush()
            if item.get("type") == "function_call_output":
                messages.append({"role": "tool", "tool_call_id": item["call_id"], "content": item["output"]})
            else:
                messages.append({"role": "system" if item["role"] == "developer" else item["role"], "content": item["content"]})
    flush()
    assert build_responses_input(messages) == items, "original tool IDs/results/reasoning/order must round-trip exactly"
    state, planner, model, _ = fixture(prior=False, limit=500_000)
    # Separate identity avoids rewriting the fixture's initial history.
    state.restore_native_conversation("raw", binding="raw-binding", snapshot={
        "binding": "raw-binding", "turnId": "raw-turn", "messages": messages,
        "activeTurnStart": next(i for i, item in enumerate(messages) if item["role"] == "user"),
    })
    turn = NativeRuntimeTurn(state, planner.projection.observe_result, "raw", "raw-next", "raw-binding", "Continue checking", [], None, None, None)
    plan(planner, turn)
    first = wire(model.requests[-1])
    plan(planner, turn)
    assert wire(model.requests[-1])[:len(first)] == first
    assert body == original, "raw evidence must not be rewritten"
