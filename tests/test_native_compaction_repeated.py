from tests.test_native_context_compaction import Compactor, compaction_limit_with_headroom, fixture, plan
from tests.test_native_model_handoff import _pair


def test_success_does_not_exhaust_compaction_for_new_history_in_same_turn():
    compactor = Compactor()
    state, planner, model, turn = fixture(compactor)
    usage = {}
    assert plan(planner, turn, usage)["nextStep"] == "done"
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": None,
        "tool_calls": [{"id": "large-older-read", "type": "function", "function": {"name": "read", "arguments": "{}"}}]})
    state.settle_native_call("s", binding="b", call_id="large-older-read", content="New settled observation " * 5000)
    for index in range(100, 106):
        _pair(state, index)
    assert plan(planner, turn, usage)["nextStep"] == "done"
    assert len(compactor.calls) == 2
    assert len(model.requests) == 2
    assert usage["compactionCount"] == 2
    assert turn.compaction["applied"] is True
    second_history, metadata = compactor.calls[1]
    assert metadata["_priorHandoff"] == compactor.summary
    assert all(compactor.summary not in item["text"] for item in second_history)
    recovery = metadata["_recoveryHistory"]
    assert any(compactor.summary in item["text"] for item in recovery)
    assert [recovery[index] for index in metadata["_handoffArchiveIndices"]] == list(second_history)


def test_failed_compaction_is_not_retried_against_unchanged_history():
    compactor = Compactor(summary="")
    from agent_runtime_native_turn import NativeRuntimeTurn

    state, planner, _model, turn = fixture(compactor)
    assert plan(planner, turn)["plannerFailure"]["code"] == "context_compaction_failed"
    resumed = NativeRuntimeTurn(state, planner.projection.observe_result, "s", "current", "b", "", [], None, None, None, compaction_only=True)
    pause = plan(planner, resumed)
    assert pause["nextStep"] == "paused"
    assert pause["businessStatus"]["code"] == "suppressed_after_attempt"
    assert len(compactor.calls) == 1


def test_failed_compaction_can_retry_after_new_settled_history_in_same_turn():
    compactor = Compactor(summary="")
    old_context_repeats = 3600
    state, planner, model, turn = fixture(
        compactor, limit=compaction_limit_with_headroom(13_000), old_context_repeats=old_context_repeats,
    )
    assert plan(planner, turn)["nextStep"] == "done"
    assert len(compactor.calls) == 1
    first = turn.compaction
    assert first["triggerTokens"] <= first["beforeTokens"] < first["hardLimitTokens"]
    assert first["failureClass"] == "schema_privacy"
    assert first["applied"] is False
    [uncompressed] = model.requests
    assert any(row.get("content") == "old context " * old_context_repeats for row in uncompressed["messages"])

    compactor.summary = "Earlier task: inspected fixture; no writes approved."
    state.append_native_assistant("s", binding="b", message={
        "role": "assistant", "content": "NEW_SETTLED_RESULT",
    })
    assert plan(planner, turn)["nextStep"] == "done"
    assert len(compactor.calls) == 2
    assert len(model.requests) == 2
    assert turn.compaction["applied"] is True
    import json
    from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX
    assert any(
        row.get("content") == "NEW_SETTLED_RESULT"
        or (
            isinstance(row.get("content"), str)
            and row["content"].startswith(NATIVE_RUNTIME_CONTEXT_PREFIX)
            and json.loads(row["content"][len(NATIVE_RUNTIME_CONTEXT_PREFIX):]).get("priorAssistantText") == "NEW_SETTLED_RESULT"
        )
        for row in model.requests[-1]["messages"]
    )
