"""Large-window native requests keep old evidence accessible without replaying its full body."""

import json
from dataclasses import replace

from agent_handoff_operations import lookup_native_handoff_receipt
from agent_tool_result_reader import bind_tool_result_context, read_tool_result
from backend.context.budget import native_context_guard
from backend.context.observations import sanitize_planner_observation_text
from tests.test_native_context_compaction import Compactor, fixture, plan


def add_group(state, number, *, size=9_000, kinds=("skill",)):
    results = {}
    calls = []
    for index, kind in enumerate(kinds):
        call_id = f"call-{number}-{index}"
        calls.append({"id": call_id, "type": "function", "function": {"name": "read", "arguments": "{}"}})
        observation = {
            "kind": kind, "actionId": "reused", "runtimeTool": "read", "status": "executed",
            "outcome": {"status": "failed" if kind == "error" else "ok"},
            "summary": f"result {number}", "observation": call_id + "." * size,
        }
        if kind == "error":
            observation["kind"] = "skill"
        results[call_id] = json.dumps({"observations": [observation]})
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "tool_calls": calls})
    state.settle_native_calls("s", binding="b", results=results)


def observations(messages):
    return {row["tool_call_id"]: json.loads(row["content"])["observations"][0]
            for row in messages if row.get("role") == "tool"}


def test_only_old_successful_bodies_change_and_read_back_by_exact_call(monkeypatch):
    monkeypatch.setenv("VRCFORGE_RUNTIME_WORK_BUDGET_TOKENS", "16000")
    state, planner, model, turn = fixture(Compactor(), prior=False, limit=1_048_576)
    add_group(state, 0, kinds=("skill", "write", "error"))
    for i in range(1, 10):
        add_group(state, i)
    raw = observations(turn.messages())
    usage = {}
    plan(planner, turn, usage)
    sent = observations(model.requests[-1]["messages"])
    assert sent.keys() == raw.keys()
    assert sent["call-0-0"].get("observationTruncated") is True
    for key in ("call-0-1", "call-0-2", "call-8-0", "call-9-0"):
        assert sent[key] == raw[key]
    assert observations(turn.messages()) == raw
    assert usage["nativeContextGuard"]["shortenedToolResults"] > 0
    with bind_tool_result_context("s", "current", "", [],
                                  handoff_lookup=lambda _, identity: lookup_native_handoff_receipt(turn.snapshot(), identity)):
        for key, item in sent.items():
            if item.get("observationTruncated"):
                page = read_tool_result(item["observationRead"]["arguments"], sanitize=sanitize_planner_observation_text)
                assert json.loads(page["text"])["observation"] == raw[key]["observation"]
    add_group(state, 10, size=20)
    plan(planner, turn)
    following = observations(model.requests[-1]["messages"])
    assert all(following[key] == value for key, value in sent.items())


def test_large_window_compacts_remaining_history_without_reducing_capacity(monkeypatch):
    monkeypatch.setenv("VRCFORGE_RUNTIME_WORK_BUDGET_TOKENS", "16000")
    compactor = Compactor()
    state, planner, model, turn = fixture(compactor, prior=False, limit=1_048_576)
    for i in range(12):
        add_group(state, i, kinds=("skill", "write"))
    usage = {}
    plan(planner, turn, usage)
    assert len(compactor.calls) == 1
    assert turn.compaction["applied"] and not turn.compaction["pressure"]
    assert turn.compaction["triggerTokens"] == 32_000
    assert turn.compaction["hardLimitTokens"] == 996_148
    assert turn.compaction["beforeTokens"] < 891_290
    assert any(row.get("content") == "Continue checking" for row in turn.messages())
    assert any(row.get("role") == "user" and row["content"].endswith("\nContinue checking")
               for row in model.requests[-1]["messages"])
    assert usage["nativeContextGuard"]["contextLimit"] == 1_048_576


def test_history_without_shortenable_reads_still_uses_the_budget_and_can_continue_on_failure(monkeypatch):
    monkeypatch.setenv("VRCFORGE_RUNTIME_WORK_BUDGET_TOKENS", "16000")
    compactor = Compactor(summary="")
    state, planner, model, turn = fixture(compactor, prior=False, limit=1_048_576)
    for i in range(16):
        add_group(state, i, kinds=("write",))
    raw = observations(turn.messages())
    assert plan(planner, turn)["nextStep"] == "done"
    assert len(compactor.calls) == 1
    assert observations(model.requests[-1]["messages"]) == raw
    add_group(state, 16)
    assert plan(planner, turn)["nextStep"] == "done"
    assert len(compactor.calls) == 1


def test_receipt_before_history_shortening_cannot_pin_the_new_estimate():
    _, planner, _, _ = fixture(prior=False, limit=1_048_576)
    with planner.turn_scope.bind({}):
        metadata = replace(planner.turn_scope.metadata, provider="test", model="large", provider_route="route")
    request = {"messages": [{"role": "user", "content": "current"}]}
    previous = {"sessionId": "s", "providerRoute": "route", "observedProvider": "test", "observedModel": "large",
                "observedInputTokens": 600_000, "requestTokens": 500_000, "messageCount": 1,
                "contextLimit": 1_048_576, "shortenedToolResults": 1}
    guard = native_context_guard(metadata, 128_000, request, session_id="s", prior_measurement=previous)
    assert guard["beforeTokens"] == guard["requestTokens"]
    assert "softProjectedTokens" not in guard
