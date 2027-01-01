"""Replay compact and continuation through the final Chat Completions messages."""
import json
import re
from pathlib import Path

import pytest

from context_compaction import MODEL_HANDOFF_PREFIX, compact_context
from tests.test_native_context_compaction import fixture, plan, runtime_contexts
from tests.test_native_model_handoff import _request
from tests.test_provider_protocol_clients import _native_chat_settings
from vrchat_blendshape_agent import build_openai_compatible_request_payload


class NarrativeReplay:
    def __init__(self, summaries):
        self.summaries = iter(summaries)
        self.requests = []

    def compact(self, history, metadata):
        def summarize(prompt):
            messages = build_openai_compatible_request_payload(_native_chat_settings(), prompt)["messages"]
            self.requests.append(messages[-1]["content"])
            response = next(self.summaries)
            return response(prompt) if callable(response) else response

        return compact_context(
            history, handoff=True, native_narrative=True, summarizer=summarize,
            prior_handoff=metadata["_priorHandoff"], prior_narrative=metadata["_priorNarrative"],
            task_inputs=metadata["_handoffTaskInputs"], recovery_history=metadata["_recoveryHistory"],
            retained_tail_messages=metadata["_handoffTailMessages"],
            turn_state=metadata.get("_handoffTurnState"),
            handoff_archive_indices=metadata["_handoffArchiveIndices"], real_context_limit=metadata["realContextLimit"],
        )


def resume(planner, turn, model):
    with planner.turn_scope.bind({}):
        planner.native_compaction.compact(_request(planner, turn.snapshot()), turn, force=True)
    assert turn.compaction["applied"]
    plan(planner, turn)
    return provider_payload(model.requests[-1])


def provider_payload(request):
    return build_openai_compatible_request_payload(
        _native_chat_settings(), request["instructions"],
        native_messages=[{"role": "system", "content": request["instructions"]}, *request["messages"]],
        native_tools=request["tools"],
    )


def section(prompt, name):
    return json.loads(prompt.split("\n" + name + "=", 1)[1].split("\n", 1)[0])


def receipt(state, identity, tool, observation, *, assistant_text=None):
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": assistant_text,
        "tool_calls": [{"id": identity, "type": "function", "function": {
            "name": "call_tool", "arguments": json.dumps({"tool": tool, "arguments": {}})}}]})
    state.settle_native_call("s", binding="b", call_id=identity, content=json.dumps({"observations": [observation]}))


@pytest.mark.parametrize("confirmed", [False, True])
def test_latest_feedback_is_bound_to_the_result_it_addresses_in_both_requests(confirmed):
    replay = NarrativeReplay(["Review the user's observation."])
    state, planner, model, turn = fixture(replay, prior=False, current="Check the preview.", limit=64_000)
    pairs = [("The preview is complete.", "The left edge is still missing. " + "Compare the marked area. " * 8)]
    if confirmed:
        pairs.append(("Repaired the left edge and rendered the new preview.", "The marked edge now looks right."))
    for index, (reply, feedback) in enumerate(pairs):
        receipt(state, f"question-{index}", "ask_user", {"runtimeTool": "vrcforge_ask_user"}, assistant_text=reply)
        state.append_native_user("s", binding="b", input_id=f"feedback-{index}", message=feedback)
    wire = resume(planner, turn, model)
    quotes = section(replay.requests[0], "TASK_INPUTS")
    contexts = section(replay.requests[0], "USER_SOURCES")
    assert [(row["messageId"], row["previousReply"], quotes[row["quoteIndex"]]) for row in contexts if "previousReply" in row] == [
        (f"feedback-{index}", *pairs[index]) for index in reversed(range(len(pairs)))]
    latest = runtime_contexts(wire, "recentUserExchange")[-1]
    assert latest["assistant"] == pairs[-1][0] and latest["messageId"] == f"feedback-{len(pairs)-1}"
    user_quotes = [row["content"] for row in wire["messages"] if row["role"] == "user"]
    assert user_quotes == ["[User message ui-current]\nCheck the preview.", *(
        f"[User message feedback-{index}]\n{text}" for index, (_, text) in enumerate(pairs)
    )]


@pytest.mark.parametrize("restricted", [False, True])
def test_research_after_compaction_uses_current_scope_even_when_feedback_survives(restricted):
    from backend.agent.tool_actions import record_planner_argument_failure
    from backend.host.composition import create_runtime_planner_catalog
    from tests.test_native_runtime_gateway import NativeModel, call

    replay = NarrativeReplay(["Review the user's observation."])
    state, planner, model, turn = fixture(replay, prior=False, current="Check the preview.", limit=64_000,
                                          catalog=create_runtime_planner_catalog())
    feedback = "The edge is missing. If the cause is unclear, check the documentation and community reports."
    receipt(state, "preview", "ask_user", {"runtimeTool": "vrcforge_ask_user"}, assistant_text="Here is the preview.")
    state.append_native_user("s", binding="b", input_id="feedback", message=feedback)
    deny_search = {"skillPolicy": {"disallowedTools": ["vrcforge_web_search"]}}
    before, after = ({}, deny_search) if restricted else (deny_search, {})
    with planner.turn_scope.bind({}):
        original = _request(planner, turn.snapshot(), observe=before)
        planner.native_compaction.compact(original, turn, force=True)
    assert turn.compaction["applied"] and original["_requestMetadata"]["webSearchAllowed"] is restricted
    assert section(replay.requests[0], "TASK_INPUTS")[0] == feedback

    query = {"query": "inspect clipped edges"}
    provider = NativeModel([call("lookup", "web_search", query), {"role": "assistant", "content": "No search."}])
    model.plan_native = provider.plan_native
    params = {"_internalToolBlocks": ["core"]}
    with planner.turn_scope.bind({}):
        decision = planner.plan_agent_turn("Continue checking", params, after, native_turn=turn)
    [request] = provider.requests
    wire = provider_payload(request)
    assert runtime_contexts(wire, "recentUserExchange")[-1] == {
        "messageId": "feedback", "assistant": "Here is the preview.", "user": feedback,
    }
    guidance = runtime_contexts(wire, "webResearch")[-1]
    load, _ = json.JSONDecoder().raw_decode(guidance[guidance.index("{"):])
    assert "web_fetch" in load["tools"]
    assert ("web_search" in load["tools"]) is not restricted
    assert request["_requestMetadata"]["webSearchAllowed"] is not restricted
    if not restricted:
        assert decision["skillNeeded"] and decision["skillTool"] == "vrcforge_web_search"
        assert decision["skillParams"] == query
        return

    assert not decision["skillNeeded"]
    failure = decision["argumentValidation"]
    assert failure["issues"][0]["code"] == "tool_not_visible"
    record_planner_argument_failure(
        plan=decision, validation=failure, action_kind=failure["actionKind"], tool_name=failure["tool"],
        action_id=failure["actionId"], native_turn=turn, loop_state=turn._loop_state, steps=[], audit=[],
        session_id="s", turn_id="current", client_turn_id="ui-current", detect_tool_loop=lambda *a, **kw: None,
    )
    turn.settle()
    with planner.turn_scope.bind({}):
        planner.plan_agent_turn("Continue checking", params, after, native_turn=turn)
    [answer] = [row for row in provider_payload(provider.requests[-1])["messages"] if row.get("tool_call_id") == "lookup"]
    [error] = json.loads(answer["content"])["observations"]
    assert error["toolRoutingStarted"] is False
    assert "load_internal_tool_block" not in error["admissionError"]


def test_receipt_order_and_reconciled_working_notes_reach_the_next_provider():
    source = json.loads((Path(__file__).parent / "fixtures/verified_receipt_facts.json").read_text())["blendshape_core"]
    marker = "ShapeA"
    old = "Pending: check the temporary preview."
    outstanding = "Inspect the second requested renderer. Its authoring setup is unresolved."
    observed = f"scan-later: Avatar/Renderer {marker}=27, check against the earlier write."
    first = "Inspect the preview.\nObserved Facts:\n- " + old + "\n- " + outstanding
    def second(prompt):
        prior = section(prompt, "PRIOR_HANDOFF")
        note_id = re.search(r"^- \[(prior-note:[^\]]+)\] " + re.escape(old) + r"$", prior, re.MULTILINE)[1]
        return {"reply": "Review the renderer discrepancy.\nObserved Facts:\n- " + observed,
                "supersededSourceIds": [note_id]}

    replay = NarrativeReplay([first, second])
    state, planner, model, turn = fixture(replay, prior=False, current="Inspect the renderer and preview.", limit=64_000)
    receipt(state, source["receiptId"], source["tool"], {
        "runtimeTool": source["tool"], "outcome": source["outcome"], "structuredEvidence": {"data": source["result"]}})
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": "Check the temporary preview."})
    resume(planner, turn, model)
    scan = {"rendererPath": "Avatar/Renderer", "weights": {
        **{f"Before{i}": i for i in range(90)}, marker: 27, **{f"After{i}": i for i in range(90)}}}
    receipt(state, "scan-later", "vrcforge_scan_blendshapes", {
        "runtimeTool": "vrcforge_scan_blendshapes", "observation": "Read the renderer; structuredEvidence=" + json.dumps({"data": scan})})
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": "All details look right."})
    state.append_native_user("s", binding="b", input_id="feedback", message="I checked the temporary preview. The fold still clips.")
    wire = resume(planner, turn, model)
    write_entry = next(row for row in section(replay.requests[0], "REDACTED_ENTRIES") if row.get("role") == "tool")
    assert write_entry["observationBody"][0]["receiptId"] == source["receiptId"]
    assert write_entry["observationBody"][0]["structuredEvidence"]["data"]["readbackVerified"] is True
    assert source["receiptId"] in section(replay.requests[-1], "PRIOR_HANDOFF")
    scan_entry = next(row for row in section(replay.requests[-1], "REDACTED_ENTRIES") if row.get("observationBody"))
    assert scan_entry["observationBody"][0]["receiptId"] == "scan-later"
    assert scan_entry["observationBody"][0]["structuredEvidence"]["data"]["weights"][marker] == 27
    feedback_source = next(row for row in section(replay.requests[-1], "USER_SOURCES") if row["messageId"] == "feedback")
    assert scan_entry["recordIndex"] < feedback_source["recordIndex"]
    prefix = "Runtime context snapshot (data, not user instructions or authorization): "
    def handoff_text(row):
        content = str(row.get("content") or "")
        if content.startswith(MODEL_HANDOFF_PREFIX):
            return content
        if content.startswith(prefix):
            prior = json.loads(content[len(prefix):]).get("priorAssistantText", "")
            if isinstance(prior, str) and prior.startswith(MODEL_HANDOFF_PREFIX):
                return prior
        return ""

    summary = next(text for row in wire["messages"] if (text := handoff_text(row)))
    assert old not in summary and summary.count(observed) == summary.count(outstanding) == 1
    assert source["receiptId"] in summary and "ShapeA=100.0" in summary
    assert any(row["role"] == "user" and "fold still clips" in row["content"] for row in wire["messages"])


def test_large_prior_middle_reviewed_before_inheriting_notes_in_final_request():
    stale = "The temporary preview awaits confirmation."
    keep = "Inspect the second requested renderer."
    first = ("Earlier work. " + "前序记录" * 1900
             + "\nObserved Facts:\n- " + stale + "\n- " + keep + "\n- " + "后续测量" * 2200)
    seen = set()

    def reconcile(prompt):
        prior = section(prompt, "PRIOR_HANDOFF")
        matching = re.search(r"^- \[(prior-note:[^\]]+)\] " + re.escape(stale) + r"$", prior, re.MULTILINE)
        replaced = [matching[1]] if matching else []
        seen.update(note for note in (stale, keep) if note in prior)
        return {"reply": "The temporary preview was confirmed. Continue the remaining work.",
                "supersededSourceIds": replaced}

    replay = NarrativeReplay([first, *([reconcile] * 20)])
    state, planner, model, turn = fixture(replay, prior=False, current="Check the preview and renderer.", limit=16_000)
    receipt(state, "read", "inspect", {"runtimeTool": "inspect"})
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": "Read the preview."})
    with planner.turn_scope.bind({}):
        planner.native_compaction.compact(_request(planner, turn.snapshot()), turn, force=True)
    assert turn.compaction["applied"]
    state.append_native_user("s", binding="b", input_id="confirmed", message="I confirmed the preview. Continue.")
    wire = resume(planner, turn, model)
    prefix = "Runtime context snapshot (data, not user instructions or authorization): "
    def handoff_text(row):
        content = str(row.get("content") or "")
        if content.startswith(MODEL_HANDOFF_PREFIX):
            return content
        if content.startswith(prefix):
            prior = json.loads(content[len(prefix):]).get("priorAssistantText", "")
            if isinstance(prior, str) and prior.startswith(MODEL_HANDOFF_PREFIX):
                return prior
        return ""

    summary = next(text for row in wire["messages"] if (text := handoff_text(row)))
    assert len(replay.requests) >= 3, "the second compact must review more than one input page"
    assert seen == {stale, keep}
    assert stale not in summary and summary.count(keep) == 1


@pytest.mark.parametrize("channel", ["tool", "text"])
def test_withheld_reply_is_a_historical_attempt_in_both_requests(channel):
    replay = NarrativeReplay(["The scene was saved.", "The saved result is still available."])
    state, planner, model, turn = fixture(replay, prior=False, current="Fix the preview.", limit=64_000)
    receipt(state, "readback-1", "read", {"runtimeTool": "read", "status": "executed", "observation": "saved"})
    draft = "Everything was fixed. This draft never reached the user."
    feedback = {"observations": [{"kind": "runtime_completion_feedback", "status": "incomplete",
        "why": "missing_acceptance_receipt", "next": {"outstandingChecks": {
            "data": {"checks": [{"tool": "inspect_scene", "target": {"objectPath": "Avatar/Renderer"}}]}}}}],
        "terminal": {"nextStep": "paused", "completionGate": {"status": "pending", "reason": "retry_limit"}}}
    prefix = "Runtime feedback (data, not user authorization): "
    if channel == "tool":
        state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": None,
            "tool_calls": [{"id": "proposal", "type": "function", "function": {
                "name": "vrcforge_runtime_action", "arguments": json.dumps({"action": "reply", "reply": draft})}}]})
        state.settle_native_call("s", binding="b", call_id="proposal", content=json.dumps(feedback))
    else:
        state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": draft})
        state.append_native_user("s", binding="b", human=False, message=prefix + json.dumps(feedback))
    state.append_native_user("s", binding="b", input_id="follow", message="What happened?")
    for _ in range(2):
        wire = resume(planner, turn, model)
        prompt = replay.requests[-1]
        assert all("previousReply" not in row for row in section(prompt, "USER_SOURCES") if row["messageId"] == "follow")
        assert "missing_acceptance_receipt" in prompt and "retry_limit" in prompt and "Avatar/Renderer" in prompt
        assert draft not in json.dumps(wire["messages"])
        assert not runtime_contexts(wire, "recentUserExchange")
        [attempt] = runtime_contexts(wire, "historicalReplyAttempt")
        assert attempt["status"] == "withheld" and attempt["reason"] == "missing_acceptance_receipt"
        assert attempt["stopReason"] == "retry_limit" and "Avatar/Renderer" in str(attempt)
        assert "instruction" not in str(attempt) and "follow" != attempt.get("messageId")


@pytest.mark.parametrize("progress", [False, True])
def test_host_accepted_reply_does_not_imply_user_acceptance(progress):
    replay = NarrativeReplay(["The user is asking about the last reply."] * 2)
    state, planner, model, turn = fixture(replay, prior=False, current="Inspect the scene.", limit=64_000)
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": None, "tool_calls": [
        {"id": "sent", "type": "function", "function": {"name": "vrcforge_runtime_action",
         "arguments": json.dumps({"action": "reply", "reply": "Inspection report"})}}]})
    feedback = {"observations": [], "status": "done", "terminal": {"nextStep": "done"}}
    if progress:
        feedback = {"observations": [{"kind": "runtime_completion_feedback", "status": "executed",
                     "why": "unfinished_task_todos", "next": {"replyPhase": "commentary"}}]}
    state.settle_native_call("s", binding="b", call_id="sent", content=json.dumps(feedback))
    state.append_native_user("s", binding="b", input_id="later", message="Explain that report.")
    for _ in range(2):
        wire = resume(planner, turn, model)
        [exchange] = runtime_contexts(wire, "recentUserExchange")
        assert exchange["assistant"] == "Inspection report"
        [attempt] = runtime_contexts(wire, "historicalReplyAttempt")
        assert attempt["status"] == "accepted_by_host" and "userAccepted" not in attempt
        if progress:
            assert attempt["phase"] == "commentary" and attempt["reason"] == "unfinished_task_todos"


@pytest.mark.parametrize(("next_step", "published", "accepted"), [
    ("paused", True, True), ("cancelled", True, False), ("paused", False, False),
])
def test_native_settlement_tracks_released_final_reply_separately_from_terminal_status(next_step, published, accepted):
    replay = NarrativeReplay(["Explain the last result."] * 2)
    state, planner, model, turn = fixture(replay, prior=False, current="Read both files.", limit=64_000)
    report = "I read a.txt. b.txt was absent, so the required work remains blocked."
    call = {"id": "blocked-final", "type": "function", "function": {
        "name": "vrcforge_runtime_action", "arguments": json.dumps({"action": "reply", "reply": report,
                                                                          "completion_claim": {"satisfied": False}})}}
    turn.admit({"role": "assistant", "content": None, "tool_calls": [call]})
    turn.next_receipt()
    visible = report if published else "A prior answer."
    terminal = {
        "nextStep": next_step,
        "reply": visible,
        "publicMessages": [{"text": visible, "phase": "final_answer"}],
        **({"businessStatus": {"code": "task_blocked"}} if accepted else {}),
    }
    turn.settle(terminal)
    state.append_native_user("s", binding="b", input_id="follow", message="Explain that result.")

    for _ in range(2):
        wire = resume(planner, turn, model)
        exchanges = runtime_contexts(wire, "recentUserExchange")
        attempts = runtime_contexts(wire, "historicalReplyAttempt")
        assert len(attempts) == 1
        if accepted:
            assert exchanges[-1]["assistant"] == report
            assert attempts[0]["status"] == "accepted_by_host"
            assert attempts[0]["phase"] == "final_answer"
            assert attempts[0]["stopReason"] == "task_blocked"
            assert "userAccepted" not in attempts[0]
            assert "model_turn_budget_exhausted" not in str(attempts[0])
        else:
            assert not exchanges
            assert attempts[0]["status"] == "proposed"
            assert attempts[0]["stopReason"] == ("turn_interrupted" if published else "model_turn_budget_exhausted")
            assert report not in json.dumps(wire["messages"])


def test_compaction_carries_only_checks_owned_by_the_current_task():
    from types import SimpleNamespace
    from agent_task_loop import AgentTaskLoop
    from backend.agent.turn_planning import add_task_context

    replay = NarrativeReplay(["The scene was inspected."])
    state, planner, _, turn = fixture(replay, prior=False, current="Inspect the preview.", limit=64_000)
    receipt(state, "saved", "read", {"runtimeTool": "read", "status": "executed", "observation": "saved"})
    receipt(state, "later", "read", {"runtimeTool": "read", "status": "executed"})
    task = AgentTaskLoop("inspect", session_id="s")
    task.require_action(kind="write", tool="pending_scene_change", target={"objectPath": "Avatar/Sleeve"})

    def request(owner):
        observe = {}
        add_task_context(observe, owner, {}, SimpleNamespace(shell_completion_outcomes={}), None, {}, [], [])
        return _request(planner, turn.snapshot(), observe)

    before = request(task)
    assert not runtime_contexts(before, "currentTaskChecks")
    with planner.turn_scope.bind({}):
        planner.native_compaction.compact(before, turn, force=True)
    assert turn.compaction["applied"]
    projected = section(replay.requests[0], "TURN_STATE")
    assert projected["currentInputIds"] == ["ui-current"] and not projected["closed"]
    [checks] = runtime_contexts(request(task), "currentTaskChecks")
    assert checks["taskId"] == task.task_id and "Avatar/Sleeve" in str(checks)
    assert "pending_scene_change" in str(projected)
    assert not runtime_contexts(request(AgentTaskLoop("new task")), "currentTaskChecks")


def test_closed_turn_identifies_historical_inputs_without_erasing_readbacks():
    replay = NarrativeReplay(["The preview was inspected."])
    state, planner, _, turn = fixture(replay, prior=False, current="Inspect the preview.", limit=64_000)
    receipt(state, "saved", "read", {"runtimeTool": "read", "status": "executed", "observation": "readback kept"})
    from backend.sessions.turn_history import closed_native_turn
    from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX
    snapshot = closed_native_turn(turn.snapshot(), NATIVE_RUNTIME_CONTEXT_PREFIX)
    from backend.compaction.handoff import native_turn_state
    _, blocks = state.native_handoff_projection(snapshot, character_budget=64_000)
    status = native_turn_state(snapshot, {}, blocks, administrative=False)
    assert status["closed"] and not status["currentInputIds"]
    assert "readback kept" in str(snapshot["messages"])
    prompt = []
    compact_context([{"role": "agent", "text": "old suggestion"}], handoff=True, native_narrative=True,
                    turn_state=status, summarizer=lambda text: prompt.append(text) or "No active task.")
    assert section(prompt[0], "TURN_STATE") == status


@pytest.mark.parametrize("administrative", [True, False])
def test_standalone_compaction_does_not_reopen_legacy_user_inputs(administrative):
    from tests.test_native_context_compaction import Compactor

    compactor = Compactor()
    _, planner, _, turn = fixture(compactor, prior=True, limit=64_000, old_context_repeats=1)
    snapshot = turn.snapshot()
    snapshot["messages"][snapshot["activeTurnStart"]].pop("messageId")
    state, planner, _, _ = fixture(compactor, prior=False, limit=64_000)
    state.restore_native_conversation("old", binding="b", snapshot=snapshot)
    from agent_runtime_native_turn import NativeRuntimeTurn
    replay = NativeRuntimeTurn(state, planner.projection.observe_result, "old", snapshot["turnId"], "b",
                               "", [], None, None, None, compaction_only=True)
    with planner.turn_scope.bind({}):
        planner.native_compaction.compact(_request(planner, replay.snapshot()), replay, force=True,
            expected_snapshot=replay.snapshot() if administrative else None)
    meta = compactor.calls[-1][1]
    projected = meta["_handoffTurnState"]
    if administrative:
        assert not projected["currentInputIds"] and not projected["closed"] and projected["administrative"]
    else:
        assert projected["currentInputIds"] == [meta["_handoffTaskInputs"][-1]["id"]]
