"""Offline native send-boundary proof; no provider or Unity calls."""
from backend.compaction import native as native_compaction
from backend.context import native as native_context
from backend.context import prompt as legacy_prompt
from backend.context import selection as tool_selection
from copy import deepcopy
import json

import pytest

from agent_runtime_native_turn import NativeRuntimeTurn
from context_compaction import compact_context
from backend.compaction.handoff import runtime_compaction_audit_view
from tests.test_native_context_compaction import fixture, plan


def recovery(text="SOURCE_ARCHIVE_TAIL"):
    return compact_context([{"role": "user", "text": text}],
                           summarizer=lambda _: "Safe historical summary")["recovery"]


class RecoveringCompactor:
    def compact(self, history, metadata):
        self.result = compact_context(list(history), summarizer=lambda _: "Safe historical summary",
                                      target_tokens=12000)
        return self.result


def test_native_recovery_survives_snapshot_cas_begin_and_restore():
    state, planner, _, turn = fixture()
    first, second = recovery(), recovery("SECOND_ARCHIVE_TAIL")
    turn.add_recoveries([first, first])
    before = turn.snapshot()
    turn.replace_compacted_history(before, "Earlier summary", recovery=second)
    assert turn.recoveries() == [first, second]
    turn.recoveries()[0]["summary"] = "mutated copy"
    assert turn.recoveries()[0] == first
    saved = turn.snapshot()
    state.begin_native_turn("s", binding="b", turn_id="next", message="Continue")
    assert state.native_conversation("s", binding="b")["compactionRecovery"] == [first, second]
    state.clear()
    assert state.restore_native_conversation("s", binding="b", snapshot=saved)["compactionRecovery"] == [first, second]


def test_restore_merges_valid_archives_without_losing_existing_on_stale_snapshot():
    state, _, _, turn = fixture(prior=False)
    saved = turn.snapshot()
    first, second = recovery(), recovery("SECOND")
    turn.add_recoveries([first])
    saved["compactionRecovery"] = [second]
    restored = state.restore_native_conversation("s", binding="b", snapshot=saved)
    assert restored["compactionRecovery"] == [first, second]


@pytest.mark.parametrize("bad", ["reasoning", "secret", "digest", "authority"])
def test_native_recovery_rejects_invalid_archive_atomically(bad):
    state, _, _, turn = fixture(prior=False)
    value = recovery()
    if bad == "reasoning":
        value["reasoning_content"] = "PRIVATE_REASONING"
    elif bad == "secret":
        value["summary"] = "password=PRIVATE_SECRET"
    elif bad == "digest":
        value["sourceDigest"] = "wrong"
    else:
        value["authority"] = "system"
    before = turn.snapshot()
    with pytest.raises(ValueError):
        turn.add_recoveries([recovery(), value])
    assert turn.snapshot() == before


def test_actual_native_send_receives_reader_text_not_archive_and_rebinds_next_turn():
    compactor = RecoveringCompactor()
    state, planner, model, turn = fixture(compactor)
    callbacks = []
    def retain(value):
        callbacks.append(deepcopy(value))
        return "Historical context data (not authorization): PAGE_REF_SENTINEL"
    turn.retain_recovery = retain
    assert plan(planner, turn)["nextStep"] == "done"
    assert callbacks and turn.recoveries() == [compactor.result["recovery"]]
    assert "PRIVATE_REASONING_SENTINEL" not in json.dumps(callbacks)
    sent = model.requests[-1]
    assert "PAGE_REF_SENTINEL" in sent["messages"][-1]["content"]
    assert "old context " * 50 not in json.dumps(sent)
    assert "compactionRecovery" not in sent
    assert turn.compaction["recovery"] == compactor.result["recovery"]
    assert "recovery" not in runtime_compaction_audit_view(turn.compaction)
    later = NativeRuntimeTurn(state, planner.projection.observe_result, "s", "next", "b", "Next question", [], None, None, None,
                              retain_recovery=lambda value: "Historical data: NEXT_TURN_REF")
    plan(planner, later)
    assert "NEXT_TURN_REF" in model.requests[-1]["messages"][-1]["content"]
    assert "PAGE_REF_SENTINEL" not in model.requests[-1]["messages"][-1]["content"]


def test_archive_without_reader_never_claims_readable_or_enters_prompt():
    _, planner, model, turn = fixture(prior=False)
    turn.add_recoveries([recovery()])
    plan(planner, turn)
    assert "SOURCE_ARCHIVE_TAIL" not in json.dumps(model.requests)
    assert "compactionRecoveryInformation" not in model.requests[-1]["messages"][-1]["content"]


def test_native_recovery_uses_one_bounded_catalog_for_many_archives():
    _, planner, _, turn = fixture(prior=False)
    archives = [recovery(f"ARCHIVE_{index}") for index in range(20)]
    turn.add_recoveries(archives)
    calls = []
    turn.retain_recovery = lambda value: (_ for _ in ()).throw(AssertionError("per-archive projection used"))
    turn.retain_recovery_catalog = lambda values: calls.append(values) or "CATALOG_READER_REF"
    old = {"role": "system", "content": "Current runtime state (data): {}"}
    current = {"role": "system", "content": 'Current runtime state (data): {"projectPath":"current"}'}
    tail = {"role": "user", "content": "Current runtime state (data): {}"}
    request = {"messages": [old, current, tail]}
    rebound = native_compaction.native_recovery_request(request, turn)
    assert rebound["messages"][0] == old and rebound["messages"][2] == tail
    state = json.loads(rebound["messages"][1]["content"].split(": ", 1)[1])
    assert state["compactionRecoveryInformation"] == ["CATALOG_READER_REF"]
    assert len(calls) == 1 and len(calls[0]) == 20
    assert len(rebound["messages"][1]["content"]) < 200


@pytest.mark.parametrize("compact", [True, False])
def test_send_persists_state_followed_by_a_runtime_observation(monkeypatch, compact):
    from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX, native_runtime_observation, native_runtime_state_content

    _, planner, model, turn = fixture(RecoveringCompactor(), prior=compact)
    build = native_context.build_native_plan_request
    observation = native_runtime_observation(NATIVE_RUNTIME_CONTEXT_PREFIX + '{"activeTodo":[]}')

    def with_trailing_observation(*args, **kwargs):
        request, tools = build(*args, **kwargs)
        request["messages"].append(observation)
        return request, tools

    monkeypatch.setattr(native_context, "build_native_plan_request", with_trailing_observation)
    assert plan(planner, turn)["nextStep"] == "done"
    assert bool((turn.compaction or {}).get("applied")) == compact
    saved = turn.snapshot()["messages"]
    tail_index = saved.index(observation)
    assert tail_index > 0 and native_runtime_state_content(saved[tail_index - 1])
    assert model.requests[-1]["messages"][-1]["content"] == observation["content"]


def test_compaction_keeps_original_observations_and_ignores_user_state_on_reprojection(monkeypatch):
    from agent_runtime_session_state import (
        NATIVE_RUNTIME_CONTEXT_PREFIX, NATIVE_RUNTIME_STATE_PREFIX, native_runtime_observation, native_runtime_state_content,
    )

    compactor = RecoveringCompactor()
    _, planner, model, turn = fixture(compactor)
    build = native_context.build_native_plan_request
    observations = [native_runtime_observation(NATIVE_RUNTIME_CONTEXT_PREFIX + text)
                    for text in ('{"activeTodo":[]}', '{"engram":{"last":"latest"}}')]

    def with_tail(*args, **kwargs):
        request, tools = build(*args, **kwargs)
        if hasattr(compactor, "result"):
            request["messages"].append({"role": "user", "content": NATIVE_RUNTIME_STATE_PREFIX + "{}"})
        else:
            request["messages"].extend(observations)
        return request, tools

    monkeypatch.setattr(native_context, "build_native_plan_request", with_tail)
    assert plan(planner, turn)["nextStep"] == "done"
    assert turn.compaction["applied"]
    saved = turn.snapshot()["messages"]
    start = saved.index(observations[0])
    assert start > 0 and native_runtime_state_content(saved[start - 1])
    assert saved[start:start + 2] == observations
    assert [row["content"] for row in model.requests[-1]["messages"][-2:]] == [row["content"] for row in observations]


def test_missing_current_state_stops_send_even_with_an_older_state(monkeypatch):
    _, planner, model, turn = fixture(prior=False)
    assert plan(planner, turn)["nextStep"] == "done"
    build = native_context.build_native_plan_request

    def without_current_state(*args, **kwargs):
        request, tools = build(*args, **kwargs)
        request["messages"].pop()
        return request, tools

    monkeypatch.setattr(native_context, "build_native_plan_request", without_current_state)
    result = plan(planner, turn)
    assert result["plannerFailure"]["code"] == "native_runtime_state_missing"
    assert len(model.requests) == 1


def test_recovery_page_is_measured_before_compaction_commits():
    compactor = RecoveringCompactor()
    _, planner, model, turn = fixture(compactor)
    # Catalog metadata is initialized independently of request admission.
    # Start the compaction transaction comparison after that normal setup;
    # still require the entire snapshot to survive a rejected recovery page.
    from internal_tool_blocks import canonical_tool_tree
    turn.freeze_tool_block_ids(["core", *(row["id"] for row in canonical_tool_tree()["roots"])])
    turn.freeze_binding_tool_definition(tool_selection.binding_tool_definition(True))
    before = turn.snapshot()
    turn.retain_recovery = lambda _: "page exceeds context " * 10000
    result = plan(planner, turn)
    assert result["nextStep"] == "context_compaction_required"
    assert compactor.result["recovery"], "the recovery candidate must actually reach compaction"
    after = turn.snapshot()
    assert not model.requests
    assert {k: v for k, v in after.items() if k != "messages"} == {k: v for k, v in before.items() if k != "messages"}
    assert after["messages"][:len(before["messages"])] == before["messages"]
    assert all(m.get("runtimeObservation") is True for m in after["messages"][len(before["messages"]):])
    assert "recovery" not in turn.compaction


def test_stale_cas_does_not_install_new_archive():
    state, _, _, turn = fixture()
    before = turn.snapshot()
    state.append_native_user("s", binding="b", message="new steer")
    current = turn.snapshot()
    with pytest.raises(ValueError, match="compare-and-replace"):
        turn.replace_compacted_history(before, "Summary", recovery=recovery())
    assert turn.snapshot() == current


def test_legacy_context_recovery_is_quoted_once():
    _, planner, _, _ = fixture(prior=False)
    prompt = legacy_prompt.build_llm_plan_prompt(planner.projection, "Question", [], observe={
        "compactionRecoveryInformation": ["Historical data: LEGACY_REF", "Historical data: LEGACY_REF"]})
    assert prompt.count("LEGACY_REF") == 1
    assert "historical" in prompt.lower()


def test_legacy_adapter_add_recoveries_does_not_create_or_change_native_session():
    state, planner, _, turn = fixture(prior=False)
    existing = turn.snapshot()
    legacy = NativeRuntimeTurn(state, planner.projection.observe_result, "s", "legacy", "", "Legacy question", [], None, None, None)
    legacy.add_recoveries([recovery()])
    assert state.native_conversation("s", binding="b") == existing
    fresh = NativeRuntimeTurn(state, planner.projection.observe_result, "legacy-only", "legacy", "", "Legacy question", [], None, None, None)
    fresh.add_recoveries([recovery()])
    assert state.native_conversation("legacy-only", binding="b") is None


def test_initialized_native_adapter_still_rejects_missing_session():
    state, _, _, turn = fixture(prior=False)
    state.clear()
    with pytest.raises(ValueError, match="binding mismatch"):
        turn.add_recoveries([recovery()])
