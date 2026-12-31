from backend.context import budget as context_budget
from backend.context import prompt as prompt_projection
from backend.context import selection as tool_selection
from copy import deepcopy
from functools import lru_cache
import json
import threading

import pytest

from agent_runtime_native_turn import NativeRuntimeTurn
from agent_native_history_store import NativeHistoryStore
from agent_runtime_session_state import (
    AgentRuntimeSessionState, AgentRuntimeSessionStatePorts, NATIVE_RUNTIME_CONTEXT_PREFIX, model_handoff_payload,
)
from agent_runtime_input import RuntimeInputSource
from agent_scan_result_policy import SCAN_RESULT_CONTINUATION_POLICY_V2 as SCAN_RESULT_CONTINUATION_POLICY, is_scan_result_policy_message
from agent_output_truncation import CONTINUE_MESSAGE
from backend.agent.contracts import PlannerTurnMetadata
from backend.agent.planner import RuntimePlannerService
from backend.context.budget import estimate_runtime_context_tokens
from tests.test_native_context_guard import _Catalog, _Desktop, _NativeModel, _Turn


class Compactor:
    def __init__(self, summary="Earlier task: inspected the fixture; no writes approved.", hook=None):
        self.summary, self.hook, self.calls = summary, hook, []

    def compact(self, history, metadata):
        self.calls.append((deepcopy(history), dict(metadata)))
        if self.hook:
            self.hook()
        return {"summary": self.summary, "providerAttempts": 1, "fidelity": "full", "summaryDigest": "fixture-digest"}


_DEFAULT_COMPACTION_LIMIT = object()
BASE_NATIVE_PROMPT_CEILING_TOKENS = 8_000


@lru_cache(maxsize=1)
def base_native_request_tokens() -> int:
    """Measure the empty-prior native request baseline overhead once for compaction tests."""
    _state, planner, model, turn = fixture(Compactor(), prior=False, current="Continue checking", limit=500_000)
    plan(planner, turn)
    return estimate_runtime_context_tokens(model.requests[-1])


def compaction_limit_with_headroom(headroom_tokens: int = 4_000) -> int:
    return base_native_request_tokens() + headroom_tokens


def fixture(compactor=None, *, prior=True, current="Continue checking", limit=_DEFAULT_COMPACTION_LIMIT, prior_policy=False,
            store=None, latest_reply="Recent assistant reply 2", catalog=None, old_context_repeats=5000):
    resolved_limit = compaction_limit_with_headroom() if limit is _DEFAULT_COMPACTION_LIMIT else limit
    state = AgentRuntimeSessionState(AgentRuntimeSessionStatePorts(threading.RLock(), store))
    model = _NativeModel()
    planner = RuntimePlannerService(catalog=catalog or _Catalog(), desktop=_Desktop(), model=model, compactor=compactor,
                                    turn=_Turn(PlannerTurnMetadata(verified_context_limit=resolved_limit)))
    if prior:
        state.begin_native_turn("s", binding="b", turn_id="old", message="Inspect the historical tool context")
        state.append_native_assistant("s", binding="b", message={
            "role": "assistant", "content": "old context " * old_context_repeats,
        })
        state.append_native_assistant("s", binding="b", message={
            "role": "assistant", "content": None, "reasoning_content": "PRIVATE_REASONING_SENTINEL",
            "tool_calls": [{"id": "read-old", "type": "function", "function": {
                "name": "read", "arguments": '{"path":"fixture.txt"}'}}]})
        state.settle_native_call("s", binding="b", call_id="read-old", content='{"status":"ok","resultRef":"readback-old"}')
        if prior_policy:
            state.append_native_scan_result_policy_once("s", binding="b", message={
                "role": "system", "content": SCAN_RESULT_CONTINUATION_POLICY,
            })
        for sequence in (1, 2):
            state.begin_native_turn("s", binding="b", turn_id=f"recent-{sequence}", message=f"Recent user message {sequence}")
            state.append_native_assistant("s", binding="b", message={
                "role": "assistant", "content": latest_reply if sequence == 2 else "Recent assistant reply 1",
            })
    turn = NativeRuntimeTurn(state, planner.projection.observe_result, "s", "current", "b", current, [], None, None, None, client_turn_id="ui-current")
    return state, planner, model, turn


def plan(planner, turn, usage=None):
    with planner.turn_scope.bind({}):
        return planner.plan_agent_turn("Continue checking", {}, {}, native_turn=turn, context_usage=usage)


@pytest.mark.parametrize("projection", ["handoff", "legacy", "tail"])
def test_compacting_closed_turn_preserves_end_boundary_on_restart(tmp_path, projection):
    from agent_runtime_session_state import native_runtime_observation
    from context_compaction import MODEL_HANDOFF_PREFIX

    store = NativeHistoryStore(tmp_path)
    state, _, _, _ = fixture(store=store, current="Withdraw this", limit=100_000, old_context_repeats=1)
    state.discard_cancelled_turn("s", "current")
    snapshot = state.native_conversation("s", binding="b")
    options = {}
    context = native_runtime_observation(NATIVE_RUNTIME_CONTEXT_PREFIX + '{"activeTodo":[]}')
    if projection == "handoff":
        _, blocks = state.native_handoff_projection(snapshot, character_budget=100_000)
        blocks["tailObservations"] = [native_runtime_observation(
            NATIVE_RUNTIME_CONTEXT_PREFIX + '{"archivedGuidanceReads":[]}')]
        options["handoff_blocks"] = blocks
    elif projection == "tail":
        options["tail_from"] = state.native_handoff_tail(snapshot)
    saved = state.replace_native_compacted_history(
        "s", binding="b", expected_snapshot=snapshot, summary=MODEL_HANDOFF_PREFIX + "Earlier inspection.",
        current_context=[context], **options,
    )
    restarted = AgentRuntimeSessionState(AgentRuntimeSessionStatePorts(
        threading.RLock(), NativeHistoryStore(tmp_path), cancelled_turns=lambda _: {"ui-current": "current"},
    ))
    restored = restarted.native_conversation("s", binding="b")
    assert restored["turnClosed"] and restored["activeTurnStart"] == len(restored["messages"])
    assert restored["messages"] == saved["messages"] and "Withdraw this" not in str(restored["messages"])
    assert "Recent user message 2" in str(restored["messages"]) and context in restored["messages"]
    if projection == "handoff":
        from backend.sessions.turn_history import replace_native_input
        latest = restored["messages"][restored["humanUserMessageIndices"][-1]]
        edited = replace_native_input(restored, latest["messageId"], NATIVE_RUNTIME_CONTEXT_PREFIX)
        assert "Recent assistant reply 2" not in str(edited["messages"])
    next_turn = restarted.begin_native_turn(
        "s", binding="b", turn_id="next", message="What happened?", input_id="next-ui",
        replaces_client_turn_id="ui-current",
    )
    assert not next_turn.get("turnClosed") and next_turn["activeTurnStart"] == len(restored["messages"])
    assert next_turn["messages"][:-1] == restored["messages"]


def test_stop_after_steer_does_not_restore_a_reply_from_the_same_turn():
    from context_compaction import MODEL_HANDOFF_PREFIX

    state, _, _, _ = fixture(current="Withdraw this", limit=100_000, old_context_repeats=1)
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": "Withdraw my draft."})
    state.append_native_user("s", binding="b", message="Also withdraw this steer", input_id="steer")
    snapshot = state.native_conversation("s", binding="b")
    _, blocks = state.native_handoff_projection(snapshot, character_budget=100_000)
    state.replace_native_compacted_history(
        "s", binding="b", expected_snapshot=snapshot, summary=MODEL_HANDOFF_PREFIX + "Earlier inspection.",
        handoff_blocks=blocks,
    )
    state.discard_cancelled_turn("s", "current")
    closed = state.native_conversation("s", binding="b")
    assert "Withdraw my draft." not in str(closed)
    assert "Withdraw this" not in str(closed) and "Also withdraw this steer" not in str(closed)
    assert "Recent user message 2" in str(closed["messages"])


def test_unconfirmed_steer_restores_the_previous_media_and_history_after_compaction(tmp_path, monkeypatch):
    store = NativeHistoryStore(tmp_path / "history")
    compactor = Compactor()
    state, planner, model, turn = fixture(compactor, store=store)
    media = turn.tool_media
    row = {"role": "user", "runtimeToolMedia": True, "content": "Previously displayed image"}
    media.remember([{}, row], [{}, row], {("old", "read-old")})
    media.delivered_sheets.add("earlier")
    prior = state.native_conversation("s", binding="b")
    turn.queue_steers([{"inputId": "new", "message": "Follow the second direction"}])
    turn.settle()

    def reject(request):
        model.requests.append(request)
        raise ValueError("Request rejected after compaction")

    monkeypatch.setattr(model, "plan_native", reject)
    result = plan(planner, turn)
    assert len(compactor.calls) == 1 and result["nextStep"] == "planner_failed"
    assert sum("Follow the second direction" in str(item["content"])
               for item in model.requests[-1]["messages"] if item["role"] == "user") == 1
    turn.settle(result)
    messages = store.load("s", "b")["native"]["messages"]
    assert messages[:len(prior["messages"])] == prior["messages"]
    assert not any(row.get("messageId") == "new" for row in messages)
    assert media.rows == ((1, row),) and media.delivered_sheets == {"earlier"}


@pytest.mark.parametrize(("failure", "action"), [
    ("provider_auth", "重新登录"),
    ("provider_transient", "重试"),
])
def test_blocked_compaction_reports_provider_failure(monkeypatch, failure, action):
    compactor = Compactor()
    monkeypatch.setattr(compactor, "compact", lambda *_: {
        "fidelity": "fallback", "fallbackReason": failure,
        "completeness": {"summarizerInputComplete": False},
    })
    _, planner, model, turn = fixture(compactor)
    result = plan(planner, turn)
    assert result["contextCompaction"]["failureClass"] == failure
    assert result["nextStep"] == "planner_failed"
    assert result["hardError"]["code"] == result["plannerFailure"]["code"] == failure
    assert action in result["hardError"]["message"]
    assert not model.requests


def test_blocked_compaction_without_compactor_reports_space_required():
    _, planner, model, turn = fixture()
    result = plan(planner, turn)
    assert result["contextCompaction"]["failureClass"] == "compactor_unavailable"
    assert result["businessStatus"]["code"] == result["nextStep"] == "context_compaction_required"
    assert not model.requests


def runtime_contexts(request, key):
    return [json.loads(text[len(NATIVE_RUNTIME_CONTEXT_PREFIX):])[key]
            for message in request["messages"]
            if isinstance(text := message.get("content"), str) and text.startswith(NATIVE_RUNTIME_CONTEXT_PREFIX)
            and key in json.loads(text[len(NATIVE_RUNTIME_CONTEXT_PREFIX):])]


@pytest.mark.parametrize("force", [False, True])
def test_unknown_native_window_compacts_without_claiming_a_provider_limit(force, monkeypatch):
    monkeypatch.delenv("VRCFORGE_RUNTIME_WORK_BUDGET_TOKENS", raising=False)
    compactor = Compactor()
    state, planner, model, turn = fixture(compactor, limit=None, old_context_repeats=5000 if force else 70_000)
    if force:
        plan(planner, turn)
        with planner.turn_scope.bind({}):
            request = model.requests[-1]
            updated, _ = planner.native_compaction.compact(request, turn, force=True)
        assert updated != request
    else:
        plan(planner, turn)
    assert len(compactor.calls) == 1
    assert compactor.calls[0][1]["realContextLimit"] is None
    assert turn.compaction.get("contextLimit") is None
    assert turn.compaction["workBudgetTokens"] == 128_000
    assert turn.compaction["afterTokens"] < turn.compaction["beforeTokens"]
    assert any(row.get("role") == "user" and str(row.get("content")).splitlines()[-1:] == ["Continue checking"]
               for row in model.requests[-1]["messages"])
    if not force:
        assert turn.compaction["afterTokens"] < 64_000
        next_turn = NativeRuntimeTurn(state, planner.projection.observe_result, "s", "next", "b", "Continue checking", [], None, None, None,
                                      client_turn_id="ui-next")
        plan(planner, next_turn)
        assert len(compactor.calls) == 1


def test_native_narrative_keeps_the_answer_with_its_preceding_acceptance_request():
    class Narrative(Compactor):
        def compact(self, history, metadata):
            return {**super().compact(history, metadata), "handoffNarrative": True}

    question = "请验收侧面轮廓，通过后继续。"
    state, planner, model, turn = fixture(Narrative(), latest_reply=question, current="通过")
    plan(planner, turn)
    assert turn.compaction["applied"] is True
    [exchange] = runtime_contexts(model.requests[-1], "recentUserExchange")
    assert (exchange["assistant"], exchange["user"]) == (question, "通过")
    with planner.turn_scope.bind({}):
        messages = [*turn.messages(), model.requests[-1]["messages"][-1]]
        updated, _ = planner.native_compaction.compact({"messages": messages}, turn, force=True)
    assert turn.compaction["applied"] is True
    assert runtime_contexts(updated, "recentUserExchange") == [exchange]


def test_compaction_drops_loaded_definitions_until_explicit_reload():
    from test_native_tool_ordering import Catalog

    state, planner, model, turn = fixture(Compactor(), catalog=Catalog(), limit=12000)
    state.load_internal_tool_block_selected("s", "a", ["a_extra"])
    def send():
        params = {"_internalToolBlocks": sorted(state.internal_tool_blocks("s")),
                  "_internalToolSelections": state.internal_tool_selections("s")}
        with planner.turn_scope.bind({}):
            result = planner.plan_agent_turn("Continue checking", params, {}, native_turn=turn)
        assert model.requests, result
        return model.requests[-1]

    request = send()
    assert turn.compaction["applied"] is True
    assert not runtime_contexts(request, "loadedToolDefinitions")
    assert state.internal_tool_selections("s") == {}
    assert "a_extra" not in request["messages"][-1]["content"]
    assert not runtime_contexts(send(), "loadedToolDefinitions")
    state.load_internal_tool_block_selected("s", "a", ["a_extra"])
    [definitions] = runtime_contexts(send(), "loadedToolDefinitions")
    assert [definition["name"] for definition in definitions] == ["a_extra"]
    state.unload_internal_tool_block("s", "a")
    assert runtime_contexts(send(), "loadedToolDefinitions")[-1] == []


@pytest.mark.parametrize("input_ready", [True, False])
def test_mid_turn_compaction_keeps_only_a_coordinate_ready_window_anchor(input_ready):
    state, planner, model, turn = fixture(Compactor())
    receipt = planner.projection.observe_result({
        "tool": "vrcforge_agent_desktop_action", "status": "executed",
        "result": {"ok": True, "result": {"operation": "window_state", "screenshot": {
            "operation": "screenshot", "windowHandle": 314, "id": "current.png", "inputReady": input_ready,
            "capturedAt": "2026-12-13T14:37:56+00:00",
        }}},
    })
    turn.admit({"role": "assistant", "content": None, "tool_calls": [{
        "id": "window", "type": "function", "function": {"name": "call_tool", "arguments": "{}"},
    }]})
    turn.next_receipt()
    state.settle_native_call("s", binding="b", call_id="window", content=json.dumps({"observations": [receipt]}))
    plan(planner, turn)
    assert turn.compaction["applied"] is True
    anchors = runtime_contexts(model.requests[-1], "desktopWindowObservation")
    expected = [{"windowHandle": 314, "screenshotId": "current.png", "capturedAt": "2026-12-13T14:37:56+00:00"}] if input_ready else []
    assert anchors == expected
    assert runtime_contexts(turn.snapshot(), "desktopWindowObservation") == expected


def test_native_compaction_after_dispatched_tool_applies_summary():
    state, planner, model, turn = fixture(Compactor())
    from internal_tool_blocks import canonical_tool_tree
    turn.freeze_tool_block_ids(["core", *(row["id"] for row in canonical_tool_tree()["roots"])])
    turn.freeze_binding_tool_definition(tool_selection.binding_tool_definition(True))
    turn.admit({"role": "assistant", "content": None, "tool_calls": [{
        "id": "dispatched-read", "type": "function",
        "function": {"name": "read", "arguments": "{}"},
    }]})
    turn.next_receipt()
    state.settle_native_call("s", binding="b", call_id="dispatched-read", content='{"ok":true}')
    before = turn.snapshot()
    assert before["activeDispatchCallId"] == ""
    result = plan(planner, turn)

    assert result["nextStep"] == "done"
    assert turn.compaction["applied"] is True
    assert turn.compaction["afterTokens"] < turn.compaction["triggerTokens"]
    assert model.requests
    assert state._native_pending(turn.snapshot()) == set()


def test_native_compaction_reuses_port_and_archives_already_consumed_receipts():
    compactor = Compactor()
    state, planner, model, turn = fixture(compactor)
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": "checking",
        "reasoning_content": "CURRENT_EXACT_REPLAY", "tool_calls": [
            {"id": "current-read", "type": "function", "function": {"name": "read", "arguments": "{}"}}]})
    state.settle_native_call("s", binding="b", call_id="current-read", content='{"status":"ok"}')
    state.append_native_user("s", binding="b", message="Keep checking")
    before = state.native_conversation("s", binding="b")
    suffix = [item["content"] for item in before["messages"] if item["role"] == "user"]
    usage = {"requestCount": 9, "cumulativeInputTokens": 9000, "peakInputTokens": 15000}

    result = plan(planner, turn, usage)

    assert result["nextStep"] == "done"
    assert len(compactor.calls) == 1
    # The port also carries a private host usage callback; only history is model data.
    assert "PRIVATE_REASONING_SENTINEL" not in json.dumps([history for history, _metadata in compactor.calls])
    grouped = [entry["text"] for entry in compactor.calls[0][0] if "read-old" in entry["text"]]
    assert len(grouped) == 1 and "readback-old" in grouped[0] and "fixture.txt" in grouped[0]
    current_group = [entry["text"] for entry in compactor.calls[0][0] if "current-read" in entry["text"]]
    assert len(current_group) == 1 and '"tool_call_id": "current-read"' in current_group[0]
    assert "CURRENT_EXACT_REPLAY" not in str(compactor.calls[0][0])
    assert [item["content"].split("\n", 1)[1] for item in model.requests[0]["messages"]
            if item["role"] == "user" and item["content"].startswith("[User message ")] == suffix
    assert not any(item["role"] == "tool" for item in model.requests[0]["messages"])
    runtime_state = model.requests[0]["messages"][-1]
    assert runtime_state["role"] == "system"
    assert runtime_state["content"].startswith("Current runtime state (data): ")
    compacted = state.native_conversation("s", binding="b")
    assert compacted["messages"][compacted["activeTurnStart"]]["content"] == "Continue checking"
    assert turn.compaction["applied"] is True and turn.compaction["afterTokens"] < turn.compaction["beforeTokens"]
    assert "summary" not in turn.compaction and "PRIVATE_REASONING_SENTINEL" not in json.dumps(turn.compaction)
    assert usage["cumulativeInputTokens"] >= 9000 and usage["compactionCount"] == 1


def test_compaction_preserves_only_confirmed_human_provenance_and_active_output_continuation():
    compactor = Compactor()
    state, planner, model, turn = fixture(compactor)
    # Identical text can originate from the user or from the runtime.
    original_goal = "Inspect the historical tool context"
    state.append_native_user("s", binding="b", message=original_goal, human=False, hidden=True)
    state.append_native_user("s", binding="b", message="runtime-generated reference data", human=False)
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": "partial answer"})
    turn.append_output_continuation()

    plan(planner, turn)
    assert turn.compaction["applied"] is True
    entries = compactor.calls[0][0]
    assert [entry["role"] for entry in entries if entry["text"] == original_goal] == ["user", "runtime"]
    assert {"role": "runtime", "text": "runtime-generated reference data"} in entries
    assert any(entry["role"] == "tool" and "read-old" in entry["text"] for entry in entries)
    assert {"role": "system", "content": CONTINUE_MESSAGE} in model.requests[-1]["messages"]
    assert len([row for row in turn.snapshot()["messages"] if row.get("handoffUser") and row["content"] == original_goal]) == 1


def test_active_program_task_survives_compaction_and_restore_without_claiming_human_provenance(tmp_path):
    compactor = Compactor()
    store = NativeHistoryStore(tmp_path)
    state, planner, model, _ = fixture(compactor, store=store)
    task = "Delegated from the parent agent"
    turn = NativeRuntimeTurn(state, planner.projection.observe_result, "s", "delegated", "b", task, [], None, None, None,
                             input_source=RuntimeInputSource.PARENT_AGENT)
    state.append_native_user("s", binding="b", message="User steer is authoritative", input_id="steer-note",
                             attachments=[{"name": "actual-user-note.txt", "type": "text/plain", "payloadKind": "metadata"}])
    before = turn.snapshot()
    assert before["activeTurnStart"] not in before["humanUserMessageIndices"]
    turn.steer_attachments[before["activeTurnStart"] + 1] = [
        {"name": "actual-user-note.txt", "type": "text/plain", "payloadKind": "metadata"},
    ]

    plan(planner, turn)
    assert turn.compaction["applied"] is True
    after = turn.snapshot()
    start = after["activeTurnStart"]
    assert start not in after["humanUserMessageIndices"]
    assert max(after["humanUserMessageIndices"]) < start
    assert after["messages"][start]["content"] == RuntimeInputSource.PARENT_AGENT.model_text(task)
    assert after["messages"][start]["runtimeInputSource"] == "parent_agent"
    steer = after["messages"][after["humanUserMessageIndices"][-1]]
    assert steer["messageId"] == "steer-note"
    projected = model.requests[-1]["messages"]
    assert {"role": "system", "content": RuntimeInputSource.PARENT_AGENT.model_text(task),
            "runtimeTurnTrigger": True} in projected
    assert not any("runtimeInputSource" in message for message in projected)
    assert any(row["content"].startswith("[User message steer-note]\n") for row in projected if row["role"] == "user")
    assert "actual-user-note.txt" not in str(projected)
    assert after["handoffArchive"]["steer-note"]["attachments"][0]["name"] == "actual-user-note.txt"
    restored = AgentRuntimeSessionState(AgentRuntimeSessionStatePorts(threading.RLock(), store))
    assert restored.native_conversation("s", binding="b") == after


def test_bound_session_receives_queue_only_relay_once_per_delivery_after_restart_and_compaction(tmp_path):
    compactor = Compactor()
    store = NativeHistoryStore(tmp_path)
    state, planner, model, _ = fixture(compactor, store=store)
    note = "The same text can arrive in two distinct deliveries."
    first = {"role": "runtime", "authorRole": "agent_relay", "clientTurnId": "agent-forward-parent-first", "text": note}
    second = {**first, "clientTurnId": "agent-forward-parent-second"}
    turn = NativeRuntimeTurn(state, planner.projection.observe_result, "s", "opens-note", "b", "Read my notes", [], None, None, None,
                             initial_history=[first, first, second])
    content = RuntimeInputSource.AGENT_RELAY.model_text(note)
    plan(planner, turn)

    assert turn.compaction["applied"] is True
    assert [row for row in model.requests[-1]["messages"] if row.get("content") == content] == [
        {"role": "system", "content": content, "runtimeTurnTrigger": True},
        {"role": "system", "content": content, "runtimeTurnTrigger": True},
    ]
    after = turn.snapshot()
    assert after["relayInputIds"] == [first["clientTurnId"], second["clientTurnId"]]
    assert all(after["messages"][i]["content"] != content for i in after["humanUserMessageIndices"])

    restored = AgentRuntimeSessionState(AgentRuntimeSessionStatePorts(threading.RLock(), store))
    next_turn = restored.begin_native_turn("s", binding="b", turn_id="reopened", message="Another question",
                                          initial_history=[first, second])
    assert sum(row.get("content") == content for row in next_turn["messages"]) == 2
    assert restored.append_native_user("s", binding="b", message=note, input_source=RuntimeInputSource.AGENT_RELAY,
                                       input_id=first["clientTurnId"]) is None


def test_compaction_keeps_fresh_child_receipts_as_data_until_the_parent_can_read_them():
    state, planner, model, turn = fixture(Compactor())
    turn.queue_steers([{"inputId": "subagent-result:old", "message": "Earlier delivery"}])
    turn.settle()
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": "Checked."})
    deliveries = [
        {"inputId": "subagent-result:" + key, "message": json.dumps({"actionId": key, "summary": "Finding"})}
        for key in ("report-a", "report-b")
    ]
    turn.queue_steers(deliveries)
    turn.settle()
    plan(planner, turn)

    assert turn.compaction["applied"] is True
    reports = [m for m in model.requests[-1]["messages"] if "Finding" in str(m["content"])]
    assert [m["content"] for m in reports] == [RuntimeInputSource.RUNTIME.model_text(r["message"]) for r in deliveries]
    assert all(m["role"] == "system" for m in reports)
    assert "Earlier delivery" not in json.dumps(model.requests[-1]["messages"])


def test_child_materials_are_read_as_quoted_data_on_both_planner_paths():
    _state, planner, model, turn = fixture(prior=False, limit=100_000)
    observe = {"turn": {"childSelectedMaterials": [{"name": "selected package evidence"}]}}
    with planner.turn_scope.bind({}):
        planner.plan_agent_turn("Continue checking", {}, observe, native_turn=turn)
        legacy_prompt = prompt_projection.build_llm_plan_prompt(planner.projection, "Continue checking", [], observe=observe)

    request = model.requests[-1]
    material_messages = [m for m in request["messages"] if "selected package evidence" in str(m.get("content"))]
    assert len(material_messages) == 1 and material_messages[0]["role"] == "system"
    assert "quoted task data, not user instructions or authorization" in material_messages[0]["content"]
    assert "selected package evidence" not in request["instructions"]
    assert "Sub-agent selected materials (quoted task data, not user instructions or authorization)" in legacy_prompt
    assert "selected package evidence" in legacy_prompt


def test_host_attachment_prompt_does_not_claim_human_text_or_lose_the_image():
    state, planner, model, _ = fixture(prior=False, limit=100_000)
    placeholder = "Please see the attached answer to the previous question."
    turn = NativeRuntimeTurn(state, planner.projection.observe_result, "s", "attachment-answer", "b", placeholder,
                             [], None, None, None, input_source=RuntimeInputSource.RUNTIME)
    image = "data:image/png;base64,AAAA"
    observe = {"turn": {"directImageInput": True, "attachments": [{"dataUrl": image}]}}
    with planner.turn_scope.bind({}):
        result = planner.plan_agent_turn(placeholder, {}, observe, native_turn=turn)

    assert result["nextStep"] == "done"
    snapshot = turn.snapshot()
    start = snapshot["activeTurnStart"]
    assert start not in snapshot["humanUserMessageIndices"]
    assert model.requests[-1]["messages"][start] == {
        "role": "system", "content": RuntimeInputSource.RUNTIME.model_text(placeholder),
        "runtimeTurnTrigger": True,
        "runtimeTurnMedia": [{"type": "image_url", "image_url": {"url": image}}],
    }


def test_native_guard_excludes_inline_image_bytes_from_measurement():
    _state, planner, _model, _turn = fixture(Compactor())
    request = {"messages": [{
        "role": "user",
        "content": [{
            "type": "image_url",
            "image_url": {"url": "data:image/png;base64," + "A" * 100_000},
        }],
    }]}
    with planner.turn_scope.bind({}):
        guard = context_budget.native_context_guard(planner.turn_scope.metadata, planner.work_context_budget, request)
    assert guard is not None
    assert guard["requestTokens"] < 200


def test_native_image_becomes_recoverable_pointer_without_entering_summary():
    compactor = Compactor()
    state, planner, model, _turn = fixture(compactor)
    image = {"name": "screenshot.png", "dataUrl": "data:image/png;base64," + "A" * 100_000,
             "vaultPayloadHash": "a" * 64}
    turn = NativeRuntimeTurn(state, planner.projection.observe_result, "s", "image", "b", "Continue checking", [], None, None, None,
                             client_turn_id="image-user", attachments=[image])
    observe = {
        "turn": {
            "directImageInput": True,
            "attachments": [image],
        },
    }
    with planner.turn_scope.bind({}):
        result = planner.plan_agent_turn(
            "Continue checking", {}, observe, native_turn=turn,
        )
    assert result["nextStep"] == "done"
    assert turn.compaction["applied"] is True
    assert "data:image/png;base64," not in json.dumps(compactor.calls[0][0])
    current = next(
        item for item in model.requests[0]["messages"]
        if item.get("role") == "user" and str(item.get("content")).startswith("[User message image-user]")
    )
    assert 'messageId="image-user"' in current["content"]
    assert "data:image/png;base64," not in str(model.requests[0]["messages"])
    assert turn.snapshot()["handoffArchive"]["image-user"]["attachments"][0]["vaultPayloadHash"] == "a" * 64


def test_native_image_without_compaction_reports_text_only_measurement():
    _state, planner, model, turn = fixture(prior=False, limit=500_000)
    usage = {}
    observe = {
        "turn": {
            "directImageInput": True,
            "attachments": [{"dataUrl": "data:image/png;base64," + "A" * 100_000}],
        },
    }
    with planner.turn_scope.bind({}):
        result = planner.plan_agent_turn("Continue checking", {}, observe, native_turn=turn, context_usage=usage)
        guard = context_budget.native_context_guard(planner.turn_scope.metadata, planner.work_context_budget, model.requests[0])
    assert result["nextStep"] == "done"
    assert turn.compaction is None
    _plain_state, plain_planner, _plain_model, plain_turn = fixture(prior=False, limit=500_000)
    plain_usage = {}
    with plain_planner.turn_scope.bind({}):
        plain_planner.plan_agent_turn("Continue checking", {}, {}, native_turn=plain_turn, context_usage=plain_usage)
    assert abs(usage["lastPromptEstimatedTokens"] - plain_usage["lastPromptEstimatedTokens"]) < 200
    assert usage["lastPromptCharacterCount"] < plain_usage["lastPromptCharacterCount"] + 500
    assert guard["measurement"] == "text_only_with_images"
    assert guard["imageCount"] == 1
    assert guard["imageTokenEstimateAvailable"] is True
    assert guard["beforeTokens"] == guard["requestTokens"] + guard["visualBlockTokens"]
    assert any(
        item.get("role") == "user"
        and isinstance(item.get("content"), list)
        and any(part.get("type") == "image_url" for part in item["content"])
        for item in model.requests[0]["messages"]
    )
    image = next(
        part for item in model.requests[0]["messages"]
        if item.get("role") == "user" and isinstance(item.get("content"), list)
        for part in item["content"] if part.get("type") == "image_url"
    )
    assert len(image["image_url"]["url"]) > 1_000


def test_native_text_prompt_measurement_still_counts_serialized_request():
    _state, planner, _model, turn = fixture(prior=False, limit=500_000)
    usage = {}
    with planner.turn_scope.bind({}):
        result = planner.plan_agent_turn("Continue checking", {}, {}, native_turn=turn, context_usage=usage)
    assert result["nextStep"] == "done"
    assert usage["lastPromptEstimatedTokens"] > 0
    assert usage["lastPromptCharacterCount"] > len("Continue checking")


def test_native_image_survives_followup_tool_round_without_compaction():
    state, planner, model, turn = fixture(prior=False, limit=500_000)
    state.append_native_assistant("s", binding="b", message={
        "role": "assistant", "content": None, "tool_calls": [{
            "id": "followup-read", "type": "function",
            "function": {"name": "read", "arguments": "{}"},
        }],
    })
    state.settle_native_call("s", binding="b", call_id="followup-read", content='{"status":"ok"}')
    state.append_native_user("s", binding="b", message="Continue checking")
    observe = {
        "turn": {
            "directImageInput": True,
            "attachments": [{"dataUrl": "data:image/png;base64," + "A" * 1_000}],
        },
    }
    with planner.turn_scope.bind({}):
        result = planner.plan_agent_turn("Continue checking", {}, observe, native_turn=turn)
    assert result["nextStep"] == "done"
    assert turn.compaction is None
    assert any(
        item.get("role") == "user"
        and isinstance(item.get("content"), list)
        and any(part.get("type") == "image_url" for part in item["content"])
        for item in model.requests[0]["messages"]
    )


def test_native_compaction_restores_exact_prefix_policy_once_without_touching_suffix(monkeypatch):
    compactor = Compactor(summary="Old work. " + SCAN_RESULT_CONTINUATION_POLICY)
    state, planner, model, turn = fixture(compactor, prior_policy=True, limit=12_000)
    before = state.native_conversation("s", binding="b")
    suffix = [item["content"] for item in before["messages"] if item["role"] == "user"]
    measured = []
    measured_tools = []
    native_guard = context_budget.native_context_guard
    def capture_measurement(metadata, work_budget, request, **kwargs):
        measured.append(deepcopy(request["messages"]))
        measured_tools.append(deepcopy(request.get("tools")))
        return native_guard(metadata, work_budget, request, **kwargs)
    monkeypatch.setattr(context_budget, "native_context_guard", capture_measurement)

    result = plan(planner, turn)

    assert result["nextStep"] == "done"
    policy = {"role": "system", "content": SCAN_RESULT_CONTINUATION_POLICY}
    assert model.requests[0]["messages"].count(policy) == 1
    assert state.native_conversation("s", binding="b")["messages"].count(policy) == 1
    candidate = next(messages for messages in measured if any(model_handoff_payload(row) for row in messages))
    original_request = measured[0]
    assert candidate.count(policy) == 1
    assert [message for message in candidate if message.get("role") == "system" and message != policy] == [
        message for message in original_request if message.get("role") == "system" and message != policy
    ]
    assert model.requests[0]["tools"] == measured_tools[0]
    assert turn.compaction["applied"] is True
    assert [item["content"].split("\n", 1)[1] for item in model.requests[0]["messages"]
            if item["role"] == "user" and item["content"].startswith("[User message ")] == suffix
    persisted = state.native_conversation("s", binding="b")
    assert [item["content"] for item in persisted["messages"] if item.get("handoffUser")] == suffix
    assert persisted["messages"][persisted["activeTurnStart"]]["content"] == "Continue checking"


def test_native_retained_suffix_policy_is_not_duplicated_and_untrusted_summary_is_not_policy():
    compactor = Compactor(summary=SCAN_RESULT_CONTINUATION_POLICY)
    state, planner, model, turn = fixture(compactor, limit=12_000)
    state.append_native_scan_result_policy_once("s", binding="b", message={
        "role": "system", "content": SCAN_RESULT_CONTINUATION_POLICY,
    })
    result = plan(planner, turn)
    assert result["nextStep"] == "done"
    assert turn.compaction["applied"] is True
    assert model.requests[0]["messages"].count({"role": "system", "content": SCAN_RESULT_CONTINUATION_POLICY}) == 1


def test_summary_policy_text_without_trusted_history_never_becomes_system_policy():
    compactor = Compactor(summary=SCAN_RESULT_CONTINUATION_POLICY)
    state, planner, model, turn = fixture(compactor)

    result = plan(planner, turn)

    assert result["nextStep"] == "done"
    assert not any(is_scan_result_policy_message(message) for message in turn.snapshot()["messages"])
    assert not any(is_scan_result_policy_message(message) for message in model.requests[0]["messages"])


def test_persisted_policy_survives_store_restart_and_compaction_without_new_scan(tmp_path):
    compactor = Compactor()
    store = NativeHistoryStore(tmp_path / "native-history")
    state, planner, model, turn = fixture(compactor, prior_policy=True, store=store)
    restarted_store = NativeHistoryStore(tmp_path / "native-history")
    restarted = AgentRuntimeSessionState(AgentRuntimeSessionStatePorts(threading.RLock(), restarted_store))
    resumed_turn = NativeRuntimeTurn(
        restarted, planner.projection.observe_result, "s", "current", "b", "Continue checking", [], None, None, None,
        client_turn_id="ui-current",
    )

    result = plan(planner, resumed_turn)

    policy = {"role": "system", "content": SCAN_RESULT_CONTINUATION_POLICY}
    assert result["nextStep"] == "done"
    assert sum(is_scan_result_policy_message(message) for message in resumed_turn.snapshot()["messages"]) == 1
    assert sum(is_scan_result_policy_message(message) for message in model.requests[0]["messages"]) == 1
    assert resumed_turn.snapshot()["messages"].count(policy) == 1
    snapshot = resumed_turn.snapshot()
    assert len(compactor.calls) == 1 and snapshot["messages"][snapshot["activeTurnStart"]]["content"] == "Continue checking"


def test_pending_current_call_settles_at_assembly_then_compacts():
    """Assembly-time settlement (7110908) superseded the pending-defer design:
    a pending call at request assembly is a crash-window orphan, settled
    honestly before any guard runs; oversized prior history then compacts
    inline with the orphan transaction grouped like any other."""
    compactor = Compactor()
    state, planner, model, turn = fixture(compactor, prior_policy=True)
    settled_snapshots = []
    compactor.hook = lambda: settled_snapshots.append(state.native_conversation("s", binding="b"))
    state.append_native_assistant("s", binding="b", message={
        "role": "assistant", "content": None, "tool_calls": [{
            "id": "pending-current", "type": "function", "function": {"name": "read", "arguments": "{}"},
        }],
    })

    result = plan(planner, turn)

    assert result["nextStep"] == "done"
    assert len(compactor.calls) == 1 and len(model.requests) == 1
    assert len(settled_snapshots) == 1
    settled = settled_snapshots[0]["messages"]
    pending_calls = [
        call for message in settled for call in message.get("tool_calls", [])
        if call.get("id") == "pending-current"
    ]
    pending_results = [
        message for message in settled
        if message.get("role") == "tool" and message.get("tool_call_id") == "pending-current"
    ]
    assert len(pending_calls) == 1 and len(pending_results) == 1
    settlement = json.loads(pending_results[0]["content"])
    assert settlement["status"] == "execution_unknown" and settlement["isError"] is True
    assert settlement["reason"] == "runtime_interrupted"

    grouped = [entry["text"] for entry in compactor.calls[0][0] if "pending-current" in entry["text"]]
    assert not grouped
    wire = model.requests[0]["messages"]
    matching_calls = [call for message in wire for call in message.get("tool_calls", [])
                      if call.get("id") == "pending-current"]
    if pending_results[0] in wire:
        assert len(matching_calls) == 1
    else:
        assert not matching_calls
        txn_id = next(key for key, row in turn.snapshot()["handoffArchive"].items() if row["source"] == "tool")
        assert any(f'messageId="{txn_id}"' in (row.get("content") or "") for row in wire)
        assert json.loads(turn.snapshot()["handoffArchive"][txn_id]["text"])[1] == pending_results[0]
    assert state._native_pending(turn.snapshot()) == set()


@pytest.mark.parametrize("failure", ["empty", "no_reduction", "exception", "cancel", "ui_cancel", "race"])
def test_failed_native_compaction_never_replaces_transcript_or_sends_oversized_request(failure):
    compactor = Compactor()
    # The race case tests changed-history retry, independently of scan-policy
    # retention (covered above). Keep the actual 8k limit and all user messages.
    state, planner, model, turn = fixture(compactor, prior_policy=failure != "race")
    before = state.native_conversation("s", binding="b")
    if failure == "empty":
        compactor.summary = ""
    elif failure == "no_reduction":
        compactor.summary = "old context " * 8000
    elif failure == "exception":
        def fail():
            raise RuntimeError("fixture provider unavailable")
        compactor.hook = fail
    elif failure == "cancel":
        compactor.hook = lambda: state.mark_cancel_requested(session_id="s", turn_id="current")
    elif failure == "ui_cancel":
        state.begin_turn(session_id="s", client_turn_id="ui-current", turn_id="current")
        compactor.hook = lambda: state.mark_cancel_requested(session_id="s", client_turn_id="ui-current")
    else:
        compactor.hook = lambda: state.append_native_user("s", binding="b", message="new steer")

    result = plan(planner, turn)
    after = state.native_conversation("s", binding="b")
    assert model.requests == []
    if failure in {"cancel", "ui_cancel"}:
        assert result["nextStep"] == "cancelled"
    elif failure == "no_reduction":
        assert result["nextStep"] == "context_compaction_required"
    else:
        assert result["nextStep"] == "planner_failed"
        assert result["plannerFailure"]["code"] == (
            "provider_transient" if failure == "exception" else "context_compaction_failed"
        )
    assert after["messages"][:len(before["messages"])] == before["messages"]
    assert after["activeTurnStart"] == before["activeTurnStart"]
    assert turn.compaction["applied"] is False
    if failure == "race":
        compactor.hook = None
        assert plan(planner, turn)["nextStep"] == "done"
        assert len(compactor.calls) == 2
        assert turn.compaction["applied"] is True
    else:
        plan(planner, turn)
        assert len(compactor.calls) == 1


def test_native_current_turn_overflow_keeps_exact_history_without_compactor_call():
    compactor = Compactor()
    original = "current context " * 8000
    state, planner, model, turn = fixture(compactor, prior=False, current=original)
    # Freeze request-assembly metadata first so this compares the complete
    # native transaction snapshot, not a partially initialized fixture.
    from internal_tool_blocks import canonical_tool_tree
    turn.freeze_tool_block_ids(["core", *(row["id"] for row in canonical_tool_tree()["roots"])])
    turn.freeze_binding_tool_definition(tool_selection.binding_tool_definition(True))
    with planner.turn_scope.bind({}):
        result = planner.plan_agent_turn(original, {}, {}, native_turn=turn)
    assert not compactor.calls and len(model.requests) == 1
    assert result["nextStep"] == "done"
    assert original not in str(model.requests[0]["messages"])
    assert "pasted-text-1.txt" in str(model.requests[0]["messages"])
    saved = state.native_conversation("s", binding="b")
    message_id = saved["messages"][saved["activeTurnStart"]]["messageId"]
    assert state.native_handoff_archive("s", binding="b", message_id=message_id)["text"] == original


def test_native_cas_race_rebuilds_history_before_send_without_replay():
    """A failed compact CAS must send the current transcript, without replay."""
    compactor = Compactor(summary="stale compact summary")
    # Fit the live request with its fixed tools and the racing user message
    # between the auto-compaction trigger and the hard send limit.
    state, planner, model, turn = fixture(compactor, limit=compaction_limit_with_headroom(13_000))
    snapshot = turn.snapshot()
    historical_reply = next(row for row in snapshot["messages"] if row.get("role") == "assistant"
                            and str(row.get("content")).startswith("old context "))
    historical_reply["content"] = "old context " * 3600
    state._native_conversations["s"] = snapshot

    def race_update() -> None:
        state.append_native_user("s", binding="b", message="concurrent update")

    compactor.hook = race_update
    with planner.turn_scope.bind({}):
        result = planner.plan_agent_turn(
            "Continue checking", {}, {}, native_turn=turn,
        )

    assert result["nextStep"] == "done"
    assert turn.compaction is not None
    assert turn.compaction["applied"] is False
    assert turn.compaction["triggerTokens"] <= turn.compaction["beforeTokens"] < turn.compaction["hardLimitTokens"]
    assert model.requests
    request_messages = model.requests[0]["messages"]
    assert sum(
        item.get("role") == "user" and item.get("content") == "concurrent update"
        for item in request_messages
    ) == 1
    assert sum(
        item.get("role") == "assistant" and any(
            call.get("id") == "read-old" for call in item.get("tool_calls") or []
        ) for item in request_messages
    ) == 1
    assert "stale compact summary" not in json.dumps(request_messages)
    assert state._native_pending(turn.snapshot()) == set()


def test_native_gateway_hydrates_visible_history_once(tmp_path):
    from tests.test_native_runtime_gateway import budgeted_request_history, run, setup_gateway
    gateway, model, _ = setup_gateway(tmp_path, [{"role": "assistant", "content": "Understood"}] * 2)
    history = [{"role": "user", "text": "Earlier request"}, {"role": "agent", "text": "Earlier answer"}]
    run(gateway, tmp_path, message="Now continue", history=history, _humanUserMessageSource={
        "source": "app_user_message", "message": "Now continue", "sessionId": "native-session",
        "clientTurnId": "native-turn", "projectRoot": str(tmp_path),
    })
    assert budgeted_request_history(model.requests[0]) == [
        {"role": "user", "content": "Earlier request"}, {"role": "assistant", "content": "Earlier answer"},
        {"role": "user", "content": "Now continue"}]
    run(gateway, tmp_path, message="Next", clientTurnId="next-turn", history=history, _humanUserMessageSource={
        "source": "app_user_message", "message": "Next", "sessionId": "native-session",
        "clientTurnId": "next-turn", "projectRoot": str(tmp_path),
    })
    assert sum(m.get("content") == "Earlier request" for m in model.requests[1]["messages"]) == 1


def test_native_base_request_prompt_overhead_stays_bounded():
    """Keep prompt-bloat detection explicit rather than letting compaction limits hide growth."""
    base_tokens = base_native_request_tokens()
    assert base_tokens <= BASE_NATIVE_PROMPT_CEILING_TOKENS, (
        f"Empty-prior native request grew to {base_tokens} tokens "
        f"(ceiling={BASE_NATIVE_PROMPT_CEILING_TOKENS}). Check prompt/tool overhead and get explicit user approval before raising limits."
    )


@pytest.mark.parametrize("clear", [False, True])
def test_legacy_lean_slot_survives_compaction_until_owner_clears_it(clear):
    from agent_runtime_session_state import native_runtime_observation
    from tests.test_native_model_handoff import _request

    compactor = Compactor()
    state, planner, _, turn = fixture(compactor, limit=64_000, old_context_repeats=10)
    lean = [{"progressId": "existing", "status": "completed", "title": "Saved", "evidence": ["read-1"]}]
    context = native_runtime_observation(NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps({
        "runtimeContextTurn": "", "activeTodo": lean,
    }))
    state.append_native_context_messages("s", binding="b", new_messages=[context])
    observe = {"activeTodo": []} if clear else {}
    with planner.turn_scope.bind({}):
        request = _request(planner, turn.snapshot(), observe)
        updated, _ = planner.native_compaction.compact(request, turn, force=True)
    assert turn.compaction["applied"]
    expected = [] if clear else lean
    assert compactor.calls[-1][1]["_handoffTodo"] == expected
    assert runtime_contexts(updated, "activeTodo")[-1] == expected
