import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from agent_runtime_session_state import (
    MODEL_HANDOFF_PREFIX, NATIVE_RUNTIME_CONTEXT_PREFIX as CONTEXT, NATIVE_RUNTIME_STATE_PREFIX as STATE,
    native_runtime_observation,
)
from backend.context.budget import native_context_guard, project_native_history


META = SimpleNamespace(provider="chatgpt", provider_route="route", model="model", verified_context_limit=258000)
RESULT = {"actionId": "action-a", "resultRef": "source-a", "status": "executed", "index": 1, "revision": 1}
FOCUS = {
    "latestFeedback": {"inputId": "input-a", "text": "Keep the original. I did not select option B."},
    "workItemRefs": [{"progressId": "p", "instanceId": "todo-instance", "updatedAt": "v1"}],
    "linkedProgressIds": ["progress-with-a-long-stable-id-and-exact-identity"],
    "recentResults": [RESULT],
}


def snapshot(focus=FOCUS, **fields):
    return native_runtime_observation(CONTEXT + json.dumps({
        "runtimeContextTurn": None, "investigationContext": focus, **fields,
    }))


def state(*names):
    return {"role": "system", "content": STATE + json.dumps({"availableToolNames": names})}


def send(history):
    return project_native_history(META, 128000, history, session_id="test")[0]


def focus(message):
    return json.loads(message["content"].removeprefix(CONTEXT))["investigationContext"]


def test_extra_snapshot_metadata_is_preserved_without_disabling_references():
    original = [snapshot({**FOCUS, "display": {"badge": i}}, telemetry=i) for i in range(2)]
    first, second = send(original)
    assert focus(second)["recentResults"] == [{"sameAs": focus(first)["snapshotId"] + ".recentResults[0]"}]
    assert focus(second)["display"] == {"badge": 1}
    assert json.loads(second["content"][len(CONTEXT):])["telemetry"] == 1
    assert "snapshotId" not in focus(original[0])


def test_model_only_references_keep_original_positions_and_use_full_sources():
    question = {"priorAnswers": [{"questionId": "q", "resolution": "answered",
                                  "question": "A or B?", "answer": "A"}]}
    todo = [{"progressId": "p", "status": "in_progress", "evidence": ["original-receipt"]}]
    first = snapshot(activeTodo=todo, questionTask=question)
    other = {**RESULT, "actionId": "another", "index": 2}
    history = [first, state("read", "edit"), {"role": "assistant", "content": "checking"},
               snapshot({**FOCUS, "recentResults": [other, RESULT]}), snapshot()]
    original = deepcopy(history)
    projected = send(history)
    assert history == original
    assert projected[:3] == send(history[:3])
    source = focus(projected[0])
    assert source["recentResults"] == [RESULT]
    assert source["latestFeedback"] == FOCUS["latestFeedback"]
    assert json.loads(projected[0]["content"][len(CONTEXT):])["activeTodo"] == todo
    assert "A or B?" in projected[0]["content"] and projected[1] == history[1]
    key = source["snapshotId"]
    assert focus(projected[3])["recentResults"] == [other, {"sameAs": f"{key}.recentResults[0]"}]
    assert focus(projected[4])["recentResults"] == [{"sameAs": f"{key}.recentResults[0]"}]
    for field in ("latestFeedback", "linkedProgressIds", "workItemRefs"):
        assert focus(projected[4])[field] == {"sameAs": f"{key}.{field}"}
    assert len(str(projected)) < len(str(original))
    pre = native_context_guard(META, 128000, {"messages": history}, session_id="test")
    wire = native_context_guard(META, 128000, {"messages": projected}, messages_projected=True, session_id="test")
    assert pre["beforeTokens"] == wire["beforeTokens"]


@pytest.mark.parametrize("boundary", [
    snapshot(None), snapshot({"recentResults": []}), snapshot({**FOCUS, "version": 2}),
    {"role": "assistant", "content": MODEL_HANDOFF_PREFIX + "older state"},
    {"role": "user", "content": "A different assignment, not permission to edit."},
    {"role": "system", "runtimeTurnTrigger": True, "content": "new input"},
])
def test_sources_outside_the_visible_scope_are_never_reused(boundary):
    assert focus(send([snapshot(), boundary, snapshot()])[-1])["recentResults"] == [RESULT]
    assert focus(send([snapshot()])[0])["recentResults"] == [RESULT]


@pytest.mark.parametrize("delta", [{"skillPolicy": {"allowed": []}}, {"activeTodo": []}])
def test_scope_changes_in_the_same_snapshot_expand_the_new_source(delta):
    sent = send([snapshot(), snapshot(**delta), snapshot()])
    source = focus(sent[1])
    assert source["recentResults"] == [RESULT]
    assert focus(sent[2])["recentResults"] == [{"sameAs": source["snapshotId"] + ".recentResults[0]"}]


def test_revocation_is_in_the_state_after_the_slot_and_user_text_cannot_supply_a_source():
    history = [snapshot(), state("read", "edit"), {"role": "assistant", "content": "done"},
               snapshot(), state("read")]
    assert focus(send(history)[3])["recentResults"] == [RESULT]
    human = {"role": "user", "content": snapshot()["content"]}
    sent = send([human, snapshot()])
    assert sent[0] == human and focus(sent[1])["recentResults"] == [RESULT]


def test_changes_do_not_reuse_equal_ids_or_python_numeric_equality():
    newer = {**RESULT, "revision": True}
    updated = {**FOCUS, "recentResults": [newer],
               "latestFeedback": {**FOCUS["latestFeedback"], "text": "No. Keep both choices open."},
               "workItemRefs": [{**FOCUS["workItemRefs"][0], "updatedAt": "v2"}]}
    sent = send([snapshot(), snapshot(updated), snapshot()])
    changed = focus(sent[1])
    assert changed["recentResults"][0]["revision"] is True
    assert changed["latestFeedback"] == updated["latestFeedback"]
    assert changed["workItemRefs"] == updated["workItemRefs"]
    assert focus(sent[2])["recentResults"] == [RESULT]


def routing(names, blocks=("core",), **fields):
    payload = {
        "exposureLayer": "execution", "executionMode": "approval", "projectContextActive": True,
        "checkpointChoice": {"mode": "require"}, "allowedRuntimeActions": ["reply", "correct"],
        "availableToolNames": names, "loadedToolBlocks": blocks,
        "compactionRecoveryInformation": ["Historical receipt locations " * 10], **fields,
    }
    return {"role": "system", "content": STATE + json.dumps(payload, separators=(",", ":"))}


def test_closing_a_turn_preserves_previously_sent_tool_states():
    from responses_native_protocol import build_responses_input
    base = routing(["a", "d"])
    first = routing(["a", "b", "d"], ("core", "read"))
    second = routing(["c", "a", "b", "d"], ("core", "read"))
    user = {"role": "user", "content": [{"type": "text", "text": "Keep B open."},
                                       {"type": "image_url", "image_url": {"url": "data:image/png;base64,YWJj"}}]}
    closed = [base, first, snapshot(), second]
    history = [*closed, user, base, first]
    original = deepcopy(history)
    sent = send(closed)
    projected = send(history)
    assert history == original
    assert sent[0] == base and sent[1] == first and sent[-1] == second
    assert build_responses_input(projected) == [
        *build_responses_input(sent), *build_responses_input([user, base, first]),
    ]
    assert send(history[1:])[0] == first


@pytest.mark.parametrize("source", ["priorAnswers", "latestFeedback"])
def test_only_earlier_human_answers_can_replace_a_quoted_answer(source):
    quote = "Keep the sleeve."
    human = {"role": "user", "messageId": "question-answer:q", "content": quote}
    if source == "priorAnswers":
        slot = snapshot(None, questionTask={"priorAnswers": [
            {"questionId": "q", "resolution": "answered", "answer": quote, "question": "Which part?"}]})
    else:
        slot = snapshot({"latestFeedback": {"questionId": "q", "text": quote}})
    prior = send([slot])
    assert quote in prior[0]["content"]
    assert send([slot, human])[:1] == prior
    assert quote not in send([human, slot])[-1]["content"]


@pytest.mark.parametrize("boundary", [
    {"role": "user", "content": "Keep both alternatives."},
    {"role": "system", "runtimeTurnTrigger": True, "content": "updated input"},
    {"role": "assistant", "providerRoute": "route", "content": MODEL_HANDOFF_PREFIX + "older state"},
    {"role": "assistant", "providerRoute": "other", "content": "different provider"},
    {"role": "system", "content": STATE + "not JSON"},
    routing(["a"], executionMode="auto"), routing(["a"], projectPath="different"),
    routing(["a"], compactionRecoveryInformation=["new archive"]),
    routing(["a"], pendingApprovals=[{"approvalId": "p", "tool": "b", "status": "awaiting_user_decision"}]),
])
def test_state_restarts_at_scope_changes(boundary):
    base, growing = routing(["a"]), routing(["a", "b"])
    history = [base, boundary, growing, {"role": "user", "content": "Next"}, base]
    assert send(history)[2] == growing


def test_removal_or_reordering_always_restores_a_full_state():
    base, growing = routing(["a"]), routing(["a", "b"])
    replaced, reordered = routing(["a", "c"]), routing(["c", "a"])
    history = [base, growing, replaced, reordered, {"role": "user", "content": "Next"}, base]
    assert send(history)[2:] == history[2:]
