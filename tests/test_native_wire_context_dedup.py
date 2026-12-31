"""Regression tests for Batch 1 native wire context deduplication."""
from __future__ import annotations
from backend.context import native as native_context

import json
import threading
from pathlib import Path

import pytest

from agent_native_history_store import NativeHistoryStore
from backend.context.native import retained_tool_definitions
from agent_runtime_native_turn import NativeRuntimeTurn
from agent_runtime_session_state import (
    NATIVE_RUNTIME_CONTEXT_PREFIX,
    AgentRuntimeSessionState,
    AgentRuntimeSessionStatePorts,
    native_runtime_observation,
)
from context_compaction import MODEL_HANDOFF_PREFIX
from backend.tools.contracts import PlannerCatalogSnapshot, PlannerTool
from backend.agent.contracts import PlannerTurnMetadata
from backend.agent.planner import RuntimePlannerService
from backend.context.instructions import _merged_slot_context
from responses_native_protocol import build_responses_input
from tests.test_native_context_compaction import Compactor, fixture, plan, runtime_contexts
from tests.test_native_context_guard import _Desktop, _NativeModel, _Turn
from tests.test_runtime_planner_service import FakeCatalog


def _context_payloads(messages: list[dict], key: str) -> list[dict]:
    out = []
    for item in messages:
        content = item.get("content")
        if (
            item.get("runtimeObservation") is True
            and isinstance(content, str)
            and content.startswith(NATIVE_RUNTIME_CONTEXT_PREFIX)
        ):
            payload = json.loads(content[len(NATIVE_RUNTIME_CONTEXT_PREFIX):])
            if key in payload:
                out.append(payload)
    return out


def test_old_snapshots_keep_first_clue_positions_across_selection_changes():
    from types import SimpleNamespace
    from backend.context.instructions import project_provider_history

    def knowledge(view):
        return native_runtime_observation(NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps(
            {"relatedContext": view}, ensure_ascii=False, separators=(",", ":")))

    clues = [{"clueId": str(i), "revision": "one"} for i in range(11)]
    old = {"objects": [{"kind": "avatarPath", "value": "A"}], "sources": [],
           "historicalClues": clues[:10], "mechanismWarnings": [{"warning": "expired"}]}
    history = [{"role": "user", "content": "start"}, knowledge(old),
               {"role": "assistant", "content": "one"}, knowledge({**old, "historicalClues": clues}),
               {"role": "user", "content": "continue"}]
    metadata = SimpleNamespace(provider="chatgpt", provider_route="", thinking_level="none")
    before = json.dumps(history)
    prefixes = []
    for selected in (clues[:10], [], clues[:9] + clues[10:], clues[:10], clues[:9]):
        current = {"sources": [], "historicalClues": selected}
        sent = project_provider_history(metadata, history, related_context=current)
        prefixes.append(sent[:len(history)])
        views = [row["relatedContext"] for row in _context_payloads(sent, "relatedContext")]
        assert [view["historicalClues"] for view in views] == [clues[:10], clues[10:]]
        assert not any(view.get("mechanismWarnings") for view in views)
    assert all(prefix == prefixes[0] for prefix in prefixes)
    assert json.dumps(history) == before


def _retrieval(label):
    return {"historicalClues": [{"clueId": label, "revision": "1"}],
            "mechanismWarnings": [{"warning": label}]}


def _skill_page():
    source = {"name": "guide", "file": "SKILL.md", "version": "1"}
    return {"sources": [source], "deliveries": [
        {**source, "start": 0, "end": 6, "totalChars": 6, "text": "needle"}]}


def _send_knowledge(planner, model, turn, store, related):
    with planner.turn_scope.bind({}):
        result = planner.plan_agent_turn("Continue checking", {}, {"relatedContext": related}, native_turn=turn)
    assert result["nextStep"] == "done"
    wire = build_responses_input(model.requests[-1]["messages"])
    views = runtime_contexts({"messages": wire}, "relatedContext")
    assert not any("mechanismWarnings" in view for view in views)
    assert views == runtime_contexts(store.load("s", "b")["native"], "relatedContext")
    return views


def test_native_storage_keeps_skill_and_first_retrieval_together(tmp_path):
    store = NativeHistoryStore(tmp_path)
    _, planner, model, turn = fixture(prior=False, store=store, limit=500_000)
    static = _skill_page()
    current = {**static, **_retrieval("first")}
    expected = [{**static, "historicalClues": current["historicalClues"]}]
    assert _send_knowledge(planner, model, turn, store, current) == expected
    assert _send_knowledge(planner, model, turn, store, current) == expected


def test_consecutive_native_retrieval_never_leaves_object_or_empty_source_shells(tmp_path):
    store = NativeHistoryStore(tmp_path)
    state, planner, model, turn = fixture(prior=False, store=store, limit=500_000)
    expected = []
    for index, dynamic in enumerate((_retrieval("first"), _retrieval("second"), {})):
        if index:
            turn = NativeRuntimeTurn(state, planner.projection.observe_result, "s", f"next-{index}", "b",
                                     "Continue checking", [], None, None, None, client_turn_id=f"ui-{index}")
        related = {"sources": [], "objects": [{"kind": "avatarPath", "value": "A"}], **dynamic}
        if dynamic:
            expected.append({"historicalClues": dynamic["historicalClues"]})
            if index == 0:
                expected[0]["objects"] = related["objects"]
        assert _send_knowledge(planner, model, turn, store, related) == expected


@pytest.mark.parametrize("with_skill", [False, True])
def test_two_compactions_and_cold_reload_keep_only_current_revision(tmp_path, with_skill):
    from tests.test_native_model_handoff import ModelHandoff, _pair, _request

    store = NativeHistoryStore(tmp_path)
    state, planner, model, turn = fixture(ModelHandoff(), store=store, limit=500_000, old_context_repeats=90)
    static = _skill_page() if with_skill else {}
    first = {"clueId": "pin", "revision": "1"}
    current = {**first, "revision": "2", "details": {"check": "Inspect current part"}}
    objects = [{"kind": "avatarPath", "value": "A"}]
    view = {**static, "objects": objects, "historicalClues": [current]}
    initial = {**view, "historicalClues": [first]}
    assert _send_knowledge(planner, model, turn, store, initial) == [initial]
    _pair(state, 1)
    assert _send_knowledge(planner, model, turn, store, view) == [
        initial, {"superseded": [first], "historicalClues": [current]}]

    def start(state, label):
        return NativeRuntimeTurn(state, planner.projection.observe_result, "s", label, "b",
                                 "Continue checking", [], None, None, None, client_turn_id=f"ui-{label}")

    for epoch in (1, 2):
        _pair(state, 10 + epoch)
        turn = start(state, f"cut-{epoch}")
        with planner.turn_scope.bind({}):
            request = _request(planner, turn.snapshot(), {"relatedContext": view})
            planner.native_compaction.compact(request, turn, force=True, related_context=view)
        assert turn.compaction["applied"] and turn.compaction_epoch() == epoch
        assert _send_knowledge(planner, model, turn, store, view) == [view]
        _pair(state, 20 + epoch)
        assert _send_knowledge(planner, model, turn, store, view) == [view]
    reopened = NativeHistoryStore(tmp_path)
    state = AgentRuntimeSessionState(AgentRuntimeSessionStatePorts(threading.RLock(), reopened))
    assert state.native_conversation("s", binding="b") == turn.snapshot()
    assert _send_knowledge(planner, model, start(state, "resumed"), reopened, view) == [view]


def _planner_with_tools(tools: tuple[PlannerTool, ...], *, compactor=None, limit: int | None = 500_000):
    snap = PlannerCatalogSnapshot(visible_tools=tools, routable_tools=tools)
    return RuntimePlannerService(
        catalog=FakeCatalog(planning=snap, execution=snap),
        desktop=_Desktop(),
        model=_NativeModel(),
        compactor=compactor,
        turn=_Turn(PlannerTurnMetadata(verified_context_limit=limit)),
    )


def _core_and_block_tools() -> tuple[PlannerTool, ...]:
    return (
        PlannerTool(
            "core_write",
            "Write core.",
            "write",
            block="core",
            runtime_name="vrcforge_core_write",
            input_schema={"type": "object", "properties": {"path": {"type": "string"}}},
            write=True,
        ),
        PlannerTool(
            "tool_a",
            "Read A.",
            "read",
            block="avatar/a",
            runtime_name="vrcforge_tool_a",
            input_schema={"type": "object", "properties": {"a": {"type": "string"}}},
            write=False,
        ),
        PlannerTool(
            "tool_b",
            "Read B.",
            "read",
            block="avatar/b",
            runtime_name="vrcforge_tool_b",
            input_schema={"type": "object", "properties": {"b": {"type": "string"}}},
            write=False,
        ),
    )


def test_visual_feedback_updates_preserve_the_wire_prefix_and_clear_the_current_task():
    from backend.context.instructions import project_provider_history

    planner = _planner_with_tools(_core_and_block_tools())
    history = [{"role": "user", "content": "Check both sleeves."}]
    left, right = [
        {"questionId": side, "question": f"Is the {side} sleeve correct?", "resolution": "fail",
         "answer": f"Adjust the {side} cuff."} for side in ("left", "right")
    ]
    wire = []
    for pending in ([left, right], [right], [], None):
        observe = {"questionTask": {"openVisualFeedback": pending}} if pending is not None else {}
        request, _ = native_context.build_native_plan_request(
            planner.projection, history, observe=observe, exposure_layer="execution",
            project_context_active=True, project_path="D:/proj", internal_tool_blocks=[],
            global_instructions="", project_instructions="",
        )
        history = request["messages"]
        with planner.turn_scope.bind({}):
            delivered = project_provider_history(planner.turn_scope.metadata, history)
        current = _merged_slot_context(delivered, "runtimeContextTurn")
        if pending is None:
            assert "questionTask" not in current
        else:
            assert current["questionTask"]["openVisualFeedback"] == pending
        updated = build_responses_input(delivered)
        assert updated[:len(wire)] == wire
        wire = updated
        history = [*history, {"role": "user", "content": "Recheck the remaining work."}]


def test_runtime_context_turn_emits_only_changed_fields_and_clears_once() -> None:
    planner = _planner_with_tools(_core_and_block_tools())
    history: list[dict] = [{"role": "user", "content": "Inspect avatar"}]
    observe1 = {
        "turn": {"attachments": [{"name": "notes.txt", "kind": "text", "text": "keep sleeve toggle"}]},
        "activeTodo": [{"id": "t1", "status": "in_progress"}],
        "projectRecoveries": [{"id": "rec-1", "status": "pending"}],
        "investigationContext": {"recentResults": [{"actionId": "act-1"}]},
    }
    req1, _ = native_context.build_native_plan_request(planner.projection,
        history,
        observe=observe1,
        exposure_layer="execution",
        project_context_active=True,
        project_path="D:/proj",
        internal_tool_blocks=[],
        global_instructions="",
        project_instructions="",
    )
    from backend.tasks.todo_gates import project_lean_active_todo
    slots1 = _context_payloads(req1["messages"], "runtimeContextTurn")
    assert len(slots1) == 1
    assert "keep sleeve toggle" in slots1[0]["runtimeContextTurn"]
    assert "activatedToolDefinitions" in slots1[0]
    assert slots1[0]["activeTodo"] == project_lean_active_todo(observe1["activeTodo"])
    assert slots1[0]["projectRecoveries"] == observe1["projectRecoveries"]
    assert slots1[0]["investigationContext"] == observe1["investigationContext"]

    # Append the first turn slot and simulate a tool step where only investigationContext changes.
    history.append(native_runtime_observation(
        NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps(slots1[0], ensure_ascii=False, separators=(",", ":"))
    ))
    history.append({"role": "tool", "tool_call_id": "c1", "content": '{"ok":true}'})
    observe2 = {**observe1, "investigationContext": {"recentResults": [{"actionId": "act-2"}]}}
    req2, _ = native_context.build_native_plan_request(planner.projection,
        history,
        observe=observe2,
        exposure_layer="execution",
        project_context_active=True,
        project_path="D:/proj",
        internal_tool_blocks=[],
        global_instructions="",
        project_instructions="",
    )
    slots2 = _context_payloads(req2["messages"], "runtimeContextTurn")
    assert len(slots2) == 2
    assert slots2[1] == {
        "runtimeContextTurn": None,
        "investigationContext": {"recentResults": [{"actionId": "act-2"}]},
    }

    # Identical state on the next step emits NO additional runtimeContextTurn message.
    history.append(native_runtime_observation(
        NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps(slots2[1], ensure_ascii=False, separators=(",", ":"))
    ))
    req3, _ = native_context.build_native_plan_request(planner.projection,
        history,
        observe=observe2,
        exposure_layer="execution",
        project_context_active=True,
        project_path="D:/proj",
        internal_tool_blocks=[],
        global_instructions="",
        project_instructions="",
    )
    assert len(_context_payloads(req3["messages"], "runtimeContextTurn")) == 2

    # Removing projectRecoveries emits None ONCE; subsequent step does not re-emit None.
    observe4 = {k: v for k, v in observe2.items() if k != "projectRecoveries"}
    req4, _ = native_context.build_native_plan_request(planner.projection,
        history,
        observe=observe4,
        exposure_layer="execution",
        project_context_active=True,
        project_path="D:/proj",
        internal_tool_blocks=[],
        global_instructions="",
        project_instructions="",
    )
    slots4 = _context_payloads(req4["messages"], "runtimeContextTurn")
    assert len(slots4) == 3
    assert slots4[2] == {"runtimeContextTurn": None, "projectRecoveries": None}

    history.append(native_runtime_observation(
        NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps(slots4[2], ensure_ascii=False, separators=(",", ":"))
    ))
    req5, _ = native_context.build_native_plan_request(planner.projection,
        history,
        observe=observe4,
        exposure_layer="execution",
        project_context_active=True,
        project_path="D:/proj",
        internal_tool_blocks=[],
        global_instructions="",
        project_instructions="",
    )
    assert len(_context_payloads(req5["messages"], "runtimeContextTurn")) == 3
    merged = _merged_slot_context(req5["messages"], "runtimeContextTurn")
    assert merged["runtimeContextTurn"] == slots1[0]["runtimeContextTurn"]
    assert "projectRecoveries" not in merged
    assert merged["activeTodo"] == project_lean_active_todo(observe1["activeTodo"])
    assert merged["activatedToolDefinitions"] == slots1[0]["activatedToolDefinitions"]
    assert merged["investigationContext"] == observe2["investigationContext"]


def test_compaction_reconstructs_merged_turn_context_after_deltas() -> None:
    tools = _core_and_block_tools()
    state = AgentRuntimeSessionState(AgentRuntimeSessionStatePorts(threading.RLock()))
    planner = _planner_with_tools(tools, compactor=Compactor(), limit=500_000)
    model = planner._model
    turn = NativeRuntimeTurn(state, planner.projection.observe_result, "s", "t1", "b", "Write core", [], None, None, None, client_turn_id="ct1")

    observe1 = {
        "activeTodo": [{"id": "todo-1", "status": "in_progress"}],
        "investigationContext": {"recentResults": [{"actionId": "act-1"}]},
    }
    with planner.turn_scope.bind({}):
        planner.plan_agent_turn(
            "Write core",
            {"_internalToolBlocks": ["core"]},
            observe1,
            native_turn=turn,
        )
    req1 = model.requests[-1]
    state.append_native_assistant("s", binding="b", message={
        "role": "assistant", "content": None,
        "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "read", "arguments": "{}"}}],
    })
    state.settle_native_call("s", binding="b", call_id="c1", content='{"ok":true}')

    observe2 = {
        "activeTodo": [{"id": "todo-1", "status": "in_progress"}],
        "investigationContext": {"recentResults": [{"actionId": "act-2"}]},
    }
    with planner.turn_scope.bind({}):
        planner.plan_agent_turn(
            "Write core",
            {"_internalToolBlocks": ["core"]},
            observe2,
            native_turn=turn,
        )
    req2 = model.requests[-1]
    slots2 = _context_payloads(req2["messages"], "runtimeContextTurn")
    assert len(slots2) == 2
    assert "activatedToolDefinitions" not in slots2[1]

    with planner.turn_scope.bind({}):
        compacted_req, _ = planner.native_compaction.compact(req2, turn, force=True)
    assert turn.compaction["applied"] is True
    from backend.tasks.todo_gates import project_lean_active_todo
    compacted_slots = _context_payloads(compacted_req["messages"], "runtimeContextTurn")
    assert len(compacted_slots) >= 1
    assert [d["name"] for d in compacted_slots[0]["activatedToolDefinitions"]] == ["core_write"]
    assert compacted_slots[0]["activeTodo"] == project_lean_active_todo(observe2["activeTodo"])
    assert compacted_slots[0]["investigationContext"] == observe2["investigationContext"]
    assert compacted_slots[0]["webResearch"] == slots2[0]["webResearch"]
    merged = _merged_slot_context(compacted_req["messages"], "runtimeContextTurn")
    assert [d["name"] for d in merged["activatedToolDefinitions"]] == ["core_write"]
    assert merged["activeTodo"] == project_lean_active_todo(observe2["activeTodo"])
    assert merged["investigationContext"] == observe2["investigationContext"]


def test_post_compaction_loaded_tool_definitions_dedups_and_uses_delta() -> None:
    from backend.context.observations import planner_tool_usage_description

    tools = _core_and_block_tools()
    planner = _planner_with_tools(tools)
    def_a = {
        "name": "tool_a",
        "description": planner_tool_usage_description("tool_a", "Read A.", write=False),
        "parameters": dict(tools[1].input_schema),
    }
    def_b = {
        "name": "tool_b",
        "description": planner_tool_usage_description("tool_b", "Read B.", write=False),
        "parameters": dict(tools[2].input_schema),
    }

    # History after compaction already contains host loadedToolDefinitions=[tool_a]
    # plus a subsequent tool result that loaded tool_b.
    messages = [
        {"role": "assistant", "content": MODEL_HANDOFF_PREFIX + "Earlier summary"},
        native_runtime_observation(
            NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps({"loadedToolDefinitions": [def_a]}, separators=(",", ":"))
        ),
        {"role": "user", "content": "Continue"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "load-b", "type": "function", "function": {"name": "load_internal_tool_block", "arguments": "{}"}}],
        },
        {
            "role": "tool",
            "tool_call_id": "load-b",
            "content": json.dumps({"observations": [{"loadedToolDefinitions": [def_b]}]}),
        },
    ]

    # Case 1: both tool_a and tool_b are already retained -> emit NO new host loadedToolDefinitions!
    observe_ab = {"internalToolSelections": {"avatar/a": ["tool_a"], "avatar/b": ["tool_b"]}}
    req1, _ = native_context.build_native_plan_request(planner.projection,
        messages,
        observe=observe_ab,
        exposure_layer="execution",
        project_context_active=True,
        project_path="D:/proj",
        internal_tool_blocks=["avatar/a", "avatar/b"],
        global_instructions="",
        project_instructions="",
    )
    host_defs_1 = _context_payloads(req1["messages"], "loadedToolDefinitions")
    assert len(host_defs_1) == 1, "must not re-emit all definitions when tool_b came from tool receipt"

    # Case 2: schema of tool_b changes -> emit ONLY tool_b with loadedToolDefinitionsMode='delta'.
    changed_b = PlannerTool(
        "tool_b",
        "Read B updated.",
        "read",
        block="avatar/b",
        runtime_name="vrcforge_tool_b",
        input_schema={"type": "object", "properties": {"b": {"type": "string"}, "v": {"type": "integer"}}},
        write=False,
    )
    planner_changed = _planner_with_tools((tools[0], tools[1], changed_b))
    req2, _ = native_context.build_native_plan_request(planner_changed.projection,
        messages,
        observe=observe_ab,
        exposure_layer="execution",
        project_context_active=True,
        project_path="D:/proj",
        internal_tool_blocks=["avatar/a", "avatar/b"],
        global_instructions="",
        project_instructions="",
    )
    host_defs_2 = _context_payloads(req2["messages"], "loadedToolDefinitions")
    assert len(host_defs_2) == 2
    assert host_defs_2[1]["loadedToolDefinitionsMode"] == "delta"
    assert [d["name"] for d in host_defs_2[1]["loadedToolDefinitions"]] == ["tool_b"]
    retained_after_delta = retained_tool_definitions(req2["messages"])
    assert set(retained_after_delta) == {"tool_a", "tool_b"}
    assert retained_after_delta["tool_b"]["description"] == planner_tool_usage_description(
        "tool_b", "Read B updated.", write=False,
    )

    # Case 3: unloading tool_a prunes the old schema without resending tool_b.
    req3, _ = native_context.build_native_plan_request(planner_changed.projection,
        req2["messages"],
        observe={"internalToolSelections": {"avatar/b": ["tool_b"]}},
        exposure_layer="execution",
        project_context_active=True,
        project_path="D:/proj",
        internal_tool_blocks=["avatar/b"],
        global_instructions="",
        project_instructions="",
    )
    host_defs_3 = _context_payloads(req3["messages"], "loadedToolDefinitions")
    assert [d["name"] for row in host_defs_3 for d in row["loadedToolDefinitions"]] == ["tool_b"]
    assert "Read A." not in json.dumps(req3["messages"])
    assert "Read A." in json.dumps(req2["messages"])
    assert any(row.get("tool_call_id") == "load-b" for row in req3["messages"])
    retained_after_unload = retained_tool_definitions(req3["messages"])
    assert set(retained_after_unload) == {"tool_b"}


def test_related_context_suppresses_empty_oscillating_shells_and_keeps_new_deliveries() -> None:
    planner = _planner_with_tools(_core_and_block_tools())
    source_a = {"name": "vrcforge-avatar-wardrobe", "file": "SKILL.md", "version": "1.1.42", "scope": "wardrobe"}
    source_b = {"name": "vrcforge-avatar-ft", "file": "SKILL.md", "version": "1.0.0", "scope": "ft"}

    # Step 0: an initial empty no_match diagnostics shell emits no relatedContext message.
    history: list[dict] = [{"role": "user", "content": "Fix outfit"}]
    req0, _ = native_context.build_native_plan_request(planner.projection,
        history,
        observe={"relatedContext": {"diagnostics": [{"stage": "selection", "status": "no_match"}]}},
        exposure_layer="execution",
        project_context_active=True,
        project_path="D:/proj",
        internal_tool_blocks=[],
        global_instructions="",
        project_instructions="",
    )
    assert _context_payloads(req0["messages"], "relatedContext") == []

    # Step 1: initial delivery emits relatedContext.
    req1, _ = native_context.build_native_plan_request(planner.projection,
        history,
        observe={"relatedContext": {
            "sources": [source_a],
            "deliveries": [{**source_a, "start": 0, "end": 12, "text": "Wardrobe body"}],
            "toolHints": [{"leafPath": "l1", "toolNames": ["t1"], "loadCall": None}],
        }},
        exposure_layer="execution",
        project_context_active=True,
        project_path="D:/proj",
        internal_tool_blocks=[],
        global_instructions="",
        project_instructions="",
    )
    rc1 = _context_payloads(req1["messages"], "relatedContext")
    assert len(rc1) == 1
    history.append(native_runtime_observation(
        NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps(rc1[0], ensure_ascii=False, separators=(",", ":"))
    ))

    # Step 2: same source already visible, only objects/loadCall:null toolHints differ -> suppressed.
    req2, _ = native_context.build_native_plan_request(planner.projection,
        history,
        observe={"relatedContext": {
            "sources": [source_a],
            "objects": [{"kind": "gameObjectPath", "value": "Avatar/MellowKnit"}],
            "toolHints": [{"leafPath": "l2", "toolNames": ["t2"], "loadCall": None}],
        }},
        exposure_layer="execution",
        project_context_active=True,
        project_path="D:/proj",
        internal_tool_blocks=[],
        global_instructions="",
        project_instructions="",
    )
    assert len(_context_payloads(req2["messages"], "relatedContext")) == 1

    # Step 3: an actionable loadCall or a new source MUST emit.
    req3, _ = native_context.build_native_plan_request(planner.projection,
        history,
        observe={"relatedContext": {
            "sources": [source_a],
            "toolHints": [{"leafPath": "l3", "toolNames": ["t3"], "loadCall": {"tool": "load_internal_tool_block"}}],
        }},
        exposure_layer="execution",
        project_context_active=True,
        project_path="D:/proj",
        internal_tool_blocks=[],
        global_instructions="",
        project_instructions="",
    )
    assert len(_context_payloads(req3["messages"], "relatedContext")) == 2

    req4, _ = native_context.build_native_plan_request(planner.projection,
        history,
        observe={"relatedContext": {
            "sources": [source_b],
            "toolHints": [{"leafPath": "l4", "toolNames": ["t4"], "loadCall": None}],
        }},
        exposure_layer="execution",
        project_context_active=True,
        project_path="D:/proj",
        internal_tool_blocks=[],
        global_instructions="",
        project_instructions="",
    )
    assert len(_context_payloads(req4["messages"], "relatedContext")) == 2
